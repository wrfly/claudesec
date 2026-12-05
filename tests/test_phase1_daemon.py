"""Phase 1 unit & integration tests:
- PtyDaemonHost real POSIX PTY lifecycle & WindowsConPtyBackend hook
- UmbSqliteStore SQLite WAL persistence, legacy events/*.json import, ACL, 0ms pub-sub
- DirectApiSecretaryRuntime (Path B) mock Gemini (with Context Caching), Anthropic, OpenAI,
  hot model switch, control toolset, 0ms UMB wakeup loop, conversation persistence
- ClaudeSecDaemon HTTP + RFC 6455 WebSocket API, Bearer token auth, Cockpit HTML,
  decision/todo/reminder/worker endpoints
- Dual-backend config & CLI coexistence (`host: tmux | daemon`, `secretary_agent: direct`)
"""
from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from core.daemon import ClaudeSecDaemon, WebSocketClosed, daemon_status, stop_daemon
from core.direct_secretary import (
    AnthropicProvider,
    DirectApiSecretaryRuntime,
    GeminiProvider,
    OpenAICompatibleProvider,
    create_provider,
)
from core.host import SessionHost, TmuxSessionHost, get_session_host
from core.pty_host import (
    PtyDaemonHost,
    RingTerminalBuffer,
    WindowsConPtyBackend,
    render_plain_lines,
    strip_ansi,
)
from core.secretary_runtime import get_secretary_runtime
from core.umb_store import UmbSqliteStore


def _load_claudesec_module():
    path = REPO / "bin" / "claudesec"
    loader = importlib.machinery.SourceFileLoader("claudesec_phase1_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict | None = None,
    extra_headers: dict[str, str] | None = None,
    raw_body: bytes | None = None,
):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = raw_body
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed
        finally:
            exc.close()


class _MiniWsClient:
    """Minimal RFC 6455 WebSocket client for testing Daemon WS endpoints."""

    def __init__(self, host: str, port: int, path: str, *, origin: str | None = None):
        self.sock = socket.create_connection((host, port), timeout=5.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        origin_hdr = f"Origin: {origin}\r\n" if origin is not None else ""
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"{origin_hdr}"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            resp += chunk
        header_line = resp.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if "101" not in header_line:
            self.sock.close()
            raise RuntimeError(f"WS handshake failed: {header_line}")
        self._buf = bytearray(resp.split(b"\r\n\r\n", 1)[1])

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("WS closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_frame(self, payload: bytes, *, opcode: int = 0x1, fin: bool = True) -> None:
        mask = os.urandom(4)
        first = (0x80 if fin else 0x00) | (opcode & 0x0F)
        header = bytearray([first])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self.send_frame(text.encode("utf-8"), opcode=0x1, fin=True)

    def recv_json(self, timeout: float = 5.0):
        self.sock.settimeout(timeout)
        b1, b2 = self._read_exact(2)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._read_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._read_exact(8))
        payload = self._read_exact(length)
        return json.loads(payload.decode("utf-8"))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# ---------- 1. PtyDaemonHost Tests ----------


class TestPtyDaemonHost(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="claudesec-pty-test-")
        self.host = PtyDaemonHost()

    def tearDown(self) -> None:
        self.host.shutdown_all()
        self.tmp.cleanup()

    def test_implements_session_host_protocol(self) -> None:
        self.assertIsInstance(self.host, SessionHost)
        self.assertEqual(self.host.backend, "daemon")

    def test_ring_buffer_and_ansi_strip(self) -> None:
        self.assertEqual(strip_ansi("\x1b[32mhello\x1b[0m world"), "hello world")
        self.assertEqual(render_plain_lines("abc\rXY\nline2"), ["XYc", "line2"])
        buf = RingTerminalBuffer(max_bytes=4096)
        buf.append(b"A" * 3000)
        buf.append(b"B" * 3000)
        self.assertLessEqual(len(buf.snapshot_bytes()), 4096)
        self.assertTrue(buf.snapshot_text().endswith("B" * 100))

    @unittest.skipIf(sys.platform == "win32", "POSIX PTY test")
    def test_real_pty_spawn_io_resize_attach_and_kill(self) -> None:
        chunks: list[bytes] = []
        ev = threading.Event()

        handle = self.host.spawn(
            "echo-worker",
            self.tmp.name,
            ["/bin/sh"],
            env={"TEST_PTY_MARKER": "PHASE1_OK"},
            cols=100,
            rows=30,
        )
        self.assertTrue(self.host.is_alive(handle))
        self.assertTrue(self.host.alive("echo-worker"))

        def _cb(_sid: str, data: bytes) -> None:
            chunks.append(data)
            if b"MARKER=PHASE1_OK" in b"".join(chunks):
                ev.set()

        detach = self.host.attach(handle, _cb)
        try:
            self.host.resize(handle, 132, 40)
            sess = self.host.get_session(handle)
            self.assertEqual((sess.cols, sess.rows), (132, 40))

            self.host.send_input(handle, "echo MARKER=$TEST_PTY_MARKER", bracketed_paste=False, submit=True, submit_delay=0.02)
            self.assertTrue(ev.wait(timeout=5.0), f"PTY output did not arrive; screen={self.host.peek(handle)!r}")
            screen = self.host.capture_screen(handle, lines=40)
            self.assertIn("MARKER=PHASE1_OK", screen)

            self.host.focus(handle)
            self.assertEqual(self.host.focused_id, handle.id)
        finally:
            detach()

        self.host.kill(handle)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and self.host.is_alive(handle):
            time.sleep(0.05)
        self.assertFalse(self.host.is_alive(handle))

    def test_windows_conpty_placeholder_contract(self) -> None:
        win = WindowsConPtyBackend()
        self.assertEqual(win.platform_name, "win32-conpty")
        with self.assertRaises(NotImplementedError):
            win.spawn_process(["cmd.exe"], ".", {}, 80, 24)


# ---------- 2. UmbSqliteStore Tests ----------


class TestUmbSqliteStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="claudesec-umb-test-")
        self.home = Path(self.tmp.name)
        self.store = UmbSqliteStore(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_wal_mode_and_lifecycle(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        received: list[dict] = []
        unsub = self.store.subscribe(received.append, target="secretary")
        try:
            ev1 = self.store.publish("TYPE: DONE\nDID: built feature", source="worker:w1", target="secretary")
            # Duplicate unkeyed while still 'new' returns same id
            ev_dup = self.store.publish("TYPE: DONE\nDID: built feature", source="worker:w1", target="secretary")
            self.assertEqual(ev1["id"], ev_dup["id"])
            self.assertEqual(len(received), 1)

            self.assertEqual(self.store.mark_delivered([ev1["id"]], conv_id="conv-1"), 1)
            self.assertEqual(self.store.get_event(ev1["id"])["status"], "delivered")

            self.assertEqual(self.store.requeue([ev1["id"]]), 1)
            re = self.store.get_event(ev1["id"])
            self.assertEqual(re["status"], "new")
            self.assertEqual(re["retry_count"], 1)

            self.assertEqual(self.store.mark_acked([ev1["id"]]), 1)
            self.assertEqual(self.store.get_event(ev1["id"])["status"], "acked")

            # After ack, unkeyed identical message is recorded as a new event
            ev2 = self.store.publish("TYPE: DONE\nDID: built feature", source="worker:w1", target="secretary")
            self.assertGreater(ev2["id"], ev1["id"])
        finally:
            unsub()

    def test_large_payload_offload_and_acl(self) -> None:
        big = "X" * (40 * 1024)
        ev = self.store.publish(big, source="worker:w1", target="secretary")
        self.assertIsNotNone(ev["payload_ref"])
        self.assertTrue(Path(ev["payload_ref"]).is_file())
        self.assertEqual(Path(ev["payload_ref"]).read_text(encoding="utf-8"), big)

        # Hub-and-Spoke ACL blocks peer worker-to-worker
        with self.assertRaises(PermissionError):
            self.store.publish("hi peer", source="worker:a", target="worker:b")
        # Directed delegation allowed
        ok_ev = self.store.publish("sub done", source="worker:sub", target="worker:boss", delegator_of_sender="boss")
        self.assertEqual(ok_ev["to"], "worker:boss")

    def test_sync_from_legacy_event_files(self) -> None:
        ev_dir = self.home / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "000001.json").write_text(json.dumps({
            "id": 1, "at": "2026-12-05T10:00:00+08:00", "kind": "report",
            "status": "new", "fp": "fp1", "text": "legacy report 1",
        }), encoding="utf-8")
        self.assertEqual(self.store.sync_from_legacy_events(self.home, target="secretary"), 1)
        # Idempotent second sync
        self.assertEqual(self.store.sync_from_legacy_events(self.home, target="secretary"), 0)
        evs = self.store.list_events(target="secretary")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["text"], "legacy report 1")


# ---------- 3. DirectApiSecretaryRuntime (Path B) Tests ----------


class TestDirectApiSecretaryRuntime(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="claudesec-sec-test-")
        self.home = Path(self.tmp.name)
        self.umb = UmbSqliteStore(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_gemini_context_cache_and_tool_calling(self) -> None:
        calls: list[tuple[str, str, dict]] = []

        def mock_http(method, url, headers, body, timeout):
            calls.append((method, url, body))
            if "/cachedContents" in url:
                return {"name": "cachedContents/test-cache-1"}
            # First generateContent call: return functionCall for write_memory + ask_user
            gen_calls = [c for c in calls if ":generateContent" in c[1]]
            if len(gen_calls) == 1:
                return {
                    "candidates": [{
                        "content": {
                            "parts": [
                                {"functionCall": {"name": "write_memory", "args": {"path": "memory/note.md", "content": "saved note"}}},
                                {"functionCall": {"name": "ask_user", "args": {
                                    "question": "Ship Phase 1?",
                                    "options": [{"label": "A", "description": "Yes", "recommended": True}],
                                    "worker": "w1",
                                }}},
                            ]
                        }
                    }],
                    "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 40, "cachedContentTokenCount": 400},
                }
            return {
                "candidates": [{
                    "content": {"parts": [{"text": "Noted and asked user for confirmation."}]}
                }],
                "usageMetadata": {"promptTokenCount": 550, "candidatesTokenCount": 20, "cachedContentTokenCount": 400},
            }

        provider = GeminiProvider(
            model="gemini-2.5-pro",
            api_key="fake-gemini-key",
            enable_context_cache=True,
            min_cache_chars=10,
            http_client=mock_http,
        )
        sec = DirectApiSecretaryRuntime(
            home=self.home,
            provider=provider,
            system_prompt="You are a test secretary with caching enabled.",
            umb_store=self.umb,
            http_client=mock_http,
        )
        res = sec.handle_user_message("Save a note and ask user about shipping.")
        self.assertEqual(res["text"], "Noted and asked user for confirmation.")
        self.assertEqual(len(res["tool_calls"]), 2)
        self.assertEqual((self.home / "memory" / "note.md").read_text(encoding="utf-8"), "saved note")
        self.assertEqual(len(sec.list_decisions()), 1)
        # Verify Gemini Context Cache was created once and reused across both generateContent calls
        cache_calls = [c for c in calls if "/cachedContents" in c[1]]
        gen_calls = [c for c in calls if ":generateContent" in c[1]]
        self.assertEqual(len(cache_calls), 1)
        self.assertEqual(len(gen_calls), 2)
        self.assertEqual(gen_calls[0][2]["cachedContent"], "cachedContents/test-cache-1")
        self.assertEqual(sec.status_snapshot()["usage_totals"]["cached_tokens"], 800)

        # Verify path traversal protection in read_state_file
        bad = sec._exec_tool(type("TC", (), {"name": "read_state_file", "arguments": {"path": "/etc/passwd"}})())
        self.assertFalse(bad["ok"])
        self.assertIn("outside CLAUDESEC_HOME", bad["error"])

        # Verify persistence across reload
        sec2 = DirectApiSecretaryRuntime(home=self.home, provider=provider)
        self.assertGreaterEqual(len(sec2.status_snapshot()["messages"]), 4)
        self.assertEqual(len(sec2.list_decisions()), 1)

    def test_anthropic_and_openai_hot_switch_and_0ms_umb_wakeup(self) -> None:
        done_ev = threading.Event()
        invoked_cmds: list[list[str]] = []

        def mock_http(method, url, headers, body, timeout):
            if "anthropic.com" in url:
                # First call returns tool_use for exec_claudesec
                if not any(isinstance(m.get("content"), list) and m["content"][0].get("type") == "tool_result" for m in body["messages"]):
                    return {
                        "content": [{"type": "tool_use", "id": "tu_1", "name": "exec_claudesec", "input": {"args": ["status"]}}],
                        "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 50},
                    }
                return {
                    "content": [{"type": "text", "text": "Anthropic handled UMB event."}],
                    "usage": {"input_tokens": 120, "output_tokens": 15, "cache_read_input_tokens": 50},
                }
            # OpenAI-compatible
            return {
                "choices": [{"message": {"content": "OpenAI reply after hot switch."}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 10},
            }

        def fake_runner(cli_args: list[str]) -> dict:
            invoked_cmds.append(cli_args)
            return {"ok": True, "exit_code": 0, "stdout": "workers: w1 running", "stderr": ""}

        provider = AnthropicProvider(model="claude-sonnet-4-5", api_key="fake-ant", http_client=mock_http)
        sec = DirectApiSecretaryRuntime(
            home=self.home,
            provider=provider,
            umb_store=self.umb,
            cmd_runner=fake_runner,
            http_client=mock_http,
        )
        ui_events: list[tuple[str, dict]] = []
        sec.add_ui_listener(lambda et, p: (ui_events.append((et, p)), done_ev.set() if et == "secretary_message" else None))
        sec.start_background_loop()
        try:
            # Silent progress should NOT wake LLM
            self.umb.publish("TYPE: PROGRESS\nDID: step 1", source="worker:w1", target="secretary", wake_policy="silent_batch")
            time.sleep(0.1)
            self.assertFalse(done_ev.is_set())

            # Immediate event wakes Path B secretary in milliseconds (0ms doorbell)
            t0 = time.monotonic()
            ev = self.umb.publish("TYPE: DONE\nDID: finished w1", source="worker:w1", target="secretary", wake_policy="immediate")
            self.assertTrue(done_ev.wait(timeout=3.0))
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            self.assertEqual(invoked_cmds, [["status"]])
            # Event is marked acked in SQLite WAL
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and self.umb.get_event(ev["id"])["status"] != "acked":
                time.sleep(0.02)
            self.assertEqual(self.umb.get_event(ev["id"])["status"], "acked")

            # Hot-switch to OpenAI-compatible provider keeping conversation history
            prev_len = len(sec.status_snapshot()["messages"])
            sec.switch_model("openai", model="deepseek-chat", api_key="fake-oai", base_url="https://api.example.com/v1")
            res2 = sec.handle_user_message("Summarize status")
            self.assertEqual(res2["provider"], "openai")
            self.assertEqual(res2["text"], "OpenAI reply after hot switch.")
            self.assertGreater(len(sec.status_snapshot()["messages"]), prev_len)
        finally:
            sec.stop_background_loop()


# ---------- 4. Daemon HTTP + WebSocket API & Auth Tests ----------


class TestClaudeSecDaemonApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="claudesec-daemon-test-")
        self.home = Path(self.tmp.name)
        # Seed queue.md, notices.md, reminders.json, worker reports.log
        (self.home / "queue.md").write_text(
            "## 待决定\n- [ ] #42 [w1] Choose DB engine\n  A. SQLite WAL (推荐)\n  B. JSON files\n",
            encoding="utf-8",
        )
        (self.home / "notices.md").write_text("## 待办\n- [ ] #7 Review Phase 1 PR\n", encoding="utf-8")
        (self.home / "reminders.json").write_text(
            json.dumps([{"id": "rem-1", "text": "Check nightly build", "at": "2026-12-06T09:00:00"}]),
            encoding="utf-8",
        )
        wdir = self.home / "workers" / "w1"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "reports.log").write_text("TYPE: PROGRESS\nDID: Built PTY host\nNEXT: Run tests\n", encoding="utf-8")

        def mock_http(method, url, headers, body, timeout):
            return {
                "choices": [{"message": {"content": "Daemon secretary ack."}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

        self.umb = UmbSqliteStore(self.home)
        self.sec = DirectApiSecretaryRuntime(
            home=self.home,
            provider=OpenAICompatibleProvider(model="mock-model", api_key="k", http_client=mock_http),
            umb_store=self.umb,
            http_client=mock_http,
        )
        self.daemon = ClaudeSecDaemon(self.home, host="127.0.0.1", port=0, umb_store=self.umb, secretary=self.sec)
        self.info = self.daemon.start(background=True)
        self.base = self.info["url"]
        self.token = self.daemon.token

    def tearDown(self) -> None:
        self.daemon.stop()
        self.tmp.cleanup()

    def test_loopback_only_guard(self) -> None:
        with self.assertRaises(ValueError):
            ClaudeSecDaemon(self.home, host="0.0.0.0", port=0)

    def test_auth_cockpit_and_rest_endpoints(self) -> None:
        # Health is public
        code, health = _http_json(f"{self.base}/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])

        # Cockpit HTML served at /
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{self.base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Agent Secretary", html)

        # Unauthorized API call returns 401
        code, _ = _http_json(f"{self.base}/api/state")
        self.assertEqual(code, 401)
        code, _ = _http_json(f"{self.base}/api/state", token="wrong-token")
        self.assertEqual(code, 401)

        # Authorized /api/state
        code, state = _http_json(f"{self.base}/api/state", token=self.token)
        self.assertEqual(code, 200)
        self.assertEqual(len(state["decisions"]), 1)
        self.assertEqual(len(state["todos"]), 1)
        self.assertEqual(len(state["reminders"]), 1)

        # Worker steps telemetry
        code, steps = _http_json(f"{self.base}/api/workers/w1/steps", token=self.token)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(steps["steps"]), 1)

        # Answer decision #42 -> updates queue.md & emits UMB event
        code, dec_res = _http_json(
            f"{self.base}/api/decisions/q-42/answer",
            method="POST",
            token=self.token,
            body={"answer": "A"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(dec_res["decision"]["status"], "answered")
        self.assertIn("[x] #42", (self.home / "queue.md").read_text(encoding="utf-8"))

        # Complete todo #7
        code, _ = _http_json(f"{self.base}/api/todos/7/done", method="POST", token=self.token, body={})
        self.assertEqual(code, 200)
        self.assertIn("[x] #7", (self.home / "notices.md").read_text(encoding="utf-8"))

        # Cancel reminder
        code, _ = _http_json(f"{self.base}/api/reminders/rem-1/cancel", method="POST", token=self.token, body={})
        self.assertEqual(code, 200)
        code, rems = _http_json(f"{self.base}/api/reminders", token=self.token)
        self.assertEqual(rems["reminders"], [])

        # Secretary chat + model switch
        code, chat = _http_json(
            f"{self.base}/api/secretary/chat",
            method="POST",
            token=self.token,
            body={"text": "Hello secretary"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(chat["reply"]["text"], "Daemon secretary ack.")

        code, sw = _http_json(
            f"{self.base}/api/secretary/model",
            method="POST",
            token=self.token,
            body={"provider": "gemini", "model": "gemini-2.5-flash", "api_key": "k2"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(sw["provider"], "gemini")
        self.assertEqual(sw["model"], "gemini-2.5-flash")

    @unittest.skipIf(sys.platform == "win32", "POSIX PTY WebSocket test")
    def test_websocket_events_and_pty_bidirectional_stream(self) -> None:
        # 1. Events WS
        ws_ev = _MiniWsClient("127.0.0.1", self.daemon.port, f"/ws/events?token={self.token}")
        try:
            hello = ws_ev.recv_json(timeout=3.0)
            self.assertEqual(hello["type"], "hello")

            code, _ = _http_json(
                f"{self.base}/api/events",
                method="POST",
                token=self.token,
                body={"text": "WS_EVENT_PING", "source": "system", "target": "worker:demo"},
            )
            self.assertEqual(code, 201)
            msg = ws_ev.recv_json(timeout=3.0)
            self.assertEqual(msg["type"], "umb_event")
            self.assertEqual(msg["payload"]["text"], "WS_EVENT_PING")
        finally:
            ws_ev.close()

        # 2. Spawn PTY via REST and interact over /ws/pty/<name>
        code, created = _http_json(
            f"{self.base}/api/workers",
            method="POST",
            token=self.token,
            body={"name": "ws-shell", "cmd": ["/bin/sh"], "cwd": str(self.home)},
        )
        self.assertEqual(code, 201)
        sid = created["session"]["id"]

        ws_pty = _MiniWsClient("127.0.0.1", self.daemon.port, f"/ws/pty/{sid}?token={self.token}")
        try:
            snap = ws_pty.recv_json(timeout=3.0)
            self.assertEqual(snap["type"], "snapshot")
            ws_pty.send_text(json.dumps({"type": "input", "data": "echo WS_PTY_STREAM_OK\r"}))
            collected = ""
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and "WS_PTY_STREAM_OK" not in collected:
                pkt = ws_pty.recv_json(timeout=1.0)
                if pkt.get("type") == "output":
                    collected += pkt.get("data", "")
            self.assertIn("WS_PTY_STREAM_OK", collected)
        finally:
            ws_pty.close()
            _http_json(f"{self.base}/api/workers/ws-shell/kill", method="POST", token=self.token, body={})


# ---------- 5. Config & CLI Coexistence Tests ----------


class TestPhase1Coexistence(unittest.TestCase):
    def test_default_tmux_preserved_and_daemon_direct_registered(self) -> None:
        cs = _load_claudesec_module()
        self.assertEqual(cs.DEFAULT_CONFIG["host"], "tmux")
        self.assertEqual(cs.DEFAULT_CONFIG["secretary_agent"], "claude")
        self.assertIn("direct", cs.SECRETARY_AGENTS)
        self.assertFalse(cs.secretary_is_claude_code(override="direct"))
        self.assertTrue(cs.secretary_is_claude_code(override="claude"))
        self.assertTrue(cs.secretary_is_claude_code(override="ttadk"))

        self.assertIsInstance(get_session_host({"host": "tmux"}), TmuxSessionHost)
        self.assertIsInstance(get_session_host({}), TmuxSessionHost)
        self.assertIsInstance(get_session_host({"host": "daemon"}), PtyDaemonHost)
        self.assertIsInstance(get_secretary_runtime("direct"), DirectApiSecretaryRuntime)

    def test_cli_daemon_status_when_stopped(self) -> None:
        with tempfile.TemporaryDirectory(prefix="claudesec-cli-test-") as td:
            env = os.environ.copy()
            env["CLAUDESEC_HOME"] = td
            env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            proc = subprocess.run(
                [sys.executable, str(REPO / "bin" / "claudesec"), "daemon", "status"],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("stopped", proc.stdout)


    def test_cli_daemon_start_status_stop_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="claudesec-cli-daemon-") as td:
            home = Path(td)
            # Pick a free loopback port
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            env = os.environ.copy()
            env["CLAUDESEC_HOME"] = td
            env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            try:
                p_start = subprocess.run(
                    [sys.executable, str(REPO / "bin" / "claudesec"), "daemon", "start", "--port", str(port)],
                    capture_output=True, text=True, env=env, timeout=15,
                )
                self.assertEqual(p_start.returncode, 0, p_start.stderr)
                self.assertIn("started", p_start.stdout)
                self.assertIn("cockpit:", p_start.stdout)

                st = daemon_status(home)
                self.assertTrue(st["running"])
                self.assertTrue(st["healthy"])

                p_stop = subprocess.run(
                    [sys.executable, str(REPO / "bin" / "claudesec"), "daemon", "stop"],
                    capture_output=True, text=True, env=env, timeout=10,
                )
                self.assertEqual(p_stop.returncode, 0, p_stop.stderr)
                self.assertIn("stopped", p_stop.stdout)
                self.assertFalse(daemon_status(home)["running"])
            finally:
                stop_daemon(home)


class TestPhase1ReviewRegressions(unittest.TestCase):
    """Targeted regression tests for all 8 rv-phase1 blocking findings + PoCs."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="claudesec-rv-reg-")
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # Blocker #1: CSWSH & CSRF Origin validation + POST Bearer-only + Content-Type
    def test_blocker1_cswsh_and_csrf_guards(self) -> None:
        daemon = ClaudeSecDaemon(self.home, host="127.0.0.1", port=0)
        info = daemon.start(background=True)
        try:
            base = info["url"]
            tok = daemon.token

            # WS upgrade with evil Origin -> rejected (403)
            with self.assertRaises(RuntimeError) as cm:
                _MiniWsClient("127.0.0.1", daemon.port, f"/ws/events?token={tok}", origin="https://evil.example")
            self.assertIn("403", str(cm.exception))

            # WS upgrade with valid loopback Origin -> allowed (101)
            ws = _MiniWsClient("127.0.0.1", daemon.port, f"/ws/events?token={tok}", origin=f"http://127.0.0.1:{daemon.port}")
            try:
                self.assertEqual(ws.recv_json(timeout=3.0)["type"], "hello")
            finally:
                ws.close()

            # POST with ?token= query param ONLY (no Authorization header) -> 401
            code, _ = _http_json(f"{base}/api/events?token={tok}", method="POST", body={"text": "csrf"})
            self.assertEqual(code, 401)

            # POST with Bearer token + evil Origin -> 403
            code, _ = _http_json(
                f"{base}/api/events",
                method="POST",
                token=tok,
                body={"text": "csrf"},
                extra_headers={"Origin": "https://evil.example"},
            )
            self.assertEqual(code, 403)

            # POST with text/plain Content-Type -> 415
            code, _ = _http_json(
                f"{base}/api/events",
                method="POST",
                token=tok,
                raw_body=b'{"text":"x"}',
                extra_headers={"Content-Type": "text/plain"},
            )
            self.assertEqual(code, 415)
        finally:
            daemon.stop()

    # Blocker #2: Worker name whitelist & path traversal protection
    def test_blocker2_worker_name_validation_and_traversal(self) -> None:
        daemon = ClaudeSecDaemon(self.home, host="127.0.0.1", port=0)
        info = daemon.start(background=True)
        try:
            base = info["url"]
            tok = daemon.token
            for bad in ("..%2F..%2Fetc", "--flag", "foo..bar", "bad%2Fname", "."):
                code, _ = _http_json(f"{base}/api/workers/{bad}/steps", token=tok)
                self.assertEqual(code, 400, f"expected 400 for steps {bad}")
                code, _ = _http_json(f"{base}/api/workers/{bad}/wake", method="POST", token=tok, body={})
                self.assertEqual(code, 400, f"expected 400 for wake {bad}")
                code, _ = _http_json(f"{base}/api/workers/{bad}/shelve", method="POST", token=tok, body={})
                self.assertEqual(code, 400, f"expected 400 for shelve {bad}")
                code, _ = _http_json(f"{base}/api/workers/{bad}/interrupt", method="POST", token=tok, body={})
                self.assertEqual(code, 400, f"expected 400 for interrupt {bad}")

            code, _ = _http_json(
                f"{base}/api/workers",
                method="POST",
                token=tok,
                body={"name": "../escape", "cmd": ["/bin/sh"]},
            )
            self.assertEqual(code, 400)
        finally:
            daemon.stop()

    # Blocker #3 (PoC regression): read_state_file credential deny & write_memory allowlist
    def test_blocker3_credential_leak_and_control_plane_overwrite_poc(self) -> None:
        (self.home / "daemon.token").write_text("SECRET_TOKEN_VALUE\n", encoding="utf-8")
        (self.home / "config.json").write_text('{"api_key":"top-secret"}', encoding="utf-8")
        (self.home / "daemon.json").write_text('{"pid":1}', encoding="utf-8")
        (self.home / "umb.db").write_text("sqlite", encoding="utf-8")
        (self.home / "umb.db-wal").write_text("wal", encoding="utf-8")
        (self.home / "secrets").mkdir(parents=True, exist_ok=True)
        (self.home / "secrets" / "cred.txt").write_text("secret", encoding="utf-8")
        (self.home / "tls.key").write_text("privkey", encoding="utf-8")
        (self.home / ".env").write_text("GEMINI_API_KEY=abc", encoding="utf-8")
        (self.home / "queue.md").write_text("## 待决定\n- [ ] #1 ok\n", encoding="utf-8")

        sec = DirectApiSecretaryRuntime(
            home=self.home,
            provider=OpenAICompatibleProvider(model="m", api_key="k", http_client=lambda *a: {}),
        )
        tc = lambda n, a: type("TC", (), {"name": n, "arguments": a})()

        for forbidden in ("daemon.token", "DAEMON.TOKEN", "config.json", "Config.JSON", "daemon.json", "umb.db", "umb.db-wal", "secrets/cred.txt", "tls.key", ".env"):
            res = sec._exec_tool(tc("read_state_file", {"path": forbidden}))
            self.assertFalse(res["ok"], f"read_state_file should block {forbidden}")

        # Allowed state read
        ok_read = sec._exec_tool(tc("read_state_file", {"path": "queue.md"}))
        self.assertTrue(ok_read["ok"])

        # Blocked control-plane overwrites
        for forbidden_w in ("config.json", "daemon.token", "registry.json", "umb.db", "notes/evil.json"):
            res = sec._exec_tool(tc("write_memory", {"path": forbidden_w, "content": "pwned"}))
            self.assertFalse(res["ok"], f"write_memory should block {forbidden_w}")
        self.assertIn("top-secret", (self.home / "config.json").read_text(encoding="utf-8"))

        # Allowed memory/note writes
        for allowed_w in ("memory/prefs.md", "notes/summary.md", "lessons.md"):
            res = sec._exec_tool(tc("write_memory", {"path": allowed_w, "content": "ok"}))
            self.assertTrue(res["ok"], f"write_memory should allow {allowed_w}")

    # Blocker #4 (PoC regression): daemon stop exits gracefully without 5s SIGKILL deadlock & cleans PTY
    @unittest.skipIf(sys.platform == "win32", "POSIX signal/PTY test")
    def test_blocker4_daemon_stop_graceful_no_deadlock_and_no_orphan_pty(self) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = os.environ.copy()
        env["CLAUDESEC_HOME"] = str(self.home)
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        child_pid = None
        try:
            p_start = subprocess.run(
                [sys.executable, str(REPO / "bin" / "claudesec"), "daemon", "start", "--port", str(port)],
                capture_output=True, text=True, env=env, timeout=15,
            )
            self.assertEqual(p_start.returncode, 0, p_start.stderr)
            tok = (self.home / "daemon.token").read_text(encoding="utf-8").strip()
            # Check token file mode is strictly 0600
            self.assertEqual(os.stat(self.home / "daemon.token").st_mode & 0o777, 0o600)

            code, created = _http_json(
                f"http://127.0.0.1:{port}/api/workers",
                method="POST",
                token=tok,
                body={"name": "orphan-check", "cmd": ["sleep", "60"], "cwd": str(self.home)},
            )
            self.assertEqual(code, 201)
            child_pid = int(created["session"]["pid"])

            t0 = time.monotonic()
            p_stop = subprocess.run(
                [sys.executable, str(REPO / "bin" / "claudesec"), "daemon", "stop"],
                capture_output=True, text=True, env=env, timeout=10,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(p_stop.returncode, 0, p_stop.stderr)
            # Must exit gracefully well below the 5s SIGKILL fallback
            self.assertLess(elapsed, 3.0, f"daemon stop took {elapsed:.2f}s (deadlock?)")

            # Spawned PTY child must have been terminated by pty_host.shutdown_all()
            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.05)
                except OSError:
                    alive = False
                    break
            self.assertFalse(alive, f"PTY child pid {child_pid} was orphaned after daemon stop")
        finally:
            stop_daemon(self.home)
            if child_pid is not None:
                try:
                    os.kill(child_pid, 9)
                except OSError:
                    pass

    # Blocker #5: WS OOM cap, FIN=0 fragmentation reassembly, and /ws/pty socket cleanup on stop()
    @unittest.skipIf(sys.platform == "win32", "POSIX PTY WS test")
    def test_blocker5_ws_fragmentation_oom_and_pty_cleanup(self) -> None:
        daemon = ClaudeSecDaemon(self.home, host="127.0.0.1", port=0)
        info = daemon.start(background=True)
        try:
            base = info["url"]
            tok = daemon.token
            code, created = _http_json(
                f"{base}/api/workers",
                method="POST",
                token=tok,
                body={"name": "frag-shell", "cmd": ["/bin/sh"], "cwd": str(self.home)},
            )
            self.assertEqual(code, 201)
            sid = created["session"]["id"]

            # 1. Fragmented FIN=0 + continuation FIN=1 message works cleanly
            ws = _MiniWsClient("127.0.0.1", daemon.port, f"/ws/pty/{sid}?token={tok}")
            try:
                self.assertEqual(ws.recv_json(timeout=3.0)["type"], "snapshot")
                full = json.dumps({"type": "input", "data": "echo FRAG_OK\r"}).encode("utf-8")
                mid = len(full) // 2
                ws.send_frame(full[:mid], opcode=0x1, fin=False)
                ws.send_frame(full[mid:], opcode=0x0, fin=True)
                out = ""
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and "FRAG_OK" not in out:
                    pkt = ws.recv_json(timeout=1.0)
                    if pkt.get("type") == "output":
                        out += pkt.get("data", "")
                self.assertIn("FRAG_OK", out)
            finally:
                ws.close()

            # 2. Oversized WS frame header (>1 MiB) is rejected without OOM
            ws_big = _MiniWsClient("127.0.0.1", daemon.port, f"/ws/events?token={tok}")
            try:
                self.assertEqual(ws_big.recv_json(timeout=3.0)["type"], "hello")
                # Claim 2 MiB payload without sending 2 MiB; server must close immediately
                hdr = bytearray([0x81, 0x80 | 127]) + struct.pack("!Q", 2 * 1024 * 1024) + b"\x00\x00\x00\x00"
                ws_big.sock.sendall(bytes(hdr))
                ws_big.sock.settimeout(2.0)
                data = ws_big.sock.recv(16)
                # Server sends close frame (0x88) or EOF
                self.assertTrue(data == b"" or (data[0] & 0x0F) == 0x8)
            finally:
                ws_big.close()

            # 3. Tracked /ws/pty client is closed when daemon.stop() runs
            ws_pty2 = _MiniWsClient("127.0.0.1", daemon.port, f"/ws/pty/{sid}?token={tok}")
            self.assertEqual(ws_pty2.recv_json(timeout=3.0)["type"], "snapshot")
            daemon.stop()
            ws_pty2.sock.settimeout(2.0)
            try:
                tail = ws_pty2.sock.recv(16)
                self.assertTrue(tail == b"" or (tail[0] & 0x0F) == 0x8)
            except OSError:
                pass
            finally:
                ws_pty2.close()
        finally:
            daemon.stop()

    # Blocker #6: PTY single-chunk ring cap, duplicate name guard, zombie reaping, write timeout
    @unittest.skipIf(sys.platform == "win32", "POSIX PTY test")
    def test_blocker6_pty_hardening_and_reaping(self) -> None:
        buf = RingTerminalBuffer(max_bytes=4096)
        buf.append(b"Z" * 10000)
        self.assertEqual(len(buf.snapshot_bytes()), 4096)

        host = PtyDaemonHost()
        try:
            h1 = host.spawn("dup-test", str(self.home), ["/bin/sh"])
            with self.assertRaises(ValueError):
                host.spawn("dup-test", str(self.home), ["/bin/sh"])
            host.kill(h1)

            # Short-lived child exits and is reaped (no zombie)
            h_short = host.spawn("short-exit", str(self.home), ["/bin/sh", "-c", "exit 0"])
            sess = host.get_session(h_short)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and (sess.is_alive() or sess.exit_code is None):
                time.sleep(0.05)
            self.assertFalse(sess.is_alive())
            self.assertEqual(sess.exit_code, 0)
        finally:
            host.shutdown_all()

    # Blocker #7: process_turn serialization, error rollback, multi-tool merging, Gemini cache fallback
    def test_blocker7_concurrency_rollback_multitool_and_cache_fallback(self) -> None:
        # 1. Consecutive role="tool" merged into single role="user" for Anthropic & Gemini
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "t1", "name": "a", "arguments": {}},
                {"id": "t2", "name": "b", "arguments": {}},
            ]},
            {"role": "tool", "tool_call_id": "t1", "name": "a", "content": '{"ok":true}'},
            {"role": "tool", "tool_call_id": "t2", "name": "b", "content": '{"ok":true}'},
        ]
        ant = AnthropicProvider._to_anthropic_messages(msgs)
        self.assertEqual(len(ant), 3)
        self.assertEqual(ant[2]["role"], "user")
        self.assertEqual(len(ant[2]["content"]), 2)

        gem = GeminiProvider._to_gemini_contents(msgs)
        self.assertEqual(len(gem), 3)
        self.assertEqual(gem[2]["role"], "user")
        self.assertEqual(len(gem[2]["parts"]), 2)

        # 2. Gemini cachedContent 404 triggers cache invalidation & inline retry
        gem_calls: list[dict] = []

        def mock_gem_404(method, url, headers, body, timeout):
            if "/cachedContents" in url:
                return {"name": "cachedContents/expired-1"}
            gem_calls.append(dict(body))
            if len(gem_calls) == 1:
                raise RuntimeError("HTTP 404 from generateContent: cachedContent not found")
            return {"candidates": [{"content": {"parts": [{"text": "recovered inline"}]}}]}

        gp = GeminiProvider(model="gemini-2.5-pro", api_key="k", enable_context_cache=True, min_cache_chars=5, http_client=mock_gem_404)
        resp = gp.complete([{"role": "user", "content": "hi"}], [], "system prompt long enough")
        self.assertEqual(resp.text, "recovered inline")
        self.assertEqual(len(gem_calls), 2)
        self.assertIn("cachedContent", gem_calls[0])
        self.assertNotIn("cachedContent", gem_calls[1])
        self.assertIn("systemInstruction", gem_calls[1])

        # 3. process_turn rollback on provider error + serialization under concurrency
        in_flight = 0
        max_concurrent = 0
        fail_first = True

        def mock_oai(method, url, headers, body, timeout):
            nonlocal in_flight, max_concurrent, fail_first
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            try:
                time.sleep(0.05)
                if fail_first:
                    fail_first = False
                    raise RuntimeError("transient 503")
                return {"choices": [{"message": {"content": "ok"}}]}
            finally:
                in_flight -= 1

        sec = DirectApiSecretaryRuntime(
            home=self.home,
            provider=OpenAICompatibleProvider(model="m", api_key="k", http_client=mock_oai),
        )
        with self.assertRaises(RuntimeError):
            sec.handle_user_message("will fail")
        # Dangling user message must be rolled back
        self.assertEqual(len(sec.status_snapshot()["messages"]), 0)

        t1 = threading.Thread(target=sec.handle_user_message, args=("msg1",))
        t2 = threading.Thread(target=sec.handle_user_message, args=("msg2",))
        t1.start(); t2.start()
        t1.join(); t2.join()
        self.assertEqual(max_concurrent, 1)
        roles = [m["role"] for m in sec.status_snapshot()["messages"]]
        self.assertEqual(roles, ["user", "assistant", "user", "assistant"])

    # Blocker #8 (PoC regression): sync_from_legacy_events with to != target must not crash
    def test_blocker8_legacy_sync_different_target_idempotent_poc(self) -> None:
        ev_dir = self.home / "events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "000001.json").write_text(json.dumps({
            "id": 1, "at": "2026-12-05T10:00:00+08:00", "kind": "send",
            "status": "new", "fp": "fp-w1", "to": "worker:w1", "text": "hello w1",
        }), encoding="utf-8")
        store = UmbSqliteStore(self.home)
        self.assertEqual(store.sync_from_legacy_events(self.home, target="secretary"), 1)
        # Second sync with target="secretary" (while rec["to"] == "worker:w1") must NOT raise IntegrityError
        self.assertEqual(store.sync_from_legacy_events(self.home, target="secretary"), 0)
        evs = store.list_events(target="worker:w1")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["text"], "hello w1")


if __name__ == "__main__":
    unittest.main()
