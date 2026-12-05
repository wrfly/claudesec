"""Tests for RemoteSessionHost, SSH -R UDS RPC bridge & remote Python3 stdlib shim,
bin/claudesec `--host` / `host_for(w)` integration, `host-check`, and `spawn_default_agent` fix.

    python3 -m unittest tests/test_remote_host.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
for _p in (str(REPO), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core.host import DEFAULT_REMOTE_TMUX_SESSION, RemoteSessionHost, SessionHandle, SessionHost, TmuxSessionHost
from core.remote_bridge import (
    REMOTE_SHIM_SCRIPT,
    RemoteBridgeServer,
    _REMOTE_HOOKS_INSTALLER,
    remote_host_check,
)
from test_external_sessions import load


def _cp(stdout="", stderr="", returncode=0, args=None):
    return subprocess.CompletedProcess(args or ["ssh"], returncode, stdout, stderr)


class TestRemoteSessionHost(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.control_dir = Path(self.tmp.name) / "ssh"
        self.host = RemoteSessionHost(
            "coder@51.161.160.169",
            remote_session="claudesec-remote",
            control_dir=self.control_dir,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_implements_session_host_protocol(self):
        self.assertIsInstance(self.host, SessionHost)
        self.assertEqual(self.host.backend, "ssh-tmux")

    def test_ssh_base_args_and_control_dir_permissions(self):
        argv = self.host.ssh_base_args()
        self.assertTrue(self.control_dir.is_dir())
        self.assertEqual(stat.S_IMODE(self.control_dir.stat().st_mode), 0o700)
        joined = " ".join(argv)
        for opt in (
            "ControlMaster=auto",
            "ControlPersist=10m",
            "BatchMode=yes",
            "ConnectTimeout=10",
            "ServerAliveInterval=15",
            "ServerAliveCountMax=3",
        ):
            self.assertIn(opt, joined)
        self.assertLess(len(str(self.host.control_path)), 104)

    def test_spawn_quotes_arguments_against_shell_injection(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append((argv, kw))
            return _cp(stdout="@42\n")

        with mock.patch("core.host.subprocess.run", side_effect=fake_run):
            handle = self.host.spawn(
                "w-evil",
                "/srv/dir with space; rm -rf /",
                "agy -i '$(touch /tmp/pwn)'",
                env={"FOO": "bar;baz"},
            )
        self.assertIsInstance(handle, SessionHandle)
        self.assertEqual(handle.id, "@42")
        self.assertEqual(handle.backend, "ssh-tmux")
        self.assertEqual(handle.meta["host"], "coder@51.161.160.169")
        remote_script = calls[0][0][-1]
        self.assertIn("tmux has-session -t =claudesec-remote", remote_script)
        self.assertIn("tmux new-window -d -t =claudesec-remote:", remote_script)
        self.assertIn("tmux new-session -d -s claudesec-remote", remote_script)
        # Dangerous directory and env must be strictly shlex.quote'd
        self.assertIn("'/srv/dir with space; rm -rf /'", remote_script)
        self.assertIn("bar;baz", remote_script)
        self.assertNotIn("FOO=bar;baz", remote_script)

    def test_send_input_pipes_utf8_multiline_and_metachars_via_stdin(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append((argv, kw))
            if "list-panes" in argv[-1]:
                return _cp(stdout="%9||0\n")
            return _cp(stdout="")

        payload = "你好世界\n第二行 `uname -a` $(rm -rf /) 'single' \"double\" \\backslash"
        with mock.patch("core.host.subprocess.run", side_effect=fake_run):
            self.host.send_input("@7", payload, bracketed_paste=True, submit=True, submit_delay=0)

        # Call 0: resolve_worker_pane -> list-panes
        # Call 1: load-buffer - && paste-buffer -p -d -t %9 with stdin=payload
        # Call 2: send-keys -t %9 Enter
        self.assertEqual(len(calls), 3)
        paste_argv, paste_kw = calls[1]
        self.assertEqual(paste_kw.get("input"), payload)
        self.assertIn("tmux load-buffer -b claudesec-send -", paste_argv[-1])
        self.assertIn("tmux paste-buffer -p -d -b claudesec-send -t %9", paste_argv[-1])
        # The payload itself must NEVER appear in the remote shell command string
        self.assertNotIn("你好世界", paste_argv[-1])
        self.assertNotIn("uname -a", paste_argv[-1])
        self.assertIn("send-keys -t %9 Enter", calls[2][0][-1])

    def test_send_key_capture_focus_alive_kill_and_panes(self):
        responses = {
            "list-panes": _cp(stdout="%1|sidebar|0\n%2||1\n"),
            "send-keys": _cp(stdout=""),
            "capture-pane": _cp(stdout="line1\nline2\nline3\nline4\n"),
            "select-window": _cp(stdout=""),
            "list-windows": _cp(stdout="@1\n@2\n"),
            "display-message": _cp(stdout="0\n"),
            "kill-window": _cp(stdout=""),
            "kill-pane": _cp(stdout=""),
        }
        seen = []

        def fake_run(argv, **kw):
            cmd = argv[-1]
            seen.append(cmd)
            for key, resp in responses.items():
                if key in cmd:
                    return resp
            return _cp()

        with mock.patch("core.host.subprocess.run", side_effect=fake_run):
            self.assertEqual(self.host.resolve_worker_pane("@2"), "%2")
            self.assertEqual(self.host.worker_pane({"window": "@2"}), "%2")
            self.host.send_key("@2", "C-c")
            self.assertEqual(self.host.capture_screen("@2", lines=2), "line3\nline4")
            self.host.focus("@2")
            self.assertEqual(self.host.alive_windows(), {"@1", "@2"})
            self.assertTrue(self.host.is_alive("@2"))
            self.assertFalse(self.host.is_alive("@99"))
            self.assertTrue(self.host.is_alive("%2"))
            self.host.kill("@2")
            self.host.kill("%2")

        self.assertTrue(any("send-keys -t %2 C-c" in c for c in seen))
        self.assertTrue(any("select-window -t @2" in c for c in seen))
        self.assertTrue(any("kill-window -t @2" in c for c in seen))
        self.assertTrue(any("kill-pane -t %2" in c for c in seen))

    def test_stale_control_master_recovery(self):
        self.host.ensure_control_dir()
        self.host.control_path.write_text("stale")
        attempts = {"n": 0}

        def fake_run(argv, **kw):
            if "-O" in argv and "check" in argv:
                return _cp(returncode=255)
            if "-O" in argv and "exit" in argv:
                return _cp(returncode=0)
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise subprocess.CalledProcessError(255, argv, "", "Control socket dead")
            return _cp(stdout="ok\n")

        with mock.patch("core.host.subprocess.run", side_effect=fake_run):
            res = self.host.run_remote("echo ok")
        self.assertEqual(res.stdout.strip(), "ok")
        self.assertEqual(attempts["n"], 2)
        self.assertFalse(self.host.control_path.exists())

    def test_upload_text_pipes_via_stdin(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append((argv, kw))
            return _cp()

        with mock.patch("core.host.subprocess.run", side_effect=fake_run):
            self.host.upload_text("/home/coder/.claudesec-remote/w/initial.md", "任务：测试\n$(bad)", mode="0600")
        self.assertEqual(calls[0][1]["input"], "任务：测试\n$(bad)")
        self.assertNotIn("$(bad)", calls[0][0][-1])
        self.assertIn("chmod 0600", calls[0][0][-1])


class TestRemoteBridgeAndShimE2E(unittest.TestCase):
    """End-to-end test: real local UDS RemoteBridgeServer + real remote Python3 stdlib shim."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "claudesec-home"
        self.home.mkdir()
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        (self.home / "registry.json").write_text(json.dumps({
            "focus": "r1",
            "workers": {
                "r1": {
                    "window": "@10",
                    "dir": "/srv/app",
                    "model": "gemini-3.1-pro",
                    "task": "build feature",
                    "agent": "agy",
                    "host": "ubuntu@51.161.160.169",
                    "mode": "task",
                    "status": "STARTING",
                    "started_at": "2026-12-05T22:00:00+08:00",
                    "last_report_at": None,
                    "last_summary": "",
                    "pending_ask": None,
                    "session": None,
                    "archived": None,
                }
            },
        }))
        wdir = self.home / "workers" / "r1"
        wdir.mkdir(parents=True)
        (wdir / "prompt.md").write_text("Worker rules with claudesec watch\n")
        (wdir / "mode").write_text("task")

        self.sock_path = self.root / "b" / "r1.sock"
        self.token = "secret-token-for-r1-xyz"
        self.shim_path = self.root / "remote-shim"
        self.shim_path.write_text(REMOTE_SHIM_SCRIPT, encoding="utf-8")
        os.chmod(self.shim_path, 0o755)

        self.bridge = RemoteBridgeServer(
            "r1",
            self.sock_path,
            self.token,
            home=self.home,
            claudesec_bin=REPO / "bin" / "claudesec",
        )
        self.bridge.start(background=True)

    def tearDown(self):
        self.bridge.stop()
        self.tmp.cleanup()

    def _run_shim(self, args, *, stdin_text="", extra_env=None, token=None):
        env = dict(os.environ)
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        env["CLAUDESEC_WORKER"] = "r1"
        env["CLAUDESEC_BRIDGE_SOCK"] = str(self.sock_path)
        env["CLAUDESEC_BRIDGE_TOKEN"] = self.token if token is None else token
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(self.shim_path), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    def _raw_rpc(self, payload):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(str(self.sock_path))
            s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            data = b""
            while not data.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            return json.loads(data.decode("utf-8"))
        finally:
            s.close()

    def test_socket_and_dir_permissions(self):
        self.assertEqual(stat.S_IMODE(self.sock_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.sock_path.stat().st_mode), 0o600)

    def test_security_rejects_bad_token_disallowed_method_and_impersonation(self):
        # 1. Wrong token
        resp = self._raw_rpc({"token": "wrong", "method": "report", "params": {"text": "x"}})
        self.assertFalse(resp["ok"])
        self.assertIn("unauthorized", resp["error"])

        # 2. Disallowed arbitrary method
        resp = self._raw_rpc({"token": self.token, "method": "exec", "params": {"cmd": "id"}})
        self.assertFalse(resp["ok"])
        self.assertIn("method not allowed", resp["error"])

        # 3. Disallowed hook event
        resp = self._raw_rpc({"token": self.token, "method": "hook", "params": {"event": "secretary-start"}})
        self.assertFalse(resp["ok"])
        self.assertIn("hook event not allowed", resp["error"])

        # 4. Cross-worker impersonation
        resp = self._raw_rpc({"token": self.token, "method": "report", "params": {"name": "other", "text": "hi"}})
        self.assertFalse(resp["ok"])
        self.assertIn("worker mismatch", resp["error"])

        # 5. Shim with wrong token fails cleanly
        proc = self._run_shim(["report", "r1"], stdin_text="TYPE: PROGRESS\nDID: x\nNEXT: y\n", token="bad")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unauthorized", proc.stderr)

    def test_shim_report_and_hooks_and_watch_roundtrip(self):
        # 1. Hook agent-start records conversationId and injects prompt.md rules
        start_payload = json.dumps({"conversationId": "conv-remote-1"})
        proc = self._run_shim(["hook", "agent-start", "agy"], stdin_text=start_payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reply = json.loads(proc.stdout)
        self.assertIn("injectSteps", reply)
        self.assertIn("Worker rules with claudesec watch", reply["injectSteps"][0]["systemMessage"]["systemMessage"])
        reg = json.loads((self.home / "registry.json").read_text())
        self.assertEqual(reg["workers"]["r1"]["session"], "conv-remote-1")

        # 2. Hook agent-prompt marks worker busy
        prompt_payload = json.dumps({"conversationId": "conv-remote-1", "invocationNum": 0})
        proc = self._run_shim(["hook", "agent-prompt", "agy"], stdin_text=prompt_payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.home / "workers" / "r1" / "busy").exists())

        # 3. Report DONE through shim -> updates registry and log
        body = "TYPE: DONE\nDID: built remote host\nRESULT: all green\nDECISIONS: none\n"
        proc = self._run_shim(["report", "r1"], stdin_text=body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reg = json.loads((self.home / "registry.json").read_text())
        self.assertEqual(reg["workers"]["r1"]["status"], "DONE")
        self.assertIn("built remote host", (self.home / "reports" / "r1.log").read_text())

        # 4. Watch through shim receives an unread event queued locally for r1
        cs = load(self.home)
        cs.record_event("hello from secretary over UDS bridge", kind="message", who="r1", source="secretary")
        proc = self._run_shim(
            ["watch", "--timeout", "5", "--once"],
            extra_env={"ANTIGRAVITY_CONVERSATION_ID": "conv-remote-1"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("hello from secretary over UDS bridge", proc.stdout)

        # 5. Hook agent-exit with non-zero CLAUDESEC_RC marks worker FAILED
        proc = self._run_shim(["hook", "agent-exit", "r1"], extra_env={"CLAUDESEC_RC": "137"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reg = json.loads((self.home / "registry.json").read_text())
        self.assertEqual(reg["workers"]["r1"]["status"], "FAILED")
        self.assertIn("rc 137", reg["workers"]["r1"]["last_summary"])

    def test_remote_hooks_installer_preserves_existing_hooks(self):
        fake_cfg = self.root / "gemini-config"
        fake_cfg.mkdir()
        hooks_path = fake_cfg / "hooks.json"
        hooks_path.write_text(json.dumps({
            "user-custom": {"SessionStart": [{"type": "command", "command": "echo keep-me"}]}
        }))
        env = dict(os.environ, AGY_CONFIG_DIR=str(fake_cfg))
        proc = subprocess.run(
            [sys.executable, "-", "/home/coder/.claudesec-remote/bin/claudesec"],
            input=_REMOTE_HOOKS_INSTALLER,
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual(proc.returncode, 0)
        data = json.loads(hooks_path.read_text())
        self.assertIn("user-custom", data)
        self.assertIn("claudesec-worker", data)
        self.assertIn("/home/coder/.claudesec-remote/bin/claudesec hook agent-start agy",
                      data["claudesec-worker"]["SessionStart"][0]["command"])
        # Backup was created
        baks = list(fake_cfg.glob("hooks.json.bak-claudesec-*"))
        self.assertEqual(len(baks), 1)


class TestClaudesecRemoteIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "state"
        self.home.mkdir()
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({
            "language": "en",
            "hosts": {
                "syd": "ubuntu@51.161.160.169",
                "syd-custom": {"target": "coder@51.161.160.169", "tmux_session": "custom-sess"},
            },
        }))
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {}}))
        self.cs.alive_windows = lambda: set()

    def tearDown(self):
        self.tmp.cleanup()

    def test_host_for_routing_and_alias_resolution(self):
        local_h = self.cs.host_for({"window": "@1"})
        self.assertIsInstance(local_h, TmuxSessionHost)

        remote_h = self.cs.host_for({"window": "@2", "host": "syd"})
        self.assertIsInstance(remote_h, RemoteSessionHost)
        self.assertEqual(remote_h.ssh_target, "ubuntu@51.161.160.169")
        self.assertEqual(remote_h.remote_session, DEFAULT_REMOTE_TMUX_SESSION)

        custom_h = self.cs.host_for({"window": "@3", "host": "syd-custom"})
        self.assertIsInstance(custom_h, RemoteSessionHost)
        self.assertEqual(custom_h.ssh_target, "coder@51.161.160.169")
        self.assertEqual(custom_h.remote_session, "custom-sess")

    def test_spawn_default_agent_agy_with_gemini_model_does_not_fallback_to_claude(self):
        self.cs.AGENTS["agy"].available = lambda: (True, "test")
        cfg = {"spawn_agent": "agy"}
        self.assertEqual(self.cs.spawn_default_agent(cfg, "gemini-3.1-pro"), "agy")
        self.assertEqual(self.cs.spawn_default_agent(cfg, "gemini-2.5-flash"), "agy")
        self.assertEqual(self.cs.spawn_default_agent(cfg, None), "agy")
        # Explicit Claude model still falls back to Claude Code
        self.assertIsNone(self.cs.spawn_default_agent(cfg, "claude-opus-5-5"))
        self.assertIsNone(self.cs.spawn_default_agent(cfg, "sonnet"))

    def test_cmd_spawn_remote_writes_registry_and_skips_local_sidebar(self):
        spawned_cmds = []
        sidebar_called = []

        class FakeRemoteHost(RemoteSessionHost):
            def remote_home(self):
                return "/home/ubuntu"

            def remote_dir_exists(self, path):
                return path == "/srv/remote-repo"

            def spawn(self, name, cwd, cmd, env=None, *, target=None):
                spawned_cmds.append((name, cwd, cmd))
                return SessionHandle(id="@77", name=name, backend="ssh-tmux")

            def resolve_worker_pane(self, target):
                return "%77"

            def capture_screen(self, handle, lines=80, *, suggestion="mark", timeout=None):
                return "? for shortcuts"

            def is_alive(self, handle):
                return True

        fake_host = FakeRemoteHost("ubuntu@51.161.160.169", control_dir=self.home / "ssh")
        self.cs.host_for = lambda w, cfg=None: fake_host if (isinstance(w, dict) and w.get("host")) else self.cs.session_host(cfg)
        self.cs.deploy_remote_worker_files = lambda h, name, initial, tok, install_agy_hooks=True: {
            "claudesec_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec",
            "bridge_sock": f"/home/ubuntu/.claudesec-remote/{name}/bridge.sock",
            "initial_md": f"/home/ubuntu/.claudesec-remote/{name}/initial.md",
        }
        self.cs.start_remote_bridge = lambda home, bin_p, h, name, rsock, tok: self.home / "remote-bridge" / f"{name}.sock"
        self.cs.arrange_worker_sidebar = lambda *a, **k: sidebar_called.append(a)
        self.cs.stuck_on_dialog = lambda name, win, agent, wait=8, host=None: False

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cs.cmd_spawn(SimpleNamespace(
                name="rw",
                dir="/srv/remote-repo",
                host="syd",
                model="gemini-3.1-pro",
                discuss=False,
                agent="agy",
                for_worker=None,
                budget=None,
                effort=None,
                profile=None,
                task="implement remote feature",
            ))

        self.assertEqual(sidebar_called, [])
        self.assertEqual(len(spawned_cmds), 1)
        _, cwd, cmd = spawned_cmds[0]
        self.assertEqual(cwd, "/srv/remote-repo")
        self.assertNotIn("--settings", cmd)
        self.assertIn("/home/ubuntu/.claudesec-remote/rw/initial.md", cmd)
        self.assertIn("CLAUDESEC_BRIDGE_SOCK=/home/ubuntu/.claudesec-remote/rw/bridge.sock", cmd)
        self.assertIn("/home/ubuntu/.claudesec-remote/bin/claudesec hook agent-exit rw", cmd)

        # Prompt tells the remote worker to invoke the remote shim
        prompt_text = (self.home / "workers" / "rw" / "prompt.md").read_text()
        self.assertIn("/home/ubuntu/.claudesec-remote/bin/claudesec", prompt_text)

        # Registry records resolved host + alias
        reg = json.loads((self.home / "registry.json").read_text())
        w = reg["workers"]["rw"]
        self.assertEqual(w["host"], "ubuntu@51.161.160.169")
        self.assertEqual(w["host_alias"], "syd")
        self.assertEqual(w["window"], "@77")
        self.assertIn("[ubuntu@51.161.160.169]", out.getvalue())

    def test_status_annotates_remote_host_and_peek_interrupt_close_route_via_host_for(self):
        actions = []

        class FakeRemoteHost(RemoteSessionHost):
            def alive_windows(self):
                return {"@88"}

            def is_alive(self, handle):
                return str(handle) in ("@88", "%88")

            def resolve_worker_pane(self, target):
                return "%88"

            def capture_screen(self, handle, lines=80, *, suggestion="mark", timeout=None):
                return "remote screen line 1\nremote screen line 2\n"

            def send_key(self, handle, key):
                actions.append(("send_key", str(handle), key))

            def kill(self, handle):
                actions.append(("kill", str(handle)))

        fake_host = FakeRemoteHost("ubuntu@51.161.160.169", control_dir=self.home / "ssh")
        self.cs.host_for = lambda w, cfg=None: fake_host if (isinstance(w, dict) and w.get("host")) else self.cs.session_host(cfg)
        stopped_bridges = []
        self.cs.stop_remote_bridge = lambda home, name: stopped_bridges.append(name)

        w_entry = {
            "window": "@88", "dir": "/srv/app", "model": "gemini-3.1-pro", "task": "t",
            "agent": "agy", "host": "ubuntu@51.161.160.169", "host_alias": "syd",
            "mode": "task", "status": "PROGRESS", "started_at": "2026-12-05T22:00:00+08:00",
            "last_report_at": None, "last_summary": "working", "pending_ask": None,
            "session": "conv-88", "archived": None,
        }
        (self.home / "registry.json").write_text(json.dumps({"focus": "rw", "workers": {"rw": w_entry}}))

        # 1. status annotates [syd] and shows alive (no "(window closed)")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.cs.print_workers("rw", {"rw": w_entry})
        status_out = buf.getvalue()
        self.assertIn("rw [syd]", status_out)
        self.assertNotIn("window closed", status_out)

        # 2. peek uses RemoteSessionHost.capture_screen
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.cs.cmd_peek(SimpleNamespace(name="rw", n=10))
        self.assertIn("remote screen line 2", buf.getvalue())
        self.assertIn("[ubuntu@51.161.160.169]", buf.getvalue())

        # 3. interrupt routes via host.send_key
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.cs.cmd_interrupt(SimpleNamespace(name="rw"))
        self.assertIn(("send_key", "%88", "C-c"), actions)

        # 4. agy.answer_dialog routes via host.send_key
        with mock.patch("time.sleep", return_value=None):
            answered = self.cs.AGENTS["agy"].answer_dialog("rw", "%88", "Do you trust this folder?", host=fake_host)
        self.assertTrue(answered)
        self.assertIn(("send_key", "%88", "Enter"), actions)

        # 5. close kills remote window and stops bridge
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.cs.cmd_close(SimpleNamespace(name="rw", kill_leftovers=False, force=False))
        self.assertIn(("kill", "@88"), actions)
        self.assertEqual(stopped_bridges, ["rw"])

    def test_host_check_ready_and_missing_tool(self):
        ok_payload = json.dumps({
            "user": "coder",
            "home": "/home/coder",
            "home_writable": True,
            "tools": {
                "tmux": {"found": True, "path": "/usr/bin/tmux", "version": "tmux 3.6"},
                "python3": {"found": True, "path": "/usr/bin/python3", "version": "Python 3.14.4"},
                "git": {"found": True, "path": "/usr/bin/git", "version": "git version 2.53.0"},
                "agy": {"found": True, "path": "/home/coder/.local/bin/agy", "version": "1.5.25"},
            },
            "dir": {"path": "/home/coder/work", "exists": True, "writable": True},
        })
        host = RemoteSessionHost("coder@51.161.160.169", control_dir=self.home / "ssh")
        with mock.patch.object(host, "run_remote", return_value=_cp(stdout=ok_payload)):
            res = remote_host_check(host, remote_dir="/home/coder/work")
        self.assertTrue(res["ok"])
        self.assertEqual(res["missing"], [])

        missing_payload = json.dumps({
            "user": "coder",
            "home": "/home/coder",
            "home_writable": True,
            "tools": {
                "tmux": {"found": True, "path": "/usr/bin/tmux", "version": "tmux 3.6"},
                "python3": {"found": True, "path": "/usr/bin/python3", "version": "Python 3.14.4"},
                "git": {"found": True, "path": "/usr/bin/git", "version": "git version 2.53.0"},
                "agy": {"found": False, "path": "", "version": ""},
            },
        })
        with mock.patch.object(host, "run_remote", return_value=_cp(stdout=missing_payload)):
            res2 = remote_host_check(host)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["missing"], ["agy"])

    def test_remote_shelve_wake_archive_and_busy_and_stuck(self):
        actions = []

        class FakeRemoteHost(RemoteSessionHost):
            def remote_home(self):
                return "/home/ubuntu"

            def remote_dir_exists(self, path):
                return True

            def alive_windows(self):
                return {"@90", "@91"}

            def is_alive(self, handle):
                return str(handle) in ("@90", "%90", "@91", "%91")

            def resolve_worker_pane(self, target):
                return "%90" if target == "@90" else "%91"

            def capture_screen(self, handle, lines=80, *, suggestion="mark", timeout=None):
                return "? for shortcuts"

            def spawn(self, name, cwd, cmd, env=None, *, target=None):
                actions.append(("spawn", name, cwd, cmd))
                return SessionHandle(id="@91", name=name, backend="ssh-tmux")

            def kill(self, handle):
                actions.append(("kill", str(handle)))

        fake_host = FakeRemoteHost("ubuntu@51.161.160.169", control_dir=self.home / "ssh")
        self.cs.host_for = lambda w, cfg=None: fake_host if (isinstance(w, dict) and w.get("host")) else self.cs.session_host(cfg)
        self.cs.deploy_remote_worker_files = lambda h, name, initial, tok, install_agy_hooks=True: {
            "claudesec_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec",
            "bridge_sock": f"/home/ubuntu/.claudesec-remote/{name}/bridge.sock",
            "initial_md": f"/home/ubuntu/.claudesec-remote/{name}/initial.md",
        }
        self.cs.start_remote_bridge = lambda home, bin_p, h, name, rsock, tok: self.home / "remote-bridge" / f"{name}.sock"
        self.cs.stop_remote_bridge = lambda home, name: actions.append(("stop_bridge", name))
        self.cs.stuck_on_dialog = lambda name, win, agent, wait=8, host=None: False

        w_entry = {
            "window": "@90", "dir": "/srv/app", "model": "gemini-3.1-pro", "task": "t",
            "agent": "agy", "host": "ubuntu@51.161.160.169", "host_alias": "syd",
            "mode": "task", "status": "DONE", "started_at": "2026-12-05T22:00:00+08:00",
            "last_report_at": "2026-12-05T22:05:00+08:00", "last_summary": "done", "pending_ask": None,
            "session": "conv-90", "archived": None,
        }
        (self.home / "registry.json").write_text(json.dumps({"focus": "rw2", "workers": {"rw2": w_entry}}))
        wdir = self.home / "workers" / "rw2"
        wdir.mkdir(parents=True)
        (wdir / "busy").write_text("now")
        self.assertTrue(self.cs.worker_busy("rw2", w_entry))
        (wdir / "busy").unlink()
        self.assertFalse(self.cs.worker_busy("rw2", w_entry))

        # Archive records `host` in frontmatter
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_archive(SimpleNamespace(
                name="rw2", summary="finished", tags="remote", files=None, subagent=False, task=None, dir=None
            ))
        reg = json.loads((self.home / "registry.json").read_text())
        arch_path = self.home / "history" / reg["workers"]["rw2"]["archived"]
        self.assertIn('host: "ubuntu@51.161.160.169"', arch_path.read_text())

        # Shelve kills remote window and stops bridge
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_shelve(SimpleNamespace(name="rw2", note="pause", as_name=None, force=False, handoff=False))
        self.assertIn(("kill", "@90"), actions)
        self.assertIn(("stop_bridge", "rw2"), actions)

        # Wake respawns on remote host with --resume conv-90
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_wake(SimpleNamespace(
                name="rw2", model=None, dir=None, brief=None, effort=None, quiet=True, instruction=""
            ))
        spawns = [a for a in actions if a[0] == "spawn"]
        self.assertEqual(len(spawns), 1)
        self.assertIn("--resume conv-90", spawns[0][3])
        self.assertNotIn("--settings", spawns[0][3])


if __name__ == "__main__":
    unittest.main()
