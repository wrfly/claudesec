"""Local Persistent Daemon with HTTP + WebSocket API & Cockpit Server (Phase 1).

Implements design.md §2.3–2.4:
- Binds strictly to `127.0.0.1` with per-user Bearer token (`<home>/daemon.token`, mode 0600)
- Zero external dependencies: stdlib `ThreadingHTTPServer` + minimal RFC 6455 WebSocket
- Hosts:
  - `PtyDaemonHost` (live PTY sessions & bidirectional WS streaming `/ws/pty/<id>`)
  - `UmbSqliteStore` (SQLite WAL event bus + legacy `events/*.json` compatibility)
  - Optional `DirectApiSecretaryRuntime` (Path B 0ms event-driven direct API secretary)
  - Built-in Three-Column Web Cockpit MVP (`GET /` -> `core/cockpit.html`)
"""
from __future__ import annotations

import base64
import contextlib
from datetime import datetime, timezone
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import queue
import re
import secrets
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence

from core.direct_secretary import DirectApiSecretaryRuntime
from core.pty_host import PtyDaemonHost
from core.umb_store import UmbSqliteStore

DEFAULT_DAEMON_HOST = "127.0.0.1"
DEFAULT_DAEMON_PORT = 17830
MAX_WS_MESSAGE_BYTES = 1024 * 1024  # 1 MiB cap per frame and reassembled WS message
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_WORKER_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_STATE_FILE_LOCK = threading.RLock()


def _validate_worker_name(name: str) -> str:
    """Validate worker name against path traversal and CLI flag injection."""
    s = str(name or "").strip()
    if not s or s == "." or ".." in s or s.startswith("-") or not _WORKER_NAME_RE.fullmatch(s):
        raise ValueError(f"invalid worker name: {name!r}")
    return s


def _unique_tmp_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------- Minimal RFC 6455 WebSocket Helper ----------


class WebSocketClosed(Exception):
    pass


class WebSocketConnection:
    """Minimal RFC 6455 WebSocket framing over a raw connected TCP socket."""

    def __init__(self, sock: socket.socket, *, max_message_bytes: int = MAX_WS_MESSAGE_BYTES):
        self.sock = sock
        self._send_lock = threading.Lock()
        self.max_message_bytes = max(1024, int(max_message_bytes))
        self.closed = False

    @staticmethod
    def accept_key(client_key: str) -> str:
        digest = hashlib.sha1((client_key.strip() + _WS_GUID).encode("ascii")).digest()
        return base64.b64encode(digest).decode("ascii")

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except (OSError, ValueError) as exc:
                raise WebSocketClosed(f"recv error: {exc}") from exc
            if not chunk:
                raise WebSocketClosed("EOF")
            buf.extend(chunk)
        return bytes(buf)

    def send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        if self.closed:
            return
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        with self._send_lock:
            if self.closed:
                return
            try:
                self.sock.sendall(bytes(header) + payload)
            except OSError:
                self.closed = True
                raise WebSocketClosed("send failed")

    def send_text(self, text: str) -> None:
        self.send_frame(text.encode("utf-8"), opcode=0x1)

    def send_json(self, obj: Any) -> None:
        self.send_text(json.dumps(obj, ensure_ascii=False))

    def _read_single_frame(self, timeout: Optional[float]) -> Optional[tuple[bool, int, bytes]]:
        if self.closed:
            raise WebSocketClosed("already closed")
        if timeout is not None:
            try:
                readable, _, _ = select.select([self.sock], [], [], timeout)
            except (OSError, ValueError) as exc:
                raise WebSocketClosed(f"select error: {exc}") from exc
            if not readable:
                return None
        b1, b2 = self._recv_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._recv_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._recv_exact(8))
        if length > self.max_message_bytes:
            self.close(code=1009)
            raise WebSocketClosed(f"message too large: {length} > {self.max_message_bytes}")
        mask_key = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length) if length else b""
        if masked and payload:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv_message(self, timeout: Optional[float] = None) -> Optional[str]:
        """Receive one (possibly fragmented) text/binary message with OOM protection."""
        fragments: Optional[bytearray] = None
        first = True
        while True:
            frame = self._read_single_frame(timeout if first else max(timeout or 5.0, 5.0))
            if frame is None:
                if fragments is None:
                    return None
                raise WebSocketClosed("fragment timeout")
            first = False
            fin, opcode, payload = frame

            if opcode == 0x8:  # close
                self.close()
                raise WebSocketClosed("client close")
            if opcode == 0x9:  # ping (may interleave fragments)
                with contextlib.suppress(WebSocketClosed):
                    self.send_frame(payload, opcode=0xA)
                if fragments is None:
                    return None
                continue
            if opcode == 0xA:  # pong
                if fragments is None:
                    return None
                continue

            if opcode in (0x1, 0x2):
                if fragments is not None:
                    self.close(code=1002)
                    raise WebSocketClosed("unexpected data frame during fragmentation")
                if fin:
                    return payload.decode("utf-8", errors="replace")
                fragments = bytearray(payload)
                continue

            if opcode == 0x0:  # continuation
                if fragments is None:
                    self.close(code=1002)
                    raise WebSocketClosed("unexpected continuation frame")
                if len(fragments) + len(payload) > self.max_message_bytes:
                    self.close(code=1009)
                    raise WebSocketClosed("reassembled message too large")
                fragments.extend(payload)
                if fin:
                    return bytes(fragments).decode("utf-8", errors="replace")
                continue

            return None

    def close(self, code: Optional[int] = None) -> None:
        if self.closed:
            return
        with self._send_lock:
            if self.closed:
                return
            self.closed = True
            close_payload = struct.pack("!H", code) if code is not None else b""
            frame = bytes([0x88, len(close_payload)]) + close_payload
            with contextlib.suppress(OSError):
                self.sock.sendall(frame)
            with contextlib.suppress(OSError):
                self.sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                self.sock.close()


# ---------- State Readers (Compatible with existing ~/.claudesec/ files) ----------


def _read_json_file(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    with contextlib.suppress(OSError, ValueError):
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def _parse_queue_md(home: Path) -> list[dict[str, Any]]:
    """Parse open decision queue items from `<home>/queue.md`."""
    path = home / "queue.md"
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    items: list[dict[str, Any]] = []
    section = ""
    current: Optional[dict[str, Any]] = None
    for line in text.splitlines():
        if line.startswith("## "):
            section = line[3:].strip()
            current = None
            continue
        m = re.match(r"^- \[([ xX])\]\s+#(\d+)(?:@[\d-]+)?\s+(.*)$", line)
        if m:
            checked = m.group(1).lower() == "x"
            num = m.group(2)
            body = m.group(3).strip()
            worker = ""
            wm = re.search(r"\[([a-zA-Z0-9._-]+)\]", body)
            if wm:
                worker = wm.group(1)
            sec_lower = section.lower()
            is_closed = checked or ("done" in sec_lower) or ("已决定" in section) or ("已处理" in section)
            item = {
                "id": f"q-{num}",
                "number": int(num),
                "source": "queue.md",
                "section": section,
                "status": "answered" if is_closed else "pending",
                "question": body,
                "details": [],
                "options": [],
                "worker": worker,
            }
            if not is_closed:
                items.append(item)
                current = item
            else:
                current = None
        elif current is not None and (line.startswith("  ") or line.startswith("\t")):
            stripped = line.strip()
            if stripped:
                current["details"].append(stripped)
                opt_m = re.match(r"^(?:[-*]\s+)?([A-D1-4])[\.\)、:：]\s*(.+)$", stripped)
                if opt_m:
                    label = opt_m.group(1)
                    desc = opt_m.group(2).strip()
                    rec = ("推荐" in desc) or ("recommended" in desc.lower())
                    current["options"].append({
                        "label": label,
                        "description": desc,
                        "recommended": rec,
                    })
    return items


def _mark_queue_item_answered(home: Path, number: int, answer: str) -> bool:
    """Mark `#<number>` answered in `<home>/queue.md` (locked, atomic)."""
    path = home / "queue.md"
    with _STATE_FILE_LOCK:
        if not path.is_file():
            return False
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        pat = re.compile(rf"^(- )\[ \]( #{number}\b.*)$")
        changed = False
        new_lines: list[str] = []
        for line in lines:
            m = pat.match(line)
            if m and not changed:
                new_lines.append(f"{m.group(1)}[x]{m.group(2)} — 用户决策：{answer}")
                changed = True
            else:
                new_lines.append(line)
        if changed:
            tmp = _unique_tmp_path(path)
            tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            tmp.replace(path)
        return changed


def _parse_notices_md(home: Path) -> list[dict[str, Any]]:
    """Parse open to-do items from `<home>/notices.md`."""
    path = home / "notices.md"
    if not path.is_file():
        return []
    items: list[dict[str, Any]] = []
    section = ""
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("## "):
            section = line[3:].strip()
            continue
        m = re.match(r"^- \[([ xX])\]\s+#(\d+)(?:@[\d-]+)?\s+(.*)$", line)
        if m:
            checked = m.group(1).lower() == "x"
            sec_lower = section.lower()
            is_done = checked or ("done" in sec_lower) or ("已完成" in section)
            if not is_done:
                items.append({
                    "id": m.group(2),
                    "number": int(m.group(2)),
                    "text": m.group(3).strip(),
                    "section": section,
                    "status": "open",
                })
    return items


def _mark_notice_done(home: Path, number: int) -> bool:
    path = home / "notices.md"
    with _STATE_FILE_LOCK:
        if not path.is_file():
            return False
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        pat = re.compile(rf"^(- )\[ \]( #{number}\b.*)$")
        changed = False
        new_lines: list[str] = []
        for line in lines:
            m = pat.match(line)
            if m and not changed:
                new_lines.append(f"{m.group(1)}[x]{m.group(2)}")
                changed = True
            else:
                new_lines.append(line)
        if changed:
            tmp = _unique_tmp_path(path)
            tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            tmp.replace(path)
        return changed


def _read_reminders(home: Path) -> list[dict[str, Any]]:
    raw = _read_json_file(home / "reminders.json", [])
    if isinstance(raw, dict):
        items = list(raw.get("reminders") or raw.values())
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    return [r for r in items if isinstance(r, dict) and not r.get("done") and not r.get("cancelled")]


def _cancel_reminder(home: Path, rem_id: str) -> bool:
    path = home / "reminders.json"
    with _STATE_FILE_LOCK:
        if not path.is_file():
            return False
        raw = _read_json_file(path, None)
        if raw is None:
            return False
        changed = False
        if isinstance(raw, list):
            for r in raw:
                if isinstance(r, dict) and str(r.get("id", "")) == str(rem_id):
                    r["cancelled"] = True
                    changed = True
        elif isinstance(raw, dict):
            if isinstance(raw.get("reminders"), list):
                for r in raw["reminders"]:
                    if isinstance(r, dict) and str(r.get("id", "")) == str(rem_id):
                        r["cancelled"] = True
                        changed = True
            elif str(rem_id) in raw and isinstance(raw[str(rem_id)], dict):
                raw[str(rem_id)]["cancelled"] = True
                changed = True
        if changed:
            tmp = _unique_tmp_path(path)
            tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        return changed


def _read_worker_steps(home: Path, name: str) -> dict[str, Any]:
    """Read live step/plan telemetry and recent report entries for a worker."""
    safe_name = _validate_worker_name(name)
    workers_root = (home / "workers").resolve()
    wdir = (workers_root / safe_name).resolve()
    if workers_root not in wdir.parents:
        raise PermissionError(f"worker path escapes workers root: {name!r}")
    steps: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []

    steps_file = wdir / "steps.json"
    raw_steps = _read_json_file(steps_file, None)
    if isinstance(raw_steps, list):
        steps = [s for s in raw_steps if isinstance(s, dict)]
    elif isinstance(raw_steps, dict) and isinstance(raw_steps.get("steps"), list):
        steps = [s for s in raw_steps["steps"] if isinstance(s, dict)]

    # Parse reports.log for recent PROGRESS/DONE/BLOCKED/NEED_DECISION updates
    rep_file = wdir / "reports.log"
    if rep_file.is_file():
        text = rep_file.read_text(encoding="utf-8", errors="replace")
        chunks = re.split(r"\n(?=---\s|\[\d{4}-\d{2}-\d{2}|TYPE:)", text)
        for chunk in chunks[-10:]:
            c = chunk.strip()
            if not c:
                continue
            tm = re.search(r"TYPE:\s*(\w+)", c)
            dm = re.search(r"DID:\s*(.+)", c)
            nm = re.search(r"NEXT:\s*(.+)", c)
            reports.append({
                "type": tm.group(1) if tm else "LOG",
                "did": dm.group(1).strip() if dm else c.splitlines()[0][:160],
                "next": nm.group(1).strip() if nm else "",
                "raw": c[:1200],
            })

    # If no explicit steps.json, synthesize timeline from reports
    if not steps and reports:
        for idx, rep in enumerate(reports):
            st = "done" if rep["type"] in ("DONE", "PROGRESS") else ("failed" if rep["type"] == "FAILED" else "in_progress")
            steps.append({"title": rep["did"][:100], "status": st, "kind": rep["type"], "index": idx + 1})
        if reports[-1].get("next") and reports[-1]["type"] in ("PROGRESS", "WAITING"):
            steps.append({"title": reports[-1]["next"][:100], "status": "in_progress", "kind": "NEXT", "index": len(steps) + 1})

    return {
        "worker": name,
        "steps": steps,
        "reports": reports,
    }


# ---------- Daemon Core ----------


class ClaudeSecDaemon:
    """Local persistent Agent Secretary Daemon (HTTP + WebSocket + PTY + UMB + Path B Secretary)."""

    def __init__(
        self,
        home: Path,
        *,
        host: str = DEFAULT_DAEMON_HOST,
        port: int = DEFAULT_DAEMON_PORT,
        token: Optional[str] = None,
        pty_host: Optional[PtyDaemonHost] = None,
        umb_store: Optional[UmbSqliteStore] = None,
        secretary: Optional[DirectApiSecretaryRuntime] = None,
        claudesec_bin: Optional[Path] = None,
    ):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"Daemon must bind to loopback only (127.0.0.1), got {host!r}")
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.host = host
        self.port = int(port)
        self.token = token or self._load_or_create_token()
        self.claudesec_bin = Path(claudesec_bin) if claudesec_bin else (
            Path(__file__).resolve().parent.parent / "bin" / "claudesec"
        )

        self._ws_lock = threading.RLock()
        self._event_clients: list[WebSocketConnection] = []
        self._pty_clients: list[WebSocketConnection] = []

        self.umb = umb_store or UmbSqliteStore(self.home)
        self.pty_host = pty_host or PtyDaemonHost(on_change=self._on_pty_change)
        if pty_host is not None and pty_host._on_change is None:
            pty_host._on_change = self._on_pty_change

        self.secretary: Optional[DirectApiSecretaryRuntime] = secretary
        self._umb_unsub = self.umb.subscribe(self._on_umb_event)
        self._sec_unsub: Optional[Callable[[], None]] = None
        if self.secretary is not None:
            self.attach_secretary(self.secretary)

        self._httpd: Optional[ThreadingHTTPServer] = None
        self._server_thread: Optional[threading.Thread] = None
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._started_at: Optional[str] = None
        self._cockpit_path = Path(__file__).resolve().parent / "cockpit.html"

    def _load_or_create_token(self) -> str:
        tok_path = self.home / "daemon.token"
        if tok_path.is_file():
            existing = tok_path.read_text(encoding="utf-8").strip()
            if len(existing) >= 16:
                return existing
        tok = secrets.token_urlsafe(32)
        tmp_path = _unique_tmp_path(tok_path)
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(tok + "\n")
            os.replace(str(tmp_path), str(tok_path))
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise
        return tok

    def is_allowed_origin(self, origin: str) -> bool:
        """Allow only loopback origins matching this daemon's port (prevents CSWSH/CSRF)."""
        val = str(origin or "").strip().rstrip("/").lower()
        allowed = {
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
            f"http://[::1]:{self.port}",
        }
        return val in allowed

    def attach_secretary(self, secretary: DirectApiSecretaryRuntime) -> None:
        if self._sec_unsub is not None:
            self._sec_unsub()
        self.secretary = secretary
        self.secretary.attach_umb(self.umb)
        self._sec_unsub = self.secretary.add_ui_listener(self._on_secretary_ui)

    def _on_pty_change(self, event_type: str, payload: dict[str, Any]) -> None:
        self.broadcast_event(event_type, payload)

    def _on_umb_event(self, event: dict[str, Any]) -> None:
        self.broadcast_event("umb_event", event)

    def _on_secretary_ui(self, event_type: str, payload: dict[str, Any]) -> None:
        self.broadcast_event(event_type, payload)

    def broadcast_event(self, event_type: str, payload: dict[str, Any]) -> None:
        frame = json.dumps({"type": event_type, "payload": payload, "at": _utc_now_iso()}, ensure_ascii=False)
        dead: list[WebSocketConnection] = []
        with self._ws_lock:
            clients = list(self._event_clients)
        for ws in clients:
            try:
                ws.send_text(frame)
            except (WebSocketClosed, OSError):
                dead.append(ws)
        if dead:
            with self._ws_lock:
                for ws in dead:
                    with contextlib.suppress(ValueError):
                        self._event_clients.remove(ws)

    def verify_token(self, provided: Optional[str]) -> bool:
        if not provided:
            return False
        return hmac.compare_digest(str(provided).strip(), self.token)

    # ---------- Aggregated Domain Operations ----------

    def list_workers(self) -> list[dict[str, Any]]:
        reg = _read_json_file(self.home / "registry.json", {})
        reg_workers = reg.get("workers") if isinstance(reg, dict) else {}
        if not isinstance(reg_workers, dict):
            reg_workers = {}

        pty_by_name: dict[str, dict[str, Any]] = {}
        pty_sessions = self.pty_host.list_sessions()
        for s in pty_sessions:
            pty_by_name[s["name"]] = s

        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for name, meta in reg_workers.items():
            if not isinstance(meta, dict):
                continue
            seen.add(name)
            ps = pty_by_name.get(name)
            alive = ps["alive"] if ps else (meta.get("state") not in ("shelved", "closed", "archived"))
            result.append({
                "name": name,
                "session_id": ps["id"] if ps else meta.get("window") or name,
                "dir": meta.get("dir") or (ps["cwd"] if ps else ""),
                "agent": meta.get("agent") or "claude",
                "model": meta.get("model") or "",
                "state": meta.get("state") or ("running" if alive else "shelved"),
                "alive": bool(alive),
                "has_pty": ps is not None,
                "pty": ps,
                "discuss": bool(meta.get("discuss")),
                "delegated_by": meta.get("for") or meta.get("delegated_by") or "",
            })

        for s in pty_sessions:
            if s["name"] in seen:
                continue
            result.append({
                "name": s["name"],
                "session_id": s["id"],
                "dir": s["cwd"],
                "agent": "pty",
                "model": "",
                "state": "running" if s["alive"] else "exited",
                "alive": bool(s["alive"]),
                "has_pty": True,
                "pty": s,
                "discuss": False,
                "delegated_by": "",
            })
        return result

    def list_decisions(self) -> list[dict[str, Any]]:
        items = _parse_queue_md(self.home)
        if self.secretary is not None:
            for d in self.secretary.list_decisions():
                if d.get("status") == "pending":
                    items.insert(0, {**d, "source": "direct_secretary"})
        return items

    def answer_decision(self, decision_id: str, answer: str) -> dict[str, Any]:
        ans = str(answer or "").strip()
        if not ans:
            raise ValueError("answer must not be empty")
        worker_target = ""
        resolved: Optional[dict[str, Any]] = None

        if self.secretary is not None and decision_id.startswith("dec-"):
            resolved = self.secretary.answer_decision(decision_id, ans)
            if resolved is not None:
                worker_target = str(resolved.get("worker") or "")
        if resolved is None:
            m = re.match(r"^(?:q-)?(\d+)$", str(decision_id))
            if m:
                num = int(m.group(1))
                # Look up worker tag before marking answered
                for item in _parse_queue_md(self.home):
                    if item.get("number") == num:
                        worker_target = str(item.get("worker") or "")
                        break
                ok = _mark_queue_item_answered(self.home, num, ans)
                if not ok:
                    raise KeyError(f"decision {decision_id!r} not found")
                resolved = {"id": f"q-{num}", "number": num, "status": "answered", "answer": ans, "worker": worker_target}
            else:
                raise KeyError(f"decision {decision_id!r} not found")

        # Route decision to target worker if alive in PTY, and notify secretary via UMB
        msg = f"用户决策（{decision_id}）：{ans}"
        if worker_target:
            sess = self.pty_host.get_session(worker_target)
            if sess is not None and sess.is_alive():
                with contextlib.suppress(Exception):
                    sess.send_input(msg, bracketed_paste=True, submit=True)
            self.umb.publish(
                msg,
                source="system:cockpit",
                target=f"worker:{worker_target}",
                kind="decision",
                wake_policy="immediate",
                enforce_acl=False,
            )

        self.umb.publish(
            f"[Cockpit 决策已答复] {msg}" + (f" (已转发给 {worker_target})" if worker_target else ""),
            source="system:cockpit",
            target="secretary",
            kind="decision",
            wake_policy="immediate",
            enforce_acl=False,
        )
        self.broadcast_event("decision_answered", resolved)
        return resolved

    def state_snapshot(self) -> dict[str, Any]:
        self.umb.sync_from_legacy_events(self.home, target="secretary")
        return {
            "daemon": {
                "host": self.host,
                "port": self.port,
                "url": self.url,
                "pid": os.getpid(),
                "started_at": self._started_at,
                "home": str(self.home),
            },
            "workers": self.list_workers(),
            "pty_sessions": self.pty_host.list_sessions(),
            "focused_id": self.pty_host.focused_id,
            "secretary": self.secretary.status_snapshot() if self.secretary is not None else {
                "runtime": "external",
                "provider": "",
                "model": "",
                "busy": False,
                "messages": [],
                "pending_decisions": [],
            },
            "decisions": self.list_decisions(),
            "todos": _parse_notices_md(self.home),
            "reminders": _read_reminders(self.home),
            "recent_events": self.umb.list_events(limit=40),
        }

    def _run_cli_action(self, cli_args: list[str]) -> dict[str, Any]:
        env = os.environ.copy()
        env["CLAUDESEC_HOME"] = str(self.home)
        proc = subprocess.run(
            [sys.executable, str(self.claudesec_bin), *cli_args],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    # ---------- HTTP Server Lifecycle ----------

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _write_pid_info(self) -> None:
        info = {
            "pid": os.getpid(),
            "host": self.host,
            "port": self.port,
            "url": self.url,
            "token_file": str(self.home / "daemon.token"),
            "started_at": self._started_at,
        }
        path = self.home / "daemon.json"
        tmp = path.with_name(f".daemon.json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    def _remove_pid_info(self) -> None:
        path = self.home / "daemon.json"
        with contextlib.suppress(OSError):
            if path.is_file():
                data = _read_json_file(path, {})
                if isinstance(data, dict) and data.get("pid") == os.getpid():
                    path.unlink(missing_ok=True)

    def _build_handler_cls(self):
        daemon = self

        class DaemonHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass  # Silence noisy stderr logs in daemon/tests

            def _parsed(self) -> tuple[str, dict[str, list[str]]]:
                u = urllib.parse.urlsplit(self.path)
                return u.path, urllib.parse.parse_qs(u.query)

            def _extract_token(self, query: dict[str, list[str]], *, allow_query: bool = True) -> Optional[str]:
                auth = self.headers.get("Authorization") or ""
                if auth.lower().startswith("bearer "):
                    return auth[7:].strip()
                if allow_query:
                    toks = query.get("token")
                    if toks:
                        return toks[0]
                return None

            def _require_auth(self, query: dict[str, list[str]], *, allow_query: bool = True) -> bool:
                if daemon.verify_token(self._extract_token(query, allow_query=allow_query)):
                    return True
                self._send_json({"error": "unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return False

            def _check_origin(self) -> bool:
                origin = self.headers.get("Origin")
                if origin is not None and not daemon.is_allowed_origin(origin):
                    self._send_json({"error": "forbidden origin"}, status=HTTPStatus.FORBIDDEN)
                    return False
                return True

            def _read_json_body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(min(length, 2 * 1024 * 1024))
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    return obj if isinstance(obj, dict) else {}
                except ValueError:
                    return {}

            def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(int(status))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, html: str, status: int = HTTPStatus.OK) -> None:
                body = html.encode("utf-8")
                self.send_response(int(status))
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _upgrade_websocket(self) -> Optional[WebSocketConnection]:
                if not self._check_origin():
                    return None
                key = self.headers.get("Sec-WebSocket-Key")
                if not key:
                    self._send_json({"error": "missing Sec-WebSocket-Key"}, status=HTTPStatus.BAD_REQUEST)
                    return None
                accept = WebSocketConnection.accept_key(key)
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                )
                self.connection.sendall(resp.encode("ascii"))
                self.close_connection = True
                return WebSocketConnection(self.connection)

            def _handle_ws_events(self) -> None:
                ws = self._upgrade_websocket()
                if ws is None:
                    return
                with daemon._ws_lock:
                    daemon._event_clients.append(ws)
                try:
                    ws.send_json({"type": "hello", "payload": {"daemon": daemon.url}, "at": _utc_now_iso()})
                    while not ws.closed:
                        try:
                            msg = ws.recv_message(timeout=1.0)
                            if msg and msg.strip() == "ping":
                                ws.send_json({"type": "pong", "at": _utc_now_iso()})
                        except WebSocketClosed:
                            break
                finally:
                    ws.close()
                    with daemon._ws_lock:
                        with contextlib.suppress(ValueError):
                            daemon._event_clients.remove(ws)

            def _handle_ws_pty(self, session_ref: str) -> None:
                sess = daemon.pty_host.get_session(session_ref)
                if sess is None:
                    self._send_json({"error": f"unknown PTY session: {session_ref}"}, status=HTTPStatus.NOT_FOUND)
                    return
                ws = self._upgrade_websocket()
                if ws is None:
                    return
                with daemon._ws_lock:
                    daemon._pty_clients.append(ws)

                def _on_chunk(_sid: str, chunk: bytes) -> None:
                    with contextlib.suppress(WebSocketClosed, OSError):
                        ws.send_json({"type": "output", "data": chunk.decode("utf-8", errors="replace")})

                detach = sess.attach(_on_chunk)
                try:
                    ws.send_json({
                        "type": "snapshot",
                        "session": sess.to_dict(),
                        "data": sess.snapshot_text(),
                    })
                    while not ws.closed:
                        try:
                            raw = ws.recv_message(timeout=0.5)
                        except WebSocketClosed:
                            break
                        if raw is None:
                            continue
                        try:
                            cmd = json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(cmd, dict):
                            continue
                        ctype = cmd.get("type")
                        if ctype == "input" and sess.is_alive():
                            with contextlib.suppress(Exception):
                                sess.write(str(cmd.get("data") or ""))
                        elif ctype == "key" and sess.is_alive():
                            with contextlib.suppress(Exception):
                                sess.send_key(str(cmd.get("key") or ""))
                        elif ctype == "resize":
                            with contextlib.suppress(Exception):
                                sess.resize(int(cmd.get("cols") or 120), int(cmd.get("rows") or 36))
                finally:
                    detach()
                    ws.close()
                    with daemon._ws_lock:
                        with contextlib.suppress(ValueError):
                            daemon._pty_clients.remove(ws)

            # ---------- GET ----------

            def do_GET(self) -> None:
                path, query = self._parsed()
                if path in ("/", "/index.html"):
                    if daemon._cockpit_path.is_file():
                        self._send_html(daemon._cockpit_path.read_text(encoding="utf-8"))
                    else:
                        self._send_html("<h1>Agent Secretary Cockpit</h1>")
                    return
                if path == "/api/health":
                    self._send_json({"ok": True, "version": "phase1", "pid": os.getpid()})
                    return

                if not self._require_auth(query):
                    return

                # WebSocket upgrades
                if path == "/ws/events":
                    self._handle_ws_events()
                    return
                if path.startswith("/ws/pty/"):
                    ref = urllib.parse.unquote(path[len("/ws/pty/"):])
                    self._handle_ws_pty(ref)
                    return

                if path == "/api/state":
                    self._send_json(daemon.state_snapshot())
                    return
                if path == "/api/workers":
                    self._send_json({"workers": daemon.list_workers()})
                    return
                if path == "/api/decisions":
                    self._send_json({"decisions": daemon.list_decisions()})
                    return
                if path == "/api/todos":
                    self._send_json({"todos": _parse_notices_md(daemon.home)})
                    return
                if path == "/api/reminders":
                    self._send_json({"reminders": _read_reminders(daemon.home)})
                    return
                if path == "/api/events":
                    target = (query.get("target") or [None])[0]
                    status = (query.get("status") or [None])[0]
                    limit = int((query.get("limit") or ["100"])[0])
                    since_id = int((query.get("since_id") or ["0"])[0])
                    daemon.umb.sync_from_legacy_events(daemon.home, target="secretary")
                    evs = daemon.umb.list_events(target=target, status=status, since_id=since_id, limit=limit)
                    self._send_json({"events": evs})
                    return
                if path == "/api/secretary":
                    if daemon.secretary is None:
                        self._send_json({"runtime": "external", "messages": [], "pending_decisions": []})
                    else:
                        self._send_json(daemon.secretary.status_snapshot())
                    return

                m_steps = re.match(r"^/api/workers/([^/]+)/steps$", path)
                if m_steps:
                    name = urllib.parse.unquote(m_steps.group(1))
                    try:
                        _validate_worker_name(name)
                        self._send_json(_read_worker_steps(daemon.home, name))
                    except (ValueError, PermissionError) as exc:
                        self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return

                m_peek = re.match(r"^/api/workers/([^/]+)/peek$", path)
                if m_peek:
                    name = urllib.parse.unquote(m_peek.group(1))
                    try:
                        _validate_worker_name(name)
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                        return
                    lines = int((query.get("lines") or ["80"])[0])
                    text = daemon.pty_host.capture_screen(name, lines=lines)
                    self._send_json({"worker": name, "lines": lines, "text": text})
                    return

                self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

            # ---------- POST ----------

            def do_POST(self) -> None:
                path, query = self._parsed()
                if not self._check_origin():
                    return
                if not self._require_auth(query, allow_query=False):
                    return
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                length = int(self.headers.get("Content-Length") or 0)
                if (ctype and ctype != "application/json") or (length > 0 and ctype != "application/json"):
                    self._send_json({"error": "Content-Type must be application/json"}, status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                    return
                body = self._read_json_body()

                try:
                    if path == "/api/workers":
                        name = _validate_worker_name(str(body.get("name") or "").strip())
                        cmd = body.get("cmd")
                        cwd = str(body.get("cwd") or daemon.home)
                        if not name or not cmd:
                            self._send_json({"error": "name and cmd are required"}, status=HTTPStatus.BAD_REQUEST)
                            return
                        env = body.get("env") if isinstance(body.get("env"), dict) else None
                        cols = int(body.get("cols") or 120)
                        rows = int(body.get("rows") or 36)
                        handle = daemon.pty_host.spawn(name, cwd, cmd, env=env, cols=cols, rows=rows)
                        sess = daemon.pty_host.get_session(handle)
                        self._send_json({"ok": True, "session": sess.to_dict() if sess else {"id": handle.id, "name": name}}, status=HTTPStatus.CREATED)
                        return

                    if path == "/api/events":
                        text = str(body.get("text") or "").strip()
                        if not text:
                            self._send_json({"error": "text is required"}, status=HTTPStatus.BAD_REQUEST)
                            return
                        ev = daemon.umb.publish(
                            text,
                            source=str(body.get("source") or "system"),
                            target=str(body.get("target") or "secretary"),
                            kind=str(body.get("kind") or "report"),
                            subtype=str(body.get("subtype") or ""),
                            priority=str(body.get("priority") or "normal"),
                            wake_policy=body.get("wake_policy"),
                            key=body.get("key"),
                            enforce_acl=bool(body.get("enforce_acl", False)),
                        )
                        self._send_json({"ok": True, "event": ev}, status=HTTPStatus.CREATED)
                        return

                    if path == "/api/secretary/chat":
                        text = str(body.get("text") or "").strip()
                        if not text:
                            self._send_json({"error": "text is required"}, status=HTTPStatus.BAD_REQUEST)
                            return
                        if daemon.secretary is not None:
                            result = daemon.secretary.handle_user_message(text)
                            self._send_json({"ok": True, "reply": result})
                        else:
                            ev = daemon.umb.publish(
                                text,
                                source="user:cockpit",
                                target="secretary",
                                kind="user_message",
                                wake_policy="immediate",
                                enforce_acl=False,
                            )
                            self._send_json({"ok": True, "queued_event": ev})
                        return

                    if path == "/api/secretary/model":
                        if daemon.secretary is None:
                            self._send_json({"error": "direct secretary is not active"}, status=HTTPStatus.BAD_REQUEST)
                            return
                        provider = str(body.get("provider") or daemon.secretary.provider.provider_name)
                        model = body.get("model")
                        info = daemon.secretary.switch_model(
                            provider,
                            model=str(model) if model else None,
                            api_key=body.get("api_key"),
                            base_url=body.get("base_url"),
                        )
                        self._send_json({"ok": True, **info})
                        return

                    m_dec = re.match(r"^/api/decisions/([^/]+)/answer$", path)
                    if m_dec:
                        dec_id = urllib.parse.unquote(m_dec.group(1))
                        res = daemon.answer_decision(dec_id, str(body.get("answer") or ""))
                        self._send_json({"ok": True, "decision": res})
                        return

                    m_todo = re.match(r"^/api/todos/([^/]+)/done$", path)
                    if m_todo:
                        num = int(urllib.parse.unquote(m_todo.group(1)))
                        ok = _mark_notice_done(daemon.home, num)
                        if not ok:
                            self._send_json({"error": f"todo #{num} not found"}, status=HTTPStatus.NOT_FOUND)
                            return
                        daemon.broadcast_event("todo_done", {"number": num})
                        self._send_json({"ok": True, "number": num})
                        return

                    m_rem = re.match(r"^/api/reminders/([^/]+)/cancel$", path)
                    if m_rem:
                        rid = urllib.parse.unquote(m_rem.group(1))
                        ok = _cancel_reminder(daemon.home, rid)
                        if not ok:
                            self._send_json({"error": f"reminder {rid!r} not found"}, status=HTTPStatus.NOT_FOUND)
                            return
                        daemon.broadcast_event("reminder_cancelled", {"id": rid})
                        self._send_json({"ok": True, "id": rid})
                        return

                    m_wact = re.match(r"^/api/workers/([^/]+)/(send|interrupt|wake|shelve|kill|resize)$", path)
                    if m_wact:
                        name = _validate_worker_name(urllib.parse.unquote(m_wact.group(1)))
                        action = m_wact.group(2)
                        if action == "send":
                            text = str(body.get("text") or "")
                            sess = daemon.pty_host.get_session(name)
                            if sess is not None and sess.is_alive():
                                sess.send_input(
                                    text,
                                    bracketed_paste=bool(body.get("bracketed_paste", True)),
                                    submit=bool(body.get("submit", True)),
                                )
                                self._send_json({"ok": True, "via": "pty", "worker": name})
                            else:
                                ev = daemon.umb.publish(
                                    text,
                                    source="secretary",
                                    target=f"worker:{name}",
                                    kind="send",
                                    wake_policy="immediate",
                                    enforce_acl=False,
                                )
                                self._send_json({"ok": True, "via": "umb", "worker": name, "event": ev})
                            return
                        if action == "interrupt":
                            key = str(body.get("key") or "Escape")
                            sess = daemon.pty_host.get_session(name)
                            if sess is not None and sess.is_alive():
                                sess.send_key(key)
                                self._send_json({"ok": True, "via": "pty", "worker": name, "key": key})
                            else:
                                self._send_json(daemon._run_cli_action(["interrupt", name]))
                            return
                        if action == "resize":
                            daemon.pty_host.resize(name, int(body.get("cols") or 120), int(body.get("rows") or 36))
                            self._send_json({"ok": True, "worker": name})
                            return
                        if action == "kill":
                            daemon.pty_host.kill(name)
                            self._send_json({"ok": True, "worker": name})
                            return
                        if action == "shelve":
                            sess = daemon.pty_host.get_session(name)
                            if sess is not None and sess.is_alive():
                                sess.kill()
                                daemon.broadcast_event("worker_shelved", {"worker": name})
                                self._send_json({"ok": True, "worker": name, "via": "pty"})
                            else:
                                self._send_json(daemon._run_cli_action(["shelve", name]))
                            return
                        if action == "wake":
                            self._send_json(daemon._run_cli_action(["wake", name]))
                            return

                    self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)
                except KeyError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
                except (ValueError, PermissionError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        return DaemonHandler

    def start(self, *, background: bool = True) -> dict[str, Any]:
        """Start the HTTP/WS server (and Path B secretary background loop if attached)."""
        handler_cls = self._build_handler_cls()

        class _ReuseThreadingServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = _ReuseThreadingServer((self.host, self.port), handler_cls)
        self.port = int(self._httpd.server_address[1])
        self._started_at = _utc_now_iso()
        self._write_pid_info()

        if self.secretary is not None:
            self.secretary.start_background_loop()

        if background:
            self._server_thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.2},
                name="claudesec-daemon-http",
                daemon=True,
            )
            self._server_thread.start()
        else:
            try:
                self._httpd.serve_forever(poll_interval=0.2)
            except KeyboardInterrupt:
                pass
            finally:
                self.stop()

        return {
            "host": self.host,
            "port": self.port,
            "url": self.url,
            "cockpit_url": f"{self.url}/?token={self.token}",
            "pid": os.getpid(),
        }

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            if self._sec_unsub is not None:
                self._sec_unsub()
                self._sec_unsub = None
            if self._umb_unsub is not None:
                self._umb_unsub()
                self._umb_unsub = None
            if self.secretary is not None:
                self.secretary.stop_background_loop()
            with self._ws_lock:
                for ws in list(self._event_clients):
                    ws.close()
                self._event_clients.clear()
                for ws in list(self._pty_clients):
                    ws.close()
                self._pty_clients.clear()
            self.pty_host.shutdown_all()
            if self._httpd is not None:
                with contextlib.suppress(Exception):
                    self._httpd.shutdown()
                with contextlib.suppress(Exception):
                    self._httpd.server_close()
                self._httpd = None
            if self._server_thread is not None and self._server_thread.is_alive():
                if threading.current_thread() is not self._server_thread:
                    self._server_thread.join(timeout=2.0)
            self._remove_pid_info()


# ---------- Daemon Process Management Helpers (for CLI) ----------


def _pid_alive(pid: int) -> bool:
    """Return True if `pid` is alive and NOT a Linux zombie."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        with contextlib.suppress(OSError, ValueError):
            txt = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = txt.rfind(")")
            if rparen != -1:
                fields = txt[rparen + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
    return True


def read_daemon_info(home: Path) -> Optional[dict[str, Any]]:
    info = _read_json_file(Path(home) / "daemon.json", None)
    if not isinstance(info, dict):
        return None
    pid = info.get("pid")
    if not isinstance(pid, int) or not _pid_alive(pid):
        return None
    return info


def read_daemon_token(home: Path) -> Optional[str]:
    p = Path(home) / "daemon.token"
    if not p.is_file():
        return None
    tok = p.read_text(encoding="utf-8").strip()
    return tok or None


def daemon_status(home: Path) -> dict[str, Any]:
    info = read_daemon_info(home)
    if not info:
        return {"running": False, "home": str(home)}
    tok = read_daemon_token(home)
    url = str(info.get("url") or f"http://{info.get('host', DEFAULT_DAEMON_HOST)}:{info.get('port', DEFAULT_DAEMON_PORT)}")
    healthy = False
    with contextlib.suppress(Exception):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{url}/api/health", timeout=2.0) as resp:
            healthy = resp.status == 200
    return {
        "running": True,
        "healthy": healthy,
        "pid": info["pid"],
        "host": info.get("host"),
        "port": info.get("port"),
        "url": url,
        "cockpit_url": f"{url}/?token={tok}" if tok else url,
        "started_at": info.get("started_at"),
    }


def stop_daemon(home: Path, *, timeout: float = 5.0) -> bool:
    info = read_daemon_info(home)
    if not info:
        return False
    pid = int(info["pid"])
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            with contextlib.suppress(OSError):
                (Path(home) / "daemon.json").unlink(missing_ok=True)
            return True
        time.sleep(0.1)
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        (Path(home) / "daemon.json").unlink(missing_ok=True)
    return True
