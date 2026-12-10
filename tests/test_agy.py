"""Antigravity CLI (`agy`) integration: worker adapter, dual-mode secretary (`claude` / `agy`),
background alert watcher, protobuf usage parsing, cache hit rate, weekly quota, and USD cost.

    python3 -m unittest discover -s tests
"""
import builtins
import contextlib
import datetime as dt
import io
import json
import os
import sqlite3
import subprocess
import symtable
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_external_sessions import load


def _pb_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_f_varint(fn, val):
    return _pb_varint((fn << 3) | 0) + _pb_varint(val)


def _pb_f_bytes(fn, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return _pb_varint((fn << 3) | 2) + _pb_varint(len(data)) + data


def make_agy_db(path, entries):
    """Build a minimal agy conversation SQLite DB with gen_metadata and steps.
    entries: list of (enum_id, slug, ts_sec, inp, out, cache_read, resp_id)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE gen_metadata (idx integer primary key, data blob, size integer default 0)")
    conn.execute("CREATE TABLE steps (idx integer primary key, metadata blob)")
    seen_enum = {}
    for i, (enum_id, slug, ts_sec, inp, out, cache_read, resp_id) in enumerate(entries):
        usage = (_pb_f_varint(1, enum_id) + _pb_f_varint(2, inp) + _pb_f_varint(3, out)
                 + (_pb_f_varint(5, cache_read) if cache_read else b"")
                 + (_pb_f_bytes(7, resp_id) if resp_id else b""))
        if enum_id not in seen_enum:
            seen_enum[enum_id] = slug
            f1 = _pb_f_bytes(4, usage) + _pb_f_bytes(19, slug.rsplit("-", 1)[0])
            f3 = _pb_f_bytes(28, slug)
            conn.execute("INSERT INTO gen_metadata(idx, data) VALUES (?, ?)",
                         (len(seen_enum) - 1, _pb_f_bytes(1, f1) + _pb_f_bytes(3, f3)))
        meta = _pb_f_bytes(1, _pb_f_varint(1, int(ts_sec))) + _pb_f_bytes(9, usage)
        conn.execute("INSERT INTO steps(idx, metadata) VALUES (?, ?)", (i, meta))
    conn.commit()
    conn.close()


class AgyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "state"
        self.home.mkdir()
        self.saved_env = {k: os.environ.get(k) for k in (
            "CLAUDESEC_WORKER", "CLAUDESEC_SECRETARY", "CLAUDESEC_SECRETARY_AGENT",
            "ANTIGRAVITY_CONVERSATION_ID", "CURSOR_CONVERSATION_ID", "CLAUDE_CONFIG_DIR",
        )}
        for k in self.saved_env:
            os.environ.pop(k, None)
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "claude")
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.alerts = []
        self.cs.raise_alert = self.alerts.append

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def run_hook(self, fn, payload, env_extra=None):
        saved = {}
        for k, v in (env_extra or {}).items():
            saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        out, old_in = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(json.dumps(payload))
        try:
            with contextlib.redirect_stdout(out):
                fn()
        finally:
            sys.stdin = old_in
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return out.getvalue()


class AgyWorker(AgyBase):
    def workers(self, **workers):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": workers}))

    def test_named_group_hooks_preserve_user_and_secretary_groups(self):
        agy = self.cs.AGENTS["agy"]
        path = agy.hooks_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        user_group = {"Stop": [{"type": "command", "command": "echo mine"}]}
        path.write_text(json.dumps({"my-hook": user_group}))
        agy.install()
        self.cs.install_agy_secretary_hooks()
        conf = json.loads(path.read_text())
        self.assertEqual(conf["my-hook"], user_group)
        self.assertIn("claudesec-worker", conf)
        self.assertIn("claudesec-secretary", conf)
        self.assertEqual(sorted(conf["claudesec-worker"]), ["PreInvocation", "SessionStart", "Stop"])
        self.assertEqual(sorted(conf["claudesec-secretary"]), ["PreInvocation", "PreToolUse", "SessionStart", "Stop"])
        # Idempotent second install does not create an extra backup
        backups_before = list(path.parent.glob(path.name + ".bak-claudesec-*"))
        agy.install()
        self.cs.install_agy_secretary_hooks()
        self.assertEqual(list(path.parent.glob(path.name + ".bak-claudesec-*")), backups_before)
        # Guarded commands exit 0 with empty output outside worker/secretary
        for group_name in ("claudesec-worker", "claudesec-secretary"):
            cmd = conf[group_name]["Stop"][0]["command"].replace(str(self.cs.SELF), "/bin/false")
            r = subprocess.run(["sh", "-c", cmd], env={k: v for k, v in os.environ.items()
                                                       if k not in ("CLAUDESEC_WORKER", "CLAUDESEC_SECRETARY")},
                               capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout), (0, ""), group_name)

    def test_worker_command_and_hooks_lifecycle(self):
        cfg = self.cs.config()
        d = self.root / "work"
        d.mkdir()
        cmd = self.cs.AGENTS["agy"].command("w", "gemini-4-hydrogen-high", d, cfg, resume="conv-1", prompt=True)
        self.assertTrue(cmd.startswith("CLAUDESEC_WORKER=w "))
        self.assertIn("--model gemini-4-hydrogen-high", cmd)
        self.assertIn("--mode auto", cmd)
        self.assertIn("--settings ", cmd)
        self.assertIn("agy-secretary-settings.json", cmd)
        self.assertIn("--resume conv-1", cmd)
        self.assertIn("-i ", cmd)
        self.assertIn(str(d / "initial.md"), cmd)
        # Disabling all settings omits --settings; explicit --settings in agy_args is preserved
        cmd_off = self.cs.AGENTS["agy"].command(
            "w", "gemini-4-hydrogen-high", d,
            {**cfg, "agy_secretary_statusline": False, "agy_hide_active_items": False, "agy_alt_screen_mode": False,
             "agy_copy_on_select": False},
            resume="conv-1", prompt=False,
        )
        self.assertNotIn("--settings", cmd_off)
        cmd_custom = self.cs.AGENTS["agy"].command(
            "w", "gemini-4-hydrogen-high", d,
            {**cfg, "agy_args": ["--mode", "auto", "--settings", "/tmp/custom.json"]},
            prompt=False,
        )
        self.assertIn("--settings /tmp/custom.json", cmd_custom)
        self.assertNotIn("agy-secretary-settings.json", cmd_custom)

        self.cs.secretary_alive = lambda: True
        self.workers(w={"status": "STARTING", "agent": "agy", "window": "@1", "dir": str(d), "task": "t"})
        self.cs.worker_dir("w").mkdir(parents=True, exist_ok=True)
        (self.cs.worker_dir("w") / "prompt.md").write_text("AGY WORKER RULES")

        start_out = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_start("agy"), {"conversationId": "conv-42"}, {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(start_out["injectSteps"][0]["systemMessage"]["systemMessage"], "AGY WORKER RULES")
        self.assertEqual(self.cs.read_registry()[1]["w"]["session"], "conv-42")

        # Stop without report nags once with decision: continue; second stop (continuationActive) stops
        stop1 = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_stop("agy"),
            {"terminationReason": "NO_TOOL_CALL", "continuationActive": False}, {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(stop1["decision"], "continue")
        stop2 = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_stop("agy"),
            {"terminationReason": "NO_TOOL_CALL", "continuationActive": True}, {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(stop2, {})
        # agy 1.5.24 may leave continuationActive=False while incrementing executionNum > 0
        stop3 = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_stop("agy"),
            {"terminationReason": "NO_TOOL_CALL", "continuationActive": False, "executionNum": 1},
            {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(stop3, {})

        # Error termination marks API_ERROR and alerts secretary
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"terminationReason": "ERROR", "continuationActive": False}, {"CLAUDESEC_WORKER": "w"})
        self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "API_ERROR")
        self.assertTrue(any("Antigravity" in a for a in self.alerts))

    def test_report_refuses_agy_subagent_conversation(self):
        self.workers(w={"status": "PROGRESS", "agent": "agy", "session": "parent-conv", "dir": "/tmp", "task": "t"})
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "child-subagent-conv"
        old_in = sys.stdin
        sys.stdin = io.StringIO("TYPE: DONE\nDID: x\nRESULT: y\nDECISIONS: none\n")
        try:
            with self.assertRaises(SystemExit) as cm:
                self.cs.cmd_report(SimpleNamespace(name="w"))
            self.assertIn("subagent", str(cm.exception))
        finally:
            sys.stdin = old_in


class DualModeSecretary(AgyBase):
    def setUp(self):
        super().setUp()
        (self.home / "config.json").write_text(json.dumps({
            "language": "en", "secretary_agent": "agy", "agy_secretary_model": "gemini-4-hydrogen-high"}))
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.secretary_pane = lambda sess: "%0"
        self.cs.ensure_reminder_checker = lambda: ""

    def test_dual_mode_selection_and_argv(self):
        self.assertEqual(self.cs.secretary_agent(), "agy")
        self.assertEqual(self.cs.secretary_agent(override="claude"), "claude")
        self.assertEqual(self.cs.secretary_memory_dir(), self.home / "memory")
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.assertEqual(self.cs.secretary_agent(), "claude")
        self.assertNotEqual(self.cs.secretary_memory_dir(), self.home / "memory")

        (self.home / "config.json").write_text(json.dumps({
            "language": "en", "secretary_agent": "agy", "agy_secretary_model": "gemini-4-hydrogen-high"}))
        orig_which = self.cs.shutil.which
        self.cs.shutil.which = lambda c: "/usr/bin/agy" if c == "agy" else orig_which(c)
        try:
            exe, argv = self.cs.agy_secretary_argv(self.cs.config(), sid="conv-9", extra_args=["--sandbox"])
        finally:
            self.cs.shutil.which = orig_which
        self.assertEqual(exe, "/usr/bin/agy")
        settings_path = self.home / "agy-secretary-settings.json"
        self.assertEqual(argv, ["/usr/bin/agy", "--mode", "auto", "--settings", str(settings_path),
                                "--model", "gemini-4-hydrogen-high", "--resume", "conv-9", "--sandbox"])
        settings = json.loads(settings_path.read_text())
        self.assertTrue(settings["hideActiveItems"])
        self.assertEqual(settings["altScreenMode"], "always")
        self.assertTrue(settings["copyOnSelect"])
        self.assertEqual(settings["statusLine"]["type"], "command")
        self.assertFalse(settings["statusLine"]["stack_with_default"])
        self.assertIn("claudesec-agy-statusline", settings["statusLine"]["command"])

        # Disabling all settings omits --settings; explicit --settings in extra_args is preserved
        (self.home / "config.json").write_text(json.dumps({
            "language": "en", "secretary_agent": "agy",
            "agy_secretary_statusline": False, "agy_hide_active_items": False, "agy_alt_screen_mode": False,
            "agy_copy_on_select": False}))
        self.cs.shutil.which = lambda c: "/usr/bin/agy" if c == "agy" else orig_which(c)
        try:
            _, argv_plain = self.cs.agy_secretary_argv(self.cs.config(), sid="conv-9")
        finally:
            self.cs.shutil.which = orig_which
        self.assertEqual(argv_plain, ["/usr/bin/agy", "--mode", "auto", "--resume", "conv-9"])

    def test_agy_alt_screen_mode_config(self):
        base_off = {"agy_secretary_statusline": False, "agy_hide_active_items": False, "agy_copy_on_select": False}

        # Default (missing key) writes "always"
        p = self.cs.agy_secretary_settings_file(base_off)
        self.assertIsNotNone(p)
        self.assertEqual(json.loads(p.read_text()), {"altScreenMode": "always"})

        # Explicit overrides ("default", "never", True -> "always")
        for val, expected in [("default", "default"), ("never", "never"), (" always ", "always"), (True, "always")]:
            p = self.cs.agy_secretary_settings_file({**base_off, "agy_alt_screen_mode": val})
            self.assertIsNotNone(p, f"expected settings file for {val!r}")
            self.assertEqual(json.loads(p.read_text()), {"altScreenMode": expected})

        # False / empty / null / off values omit altScreenMode
        for off_val in (False, "", "   ", None, "false", "off", "no", "0"):
            p = self.cs.agy_secretary_settings_file({**base_off, "agy_alt_screen_mode": off_val})
            self.assertIsNone(p, f"expected None for {off_val!r}")
            p_with_hide = self.cs.agy_secretary_settings_file({
                "agy_secretary_statusline": False, "agy_hide_active_items": True, "agy_alt_screen_mode": off_val,
                "agy_copy_on_select": False,
            })
            self.assertIsNotNone(p_with_hide)
            self.assertNotIn("altScreenMode", json.loads(p_with_hide.read_text()))

    def test_agy_copy_on_select_config(self):
        base_off = {"agy_secretary_statusline": False, "agy_hide_active_items": False, "agy_alt_screen_mode": False}

        # Default (missing key) writes copyOnSelect: agy's alt-screen mouse selection is the only
        # working select&copy path there (tmux forwards drags to the app), so it must stay on.
        p = self.cs.agy_secretary_settings_file(base_off)
        self.assertIsNotNone(p)
        self.assertEqual(json.loads(p.read_text()), {"copyOnSelect": True})

        # Explicit true / "true" keep it; off values omit the key (falls back to agy's global setting)
        for off_val in (False, "", "   ", None, "false", "off", "no", "0"):
            p = self.cs.agy_secretary_settings_file({**base_off, "agy_copy_on_select": off_val})
            self.assertIsNone(p, f"expected None for {off_val!r}")
        p = self.cs.agy_secretary_settings_file({**base_off, "agy_copy_on_select": "true"})
        self.assertEqual(json.loads(p.read_text()), {"copyOnSelect": True})
        p_hide = self.cs.agy_secretary_settings_file({
            "agy_secretary_statusline": False, "agy_hide_active_items": True, "agy_alt_screen_mode": False,
            "agy_copy_on_select": False})
        self.assertEqual(json.loads(p_hide.read_text()), {"hideActiveItems": True})

    def test_run_agy_secretary_starts_clears_hold_and_cleans_up(self):
        # Seed a pending Claude alert, a previously delivered event, and an active hold-off.
        alerts = self.home / "alerts"
        alerts.mkdir()
        (alerts / "1.txt").write_text("worker w1 DONE")
        self.cs.record_event("worker w2 DONE")
        taken, _ = self.cs.pending_events()
        self.assertIsNotNone(taken)
        self.cs.take_event(taken, conv="old-conv", via="watch", flushed=True)
        self.cs.hold_events(120)

        detached = []
        spawned = {}
        state_while_running = {}
        hold_while_running = {}
        fake_pid = os.getpid() + 888888

        class FakeChild:
            def __init__(self, argv, preexec_fn=None, env=None):
                spawned["argv"] = argv
                spawned["env"] = env
                self.pid = fake_pid
                # Re-arm a hold right at spawn to verify post-spawn hold_events(0) clears it.
                cs.hold_events(60)

            def wait(self):
                state_while_running.update(cs.read_agy_secretary_state())
                hold_while_running["until"] = cs.event_hold_until()
                return 0

            def terminate(self):
                pass

        cs = self.cs
        orig_cwd = os.getcwd()
        orig_which = cs.shutil.which
        orig_popen = cs.subprocess.Popen
        orig_signal = cs.signal.signal
        orig_lacking = cs.AGENTS["agy"].lacking
        orig_pane = os.environ.get("TMUX_PANE")
        os.environ["TMUX_PANE"] = ""
        os.environ["CLAUDESEC_WORKER"] = "leaked-worker"
        cs.shutil.which = lambda c: "/usr/bin/agy" if c == "agy" else orig_which(c)
        cs.subprocess.Popen = FakeChild
        cs.signal.signal = lambda *a, **kw: None
        cs.AGENTS["agy"].lacking = lambda: ""
        cs.install_agy_secretary_hooks = lambda: None
        cs.stop_stale_event_watches = lambda *a, **kw: []
        cs.has_session = lambda sess: False
        cs.detach = lambda job, run_pid=None: detached.append(job)
        try:
            cs.run_agy_secretary(SimpleNamespace(new=True, claude_extra=[]), cs.config())
        finally:
            os.chdir(orig_cwd)
            cs.shutil.which = orig_which
            cs.subprocess.Popen = orig_popen
            cs.signal.signal = orig_signal
            cs.AGENTS["agy"].lacking = orig_lacking
            if orig_pane is None:
                os.environ.pop("TMUX_PANE", None)
            else:
                os.environ["TMUX_PANE"] = orig_pane
            os.environ.pop("CLAUDESEC_WORKER", None)

        self.assertEqual(spawned["argv"], [
            "/usr/bin/agy", "--mode", "auto",
            "--settings", str(self.home / "agy-secretary-settings.json"),
            "--model", "gemini-4-hydrogen-high",
            "-i", self.cs.AGY_NEW_WATCH_BOOT_EN,
        ])
        self.assertEqual(spawned["env"]["CLAUDESEC_SECRETARY"], "1")
        self.assertEqual(spawned["env"]["CLAUDESEC_SECRETARY_AGENT"], "agy")
        self.assertEqual(spawned["env"]["CLAUDESEC_HOME"], str(self.home))
        self.assertNotIn("CLAUDESEC_WORKER", spawned["env"])
        self.assertEqual(state_while_running.get("pid"), fake_pid)
        self.assertEqual(state_while_running.get("status"), "idle")
        self.assertNotIn("quiet_until", state_while_running)
        self.assertEqual(hold_while_running.get("until"), 0.0)
        # Both the previously delivered event and migrated Claude alert are unread ("new")
        statuses = {e["text"]: e["status"] for e in cs.all_events()}
        self.assertEqual(statuses.get("worker w1 DONE"), "new")
        self.assertEqual(statuses.get("worker w2 DONE"), "new")
        # Clean exit removes state file and shelves workers
        self.assertFalse((self.home / cs.AGY_SEC_STATE).exists())
        self.assertEqual(detached, ["wake-all", "reminders", "shelve-all"])

    def test_start_new_detached_agy_passes_auto_watch_and_cleans_stale_watches(self):
        # 1) cmd_start --new -d with secretary_agent=agy stops stale watches and passes --auto-watch
        tmux_calls = []
        stopped = []
        self.cs.tmux = lambda *a, check=True, timeout=None: (tmux_calls.append(a), "%7")[1]
        self.cs.has_session = lambda sess: True
        self.cs.secretary_pane = lambda sess: "%7"
        self.cs.secretary_runs_claudesec = lambda sess, pane: True
        self.cs.refuse_secretary_conflicts = lambda *a, **k: None
        self.cs.arrange_dashboard = lambda sess: None
        self.cs.extended_keys = lambda: None
        self.cs.clipboard_forwarding = lambda: None
        self.cs.secretary_holders = lambda: []
        self.cs.current_run = lambda: None
        self.cs.stop_stale_event_watches = lambda *a, **k: (stopped.append((a, k)), [])[1]

        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_start(SimpleNamespace(new=True, restart=False, detach=True, claude_extra=[], secretary_agent=None))
        respawn = next(c for c in tmux_calls if c[0] == "respawn-pane")
        self.assertIn(" run --new --replace --auto-watch", respawn[-1])
        self.assertEqual(len(stopped), 1)

        # Legacy --auto-watch is only passed for detached new starts, but all launches now
        # initialize/report inside run_agy_secretary, independently of this flag.
        tmux_calls.clear()
        stopped.clear()
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1/default,1,0"}):
            self.cs.cmd_start(SimpleNamespace(new=True, restart=False, detach=False, claude_extra=[], secretary_agent=None))
        respawn_fg = next(c for c in tmux_calls if c[0] == "respawn-pane")
        self.assertIn(" run --new --replace", respawn_fg[-1])
        self.assertNotIn("--auto-watch", respawn_fg[-1])
        self.assertEqual(len(stopped), 1)

        # --restart -d does not need the legacy flag or cmd_start's --new cleanup.
        tmux_calls.clear()
        stopped.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_start(SimpleNamespace(new=False, restart=True, detach=True, claude_extra=[], secretary_agent=None))
        respawn_rst = next(c for c in tmux_calls if c[0] == "respawn-pane")
        self.assertNotIn("--auto-watch", respawn_rst[-1])
        self.assertEqual(len(stopped), 0)

        # Fresh tmux session (`has_session=False`) with start --new -d also gets --auto-watch
        tmux_calls.clear()
        self.cs.has_session = lambda sess: False
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_start(SimpleNamespace(new=True, restart=False, detach=True, claude_extra=[], secretary_agent=None))
        new_sess = next(c for c in tmux_calls if c[0] == "new-session")
        self.assertIn(" run --new --auto-watch", new_sess[-1])

    def test_every_agy_launch_reports_without_user_input_and_cleans_up(self):
        # Bootstrap prompt starts with NOT_USER in both languages so PreInvocation never mistakes it for user input
        for text in (self.cs.AGY_NEW_WATCH_BOOT, self.cs.AGY_NEW_WATCH_BOOT_EN):
            self.assertTrue(text.startswith(self.cs.NOT_USER), text)
            by_user, updates = self.cs.agy_user_turn({"conversationId": "c-boot", "lastUserInput": text}, {})
            self.assertFalse(by_user)
            self.assertEqual(updates, {})

        # Bootstrap applies to new, foreground, resumed, and recovered sessions, not only --new -d.
        spawned = []
        stop_calls = []
        fake_pid = os.getpid() + 777111

        class FakeChild:
            def __init__(self, argv, preexec_fn=None, env=None):
                spawned.append(argv)
                self.pid = fake_pid

            def wait(self):
                return 0

            def terminate(self):
                pass

        cs = self.cs
        orig_cwd = os.getcwd()
        orig_which = cs.shutil.which
        orig_popen = cs.subprocess.Popen
        orig_signal = cs.signal.signal
        orig_lacking = cs.AGENTS["agy"].lacking
        orig_pane = os.environ.get("TMUX_PANE")
        os.environ["TMUX_PANE"] = ""
        cs.shutil.which = lambda c: "/usr/bin/agy" if c == "agy" else orig_which(c)
        cs.subprocess.Popen = FakeChild
        cs.signal.signal = lambda *a, **kw: None
        cs.AGENTS["agy"].lacking = lambda: ""
        cs.install_agy_secretary_hooks = lambda: None
        cs.stop_stale_event_watches = lambda *a, **kw: (stop_calls.append((a, kw)), [])[1]
        cs.has_session = lambda sess: False
        cs.detach = lambda *a, **kw: None
        try:
            cs.run_agy_secretary(SimpleNamespace(new=True, auto_watch=True, claude_extra=[]), cs.config())
            # Explicit -i in claude_extra is preserved without adding a duplicate -i
            cs.run_agy_secretary(SimpleNamespace(new=True, auto_watch=True, claude_extra=["-i", "custom"]), cs.config())
            # Foreground new starts initialize too, without the legacy flag.
            cs.run_agy_secretary(SimpleNamespace(new=True, auto_watch=False, claude_extra=[]), cs.config())
            # --restart and automatic recovery use a resumed conversation.
            with mock.patch.object(cs, "secretary_resume_id", return_value=("resumed-secretary", None)):
                cs.run_agy_secretary(SimpleNamespace(new=False, replace=True, claude_extra=[]), cs.config())
                cs.run_agy_secretary(SimpleNamespace(new=False, claude_extra=[]), cs.config())
            # An empty stale conversation falls back to fresh startup, still without user input.
            with mock.patch.object(cs, "secretary_resume_id", return_value=(None, "stale-secretary")):
                cs.run_agy_secretary(SimpleNamespace(new=False, claude_extra=[]), cs.config())
        finally:
            os.chdir(orig_cwd)
            cs.shutil.which = orig_which
            cs.subprocess.Popen = orig_popen
            cs.signal.signal = orig_signal
            cs.AGENTS["agy"].lacking = orig_lacking
            if orig_pane is None:
                os.environ.pop("TMUX_PANE", None)
            else:
                os.environ["TMUX_PANE"] = orig_pane

        self.assertIn("-i", spawned[0])
        self.assertEqual(spawned[0][spawned[0].index("-i") + 1], cs.AGY_NEW_WATCH_BOOT_EN)
        self.assertEqual(spawned[1].count("-i"), 1)
        self.assertEqual(spawned[1][spawned[1].index("-i") + 1], "custom")
        for i in (0, 2, 3, 4, 5):
            with self.subTest(launch=i):
                self.assertEqual(spawned[i][spawned[i].index("-i") + 1], cs.AGY_NEW_WATCH_BOOT_EN)
        for i in (3, 4):
            self.assertEqual(spawned[i][spawned[i].index("--resume") + 1], "resumed-secretary")
        # Each run cleans stale watches on startup AND on clean exit (6 runs * 2).
        self.assertEqual(len(stop_calls), 12)

    def test_no_undefined_global_names_in_claudesec_and_agents(self):
        repo = Path(__file__).resolve().parent.parent
        files = [repo / "bin" / "claudesec", *sorted((repo / "agents").glob("*.py"))]
        allowed = set(dir(builtins)) | {
            "__file__", "__name__", "__doc__", "__package__", "__spec__", "__cached__", "__class__",
            # Python 3.14+ (PEP 649) synthesizes these in implicit __annotate__ / class scopes
            "__classdict__", "__classdictcell__", "__conditional_annotations__",
        }
        top_defs = set()
        tables = {}
        for path in files:
            src = path.read_text()
            st = symtable.symtable(src, str(path), "exec")
            tables[path] = st
            for sym in st.get_symbols():
                if sym.is_assigned() or sym.is_imported() or sym.is_declared_global() or sym.is_namespace():
                    top_defs.add(sym.get_name())

        undefined = []
        for path, root in tables.items():
            def walk(table, enclosing):
                local_defs = {
                    s.get_name() for s in table.get_symbols()
                    if s.is_assigned() or s.is_imported() or s.is_parameter() or s.is_namespace()
                }
                for s in table.get_symbols():
                    if s.is_referenced() and (s.is_global() or s.is_free()):
                        name = s.get_name()
                        if name not in top_defs and name not in allowed and name not in enclosing:
                            undefined.append(f"{path.name}:{table.get_lineno()} ({table.get_name()}): {name}")
                next_enc = enclosing | (local_defs if table.get_type() != "class" else set())
                for child in table.get_children():
                    walk(child, next_enc)
            walk(root, set())
        self.assertEqual(undefined, [], f"Undefined global names found: {undefined}")

    def test_agy_secretary_resume_liveness_and_hooks(self):
        make_agy_db(self.cs.agy_dir() / "conversations" / "sec-conv.db",
                    [(1527, "gemini-4-hydrogen-low", time.time(), 1000, 10, 3000, "r1")])
        (self.home / "secretary.session").write_text("sec-conv\n")
        self.assertEqual(self.cs.secretary_resume_id("secretary"), ("sec-conv", None))

        # Holder & session identity
        self.cs.update_agy_secretary_state(pid=os.getpid() + 999999, session_id="sec-conv",
                                           status="idle", updated_at=time.time() - 600, pane="%0")
        self.cs.process_alive = lambda pid: True
        self.cs.process_stat = lambda pid: ("S", "12345")
        self.assertTrue(self.cs.secretary_alive())
        self.assertGreaterEqual(self.cs.secretary_idle_minutes(), 9.5)

        # SessionStart injects rules + agy addendum + briefing across steps capped below agy's 48 KiB limit
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_session_start,
            {"conversationId": "sec-conv"}, {"CLAUDESEC_SECRETARY": "1"}))
        steps = [s["systemMessage"]["systemMessage"] for s in out["injectSteps"]]
        self.assertGreaterEqual(len(steps), 2)
        for step in steps:
            self.assertLessEqual(len(step.encode("utf-8")), self.cs.AGY_SYSTEM_MESSAGE_MAX_BYTES)
        sys_msg = "\n\n".join(steps)
        self.assertIn("Antigravity CLI（agy）秘书模式说明", sys_msg)
        self.assertIn("claudesec send", sys_msg)
        self.assertIn("GEMINI.md", sys_msg)
        self.assertIn(str(self.cs.secretary_memory_dir("agy").resolve()), sys_msg)
        self.assertIn("Current state", sys_msg)

        # PreInvocation injects PROGRESS once on invocationNum=1, not on invocationNum=2
        (self.home / self.cs.PROGRESS_INBOX).write_text(
            json.dumps({"name": "w1", "at": "2026-12-04T14:00:00+08:00", "text": "TYPE: PROGRESS\nDID: built\nNEXT: test"}) + "\n")
        p1 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-conv", "invocationNum": 1, "initialNumSteps": 2, "lastUserInput": "status?"},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertIn("built", p1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertTrue((self.home / self.cs.USER_TURN).exists())

        p2 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-conv", "invocationNum": 2, "initialNumSteps": 2, "lastUserInput": "status?"},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertEqual(p2, {})

        # PreToolUse on ask_question: first time gives heads-up, second time allows & moves queue #1 to doing
        (self.home / "queue.md").write_text("# Queue\n\n## 待问\n- #1 pick A or B\n\n## 待答\n\n## 已处理\n")
        ask1 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_ask,
            {"toolCall": {"name": "ask_question", "args": {"questions": [{"header": "#1", "question": "pick"}]}}},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertEqual(ask1["decision"], "deny")
        ask2 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_ask,
            {"toolCall": {"name": "ask_question", "args": {"questions": [{"header": "#1", "question": "pick"}]}}},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertEqual(ask2["decision"], "allow")
        self.assertEqual(self.cs.queue_item_section("1"), "doing")

        # Stop clears USER_TURN, marks idle. An ERROR turn hands its events back unread with a
        # backoff; a normal end acks what was handed over (agy put that output in front of it).
        self.cs.record_event("worker w1 DONE")  # raise_alert is stubbed in this fixture
        taken, _ = self.cs.pending_events()
        self.assertIsNotNone(taken)
        self.cs.take_event(taken)  # handed to that turn
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"terminationReason": "ERROR"}, {"CLAUDESEC_SECRETARY": "1"})
        self.assertFalse((self.home / self.cs.USER_TURN).exists())
        self.assertEqual(self.cs.read_agy_secretary_state()["status"], "idle")
        self.assertEqual(self.cs.pending_events()[0]["status"], "new")  # owed again
        self.assertGreater(self.cs.event_hold_until(), time.time())
        self.cs.hold_events(0)

        # A normal end acks it, and clears the backoff
        self.cs.hold_events(90)
        taken, _ = self.cs.pending_events()
        self.cs.take_event(taken)
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"terminationReason": "COMPLETED"}, {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual(self.cs.all_events()[0]["status"], "acked")
        self.assertEqual(self.cs.event_hold_until(), 0)

        # Non-user turn (alert message) denies ask_question
        self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-conv", "invocationNum": 1, "initialNumSteps": 5, "lastUserInput": "[claudesec notice]\nfoo"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.assertFalse((self.home / self.cs.USER_TURN).exists())
        ask_denied = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_ask,
            {"toolCall": {"name": "ask_question", "args": {"questions": [{"header": "#1", "question": "pick"}]}}},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertEqual(ask_denied["decision"], "deny")

    def test_alert_batching_still_serves_the_claude_watcher(self):
        alerts = self.home / "alerts"
        alerts.mkdir()
        (alerts / "1.txt").write_text("worker a DONE")
        payload = self.cs.format_and_take_alert_batch(sorted(alerts.glob("*.txt")))
        self.assertTrue(payload.startswith("[claudesec notice]\n"))
        self.assertIn("worker a DONE", payload)
        self.assertFalse((alerts / "1.txt").exists())
        self.assertTrue((alerts / "delivered" / "1.txt").exists())
        self.assertEqual(json.loads((alerts / "inflight.json").read_text()), ["1.txt"])

    def test_alert_batch_prefixes_notice_and_error_by_what_each_one_is(self):
        alerts = self.home / "alerts"
        alerts.mkdir()
        (alerts / "1.txt").write_text("[定时任务 r7] due 09:00Z, for w: check the build")
        (alerts / "2.txt").write_text("worker w is stuck on a confirmation dialog, waiting for the user")
        (alerts / "3.txt").write_text("[budget] the window is frozen")
        payload = self.cs.format_and_take_alert_batch(sorted(alerts.glob("*.txt")))
        # errors first, then notices, each group under one prefix
        self.assertTrue(payload.startswith("[claudesec error]\n"), payload)
        lines = payload.splitlines()
        self.assertIn("stuck on a confirmation dialog", lines[1])
        self.assertEqual(lines[2], "")
        self.assertEqual(lines[3], "[claudesec notice]")
        self.assertIn("[定时任务 r7]", lines[4])
        self.assertIn("[budget]", lines[5])

    def test_a_batch_of_only_errors_takes_the_error_prefix(self):
        alerts = self.home / "alerts"
        alerts.mkdir()
        (alerts / "1.txt").write_text("worker w 卡在一个确认对话框上，等用户在窗口 w 里处理：Bash rm -rf build")
        payload = self.cs.format_and_take_alert_batch(sorted(alerts.glob("*.txt")))
        self.assertTrue(payload.startswith("[claudesec error]\n"))
        self.assertIn("Bash rm -rf build", payload)

    def test_kinds_fall_back_to_notice_when_unsure(self):
        self.assertEqual(self.cs.alert_kind("worker a DONE"), "notice")
        self.assertEqual(self.cs.alert_kind(""), "notice")
        self.assertEqual(self.cs.alert_kind("[闲置] 窗口闲置 15 分钟"), "notice")
        self.assertEqual(self.cs.alert_kind("[claudesec 预算] 已恢复"), "notice")
        self.assertEqual(self.cs.alert_kind("[残留] w 没在跑，但它留下的东西还在"), "error")
        self.assertEqual(self.cs.alert_kind("[claudesec watchdog] heartbeat failed"), "error")
        self.assertEqual(self.cs.alert_kind("worker w 这一轮因 API 错误中断"), "error")
        self.assertEqual(self.cs.alert_kind("worker w 卡住 12 分钟以上了"), "error")

    def test_send_and_report_work_for_claude_workers_under_agy_secretary(self):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "cw": {"status": "PROGRESS", "agent": "claude", "model": "claude-sonnet-5-5",
                   "window": "@2", "dir": "/tmp", "task": "t"}}}))
        self.cs.agent_running = lambda w: True
        self.cs.worker_busy = lambda n, w: False
        sent = []
        self.cs.send_text = lambda n, w, text, by="secretary": sent.append((n, text))
        old_in = sys.stdin
        sys.stdin = io.StringIO("please check tests")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.cs.cmd_send(SimpleNamespace(name="cw"))
        finally:
            sys.stdin = old_in
        self.assertEqual(sent, [("cw", "please check tests")])

        # Claude worker can also report DONE via `claudesec report` when secretary is agy
        self.cs.secretary_alive = lambda: True
        old_in = sys.stdin
        sys.stdin = io.StringIO("TYPE: DONE\nDID: fixed\nRESULT: green\nDECISIONS: none\n")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.cs.cmd_report(SimpleNamespace(name="cw"))
        finally:
            sys.stdin = old_in
        self.assertTrue(any("cw" in a for a in self.alerts))

    def test_rollback_from_agy_to_claude_recovers_claude_session_and_waiting_events(self):
        # Prior Claude Code secretary transcript exists under claude_project(HOME)
        proj = self.cs.claude_project(self.home.resolve())
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "claude-sec-old.jsonl").write_text(
            json.dumps({"type": "custom-title", "customTitle": "secretary"}, separators=(",", ":")) + "\n"
            + json.dumps({"type": "user", "message": {"content": "hi"}}, separators=(",", ":")) + "\n"
        )
        # Active agy secretary session recorded in secretary.session, and an event it never read
        make_agy_db(self.cs.agy_dir() / "conversations" / "agy-sec-1.db",
                    [(1527, "gemini-4-hydrogen-low", time.time(), 1000, 10, 0, "r1")])
        (self.home / "secretary.session").write_text("agy-sec-1\n")
        self.cs.record_event("worker w DONE")
        self.cs.hold_events(120)

        # Switch config back to claude: secretary_resume_id must recover claude-sec-old instead of exiting
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "claude"}))
        sid, stale = self.cs.secretary_resume_id("secretary")
        self.assertEqual(sid, "claude-sec-old")
        self.assertEqual(stale, "agy-sec-1")

        # events_to_alerts (what run_secretary does on this switch) hands the event to the Claude
        # watcher as an alerts/ file, once, and clears the agy backoff
        self.assertEqual(self.cs.events_to_alerts(), 1)
        files = sorted((self.home / "alerts").glob("*.txt"))
        self.assertEqual(len(files), 1)
        self.assertIn("worker w DONE", files[0].read_text())
        self.assertEqual(self.cs.pending_events()[0], None)  # nothing left for an agy watch
        self.assertEqual(self.cs.event_hold_until(), 0)

    def test_cmd_status_prints_spend_and_reminders_in_default_claude_mode(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.spend_today_line = lambda **kw: "Spent today: secretary $1.2 · everything $3.4"
        (self.home / "reminders.json").write_text(json.dumps({
            "next_id": 2,
            "items": [{"id": "r1", "due": "2099-01-01T09:00:00+00:00", "target": "secretary",
                       "text": "check release", "every": None, "status": "pending",
                       "created_at": "2026-12-04T00:00:00+00:00"}],
        }))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cs.cmd_status(None)
        text = out.getvalue()
        self.assertIn("Spent today: secretary $1.2 · everything $3.4", text)
        self.assertIn("check release", text)


class AgyUsageQuotaAndCost(AgyBase):
    def test_protobuf_usage_cache_hit_rate_quota_and_usd(self):
        now_ts = time.time()
        # Secretary agy session: 250k uncached input + 750k cache read (75% hit) + 100k output on gemini-4-hydrogen-high
        # Duplicate resp_id "r1" must be counted once!
        make_agy_db(self.cs.agy_dir() / "conversations" / "sec-agy.db", [
            (1527, "gemini-4-hydrogen-high", now_ts, 250_000, 100_000, 750_000, "r1"),
            (1527, "gemini-4-hydrogen-high", now_ts, 250_000, 100_000, 750_000, "r1"),
        ])
        # Worker agy session: 100k input + 900k cache read (90% hit) + 200k output on gemini-4-neon-high
        make_agy_db(self.cs.agy_dir() / "conversations" / "w-agy.db", [
            (1528, "gemini-4-neon-high", now_ts, 100_000, 200_000, 900_000, "r2"),
        ])
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "agy"}))
        (self.home / "secretary.session").write_text("sec-agy\n")
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w1": {"status": "PROGRESS", "agent": "agy", "session": "w-agy", "dir": "/tmp", "task": "t"},
            "c1": {"status": "PROGRESS", "agent": "cursor", "session": "cur-1", "dir": "/tmp", "task": "t"},
        }}))

        # Pricing: hydrogen [1.50, ..., 0.075, 7.50] => 0.25*1.5 + 0.75*0.075 + 0.1*7.5 = 0.375 + 0.05625 + 0.75 = 1.18125
        # neon [3.00, ..., 0.15, 15.00] => 0.1*3 + 0.9*0.15 + 0.2*15 = 0.3 + 0.135 + 3.0 = 3.435
        usage = self.cs.worker_usage(self.cs.read_registry()[1])
        self.assertEqual(usage["w1"], [100_000, 0, 900_000, 200_000])
        self.assertIsNone(usage["c1"])
        self.assertIn("cache 90%", self.cs.usage_detail(usage["w1"]))

        costs = self.cs.worker_cost(self.cs.read_registry()[1])
        self.assertAlmostEqual(costs["w1"], 3.435, places=4)
        self.assertIsNone(costs["c1"])

        # Weekly + 5h quota parsing & epoch-0 inactive group filtering
        sample_usage_json = json.dumps({
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly", "window": "weekly",
                            "remaining_fraction": 0.708,
                            "reset_time": "2026-12-11T04:28:48Z",
                        },
                        {
                            "id": "gemini-5h", "window": "5h",
                            "remaining_fraction": 0.98,
                            "reset_time": "2026-12-04T11:13:48Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [{
                        "id": "3p-weekly", "window": "weekly",
                        "remaining_fraction": 1.0,
                        "reset_time": "1970-01-01T00:00:00Z",
                    }],
                },
            ]}},
        })
        buckets = self.cs.parse_agy_usage_json(sample_usage_json)
        self.assertEqual(len(buckets), 3)
        now_dt = dt.datetime(2026, 12, 4, 6, 28, 48, tzinfo=dt.timezone.utc)
        self.assertEqual(self.cs.agy_quota_summary({"buckets": buckets}, now_dt=now_dt),
                         "5h 98% (4h45m) / 7d 71% (6d22h)")

        # Stub cached quota and verify spend_today_line() and `claudesec cost`
        self.cs.agy_quota = lambda *a, **kw: {"fetched_at": time.time(), "buckets": buckets}
        self.cs.format_reset_left = lambda iso, now_dt=None: "4h45m" if "11:13" in iso else ("6d22h" if "2026-12-11" in iso else "")
        line = self.cs.spend_today_line()
        self.assertIn("secretary $1.2", line)
        self.assertIn("everything $4.6", line)
        self.assertIn("2.3M tok", line)
        self.assertIn("cache 82%", line)
        self.assertIn("agy quota 5h 98% (4h45m) / 7d 71% (6d22h)", line)

        out, saved_argv = io.StringIO(), sys.argv
        sys.argv = ["claudesec", "cost"]
        try:
            with contextlib.redirect_stdout(out):
                self.cs.main()
        finally:
            sys.argv = saved_argv
        text = out.getvalue()
        self.assertIn("gemini-4-hydrogen-high", text)
        self.assertIn("gemini-4-neon-high", text)
        self.assertIn("75%", text)
        self.assertIn("90%", text)
        self.assertIn("82%", text)
        self.assertIn("$4.6", text)
        self.assertIn("agy weekly quota remaining: 5h 98% (4h45m) / 7d 71% (6d22h)", text)

    def test_agy_inject_steps_splits_below_48kib_without_losing_content(self):
        # Empty input -> {}
        self.assertEqual(self.cs.agy_inject_steps("", None), {})
        # Small parts pack into a single step
        small = self.cs.agy_inject_steps("part A", "part B")
        self.assertEqual(len(small["injectSteps"]), 1)
        self.assertEqual(small["injectSteps"][0]["systemMessage"]["systemMessage"], "part A\n\npart B")

        # Oversized markdown splits on heading boundaries and stays within UTF-8 byte cap
        sec1 = "# Header\n" + ("中文规则内容\n" * 1800)  # ~34 KB
        sec2 = "## Section Two\n" + ("更多规则说明\n" * 1800)  # ~34 KB
        brief = "---\n\n" + ("简报条目\n" * 1200)  # ~15 KB
        out = self.cs.agy_inject_steps(f"{sec1}\n{sec2}", brief)
        steps = [s["systemMessage"]["systemMessage"] for s in out["injectSteps"]]
        self.assertGreaterEqual(len(steps), 3)
        for step in steps:
            self.assertLessEqual(len(step.encode("utf-8")), self.cs.AGY_SYSTEM_MESSAGE_MAX_BYTES)
        joined = "\n".join(steps)
        self.assertIn("# Header", joined)
        self.assertIn("## Section Two", joined)
        self.assertTrue(any(s.startswith("## Section Two") for s in steps))
        self.assertIn("简报条目", joined)

        # Multi-byte UTF-8 without newlines splits cleanly on character boundaries (no UnicodeDecodeError)
        blob = "汉" * 20_000  # 60,000 bytes, no newlines
        hard = self.cs.agy_inject_steps(blob)
        hard_steps = [s["systemMessage"]["systemMessage"] for s in hard["injectSteps"]]
        self.assertEqual(len(hard_steps), 2)
        for step in hard_steps:
            self.assertLessEqual(len(step.encode("utf-8")), self.cs.AGY_SYSTEM_MESSAGE_MAX_BYTES)
        self.assertEqual("".join(hard_steps), blob)

        # Worker start_reply also splits oversized prompts
        big_worker = self.cs.AGENTS["agy"].start_reply("规则\n" * 10_000)
        self.assertGreaterEqual(len(big_worker["injectSteps"]), 2)
        for s in big_worker["injectSteps"]:
            self.assertLessEqual(len(s["systemMessage"]["systemMessage"].encode("utf-8")),
                                 self.cs.AGY_SYSTEM_MESSAGE_MAX_BYTES)

    def test_agy_secretary_session_start_and_resumed_prompt_never_exceed_step_cap(self):
        # Seed a realistic ~15 KB Chinese briefing (queue + notices + history)
        (self.home / "config.json").write_text(json.dumps({"language": "zh", "secretary_agent": "agy"}))
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.ensure_reminder_checker = lambda: ""
        (self.home / "queue.md").write_text(
            "# Queue\n\n## 待问\n"
            + "\n".join(f"- #{i} 决策问题第 {i} 条：{'详细背景说明' * 15}" for i in range(1, 35))
            + "\n\n## 待答\n\n## 已处理\n"
        )
        (self.home / "notices.md").write_text(
            "# Notices\n\n## 待办\n"
            + "\n".join(f"- #{i} 待办事项第 {i} 条：{'操作细节' * 10}" for i in range(1, 15))
            + "\n\n## 已做\n"
        )

        # 1) SessionStart with real ~48 KB secretary.md + agy addendum + large briefing
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_session_start,
            {"conversationId": "sec-big"}, {"CLAUDESEC_SECRETARY": "1"}))
        steps = [s["systemMessage"]["systemMessage"] for s in out["injectSteps"]]
        self.assertGreaterEqual(len(steps), 2)
        for step in steps:
            self.assertLessEqual(len(step.encode("utf-8")), self.cs.AGY_SYSTEM_MESSAGE_MAX_BYTES)
        joined = "\n\n".join(steps)
        self.assertIn("GEMINI.md", joined)
        self.assertIn("INDEX.md", joined)
        self.assertIn("不要在会话中途编辑它", joined)
        self.assertIn("当前状态（来自 registry", joined)
        self.assertIn("决策问题第 1 条", joined)

        # 2) PreInvocation on a resumed run of the SAME session (run_pid changed, no new CHECKPOINT):
        #    injects only the lightweight startup briefing + PROGRESS, NOT the full 58 KB rules again.
        self.cs.update_agy_secretary_state(run_pid=99999, briefing_injected_run=0, session_id="sec-big")
        (self.home / self.cs.PROGRESS_INBOX).write_text(
            json.dumps({"name": "w1", "at": "2026-12-05T00:00:00+08:00", "text": "TYPE: PROGRESS\nDID: half done"}) + "\n"
        )
        p_out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-big", "invocationNum": 1, "initialNumSteps": 4, "lastUserInput": "继续"},
            {"CLAUDESEC_SECRETARY": "1"}))
        p_steps = [s["systemMessage"]["systemMessage"] for s in p_out["injectSteps"]]
        for step in p_steps:
            self.assertLessEqual(len(step.encode("utf-8")), self.cs.AGY_SYSTEM_MESSAGE_MAX_BYTES)
        p_joined = "\n\n".join(p_steps)
        self.assertNotIn("Antigravity CLI（agy）秘书模式说明", p_joined)
        self.assertIn("当前状态（来自 registry", p_joined)
        self.assertIn("half done", p_joined)

        # 3) PreInvocation on a genuinely NEW session without SessionStart injects full rules capped <= 40 KB
        self.cs.update_agy_secretary_state(run_pid=99999, briefing_injected_run=0, session_id="sec-big-new")
        n_out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-big-new", "invocationNum": 1, "initialNumSteps": 1, "lastUserInput": "你好"},
            {"CLAUDESEC_SECRETARY": "1"}))
        n_steps = [s["systemMessage"]["systemMessage"] for s in n_out["injectSteps"]]
        self.assertGreaterEqual(len(n_steps), 2)
        for step in n_steps:
            self.assertLessEqual(len(step.encode("utf-8")), self.cs.AGY_SYSTEM_MESSAGE_MAX_BYTES)
        n_joined = "\n\n".join(n_steps)
        self.assertIn("INDEX.md", n_joined)
        self.assertIn("当前状态（来自 registry", n_joined)

    def test_agy_statusline_renders_cache_tokens_cost_quota_and_hides_watch_task(self):
        import fcntl
        make_agy_db(self.cs.agy_dir() / "conversations" / "sl-conv.db", [
            (1527, "gemini-4-neon-high", time.time(), 100_000, 30_000, 900_000, "r1"),
            (1527, "gemini-4-neon-high", time.time(), 100_000, 30_000, 900_000, "r1"),  # duplicate resp_id
        ])
        sl_bin = Path(__file__).resolve().parent.parent / "bin" / "claudesec-agy-statusline"
        payload = {
            "conversation_id": "sl-conv",
            "cycle_mode": "auto",
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"used_percentage": 22.5},
            "task_count": 1,
            "terminal_width": 140,
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.42, "reset_in_seconds": 1800},
                "gemini-weekly": {"remaining_fraction": 0.71, "reset_in_seconds": 500_000},
            },
        }
        env = {
            **{k: v for k, v in os.environ.items() if k not in ("CLAUDESEC_WORKER", "CLAUDESEC_BRIDGE_SOCK")},
            "AGY_DATA_DIR": str(self.cs.agy_dir()),
            "CLAUDESEC_HOME": str(self.home),
            "NO_COLOR": "1",
        }
        # Hold events-watch.lock to simulate an active `claudesec watch`
        lock_file = self.home / "events-watch.lock"
        lock_file.write_text("1234\n")
        with open(lock_file, "r+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                r = subprocess.run([str(sl_bin)], input=json.dumps(payload),
                                   capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 0, r.stderr)
                lines = r.stdout.splitlines()
                self.assertEqual(len(lines), 2, r.stdout)
                # Line 1: head + ctx + cache (900k / (100k + 900k) = 90%)
                self.assertIn("ctx 22%", lines[0])
                self.assertIn("⛁ 90%", lines[0])
                self.assertNotIn("task", lines[0])  # secretary watch task subtracted out
                # Line 2: 5h/7d quota bars (remaining, agy native) + cumulative tokens + cost ($0.885 -> $0.89)
                self.assertIn("5h ▰▰▰▱▱▱▱▱ 42% ⟳30m", lines[1])
                self.assertIn("7d ▰▰▰▰▰▰▱▱ 71%", lines[1])
                self.assertIn("↑100k ↓30k ⛁900k", lines[1])
                self.assertIn("$0.89", lines[1])

                # Secretary width (87 cols) keeps both lines and 5h/7d quota + tokens + cost
                payload_87 = {**payload, "terminal_width": 87}
                r87 = subprocess.run([str(sl_bin)], input=json.dumps(payload_87),
                                     capture_output=True, text=True, env=env)
                self.assertEqual(r87.returncode, 0, r87.stderr)
                l87 = r87.stdout.splitlines()
                self.assertEqual(len(l87), 2, r87.stdout)
                self.assertIn("ctx 22%", l87[0])
                self.assertIn("⛁ 90%", l87[0])
                self.assertIn("42% ⟳30m", l87[1])
                self.assertIn("71%", l87[1])
                self.assertIn("↑100k ↓30k ⛁900k", l87[1])
                self.assertIn("$0.89", l87[1])

                # When a second real background task runs, show 1 task
                payload["task_count"] = 2
                r2 = subprocess.run([str(sl_bin)], input=json.dumps(payload),
                                    capture_output=True, text=True, env=env)
                self.assertIn("1 task", r2.stdout)

                # Explicit cost.total_usd from agy takes precedence; narrow width drops tokens before quota
                payload["cost"] = {"total_usd": 1.66}
                payload["terminal_width"] = 50
                r3 = subprocess.run([str(sl_bin)], input=json.dumps(payload),
                                    capture_output=True, text=True, env=env)
                l3 = r3.stdout.splitlines()
                self.assertEqual(len(l3), 2, r3.stdout)
                self.assertIn("⛁ 90%", l3[0])
                self.assertIn("5h 42% ⟳30m", l3[1])
                self.assertIn("7d 71%", l3[1])
                self.assertIn("$1.66", l3[1])

                # Worker mode checks workers/<name>/events-watch.lock (NOT secretary's lock)
                # and falls back to $CLAUDESEC_HOME/agy-quota.json when stdin omits `quota`
                (self.home / "agy-quota.json").write_text(json.dumps({
                    "fetched_at": time.time(),
                    "buckets": [
                        {"group": "Gemini Models", "id": "gemini-5h", "window": "5h",
                         "remaining": 0.65, "reset_time": "2099-01-01T00:00:00Z"},
                        {"group": "Gemini Models", "id": "gemini-weekly", "window": "weekly",
                         "remaining": 0.80, "reset_time": "2099-01-07T00:00:00Z"},
                    ],
                }))
                worker_payload = {k: v for k, v in payload.items() if k != "quota"}
                worker_payload["task_count"] = 1
                worker_payload["terminal_width"] = 140
                worker_env = {**env, "CLAUDESEC_WORKER": "w1"}
                # Without worker's own watch lock, task_count=1 is NOT subtracted
                rw1 = subprocess.run([str(sl_bin)], input=json.dumps(worker_payload),
                                     capture_output=True, text=True, env=worker_env)
                self.assertIn("1 task", rw1.stdout)
                self.assertIn("65%", rw1.stdout)
                self.assertIn("80%", rw1.stdout)
                # With worker's own watch lock held, task_count=1 IS subtracted
                w_lock = self.home / "workers" / "w1" / "events-watch.lock"
                w_lock.parent.mkdir(parents=True, exist_ok=True)
                w_lock.write_text("5678\n")
                with open(w_lock, "r+") as wlf:
                    fcntl.flock(wlf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        rw2 = subprocess.run([str(sl_bin)], input=json.dumps(worker_payload),
                                             capture_output=True, text=True, env=worker_env)
                        self.assertNotIn("task", rw2.stdout)
                    finally:
                        fcntl.flock(wlf, fcntl.LOCK_UN)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def test_statusline_claude_ctx_used_vs_agy_quota_remaining(self):
        """Claude's bottom bar is native and shows context used %. This script is agy-only:
        `ctx` keeps that used reading, while 5h/7d quota shows remaining (agy native).
        Remaining alerts when the number is low: >=40 green, >=15 yellow, <15 red.
        100% remaining must stay green; 0% and 10% remaining are red."""
        sl_bin = Path(__file__).resolve().parent.parent / "bin" / "claudesec-agy-statusline"
        color_env = {
            **{k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "CLAUDESEC_WORKER", "CLAUDESEC_BRIDGE_SOCK")},
            "AGY_DATA_DIR": str(self.cs.agy_dir()),
            "CLAUDESEC_HOME": str(self.home),
        }

        def run_case(rem_5h, rem_7d, used_ctx=None):
            payload = {
                "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon"},
                "terminal_width": 140,
                "quota": {
                    "gemini-5h": {"remaining_fraction": rem_5h, "reset_in_seconds": 1800},
                    "gemini-weekly": {"remaining_fraction": rem_7d, "reset_in_seconds": 500_000},
                },
            }
            if used_ctx is not None:
                payload["context_window"] = {"used_percentage": used_ctx}
            r = subprocess.run([str(sl_bin)], input=json.dumps(payload),
                               capture_output=True, text=True, env=color_env)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout

        # ctx stays used (Claude's reading): 10% used is "ctx 10%", not the 90% left in the window.
        # Quota on the same line pair stays remaining: 90% and 100% left, both green and full-ish.
        out_used_ctx = run_case(0.90, 1.0, used_ctx=10)
        lines = out_used_ctx.splitlines()
        self.assertEqual(len(lines), 2, out_used_ctx)
        self.assertIn("ctx ", lines[0])
        self.assertIn("\033[32m10%\033[0m", lines[0])
        self.assertNotIn("90%", lines[0])
        self.assertIn("\033[32m▰▰▰▰▰▰▰\033[0m\033[2m▱\033[0m \033[32m90%\033[0m", lines[1])
        self.assertIn("\033[32m▰▰▰▰▰▰▰▰\033[0m\033[2m\033[0m \033[32m100%\033[0m", lines[1])

        # 0% remaining (red, empty bar) and 100% remaining (green, full bar). Not the used-scale colors.
        out_edges = run_case(0.0, 1.0)
        self.assertIn("\033[2m▱▱▱▱▱▱▱▱\033[0m \033[31m0%\033[0m", out_edges)
        self.assertNotIn("\033[32m0%\033[0m", out_edges)
        self.assertIn("\033[32m▰▰▰▰▰▰▰▰\033[0m\033[2m\033[0m \033[32m100%\033[0m", out_edges)
        self.assertNotIn("\033[31m100%\033[0m", out_edges)

        # 10% remaining is under the 15% line: red, one cell of an 8-cell bar.
        out_10 = run_case(0.10, 0.10)
        self.assertEqual(out_10.count("\033[31m▰\033[0m\033[2m▱▱▱▱▱▱▱\033[0m \033[31m10%\033[0m"), 2)

        # Out-of-bounds remaining_fraction clamped to 0..100% remaining (not inverted to used).
        out_clamped = run_case(1.25, -0.2)
        self.assertIn("\033[32m100%\033[0m", out_clamped)
        self.assertIn("\033[31m0%\033[0m", out_clamped)
        self.assertNotIn("\033[31m100%\033[0m", out_clamped)
        self.assertNotIn("\033[32m0%\033[0m", out_clamped)

        # Threshold edges: 40 remaining green, 39 yellow; 15 yellow, 14 red.
        out_40_39 = run_case(0.40, 0.39)
        self.assertIn("\033[32m▰▰▰\033[0m\033[2m▱▱▱▱▱\033[0m \033[32m40%\033[0m", out_40_39)
        self.assertIn("\033[33m▰▰▰\033[0m\033[2m▱▱▱▱▱\033[0m \033[33m39%\033[0m", out_40_39)
        out_15_14 = run_case(0.15, 0.14)
        self.assertIn("\033[33m▰\033[0m\033[2m▱▱▱▱▱▱▱\033[0m \033[33m15%\033[0m", out_15_14)
        self.assertIn("\033[31m▰\033[0m\033[2m▱▱▱▱▱▱▱\033[0m \033[31m14%\033[0m", out_15_14)

    def test_agy_screen_up_and_confirm_resume_with_two_line_statusline(self):
        running_screen = (
            "> 先读 /home/mr/.claudesec/workers/cl-docker-cred/initial.md\n"
            "  全文：那是秘书给你的消息原文（任务书或唤醒说明），放在文件里只为不让它出现在命令行上。照它做。\n"
            "5.2k in | 564 out | 292 thinking\n"
            "● Bash(echo \"PATH=$PATH\") (ctrl+o to expand)\n"
            "⡿  Running command...\n"
            "└ Tip: You can switch conversations with /resume.\n"
            "──────────────────────────────────────────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "──────────────────────────────────────────────────────────────────────────────\n"
            "auto · Gemini 4 Neon (Medium) │ ctx 6% │ ⛁ 85%\n"
            "5h ▰▰▰▰▰▰▱▱ 71% ⟳3h19m │ 7d ▰▰▰▰▰▱▱▱ 58% ⟳6d12h │ ↑121.6k ↓16k ⛁677.3k │ $0.71\n"
        )
        idle_screen = (
            "──────────────────────────────────────────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "──────────────────────────────────────────────────────────────────────────────\n"
            "auto · Gemini 4 Neon (Medium) │ ctx 6% │ ⛁ 85%\n"
            "5h ▰▰▰▰▰▰▱▱ 71% ⟳3h19m │ 7d ▰▰▰▰▰▱▱▱ 58% ⟳6d12h │ ↑121.6k ↓16k ⛁677.3k │ $0.71\n"
        )
        bg_strip_screen = (
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "  ● [22:56:16] some-bg-task running\n"
            "────────────────────────\n"
            "auto · Gemini 4 Neon (Medium) │ ctx 6% │ ⛁ 85%\n"
            "5h ▰▰▰▰▰▰▱▱ 71% ⟳3h19m │ 7d ▰▰▰▰▰▱▱▱ 58% ⟳6d12h │ ↑121.6k ↓16k ⛁677.3k │ $0.71\n"
        )
        history_question_screen = (
            "Do you want to proceed with option A?\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "auto · Gemini 4 Neon (Medium) │ ctx 6% │ ⛁ 85%\n"
            "5h ▰▰▰▰▰▰▱▱ 71% ⟳3h19m │ $0.71\n"
        )
        legacy_screen = (
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "? for shortcuts          auto · Gemini 4 Neon · medium\n"
        )
        trust_screen = (
            "Do you trust this folder?\n"
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "Enter to confirm · Esc to cancel\n"
        )
        modal_screen = (
            "Confirm action?\n"
            "  1. Yes\n"
            "  2. No\n"
            "Enter to confirm · Esc to cancel\n"
        )

        # Positive cases
        for s in (running_screen, idle_screen, bg_strip_screen, history_question_screen, legacy_screen):
            self.assertTrue(self.cs.agy_screen_up(s), s)
        # Negative cases
        for s in ("", "   \n", "Loading session...\n", "Error: not found\n",
                  "Quote:\n> foo\n> bar\n", trust_screen, modal_screen):
            self.assertFalse(self.cs.agy_screen_up(s), s)

        # confirm_resume succeeds on the real running two-line statusLine screen and
        # after auto-answering a trust dialog.
        agy = self.cs.AGENTS["agy"]
        d = self.home / "workers" / "w1"
        d.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(self.cs.time, "sleep", lambda _: None):
            screens = iter(["", trust_screen, running_screen, running_screen, running_screen])
            sent = []

            def fake_tmux(*args, **kwargs):
                if args[0] == "display":
                    return "0"
                if args[0] == "send-keys":
                    sent.append(args)
                return ""

            self.cs.pane_text = lambda target, suggestion="mark": next(screens, running_screen)
            self.cs.tmux = fake_tmux
            verdict, last_screen = agy.confirm_resume("w1", "%9", d, "conv-1")
            self.assertEqual(verdict, "ok")
            self.assertIn("auto · Gemini 4 Neon", last_screen)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][-1], "Enter")

            # Conversation history containing "Do you want to..." above the prompt box still succeeds
            self.cs.pane_text = lambda target, suggestion="mark": history_question_screen
            verdict2, _ = agy.confirm_resume("w1", "%9", d, "conv-1")
            self.assertEqual(verdict2, "ok")

    def test_answer_agy_secretary_dialogs_exits_on_two_line_statusline(self):
        import threading
        idle_screen = (
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "auto · Gemini 4 Neon (Medium) │ ctx 6% │ ⛁ 85%\n"
            "5h ▰▰▰▰▰▰▱▱ 71% ⟳3h19m │ 7d ▰▰▰▰▰▱▱▱ 58% ⟳6d12h │ ↑121.6k ↓16k ⛁677.3k │ $0.71\n"
        )
        seen_targets = []
        self.cs.pane_text = lambda target, suggestion="mark": seen_targets.append(target) or idle_screen
        self.cs.tmux = lambda *a, **k: ""
        with mock.patch.object(self.cs.time, "sleep", lambda _: None):
            self.cs.answer_agy_secretary_dialogs("%0", threading.Event())
        # Stopped on the very first poll and never passed screen text as a tmux target
        self.assertEqual(seen_targets, ["%0"])


if __name__ == "__main__":
    unittest.main()
