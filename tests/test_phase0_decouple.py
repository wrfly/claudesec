"""Phase 0 architecture decoupling tests:
1. SessionHost protocol & TmuxSessionHost (with sidebar safety & custom host registration)
2. SecretaryRuntime abstraction (ClaudeCode / Agy / Path B DirectApiSecretaryRuntimeBase)
3. UMB Envelope v2, >32 KiB blob offload, AF_UNIX Doorbell zero-poll watch, micro-window
   coalescing, Stop Hook missed-watch self-heal, Agy -> Claude UDS direct send, Hub-and-Spoke ACL
4. Four-stage multi-engine task router & sliding-window quota/error CircuitBreaker.

    PYTHONPATH=tests python3 -m unittest tests/test_phase0_decouple.py
"""
import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from test_external_sessions import load


class SessionHostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.lang.cache_clear()

    def tearDown(self):
        self.cs.lang.cache_clear()
        self.tmp.cleanup()

    def test_tmux_session_host_conforms_to_protocol_and_delegates(self):
        calls = []
        self.cs.tmux = lambda *args, check=True, timeout=None: (
            calls.append(args),
            "@42\n" if args[:1] == ("new-window",)
            else "@42\n@99\n" if args[:1] == ("list-windows",)
            else "%10|worker|0|claude\n%11|worker-sidebar|1|claudesec sidebar show\n" if args[:1] == ("list-panes",)
            else "line1\nline2\nline3\n" if args[:1] == ("capture-pane",)
            else ""
        )[1]

        host = self.cs.session_host()
        self.assertIsInstance(host, self.cs.SessionHost)
        self.assertEqual(host.backend, "tmux")

        handle = host.spawn("w1", str(self.home), ["echo", "hi"], env={"FOO": "bar"})
        self.assertEqual(handle.id, "@42")
        self.assertEqual(handle.name, "w1")
        self.assertTrue(host.is_alive(handle))
        self.assertFalse(host.is_alive("@404"))

        # Sidebar protection: send_key and capture_screen on @42 must resolve to main pane %10, not %11
        host.send_key(handle, "Escape")
        self.assertIn(("send-keys", "-t", "%10", "Escape"), calls)

        screen = host.capture_screen(handle, lines=2)
        self.assertEqual(screen, "line2\nline3")
        self.assertTrue(any(c[0] == "capture-pane" and "%10" in c for c in calls))

        host.kill(handle)
        self.assertIn(("kill-window", "-t", "@42"), calls)

    def test_custom_session_host_registration_and_unknown_error(self):
        class FakeDaemonHost:
            backend = "fake-daemon"
            def __init__(self, cs=None): self.cs = cs
            def spawn(self, name, cwd, cmd, env=None, *, target=None): return self.cs.SessionHandle(id="pty-1", name=name, backend=self.backend)
            def send_input(self, handle, text, bracketed_paste=True, submit=True, submit_delay=0.5): pass
            def send_key(self, handle, key): pass
            def capture_screen(self, handle, lines=80, *, suggestion="mark", timeout=None): return "ok"
            def focus(self, handle): pass
            def is_alive(self, handle): return True
            def kill(self, handle): pass

        self.cs.register_session_host("fake-daemon", FakeDaemonHost)
        host = self.cs.session_host({"host": "fake-daemon"})
        self.assertIsInstance(host, self.cs.SessionHost)
        self.assertEqual(host.spawn("w", "/tmp", ["sh"]).id, "pty-1")

        with self.assertRaises(ValueError):
            self.cs.session_host({"host": "nonexistent-backend"})


class SecretaryRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.lang.cache_clear()

    def tearDown(self):
        self.cs.lang.cache_clear()
        self.tmp.cleanup()

    def test_claude_and_agy_runtimes_real_cs_signatures(self):
        cfg = self.cs.config()
        rt_claude = self.cs.secretary_runtime("claude")
        self.assertIsInstance(rt_claude, self.cs.SecretaryRuntime)
        self.assertTrue(rt_claude.is_claude_code)
        self.assertFalse(rt_claude.uses_event_queue)
        self.assertEqual(rt_claude.ask_user_gate(), "AskUserQuestion")
        # Real cs.secretary_env() (0-arg)
        c_env = rt_claude.build_env(cfg)
        self.assertEqual(c_env.get("CLAUDE_CODE_DISABLE_AGENT_VIEW"), "1")
        # Real cs.raise_alert_file(text, key=...)
        rt_claude.deliver_event("keyed alert", key="k-1")
        self.assertTrue((self.home / "alerts" / "k-1.txt").exists())
        ctx = rt_claude.inject_turn_context(["hello", "world"])
        self.assertEqual(ctx["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("hello\n\nworld", ctx["hookSpecificOutput"]["additionalContext"])

        rt_agy = self.cs.secretary_runtime("agy")
        self.assertIsInstance(rt_agy, self.cs.SecretaryRuntime)
        self.assertFalse(rt_agy.is_claude_code)
        self.assertTrue(rt_agy.uses_event_queue)
        self.assertEqual(rt_agy.ask_user_gate(), "ask_question")
        # Real cs.agy_secretary_env() (0-arg)
        a_env = rt_agy.build_env(cfg)
        self.assertEqual(a_env.get("CLAUDESEC_SECRETARY_AGENT"), "agy")
        # Real cs.agy_secretary_argv(cfg, sid=...) returning (exe, argv)
        orig_which = self.cs.shutil.which
        self.cs.shutil.which = lambda name: "/usr/bin/agy" if name == "agy" else orig_which(name)
        try:
            argv = rt_agy.start_cmd(cfg, resume="sid-99", extra_args=("--foo",))
        finally:
            self.cs.shutil.which = orig_which
        self.assertEqual(argv[0], "/usr/bin/agy")
        self.assertIn("--resume", argv)
        self.assertIn("sid-99", argv)
        self.assertIn("--foo", argv)
        # Real cs.agy_inject_steps(*parts): must NOT double-nest {"injectSteps": {"injectSteps": ...}}
        injected = rt_agy.inject_turn_context(["part A", "part B"])
        self.assertIn("injectSteps", injected)
        self.assertIsInstance(injected["injectSteps"], list)
        self.assertIn("systemMessage", injected["injectSteps"][0])
        self.assertIn("part A", injected["injectSteps"][0]["systemMessage"]["systemMessage"])
        # Standalone fallback (cs=None) matches agy systemMessage format too
        standalone_agy = self.cs.AgySecretaryRuntime(cs=None)
        fb = standalone_agy.inject_turn_context(["hello"])
        self.assertEqual(fb, {"injectSteps": [{"systemMessage": {"systemMessage": "hello"}}]})

        # run_loop parameter pass-through: both runtimes dispatch to cs.run_secretary with claude_extra
        seen = []
        orig_run = self.cs.run_secretary
        self.cs.run_secretary = lambda a: seen.append(a)
        try:
            rt_claude.run_loop(new=True, extra_args=("--foo", "1"), wait_pids=("123:abc",), replace=True)
            rt_agy.run_loop(new=False, extra_args=("--bar",), wait_pids=("456:def",), replace=True)
        finally:
            self.cs.run_secretary = orig_run
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].secretary_agent, "claude")
        self.assertTrue(seen[0].new)
        self.assertTrue(seen[0].replace)
        self.assertEqual(seen[0].wait_pid, ["123:abc"])
        self.assertEqual(seen[0].claude_extra, ["--foo", "1"])
        self.assertEqual(seen[1].secretary_agent, "agy")
        self.assertFalse(seen[1].new)
        self.assertTrue(seen[1].replace)
        self.assertEqual(seen[1].wait_pid, ["456:def"])
        self.assertEqual(seen[1].claude_extra, ["--bar"])

    def test_path_b_direct_api_runtime_contract_and_delivery(self):
        received = []

        class MockGeminiApiRuntime(self.cs.DirectApiSecretaryRuntimeBase):
            name = "gemini-api"
            def __init__(self, cs=None):
                super().__init__(cs=cs, on_event=received.append)

        self.cs.register_secretary_runtime("gemini-api", MockGeminiApiRuntime)
        rt = self.cs.secretary_runtime("gemini-api")
        self.assertIsInstance(rt, self.cs.SecretaryRuntime)
        self.assertTrue(rt.uses_event_queue)
        self.assertEqual(rt.ask_user_gate(), "ask_user")
        self.assertEqual(rt.start_cmd({}), [])

        ev_id = rt.deliver_event("worker w finished", kind="notice", source="worker:w")
        self.assertTrue(ev_id)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["source"], "worker:w")
        self.assertEqual(len(self.cs.all_events()), 1)

        injected = rt.inject_turn_context(["progress line 1"])
        self.assertEqual(injected["messages"][0]["content"], "progress line 1")


class UmbAndWatchTests(unittest.TestCase):
    def setUp(self):
        self.saved_env = {k: os.environ.get(k) for k in (
            "CLAUDESEC_WORKER", "CLAUDESEC_SECRETARY", "CLAUDESEC_SECRETARY_AGENT",
            "ANTIGRAVITY_CONVERSATION_ID", "CURSOR_CONVERSATION_ID",
        )}
        for k in self.saved_env:
            os.environ.pop(k, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "agy"}))
        self.cs.lang.cache_clear()
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.secretary_pane = lambda sess: "%0"

    def tearDown(self):
        self.cs.lang.cache_clear()
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_envelope_v2_and_large_payload_blob_offload(self):
        small_id = self.cs.record_event("short report", source="worker:alpha", subtype="DONE")
        small = self.cs.all_events()[0]
        self.assertEqual(small["envelope_version"], 2)
        self.assertEqual(small["from"], "worker:alpha")
        self.assertEqual(small["to"], "secretary")
        self.assertEqual(small["subtype"], "DONE")
        self.assertIsNone(small["payload_ref"])
        self.assertEqual(small["text"], "short report")

        big_text = "LINE\n" + ("A" * 40000)
        big_id = self.cs.record_event(big_text, source="worker:beta", subtype="DONE")
        self.assertNotEqual(small_id, big_id)
        big = self.cs.all_events()[1]
        self.assertIsNotNone(big["payload_ref"])
        blob_path = Path(big["payload_ref"])
        self.assertTrue(blob_path.exists())
        self.assertEqual(blob_path.read_text(encoding="utf-8"), big_text)
        self.assertLess(len(big["text"].encode("utf-8")), 4096)
        self.assertIn(str(blob_path), big["text"])

        # null config value for umb_blob_offload_bytes must not raise TypeError
        (self.home / "config.json").write_text(json.dumps({
            "language": "en", "secretary_agent": "agy", "umb_blob_offload_bytes": None
        }))
        self.cs.record_event("safe after null config")

        # prune_events cleans up expired acked event AND its offloaded blob file
        big["status"] = "acked"
        self.cs.write_event(big)
        ev_file = self.cs.events_root() / f"{big['id']:06d}.json"
        old = time.time() - self.cs.EVENT_KEEP_SECS - 120
        os.utime(ev_file, (old, old))
        self.cs.prune_events()
        self.assertFalse(ev_file.exists())
        self.assertFalse(blob_path.exists())

    def test_doorbell_wakes_wait_event_without_1s_polling(self):
        def producer():
            time.sleep(0.08)
            self.cs.record_event("instant doorbell wakeup")

        t = threading.Thread(target=producer, daemon=True)
        t0 = time.monotonic()
        t.start()
        how, ev, more = self.cs.wait_event(timeout=3.0)
        elapsed = time.monotonic() - t0
        t.join(timeout=1.0)

        self.assertEqual(how, "event")
        self.assertIn("instant doorbell wakeup", ev["text"])
        self.assertEqual(more, 0)
        # Must wake well below the legacy 1.0s sleep(1) polling interval
        self.assertLess(elapsed, 0.55)

    def test_micro_window_batch_coalescing(self):
        def burst():
            time.sleep(0.04)
            self.cs.record_event("burst item 1")
            time.sleep(0.03)
            self.cs.record_event("burst item 2")
            time.sleep(0.03)
            self.cs.record_event("burst item 3")

        t = threading.Thread(target=burst, daemon=True)
        t.start()
        delivered = []
        how, evs, more = self.cs.wait_event(
            timeout=2.0,
            coalesce_ms=200,
            deliver=lambda batch, rem: delivered.append((batch, rem)),
        )
        t.join(timeout=1.0)

        self.assertEqual(how, "event")
        self.assertIsInstance(evs, list)
        self.assertEqual(len(evs), 3)
        self.assertEqual(more, 0)
        self.assertEqual(len(delivered), 1)
        formatted = self.cs.format_event_batch(evs, more)
        self.assertIn("burst item 1", formatted)
        self.assertIn("burst item 2", formatted)
        self.assertIn("burst item 3", formatted)

    def test_stop_hook_missed_watch_self_heal(self):
        def run_stop(payload):
            buf = io.StringIO()
            old_stdin = os.environ.get("CLAUDESEC_SECRETARY")
            os.environ["CLAUDESEC_SECRETARY"] = "1"
            self.cs.hook_input = lambda: payload
            try:
                with contextlib.redirect_stdout(buf):
                    self.cs.hook_agy_secretary_stop()
            finally:
                if old_stdin is None:
                    os.environ.pop("CLAUDESEC_SECRETARY", None)
                else:
                    os.environ["CLAUDESEC_SECRETARY"] = old_stdin
            return json.loads(buf.getvalue())

        # Watch not armed, first stop -> continue to arm watch immediately
        self.cs.watcher_armed = lambda who=None: False
        r1 = run_stop({"terminationReason": "COMPLETED", "continuationActive": False, "executionNum": 0})
        self.assertEqual(r1.get("decision"), "continue")
        self.assertIn("watch", r1.get("reason", ""))

        # Already nudged (continuationActive=True or executionNum=1) -> never loop
        r2 = run_stop({"terminationReason": "COMPLETED", "continuationActive": True, "executionNum": 1})
        self.assertEqual(r2, {})

        # Watch already armed -> clean stop
        self.cs.watcher_armed = lambda who=None: True
        r3 = run_stop({"terminationReason": "COMPLETED", "continuationActive": False, "executionNum": 0})
        self.assertEqual(r3, {})

        # Error turn -> never nudge
        self.cs.watcher_armed = lambda who=None: False
        r4 = run_stop({"terminationReason": "ERROR", "continuationActive": False, "executionNum": 0})
        self.assertEqual(r4, {})

    def test_agy_secretary_to_claude_worker_direct_uds_send_and_fallback(self):
        # Create a real local AF_UNIX stream server simulating Claude Code messagingSocketPath
        sock_path = Path(self.tmp.name) / "cc-worker.sock"
        received_frames = []

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(2)

        def accept_one():
            conn, _ = srv.accept()
            with conn:
                data = conn.recv(65536).decode("utf-8")
                for line in data.splitlines():
                    if line.strip():
                        received_frames.append(json.loads(line))

        t = threading.Thread(target=accept_one, daemon=True)
        t.start()

        # Write a peer key file to verify auth frame is included
        cdir = self.home / "claude-cfg"
        (cdir / "sessions").mkdir(parents=True)
        (cdir / "sessions" / "12345.abc.key").write_text(json.dumps({"peerToken": "secret-tok"}))
        self.cs.claude_dir = lambda: cdir
        self.cs.live_holder = lambda sid: {
            "pid": 12345,
            "sessionId": "sid-cc-1",
            "messagingSocketPath": str(sock_path),
        }

        # Default (umb_claude_uds unset / False): must keep tmux paste and NOT touch UDS
        pasted_default = []
        self.cs.tmux = lambda *args, check=True, timeout=None: (pasted_default.append(args), "")[1]
        orig_run = self.cs.subprocess.run
        self.cs.subprocess.run = lambda *a, **kw: SimpleNamespace(returncode=0, stdout="")
        try:
            how_default = self.cs.send_text("ccw", {"window": "@1", "agent": "claude", "session": "sid-cc-1"}, "default paste")
        finally:
            self.cs.subprocess.run = orig_run
        self.assertEqual(how_default, "pasted")
        self.assertEqual(received_frames, [])

        # Opt-in (umb_claude_uds: True): sends auth + message frames over UDS
        (self.home / "config.json").write_text(json.dumps({
            "language": "en", "secretary_agent": "agy", "umb_claude_uds": True
        }))
        how = self.cs.send_text("ccw", {"window": "@1", "agent": "claude", "session": "sid-cc-1"}, "please run tests")
        t.join(timeout=2.0)
        srv.close()

        self.assertEqual(how, "uds")
        self.assertEqual(len(received_frames), 2)
        self.assertEqual(received_frames[0], {"type": "auth", "token": "secret-tok"})
        self.assertEqual(received_frames[1]["type"], "message")
        self.assertEqual(received_frames[1]["from"], "secretary")
        self.assertIn("please run tests", received_frames[1]["text"])

        # Opt-in with dead socket -> falls back cleanly to tmux paste
        pasted = []
        self.cs.tmux = lambda *args, check=True, timeout=None: (pasted.append(args), "")[1]
        orig_run = self.cs.subprocess.run
        self.cs.subprocess.run = lambda *a, **kw: SimpleNamespace(returncode=0, stdout="")
        try:
            sock_path.unlink(missing_ok=True)
            how2 = self.cs.send_text("ccw", {"window": "@1", "agent": "claude", "session": "sid-cc-1"}, "fallback msg")
        finally:
            self.cs.subprocess.run = orig_run
        self.assertEqual(how2, "pasted")
        self.assertTrue(any("paste-buffer" in c for c in pasted))

    def test_hub_and_spoke_acl(self):
        self.assertTrue(self.cs.check_acl("system", "worker:a")[0])
        self.assertTrue(self.cs.check_acl("secretary", "worker:a")[0])
        self.assertTrue(self.cs.check_acl("worker:a", "secretary")[0])
        self.assertTrue(self.cs.check_acl("worker:sub", "worker:boss", delegator_of_sender="boss")[0])
        self.assertTrue(self.cs.check_acl("worker:boss", "worker:sub", delegator_of_target="boss")[0])
        ok, why = self.cs.check_acl("worker:a", "worker:b")
        self.assertFalse(ok)
        self.assertIn("Hub-and-Spoke", why)
        self.assertTrue(self.cs.check_acl("worker:a", "worker:b", allow_peer=True)[0])


class RouterAndCircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.lang.cache_clear()

    def tearDown(self):
        self.cs.lang.cache_clear()
        self.tmp.cleanup()

    def _fake_agents(self, avail=None):
        avail = avail or {}
        out = {}
        for name in ("claude", "ttadk", "agy", "cursor", "codex", "ferry", "ark"):
            ok = avail.get(name, True)
            out[name] = SimpleNamespace(
                name=name,
                available=lambda _ok=ok: (_ok, "" if _ok else "not installed"),
            )
        return out

    def test_explicit_agent_and_legacy_default_preserved(self):
        agents = self._fake_agents()
        # Explicit --agent always wins even with --profile
        d1 = self.cs.route_task(
            task="audit code", cfg={"spawn_agent": "ttadk"}, agents=agents,
            explicit_agent="codex", profile="fast_cheap",
        )
        self.assertEqual(d1.agent, "codex")

        # Without --profile and without auto_route, legacy spawn_agent is preserved
        d2 = self.cs.route_task(
            task="implement feature", cfg={"spawn_agent": "ttadk"}, agents=agents,
            fallback_default=lambda cfg, m: cfg.get("spawn_agent"),
        )
        self.assertEqual(d2.agent, "ttadk")
        self.assertIsNone(d2.profile)

    def test_circuit_breaker_trips_and_routes_to_fallback(self):
        breaker = self.cs.CircuitBreaker(
            self.home / "router-health.json",
            failure_threshold=3, window_secs=600, cooldown_secs=300,
        )
        t0 = 1000.0
        self.assertFalse(breaker.record_failure("cursor", None, "429 rate limit", now_ts=t0))
        self.assertFalse(breaker.record_failure("cursor", None, "429 rate limit", now_ts=t0 + 10))
        self.assertTrue(breaker.record_failure("cursor", None, "429 rate limit", now_ts=t0 + 20))

        opened, why = breaker.is_open("cursor", None, now_ts=t0 + 30)
        self.assertTrue(opened)
        self.assertIn("429", why)

        agents = self._fake_agents()
        # autonomous prefers cursor -> agy -> codex; with cursor tripped, must pick agy
        d = self.cs.route_task(
            task="implement module and run unittest",
            cfg={}, agents=agents, profile="autonomous",
            breaker=breaker, now_ts=t0 + 30,
        )
        self.assertEqual(d.agent, "agy")
        self.assertTrue(any("cursor" in s for s in d.skipped))

        # After cooldown expires (t0 + 20 + 300 = 1320), cursor is healthy again
        d_after = self.cs.route_task(
            task="implement module and run unittest",
            cfg={}, agents=agents, profile="autonomous",
            breaker=breaker, now_ts=t0 + 400,
        )
        self.assertEqual(d_after.agent, "cursor")

        # record_success clears breaker immediately
        breaker.record_failure("agy", None, "524", now_ts=t0 + 500)
        breaker.record_failure("agy", None, "524", now_ts=t0 + 501)
        breaker.record_failure("agy", None, "524", now_ts=t0 + 502)
        self.assertTrue(breaker.is_open("agy", None, now_ts=t0 + 510)[0])
        breaker.record_success("agy", None)
        self.assertFalse(breaker.is_open("agy", None, now_ts=t0 + 510)[0])

    def test_discuss_sensitive_and_quota_filtering(self):
        agents = self._fake_agents()
        # discuss mode must skip cursor and codex even if autonomous profile requested
        d_discuss = self.cs.route_task(
            task="discuss architecture",
            cfg={}, agents=agents, profile="autonomous", discuss=True,
        )
        self.assertEqual(d_discuss.agent, "agy")
        self.assertTrue(any("cursor" in s and "discuss" in s for s in d_discuss.skipped))

        # sensitive task must skip cursor and codex
        d_sens = self.cs.route_task(
            task="deploy to prod",
            cfg={}, agents=agents, profile="autonomous", sensitive=True,
        )
        self.assertEqual(d_sens.agent, "agy")

        # quota check skips agy when quota < 10%
        d_quota = self.cs.route_task(
            task="implement and test",
            cfg={}, agents=agents, profile="autonomous",
            quota_check=lambda eng, mod: (False, "quota 5% < 10%") if eng in ("cursor", "agy") else (True, ""),
        )
        self.assertEqual(d_quota.agent, "codex")
        self.assertEqual(len(d_quota.skipped), 2)

    def test_real_router_quota_check_agy_buckets_and_ttadk_pool(self):
        # Real agy_quota() shape: {"fetched_at": ..., "buckets": [{"window": "5h", "remaining": 0.05}]}
        self.cs.agy_quota = lambda: {"fetched_at": time.time(), "buckets": [{"window": "5h", "remaining": 0.05}]}
        ok_low, why_low = self.cs.router_quota_check("agy")
        self.assertFalse(ok_low)
        self.assertIn("5%", why_low)

        self.cs.agy_quota = lambda: {"fetched_at": time.time(), "buckets": [{"window": "5h", "remaining": 0.45}]}
        self.assertTrue(self.cs.router_quota_check("agy")[0])

        # Real ttadk_pool_config() + ttadk_pool_status(port) signature
        seen_ports = []
        self.cs.ttadk_pool_config = lambda: ("on", 19999)
        self.cs.ttadk_pool_status = lambda port: (seen_ports.append(port), {"ready": 0, "total": 2, "accounts": []})[1]
        ok_pool, why_pool = self.cs.router_quota_check("ttadk")
        self.assertFalse(ok_pool)
        self.assertEqual(seen_ports, [19999])
        self.assertIn("0 ready", why_pool)

        self.cs.ttadk_pool_status = lambda port: {"ready": 2, "total": 2, "accounts": []}
        self.assertTrue(self.cs.router_quota_check("ttadk")[0])

    def test_circuit_breaker_concurrent_writes_with_flock(self):
        breaker = self.cs.CircuitBreaker(
            self.home / "router-health.json",
            failure_threshold=10, window_secs=600, cooldown_secs=300,
        )
        errors = []
        def worker_fn(i):
            try:
                breaker.record_failure("cursor", "m1", f"err-{i}", now_ts=1000.0 + i)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker_fn, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertTrue(breaker.is_open("cursor", "m1", now_ts=1020.0)[0])

    def test_cmd_spawn_works_with_minimal_session_host_protocol(self):
        """A Phase 1 PtyDaemonHost implementing only the 7 SessionHost methods must not hit AttributeError."""
        spawned = []
        class MinimalHost:
            backend = "minimal-pty"
            def __init__(self, cs=None): self.cs = cs
            def spawn(self, name, cwd, cmd, env=None, *, target=None):
                spawned.append((name, cwd, target))
                return self.cs.SessionHandle(id="pty-7", name=name, backend=self.backend)
            def send_input(self, handle, text, bracketed_paste=True, submit=True, submit_delay=0.5): pass
            def send_key(self, handle, key): pass
            def capture_screen(self, handle, lines=80, *, suggestion="mark", timeout=None): return ""
            def focus(self, handle): pass
            def is_alive(self, handle): return True
            def kill(self, handle): pass

        self.cs.register_session_host("minimal-pty", MinimalHost)
        (self.home / "config.json").write_text(json.dumps({"language": "en", "host": "minimal-pty"}))
        self.cs.alive_windows = lambda: set()
        self.cs.prepare_worker = lambda *a, **kw: self.home / "w"
        (self.home / "w").mkdir(exist_ok=True)
        self.cs.stuck_on_dialog = lambda *a, **kw: False
        self.cs.arrange_worker_sidebar = lambda *a, **kw: None
        self.cs.cmd_spawn(SimpleNamespace(
            name="p1", dir=str(self.home), model=None, discuss=False, agent="claude",
            for_worker=None, budget=None, task="hello", profile=None, effort=None,
        ))
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0][0], "p1")
        self.assertIsNone(spawned[0][2])


if __name__ == "__main__":
    unittest.main()
