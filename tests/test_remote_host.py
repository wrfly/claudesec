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

from core.host import (
    DEFAULT_REMOTE_TMUX_SESSION,
    RemoteSessionHost,
    SessionHandle,
    SessionHost,
    TmuxSessionHost,
    get_session_host,
)
from core.remote_bridge import (
    REMOTE_SHIM_SCRIPT,
    RemoteBridgeServer,
    _HOST_CHECK_SCRIPT,
    _REMOTE_HOOKS_INSTALLER,
    _REMOTE_SIDEBAR_PROBE_SCRIPT,
    bridge_socket_path,
    bridge_token_path,
    cleanup_remote_worker_files,
    deploy_remote_worker_files,
    ensure_bridge_token,
    remote_host_check,
    remote_sidebar_probe,
    start_remote_bridge,
    validate_worker_name,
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
        self.assertRegex(paste_argv[-1], r"tmux load-buffer -b claudesec-[0-9a-f]{12} -")
        self.assertRegex(paste_argv[-1], r"tmux paste-buffer -p -d -b claudesec-[0-9a-f]{12} -t %9")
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
            self.host.upload_text("/home/coder/.claudesec-remote/w/initial.md", "second", mode="0600")
        self.assertEqual(calls[0][1]["input"], "任务：测试\n$(bad)")
        self.assertNotIn("$(bad)", calls[0][0][-1])
        self.assertIn("umask 077", calls[0][0][-1])
        self.assertIn("chmod 0600", calls[0][0][-1])
        # Unique temp filenames per upload (no concurrent collision)
        self.assertNotEqual(calls[0][0][-1], calls[1][0][-1])

    def test_ssh_option_injection_rejected_and_double_dash_enforced(self):
        for bad in ("-oProxyCommand=id", "-v", "user@host -oProxyCommand=id", "user@host\nid", ""):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                RemoteSessionHost(bad, control_dir=self.control_dir)

        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return _cp(stdout="ok\n")

        self.host.ensure_control_dir()
        self.host.control_path.write_text("sock")
        with mock.patch("core.host.subprocess.run", side_effect=fake_run):
            self.host.run_remote("echo hi")
            self.host.check_control()
            self.host.close_control()

        self.assertEqual(len(calls), 3)
        for argv in calls:
            idx = argv.index(self.host.ssh_target)
            self.assertEqual(argv[idx - 1], "--", f"missing -- before target in {argv}")

    def test_send_input_uses_distinct_random_buffers_and_env_key_validation(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv[-1])
            return _cp(stdout="")

        with mock.patch("core.host.subprocess.run", side_effect=fake_run):
            self.host.send_input("%1", "a", submit=False)
            self.host.send_input("%2", "b", submit=False)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0].split()[3], calls[1].split()[3])

        with self.assertRaises(ValueError):
            TmuxSessionHost._format_cmd("echo hi", env={"BAD;KEY": "1"})
        with self.assertRaises(ValueError):
            TmuxSessionHost._format_cmd("echo hi", env={"1BAD": "1"})

    def test_spawn_prepends_local_bin_path_and_supports_identity_file_port(self):
        h = RemoteSessionHost(
            "ubuntu@51.161.160.169",
            control_dir=self.control_dir,
            identity_file="~/.ssh/id_rsa_4096",
            port=2222,
        )
        base = h.ssh_base_args()
        self.assertIn("-i", base)
        self.assertIn(str(Path("~/.ssh/id_rsa_4096").expanduser()), base)
        self.assertIn("-p", base)
        self.assertIn("2222", base)

        tunnel_base = h.ssh_base_args(control_master=False)
        self.assertIn("ControlMaster=no", tunnel_base)
        self.assertIn("ControlPath=none", tunnel_base)
        self.assertIn("-i", tunnel_base)
        self.assertIn("-p", tunnel_base)

        seen = []
        with mock.patch("core.host.subprocess.run", side_effect=lambda a, **k: (seen.append(a[-1]), _cp(stdout="@5\n"))[1]):
            h.spawn("w", "/tmp", "agy")
        self.assertIn('export PATH="$HOME/.local/bin:$PATH";', seen[0])

        with self.assertRaises(ValueError):
            get_session_host({"host": "ssh-tmux"})

    def test_spawn_turns_on_the_remote_servers_clipboard_forwarding(self):
        # A remote worker's copy-on-select sends a bare OSC 52; tmux 3.5's default set-clipboard
        # = external drops it, so the remote server needs `on` too. A server keeps options only
        # once it has a session, so this runs after the window is created — and it must not
        # swallow the window id that is spawn's return, nor touch allow-passthrough.
        seen = []

        def fake_run(argv, **kw):
            seen.append(argv[-1])
            return _cp(stdout="@7\n")

        with mock.patch("core.host.subprocess.run", side_effect=fake_run):
            handle = self.host.spawn("w", "/tmp", "agy")
        script = seen[0]
        self.assertEqual(handle.id, "@7")
        self.assertIn("tmux show-options -sv set-clipboard", script)
        self.assertIn("tmux set-option -s set-clipboard on", script)
        self.assertNotIn("allow-passthrough", script)
        self.assertLess(script.index("tmux has-session"), script.index("set-clipboard on"))
        self.assertLess(script.index("set-clipboard on"), script.index("printf"))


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

    def test_worker_name_path_traversal_rejected(self):
        for bad in ("../../evil", "../a", "a/b", "-bad", "", "A_UPPER", "w;id"):
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                validate_worker_name(bad)
            with self.assertRaises(ValueError):
                bridge_socket_path(self.home, bad)
            with self.assertRaises(ValueError):
                bridge_token_path(self.home, bad)

    def test_uds_read_timeout_and_max_concurrency_and_token_file_fallback(self):
        import threading as _th

        gate = _th.Event()
        entered = _th.Event()

        def slow_dispatch(worker, method, params):
            entered.set()
            gate.wait(timeout=3.0)
            return {"ok": True, "returncode": 0, "stdout": "done\n", "stderr": ""}

        sock2 = self.root / "b2" / "r1.sock"
        srv2 = RemoteBridgeServer(
            "r1", sock2, self.token,
            dispatch=slow_dispatch,
            max_connections=1,
            read_timeout=0.3,
        )
        srv2.start(background=True)
        try:
            # 1. Slow/silent client times out cleanly
            s_idle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s_idle.settimeout(3.0)
            s_idle.connect(str(sock2))
            data = s_idle.recv(4096)
            s_idle.close()
            self.assertIn("request read timeout", json.loads(data.decode("utf-8"))["error"])

            # 2. Second concurrent connection rejected by max_connections=1
            s1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s1.settimeout(3.0)
            s1.connect(str(sock2))
            s1.sendall((json.dumps({"token": self.token, "method": "report", "params": {"text": "x"}}) + "\n").encode())
            self.assertTrue(entered.wait(timeout=2.0))

            s2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s2.settimeout(3.0)
            s2.connect(str(sock2))
            resp2 = json.loads(s2.recv(4096).decode("utf-8"))
            s2.close()
            self.assertFalse(resp2["ok"])
            self.assertIn("too many concurrent connections", resp2["error"])

            gate.set()
            resp1 = json.loads(s1.recv(4096).decode("utf-8"))
            s1.close()
            self.assertTrue(resp1["ok"])
        finally:
            gate.set()
            srv2.stop()

        # 3. Shim reads 0600 token from ~/.claudesec-remote/<worker>/token when env var is unset
        fake_home = self.root / "fake-remote-home"
        tok_dir = fake_home / ".claudesec-remote" / "r1"
        tok_dir.mkdir(parents=True)
        (tok_dir / "token").write_text(self.token + "\n", encoding="utf-8")
        os.chmod(tok_dir / "token", 0o600)
        env = dict(os.environ)
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        env.pop("CLAUDESEC_BRIDGE_TOKEN", None)
        env["HOME"] = str(fake_home)
        env["CLAUDESEC_WORKER"] = "r1"
        env["CLAUDESEC_BRIDGE_SOCK"] = str(self.sock_path)
        proc = subprocess.run(
            [sys.executable, str(self.shim_path), "report", "r1"],
            input="TYPE: PROGRESS\nDID: from token file\nNEXT: keep going\n",
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_concurrent_remote_hooks_installer_and_host_check_local_bin(self):
        fake_cfg = self.root / "gemini-conc"
        fake_cfg.mkdir()
        hooks_path = fake_cfg / "hooks.json"
        hooks_path.write_text(json.dumps({"user-keep": {"Stop": [{"type": "command", "command": "true"}]}}))
        env = dict(os.environ, AGY_CONFIG_DIR=str(fake_cfg))
        procs = [
            subprocess.Popen(
                [sys.executable, "-", "/home/coder/.claudesec-remote/bin/claudesec"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
            )
            for _ in range(4)
        ]
        for p in procs:
            out, err = p.communicate(_REMOTE_HOOKS_INSTALLER, timeout=15)
            self.assertEqual(p.returncode, 0, err)
        data = json.loads(hooks_path.read_text())
        self.assertIn("user-keep", data)
        self.assertIn("claudesec-worker", data)

        # _HOST_CHECK_SCRIPT discovers agy inside ~/.local/bin even when PATH excludes it
        fake_home = self.root / "hc-home"
        lbin = fake_home / ".local" / "bin"
        lbin.mkdir(parents=True)
        fake_agy = lbin / "agy"
        fake_agy.write_text("#!/bin/sh\necho 'agy 1.5.25'\n")
        os.chmod(fake_agy, 0o755)
        hc_env = {"HOME": str(fake_home), "PATH": "/usr/bin:/bin", "USER": "coder"}
        res = subprocess.run(
            [sys.executable, "-", ""],
            input=_HOST_CHECK_SCRIPT, capture_output=True, text=True, env=hc_env, check=True,
        )
        parsed = json.loads(res.stdout)
        self.assertTrue(parsed["tools"]["agy"]["found"])
        self.assertEqual(parsed["tools"]["agy"]["path"], str(fake_agy))

    def test_start_remote_bridge_tunnel_disables_control_master_and_uses_double_dash(self):
        host = RemoteSessionHost("ubuntu@51.161.160.169", control_dir=self.root / "ssh")
        popens = []

        class DummyProc:
            pid = 99999
            returncode = None

            def poll(self):
                return None

        def fake_popen(argv, **kw):
            popens.append(argv)
            if "remote-bridge" in argv:
                sock = bridge_socket_path(self.home, "r2")
                sock.parent.mkdir(parents=True, exist_ok=True)
                sock.write_text("placeholder")
            return DummyProc()

        with mock.patch("core.remote_bridge.subprocess.Popen", side_effect=fake_popen), \
             mock.patch.object(host, "run_remote", return_value=_cp()), \
             mock.patch("core.remote_bridge.time.sleep", return_value=None):
            start_remote_bridge(self.home, REPO / "bin" / "claudesec", host, "r2", "/home/u/.claudesec-remote/r2/bridge.sock", "tok")

        self.assertEqual(len(popens), 2)
        tunnel_argv = popens[1]
        self.assertIn("ControlMaster=no", tunnel_argv)
        self.assertIn("ControlPath=none", tunnel_argv)
        idx = tunnel_argv.index("ubuntu@51.161.160.169")
        self.assertEqual(tunnel_argv[idx - 1], "--")

    def test_watch_wait_trailing_bytes_no_spin_and_stop_reaps_active_watch_proc(self):
        import threading as _th

        # Connect and start a blocking watch_wait (timeout 30s), send trailing bytes, then stop server.
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5.0)
        s.connect(str(self.sock_path))
        req = json.dumps({
            "token": self.token,
            "method": "watch_wait",
            "params": {"timeout": 30, "once": True, "conv": "conv-reap"},
        }) + "\nTRAILING_NOISE"
        s.sendall(req.encode("utf-8"))

        # Wait briefly for the watch subprocess to register in bridge._active_procs
        deadline = os.times().elapsed + 3.0
        procs = []
        while os.times().elapsed < deadline:
            with self.bridge._procs_lock:
                procs = list(self.bridge._active_procs)
            if procs:
                break
            import time as _t
            _t.sleep(0.05)
        self.assertTrue(procs, "expected active watch subprocess to be tracked")
        tracked_proc = procs[0]
        self.assertIsNone(tracked_proc.poll())

        # Stopping the bridge must terminate the active watch subprocess (no orphan left behind)
        self.bridge.stop()
        s.close()
        self.assertIsNotNone(tracked_proc.poll())

    def test_remote_shim_watch_holds_lock_file_for_statusline(self):
        # Launch the real remote shim `watch` against RemoteBridgeServer and verify it holds
        # events-watch.lock beside bridge.sock so claudesec-agy-statusline subtracts the watch task.
        env = dict(os.environ)
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        env.pop("CLAUDESEC_HOME", None)
        env["CLAUDESEC_WORKER"] = "r1"
        env["CLAUDESEC_BRIDGE_SOCK"] = str(self.sock_path)
        env["CLAUDESEC_BRIDGE_TOKEN"] = self.token
        env["NO_COLOR"] = "1"
        proc = subprocess.Popen(
            [sys.executable, str(self.shim_path), "watch", "--timeout", "10", "--once"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        try:
            lock_path = self.sock_path.parent / "events-watch.lock"
            deadline = os.times().elapsed + 3.0
            while os.times().elapsed < deadline and not lock_path.exists():
                import time as _t
                _t.sleep(0.05)
            self.assertTrue(lock_path.exists(), "shim watch did not create events-watch.lock")
            payload = json.dumps({
                "conversation_id": "conv-none",
                "cycle_mode": "auto",
                "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
                "context_window": {"used_percentage": 12},
                "task_count": 1,
                "terminal_width": 120,
            })
            sl = subprocess.run(
                [sys.executable, str(REPO / "bin" / "claudesec-agy-statusline")],
                input=payload, capture_output=True, text=True, env=env, check=True,
            )
            self.assertNotIn("1 task", sl.stdout)
        finally:
            proc.terminate()
            proc.communicate(timeout=5)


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
        self.cs.has_session = lambda sess: False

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

        deployed_calls = []
        fake_host = FakeRemoteHost("ubuntu@51.161.160.169", control_dir=self.home / "ssh")
        self.cs.host_for = lambda w, cfg=None: fake_host if (isinstance(w, dict) and w.get("host")) else self.cs.session_host(cfg)

        def fake_deploy(h, name, initial, tok, **kw):
            deployed_calls.append(kw)
            return {
                "claudesec_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec",
                "statusline_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec-agy-statusline",
                "bridge_sock": f"/home/ubuntu/.claudesec-remote/{name}/bridge.sock",
                "initial_md": f"/home/ubuntu/.claudesec-remote/{name}/initial.md",
                "agy_settings": f"/home/ubuntu/.claudesec-remote/{name}/agy-settings.json",
            }

        self.cs.deploy_remote_worker_files = fake_deploy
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
        self.assertEqual(len(deployed_calls), 1)
        self.assertTrue(deployed_calls[0].get("statusline_script"))
        self.assertEqual(
            deployed_calls[0]["agy_settings"]["statusLine"]["command"],
            "/home/ubuntu/.claudesec-remote/bin/claudesec-agy-statusline",
        )
        _, cwd, cmd = spawned_cmds[0]
        self.assertEqual(cwd, "/srv/remote-repo")
        self.assertIn("--settings /home/ubuntu/.claudesec-remote/rw/agy-settings.json", cmd)
        self.assertIn("/home/ubuntu/.claudesec-remote/rw/initial.md", cmd)
        self.assertIn("CLAUDESEC_BRIDGE_SOCK=/home/ubuntu/.claudesec-remote/rw/bridge.sock", cmd)
        self.assertNotIn("CLAUDESEC_BRIDGE_TOKEN", cmd)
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
        cleaned_remote = []
        self.cs.stop_remote_bridge = lambda home, name: stopped_bridges.append(name)
        self.cs.cleanup_remote_worker_files = lambda h, name: cleaned_remote.append(name)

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

        # 5. close kills remote window, stops bridge, and cleans remote files
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.cs.cmd_close(SimpleNamespace(name="rw", kill_leftovers=False, force=False))
        self.assertIn(("kill", "@88"), actions)
        self.assertEqual(stopped_bridges, ["rw"])
        self.assertEqual(cleaned_remote, ["rw"])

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
        self.cs.deploy_remote_worker_files = lambda h, name, initial, tok, **kw: {
            "claudesec_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec",
            "statusline_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec-agy-statusline",
            "bridge_sock": f"/home/ubuntu/.claudesec-remote/{name}/bridge.sock",
            "initial_md": f"/home/ubuntu/.claudesec-remote/{name}/initial.md",
            "agy_settings": f"/home/ubuntu/.claudesec-remote/{name}/agy-settings.json",
        }
        self.cs.start_remote_bridge = lambda home, bin_p, h, name, rsock, tok: self.home / "remote-bridge" / f"{name}.sock"
        self.cs.stop_remote_bridge = lambda home, name: actions.append(("stop_bridge", name))
        self.cs.cleanup_remote_worker_files = lambda h, name: actions.append(("cleanup_remote", name))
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

        # Shelve kills remote window, stops bridge, and cleans remote files
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_shelve(SimpleNamespace(name="rw2", note="pause", as_name=None, force=False, handoff=False))
        self.assertIn(("kill", "@90"), actions)
        self.assertIn(("stop_bridge", "rw2"), actions)
        self.assertIn(("cleanup_remote", "rw2"), actions)

        # Wake respawns on remote host with --resume conv-90
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_wake(SimpleNamespace(
                name="rw2", model=None, dir=None, brief=None, effort=None, quiet=True, instruction=""
            ))
        spawns = [a for a in actions if a[0] == "spawn"]
        self.assertEqual(len(spawns), 1)
        self.assertIn("--resume conv-90", spawns[0][3])
        self.assertIn("--settings /home/ubuntu/.claudesec-remote/rw2/agy-settings.json", spawns[0][3])
        self.assertNotIn("CLAUDESEC_BRIDGE_TOKEN", spawns[0][3])

        # Rename refuses remote worker cleanly
        with self.assertRaises(SystemExit) as ctx:
            self.cs.cmd_rename(SimpleNamespace(old="rw2", new="rw2-new"))
        self.assertIn("remote worker", str(ctx.exception))

    def test_cmd_spawn_rollback_on_host_spawn_failure_and_cmd_remote_bridge_traversal(self):
        rolled_back = []

        class FailingRemoteHost(RemoteSessionHost):
            def remote_home(self):
                return "/home/ubuntu"

            def remote_dir_exists(self, path):
                return True

            def spawn(self, name, cwd, cmd, env=None, *, target=None):
                raise RuntimeError("remote tmux crashed")

        fake_host = FailingRemoteHost("ubuntu@51.161.160.169", control_dir=self.home / "ssh")
        self.cs.host_for = lambda w, cfg=None: fake_host if (isinstance(w, dict) and w.get("host")) else self.cs.session_host(cfg)
        self.cs.deploy_remote_worker_files = lambda h, name, initial, tok, **kw: {
            "claudesec_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec",
            "statusline_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec-agy-statusline",
            "bridge_sock": f"/home/ubuntu/.claudesec-remote/{name}/bridge.sock",
            "initial_md": f"/home/ubuntu/.claudesec-remote/{name}/initial.md",
            "agy_settings": f"/home/ubuntu/.claudesec-remote/{name}/agy-settings.json",
        }
        self.cs.start_remote_bridge = lambda home, bin_p, h, name, rsock, tok: self.home / "remote-bridge" / f"{name}.sock"
        self.cs.stop_remote_bridge = lambda home, name: rolled_back.append(("stop_bridge", name))
        self.cs.cleanup_remote_worker_files = lambda h, name: rolled_back.append(("cleanup_remote", name))

        with self.assertRaises(RuntimeError):
            self.cs.cmd_spawn(SimpleNamespace(
                name="rw-fail", dir="/srv/app", host="syd", model="gemini-3.1-pro",
                discuss=False, agent="agy", for_worker=None, budget=None, effort=None,
                profile=None, task="t",
            ))
        self.assertEqual(rolled_back, [("stop_bridge", "rw-fail"), ("cleanup_remote", "rw-fail")])

        with self.assertRaises(SystemExit) as ctx:
            self.cs.cmd_remote_bridge(SimpleNamespace(name="../../evil"))
        self.assertIn("invalid worker name", str(ctx.exception))

    def test_attach_command_uses_grouped_view_session_and_security_flags(self):
        h = RemoteSessionHost(
            "ubuntu@51.161.160.169",
            remote_session="claudesec-remote",
            control_dir=self.home / "ssh",
            identity_file="~/.ssh/id_rsa_4096",
            port=2222,
        )
        argv = h.attach_command("@77")
        self.assertIn("-t", argv)
        self.assertIn("ControlMaster=no", argv)
        self.assertIn("ControlPath=none", argv)
        self.assertIn("-i", argv)
        self.assertIn(str(Path("~/.ssh/id_rsa_4096").expanduser()), argv)
        self.assertIn("-p", argv)
        self.assertIn("2222", argv)
        idx = argv.index("ubuntu@51.161.160.169")
        self.assertEqual(argv[idx - 1], "--")
        remote_cmd = argv[-1]
        self.assertIn("tmux new-session -t claudesec-remote", remote_cmd)
        self.assertIn("set-option destroy-unattached on", remote_cmd)
        self.assertIn("set-option status off", remote_cmd)
        self.assertIn("set-window-option aggressive-resize on", remote_cmd)
        self.assertIn("select-window -t @77", remote_cmd)

    def test_mirror_tab_lifecycle_decoupled_from_remote_worker_and_reconnect(self):
        tmux_calls = []
        local_alive = set()

        def fake_tmux(*args, **kw):
            tmux_calls.append(args)
            if args and args[0] == "new-window":
                local_alive.add("@local1")
                return "@local1\n"
            if args and args[0] == "kill-window":
                local_alive.discard(args[-1])
                return ""
            return ""

        class FakeRemoteHost(RemoteSessionHost):
            def remote_home(self):
                return "/home/ubuntu"

            def remote_dir_exists(self, path):
                return True

            def alive_windows(self):
                return {"@77"}

            def is_alive(self, handle):
                return str(handle) in ("@77", "%77")

            def resolve_worker_pane(self, target):
                return "%77"

            def spawn(self, name, cwd, cmd, env=None, *, target=None):
                return SessionHandle(id="@77", name=name, backend="ssh-tmux")

            def kill(self, handle):
                pass

        fake_host = FakeRemoteHost("ubuntu@51.161.160.169", control_dir=self.home / "ssh")
        self.cs.host_for = lambda w, cfg=None: fake_host if (isinstance(w, dict) and w.get("host")) else self.cs.session_host(cfg)
        self.cs.deploy_remote_worker_files = lambda h, name, initial, tok, **kw: {
            "claudesec_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec",
            "statusline_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec-agy-statusline",
            "bridge_sock": f"/home/ubuntu/.claudesec-remote/{name}/bridge.sock",
            "initial_md": f"/home/ubuntu/.claudesec-remote/{name}/initial.md",
            "agy_settings": f"/home/ubuntu/.claudesec-remote/{name}/agy-settings.json",
        }
        self.cs.start_remote_bridge = lambda home, bin_p, h, name, rsock, tok: self.home / "remote-bridge" / f"{name}.sock"
        self.cs.stop_remote_bridge = lambda home, name: None
        self.cs.cleanup_remote_worker_files = lambda h, name: None
        self.cs.stuck_on_dialog = lambda name, win, agent, wait=8, host=None: False
        self.cs.tmux = fake_tmux
        self.cs.alive_windows = lambda: set(local_alive)
        self.cs.window_target = lambda sess, place=None: []
        self.cs.keep_secretary_first = lambda sess: None

        # 1. Without local tmux session -> spawn skips mirror tab gracefully
        self.cs.has_session = lambda sess: False
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_spawn(SimpleNamespace(
                name="rm1", dir="/srv/app", host="syd", model="gemini-3.1-pro",
                discuss=False, agent="agy", for_worker=None, budget=None, effort=None,
                profile=None, task="t",
            ))
        reg = json.loads((self.home / "registry.json").read_text())
        self.assertIsNone(reg["workers"]["rm1"].get("local_window"))
        self.assertEqual(tmux_calls, [])

        # 2. With local tmux session -> open_remote_view_tab opens background tab named rm1@syd without stealing focus
        self.cs.has_session = lambda sess: True
        lw = self.cs.open_remote_view_tab("rm1", reg["workers"]["rm1"], select=False)
        self.assertEqual(lw, "@local1")
        self.assertEqual(tmux_calls[0][0], "new-window")
        self.assertIn("-d", tmux_calls[0])
        self.assertIn("rm1@syd", tmux_calls[0])
        self.assertIn("remote-view rm1", tmux_calls[0][-1])
        self.assertFalse(any(c[0] == "select-window" for c in tmux_calls))
        # jump_window resolves to local mirror tab
        self.assertEqual(self.cs.jump_window(("s", "rm1")), "@local1")

        # 3. Closing local mirror tab does NOT affect remote worker liveness
        local_alive.clear()
        w_now = json.loads((self.home / "registry.json").read_text())["workers"]["rm1"]
        self.assertTrue(self.cs._worker_alive(w_now))
        self.assertTrue(self.cs.agent_running(w_now))

        # 4. `claudesec view rm1` reopens mirror tab and selects it
        tmux_calls.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_view(SimpleNamespace(name="rm1"))
        self.assertTrue(any(c[0] == "new-window" for c in tmux_calls))
        self.assertTrue(any(c[0] == "select-window" and "@local1" in c for c in tmux_calls))

        # 5. `cmd_remote_view` reconnects once after transient rc=255 then exits cleanly on rc=0
        run_rcs = [255, 0]
        seen_argvs = []

        def fake_subproc_run(argv, **kw):
            seen_argvs.append(argv)
            return _cp(returncode=run_rcs.pop(0))

        with mock.patch("subprocess.run", side_effect=fake_subproc_run), \
             contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_remote_view(SimpleNamespace(name="rm1", retry_delay=0))
        self.assertEqual(len(seen_argvs), 2)
        self.assertIn("-t", seen_argvs[0])

        # 6. `cmd_close` kills local mirror tab `@local1` cleanly
        tmux_calls.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_close(SimpleNamespace(name="rm1", kill_leftovers=False, force=False))
        self.assertTrue(any(c[0] == "kill-window" and "@local1" in c for c in tmux_calls))
        self.assertNotIn("@local1", local_alive)

        # 7. `cmd_remote_view` rejects invalid worker names
        with self.assertRaises(SystemExit):
            self.cs.cmd_remote_view(SimpleNamespace(name="../../evil", retry_delay=0))

    def test_remote_host_env_passthrough_on_spawn_and_wake_and_protects_core_vars(self):
        (self.home / "config.json").write_text(json.dumps({
            "language": "en",
            "hosts": {
                "syd-env": {
                    "target": "ubuntu@51.161.160.169",
                    "env": {
                        "GODEBUG": "netdns=cgo",
                        "CLAUDESEC_WORKER": "hijack-worker",
                        "CLAUDESEC_BRIDGE_SOCK": "/tmp/hijack.sock",
                        "CLAUDESEC_HOME": "/tmp/hijack-home",
                    },
                },
            },
        }))
        spawns = []

        class FakeRemoteHost(RemoteSessionHost):
            def remote_home(self):
                return "/home/ubuntu"

            def remote_dir_exists(self, path):
                return True

            def alive_windows(self):
                return {"@101", "@102"}

            def is_alive(self, handle):
                return str(handle) in ("@101", "%101", "@102", "%102")

            def resolve_worker_pane(self, target):
                return "%101" if target == "@101" else "%102"

            def spawn(self, name, cwd, cmd, env=None, *, target=None):
                spawns.append((name, cwd, cmd, env, self._format_cmd(cmd, env)))
                win = "@101" if len(spawns) == 1 else "@102"
                return SessionHandle(id=win, name=name, backend="ssh-tmux")

            def kill(self, handle):
                pass

        fake_host = FakeRemoteHost("ubuntu@51.161.160.169", control_dir=self.home / "ssh")
        self.cs.host_for = lambda w, cfg=None: fake_host if (isinstance(w, dict) and w.get("host")) else self.cs.session_host(cfg)
        self.cs.deploy_remote_worker_files = lambda h, name, initial, tok, **kw: {
            "claudesec_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec",
            "statusline_bin": "/home/ubuntu/.claudesec-remote/bin/claudesec-agy-statusline",
            "bridge_sock": f"/home/ubuntu/.claudesec-remote/{name}/bridge.sock",
            "initial_md": f"/home/ubuntu/.claudesec-remote/{name}/initial.md",
            "agy_settings": f"/home/ubuntu/.claudesec-remote/{name}/agy-settings.json",
        }
        self.cs.start_remote_bridge = lambda home, bin_p, h, name, rsock, tok: self.home / "remote-bridge" / f"{name}.sock"
        self.cs.stop_remote_bridge = lambda home, name: None
        self.cs.cleanup_remote_worker_files = lambda h, name: None
        self.cs.stuck_on_dialog = lambda name, win, agent, wait=8, host=None: False

        # 1. spawn passes host.env while protecting CLAUDESEC_WORKER / CLAUDESEC_BRIDGE_SOCK
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_spawn(SimpleNamespace(
                name="rw-env", dir="/srv/app", host="syd-env", model="gemini-3.1-pro",
                discuss=False, agent="agy", for_worker=None, budget=None, effort=None,
                profile=None, task="check dns",
            ))
        self.assertEqual(len(spawns), 1)
        _, _, _, spawn_env, formatted_spawn = spawns[0]
        self.assertEqual(spawn_env["GODEBUG"], "netdns=cgo")
        self.assertEqual(spawn_env["CLAUDESEC_WORKER"], "rw-env")
        self.assertEqual(spawn_env["CLAUDESEC_BRIDGE_SOCK"], "/home/ubuntu/.claudesec-remote/rw-env/bridge.sock")
        self.assertNotIn("CLAUDESEC_HOME", spawn_env)
        self.assertIn("GODEBUG=netdns=cgo", formatted_spawn)
        self.assertNotIn("hijack-worker", formatted_spawn)
        self.assertNotIn("/tmp/hijack.sock", formatted_spawn)

        # Registry persists sanitized host_env
        reg = json.loads((self.home / "registry.json").read_text())
        self.assertEqual(reg["workers"]["rw-env"]["host_env"], {"GODEBUG": "netdns=cgo"})

        # 2. shelve + wake still passes host.env (even if alias env is later omitted from config.json)
        reg["workers"]["rw-env"]["session"] = "conv-env"
        (self.home / "registry.json").write_text(json.dumps(reg))
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_shelve(SimpleNamespace(name="rw-env", note="pause", as_name=None, force=False, handoff=False))
        (self.home / "config.json").write_text(json.dumps({
            "language": "en",
            "hosts": {"syd-env": "ubuntu@51.161.160.169"},
        }))
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_wake(SimpleNamespace(
                name="rw-env", model=None, dir=None, brief=None, effort=None, quiet=True, instruction=""
            ))
        self.assertEqual(len(spawns), 2)
        _, _, _, wake_env, formatted_wake = spawns[1]
        self.assertEqual(wake_env["GODEBUG"], "netdns=cgo")
        self.assertEqual(wake_env["CLAUDESEC_WORKER"], "rw-env")
        self.assertEqual(wake_env["CLAUDESEC_BRIDGE_SOCK"], "/home/ubuntu/.claudesec-remote/rw-env/bridge.sock")
        self.assertIn("GODEBUG=netdns=cgo", formatted_wake)
        self.assertIn("--resume conv-env", formatted_wake)

    def test_remote_host_env_rejects_invalid_keys_and_values(self):
        bad_envs = [
            {"BAD-KEY": "1"},
            {"1BAD": "1"},
            {"BAD;KEY": "1"},
            {"": "1"},
            {"GOOD_KEY": None},
            {"GOOD_KEY": 123},
            {"GOOD_KEY": ["list"]},
            {"GOOD_KEY": "bad\x00val"},
            ["NOT_A_DICT"],
        ]
        for bad in bad_envs:
            (self.home / "config.json").write_text(json.dumps({
                "language": "en",
                "hosts": {"syd-bad": {"target": "ubuntu@51.161.160.169", "env": bad}},
            }))
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.cs.resolve_host_config("syd-bad")
                with self.assertRaises(SystemExit):
                    self.cs.cmd_spawn(SimpleNamespace(
                        name="rw-bad", dir="/srv/app", host="syd-bad", model="gemini-3.1-pro",
                        discuss=False, agent="agy", for_worker=None, budget=None, effort=None,
                        profile=None, task="t",
                    ))

    def test_deploy_remote_worker_files_uploads_statusline_and_agy_settings_and_cleanup(self):
        uploads = []
        cmds = []

        class RecordingHost(RemoteSessionHost):
            def remote_home(self):
                return "/home/dev"

            def ensure_remote_dir(self, path, mode=None):
                pass

            def upload_text(self, remote_path, content, *, mode="0600", dir_mode="0700"):
                uploads.append((remote_path, content, mode))

            def run_remote(self, remote_cmd, **kw):
                cmds.append(remote_cmd)
                return _cp()

        host = RecordingHost("dev@51.161.160.169", control_dir=self.home / "ssh")
        settings = {
            "hideActiveItems": True,
            "copyOnSelect": True,
            "altScreenMode": "always",
            "statusLine": {
                "type": "command",
                "command": "/home/dev/.claudesec-remote/bin/claudesec-agy-statusline",
                "enabled": True,
                "stack_with_default": False,
            },
        }
        paths = deploy_remote_worker_files(
            host,
            "rw-sl",
            "task body\n",
            "tok123",
            install_agy_hooks=True,
            statusline_script="#!/usr/bin/env python3\nprint('ok')\n",
            agy_settings=settings,
        )
        by_path = {p: (content, mode) for p, content, mode in uploads}
        self.assertEqual(by_path[paths["statusline_bin"]][1], "0755")
        self.assertIn("print('ok')", by_path[paths["statusline_bin"]][0])
        self.assertEqual(by_path[paths["agy_settings"]][1], "0600")
        parsed = json.loads(by_path[paths["agy_settings"]][0])
        self.assertTrue(parsed["copyOnSelect"])
        self.assertEqual(parsed["statusLine"]["command"], paths["statusline_bin"])

        cleanup_remote_worker_files(host, "rw-sl")
        rm_cmd = cmds[-1]
        self.assertIn("agy-settings.json", rm_cmd)
        self.assertIn("events-watch.lock", rm_cmd)
        self.assertIn("bridge.sock", rm_cmd)

    def test_remote_agy_settings_respects_disabled_config_explicit_flag_and_ctx_warn(self):
        spawned = []
        deployed = []

        class FakeRemoteHost(RemoteSessionHost):
            def remote_home(self):
                return "/home/dev"

            def remote_dir_exists(self, path):
                return True

            def spawn(self, name, cwd, cmd, env=None, *, target=None):
                spawned.append((name, cmd, env))
                return SessionHandle(id="@201", name=name, backend="ssh-tmux")

        fake_host = FakeRemoteHost("dev@51.161.160.169", control_dir=self.home / "ssh")
        self.cs.host_for = lambda w, cfg=None: fake_host if (isinstance(w, dict) and w.get("host")) else self.cs.session_host(cfg)
        self.cs.deploy_remote_worker_files = lambda h, name, initial, tok, **kw: (
            deployed.append(kw),
            {
                "claudesec_bin": "/home/dev/.claudesec-remote/bin/claudesec",
                "statusline_bin": "/home/dev/.claudesec-remote/bin/claudesec-agy-statusline",
                "bridge_sock": f"/home/dev/.claudesec-remote/{name}/bridge.sock",
                "initial_md": f"/home/dev/.claudesec-remote/{name}/initial.md",
                "agy_settings": f"/home/dev/.claudesec-remote/{name}/agy-settings.json",
            },
        )[1]
        self.cs.start_remote_bridge = lambda home, bin_p, h, name, rsock, tok: self.home / "remote-bridge" / f"{name}.sock"
        self.cs.stuck_on_dialog = lambda name, win, agent, wait=8, host=None: False

        # 1) All agy settings disabled -> no statusline uploaded, no --settings passed
        (self.home / "config.json").write_text(json.dumps({
            "language": "en",
            "hosts": {"syd": "dev@51.161.160.169"},
            "agy_hide_active_items": False,
            "agy_copy_on_select": False,
            "agy_alt_screen_mode": False,
            "agy_secretary_statusline": False,
        }))
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_spawn(SimpleNamespace(
                name="rw-off", dir="/srv/app", host="syd", model="gemini-4-neon-high",
                discuss=False, agent="agy", for_worker=None, budget=None, effort=None,
                profile=None, task="t",
            ))
        self.assertNotIn("statusline_script", deployed[-1])
        self.assertNotIn("agy_settings", deployed[-1])
        self.assertNotIn("--settings", spawned[-1][1])

        # 2) Explicit --settings in agy_args is preserved without duplicate, and custom ctx_warn forwarded
        (self.home / "config.json").write_text(json.dumps({
            "language": "en",
            "hosts": {"syd": "dev@51.161.160.169"},
            "agy_args": ["--mode", "auto", "--settings", "/etc/custom-agy.json"],
            "agy_ctx_warn_tokens": 150000,
        }))
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_spawn(SimpleNamespace(
                name="rw-custom", dir="/srv/app", host="syd", model="gemini-4-neon-high",
                discuss=False, agent="agy", for_worker=None, budget=None, effort=None,
                profile=None, task="t",
            ))
        self.assertEqual(spawned[-1][1].count("--settings"), 1)
        self.assertIn("/etc/custom-agy.json", spawned[-1][1])
        self.assertEqual(spawned[-1][2]["CLAUDESEC_CTX_WARN_TOKENS"], "150000")

    def test_remote_mirror_tab_arranges_sidebar_and_arrange_all_uses_local_window(self):
        sidebar_calls = []
        tmux_calls = []
        local_alive = {"@local-unrelated", "@local-mirror"}

        def fake_tmux(*args, **kw):
            tmux_calls.append(args)
            if args and args[0] == "new-window":
                local_alive.add("@local-mirror")
                return "@local-mirror\n"
            return ""

        self.cs.tmux = fake_tmux
        self.cs.has_session = lambda sess: True
        self.cs.alive_windows = lambda: set(local_alive)
        self.cs.window_target = lambda sess, place=None: []
        self.cs.keep_secretary_first = lambda sess: None
        self.cs.arrange_worker_sidebar = lambda win, name, main_pane=None: sidebar_calls.append((win, name))

        # Registry has a remote worker whose remote window ID collides with an unrelated local window ID
        (self.home / "registry.json").write_text(json.dumps({
            "focus": "rw-sb",
            "workers": {
                "rw-sb": {
                    "window": "@local-unrelated",
                    "local_window": "@local-mirror",
                    "dir": "/srv/app",
                    "model": "gemini-4-neon-high",
                    "task": "remote task",
                    "agent": "agy",
                    "host": "dev@51.161.160.169",
                    "host_alias": "syd",
                    "mode": "task",
                    "status": "PROGRESS",
                },
                "lw-sb": {
                    "window": "@local-unrelated",
                    "dir": "/tmp/local",
                    "model": "gemini-4-neon-high",
                    "task": "local task",
                    "agent": "agy",
                    "mode": "task",
                    "status": "PROGRESS",
                },
            },
        }))

        # 1) arrange_all_worker_sidebars targets local_window for remote worker, window for local worker
        self.cs.arrange_all_worker_sidebars()
        self.assertEqual(sidebar_calls, [("@local-mirror", "rw-sb"), ("@local-unrelated", "lw-sb")])

        # 2) open_remote_view_tab arranges sidebar both when creating new mirror tab and when reusing it
        sidebar_calls.clear()
        local_alive.discard("@local-mirror")
        reg = json.loads((self.home / "registry.json").read_text())
        lw = self.cs.open_remote_view_tab("rw-sb", reg["workers"]["rw-sb"], select=False)
        self.assertEqual(lw, "@local-mirror")
        self.assertEqual(sidebar_calls, [("@local-mirror", "rw-sb")])

        sidebar_calls.clear()
        lw2 = self.cs.open_remote_view_tab("rw-sb", {"window": "@99", "host": "dev@51.161.160.169", "local_window": "@local-mirror"}, select=True)
        self.assertEqual(lw2, "@local-mirror")
        self.assertEqual(sidebar_calls, [("@local-mirror", "rw-sb")])
        self.assertTrue(any(c[0] == "select-window" and "@local-mirror" in c for c in tmux_calls))

        # 3) cmd_discuss on opens/focuses the remote worker's local mirror tab with sidebar
        sidebar_calls.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_discuss(SimpleNamespace(name="rw-sb", state="on"))
        self.assertEqual(sidebar_calls, [("@local-mirror", "rw-sb")])

    def test_remote_sidebar_probe_extracts_agy_plan_and_git_and_rejects_traversal(self):
        agy_data = Path(self.tmp.name) / "remote-agy"
        sid = "conv-remote-sb-1"
        tpath = agy_data / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True)
        tpath.write_text("\n".join([
            json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-neon-high",
                "thinking": "Checking remote repo status.",
                "tool_calls": [
                    {"name": "update_steps", "args": {"steps": json.dumps([
                        {"status": "done", "title": "Fetch origin"},
                        {"status": "in_progress", "title": "Fix remote sidebar"},
                    ])}},
                    {"name": "read_file", "args": {"Path": '"/srv/app/bin/claudesec"'}},
                ],
            }),
            json.dumps({"step_index": 2, "type": "GENERIC", "status": "RUNNING", "content": "running"}),
        ]) + "\n")

        repo_dir = Path(self.tmp.name) / "remote-git-repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-b", "feat/remote-ui", str(repo_dir)], check=True, capture_output=True)
        (repo_dir / "dirty.txt").write_text("hi\n")

        env = dict(os.environ, AGY_DATA_DIR=str(agy_data))
        proc = subprocess.run(
            [sys.executable, "-", sid, str(repo_dir), "agy"],
            input=_REMOTE_SIDEBAR_PROBE_SCRIPT,
            capture_output=True, text=True, env=env, check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["plan"]["source"], "update_steps")
        self.assertEqual(len(data["plan"]["steps"]), 2)
        self.assertEqual(data["plan"]["steps"][1]["title"], "Fix remote sidebar")
        self.assertEqual(data["plan"]["model"], "gemini-4-neon-high")
        self.assertIn("Checking remote repo", data["plan"]["thinking"])
        self.assertEqual(data["plan"]["actions"][-1]["tool"], "read_file")
        self.assertEqual(data["plan"]["actions"][-1]["status"], "RUNNING")
        self.assertEqual(data["git"], ["feat/remote-ui", 1])

        # Path traversal session id is rejected cleanly
        proc_bad = subprocess.run(
            [sys.executable, "-", "../../etc/passwd", str(repo_dir), "agy"],
            input=_REMOTE_SIDEBAR_PROBE_SCRIPT,
            capture_output=True, text=True, env=env, check=True,
        )
        bad_data = json.loads(proc_bad.stdout)
        self.assertEqual(bad_data["plan"]["steps"], [])

    def test_remote_shim_watch_lock_recognized_by_statusline(self):
        import fcntl as _fcntl

        sock_dir = Path(self.tmp.name) / "remote-w"
        sock_dir.mkdir()
        sock_path = sock_dir / "bridge.sock"
        lock_path = sock_dir / "events-watch.lock"

        payload = json.dumps({
            "conversation_id": "conv-none",
            "cycle_mode": "auto",
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"used_percentage": 10},
            "task_count": 1,
            "terminal_width": 120,
        })
        base_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(Path(self.tmp.name)),
            "NO_COLOR": "1",
            "CLAUDESEC_WORKER": "rw-sl",
            "CLAUDESEC_BRIDGE_SOCK": str(sock_path),
        }
        sl_bin = str(REPO / "bin" / "claudesec-agy-statusline")

        # 1) Without active watch lock -> task_count=1 renders "1 task"
        r1 = subprocess.run([sys.executable, sl_bin], input=payload, capture_output=True, text=True, env=base_env, check=True)
        self.assertIn("1 task", r1.stdout)

        # 2) While remote shim holds LOCK_SH on events-watch.lock -> watch task is subtracted
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _fcntl.flock(fd, _fcntl.LOCK_SH)
            r2 = subprocess.run([sys.executable, sl_bin], input=payload, capture_output=True, text=True, env=base_env, check=True)
            self.assertNotIn("1 task", r2.stdout)
            # Even if CLAUDESEC_HOME is also exported on the remote host, CLAUDESEC_BRIDGE_SOCK wins
            env_with_home = {**base_env, "CLAUDESEC_HOME": str(Path(self.tmp.name) / "empty-claudesec-home")}
            r2b = subprocess.run([sys.executable, sl_bin], input=payload, capture_output=True, text=True, env=env_with_home, check=True)
            self.assertNotIn("1 task", r2b.stdout)
            payload2 = json.dumps({**json.loads(payload), "task_count": 2})
            r3 = subprocess.run([sys.executable, sl_bin], input=payload2, capture_output=True, text=True, env=base_env, check=True)
            self.assertIn("1 task", r3.stdout)
        finally:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
            os.close(fd)

        # 3) After lock released -> "1 task" reappears
        r4 = subprocess.run([sys.executable, sl_bin], input=payload, capture_output=True, text=True, env=base_env, check=True)
        self.assertIn("1 task", r4.stdout)

    def test_status_blocks_uses_local_mirror_window_for_remote_workers(self):
        (self.home / "registry.json").write_text(json.dumps({
            "focus": "rw-dash",
            "workers": {
                "rw-dash": {
                    "window": "@99",
                    "local_window": "@local-7",
                    "dir": "/srv/app",
                    "model": "gemini-4-neon-high",
                    "task": "remote dashboard check",
                    "agent": "agy",
                    "host": "dev@51.161.160.169",
                    "host_alias": "syd",
                    "mode": "task",
                    "status": "PROGRESS",
                    "started_at": "2026-12-07T14:00:00+00:00",
                    "last_report_at": "2026-12-07T14:01:00+00:00",
                    "last_summary": "running remotely",
                    "pending_ask": None,
                    "session": "conv-dash",
                    "archived": None,
                }
            },
        }))
        self.cs.alive_windows = lambda: {"@local-7"}
        self.cs.spend_today_line = lambda: ""
        _, blocks, _ = self.cs.status_blocks(100)
        w_block = next(b for b in blocks if b[0] == ("s", "rw-dash"))
        head_text = "".join(t for _, t in w_block[1][0])
        more_text = "\n".join("".join(t for _, t in line) for line in w_block[2])
        self.assertNotIn("window closed", head_text)
        self.assertIn("click to open its window", more_text)


if __name__ == "__main__":
    unittest.main()
