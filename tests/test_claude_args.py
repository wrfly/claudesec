"""`claude_args` config key and CLI passthrough on `claudesec` / `claudesec start` / `claudesec run`.

    python3 -m unittest discover -s tests
"""
import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_external_sessions import load


class ClaudeArgs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        self.cs.fresh_prompt = lambda: []
        self.calls = []
        self.cs.tmux = self.fake_tmux
        self.cs.has_session = lambda name: True
        self.cs.secretary_pane = lambda sess: "%286"
        self.cs.secretary_runs_claudesec = lambda sess, pane: True
        self.cs.arrange_dashboard = lambda sess: None
        self.cs.extended_keys = lambda: None
        self.cs.claude_sessions = lambda: []
        self.cs.current_run = lambda: None
        self.cs.process_stat = lambda pid: None

    def tearDown(self):
        self.tmp.cleanup()

    def fake_tmux(self, *args, check=True):
        self.calls.append(args)
        return ""

    def secretary_argv(self, cli_extra=None):
        started = []

        class Child:
            def __init__(self, argv, **kw):
                started.append(argv)

            def wait(self):
                return 0

        ns = argparse.Namespace(new=False, wait_pid=None, claude_extra=cli_extra or [])
        with mock.patch.object(self.cs.subprocess, "Popen", Child), \
                mock.patch.object(self.cs, "detach", lambda job: None), \
                mock.patch.object(self.cs, "memory_settings", lambda d: {}), \
                mock.patch.object(self.cs.signal, "signal", lambda *a: None), \
                mock.patch.object(self.cs.os, "chdir", lambda d: None), \
                mock.patch.object(self.cs, "in_secretary_pane", lambda sess: True), \
                mock.patch.object(self.cs.shutil, "which", lambda name: "/x/claude"), \
                mock.patch.dict(os.environ, {"TMUX_PANE": ""}):
            self.cs.cmd_run(ns)
        return started[0]

    def test_default_claude_args_applied_to_workers_and_secretary(self):
        cfg = self.cs.config()
        self.assertEqual(
            cfg["claude_args"],
            ["--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"],
        )
        d = self.cs.prepare_worker("w", cfg, "hi", str(self.home))
        cmd = self.cs.AGENTS["claude"].command("w", "claude-opus-5-5", d, cfg, prompt=False)
        self.assertIn("--permission-mode auto --dangerously-skip-permissions --allow-dangerously-skip-permissions", cmd)

        argv = self.secretary_argv()
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertIn("--allow-dangerously-skip-permissions", argv)

    def test_empty_claude_args_omits_default_flags(self):
        (self.home / "config.json").write_text(json.dumps({"claude_args": []}))
        cfg = self.cs.config()
        d = self.cs.prepare_worker("w", cfg, "hi", str(self.home))
        cmd = self.cs.AGENTS["claude"].command("w", "claude-opus-5-5", d, cfg, prompt=False)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertNotIn("--allow-dangerously-skip-permissions", cmd)

        argv = self.secretary_argv()
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--allow-dangerously-skip-permissions", argv)

    def test_top_level_unrecognized_flags_forwarded_to_start_and_run(self):
        with mock.patch("sys.argv", [
            "claudesec", "--restart", "-d",
            "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
        ]):
            self.cs.main()
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertEqual(
            respawn[-1],
            f"CLAUDESEC_HOME={self.home} {self.cs.SELF} run --replace -- "
            "--dangerously-skip-permissions --allow-dangerously-skip-permissions",
        )

    def test_start_double_dash_passthrough_preserves_flags_like_new_and_help(self):
        with mock.patch("sys.argv", [
            "claudesec", "start", "--restart", "-d", "--", "--new", "--help", "--verbose",
        ]):
            self.cs.main()
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertEqual(
            respawn[-1],
            f"CLAUDESEC_HOME={self.home} {self.cs.SELF} run --replace -- --new --help --verbose",
        )

    def test_top_level_double_dash_passthrough(self):
        self.cs.has_session = lambda name: False
        with mock.patch("sys.argv", ["claudesec", "--", "--verbose"]):
            with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1/default,1,0"}):
                self.cs.main()
        new_sess = next(c for c in self.calls if c[0] == "new-session")
        self.assertEqual(
            new_sess[-1],
            f"CLAUDESEC_HOME={self.home} {self.cs.SELF} run -- --verbose",
        )

    def test_repeatable_claude_arg_accepts_dash_values_with_or_without_equals(self):
        with mock.patch("sys.argv", [
            "claudesec", "start", "--restart", "-d",
            "--claude-arg", "--dangerously-skip-permissions",
            "--claude-arg=--allow-dangerously-skip-permissions",
            "--", "--verbose",
        ]):
            self.cs.main()
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertEqual(
            respawn[-1],
            f"CLAUDESEC_HOME={self.home} {self.cs.SELF} run --replace -- "
            "--dangerously-skip-permissions --allow-dangerously-skip-permissions --verbose",
        )

    def test_wait_pid_stays_before_double_dash_in_respawn_command(self):
        self.cs.claude_sessions = lambda: [
            {"pid": 1234, "name": "secretary", "sessionId": "s", "tmux": "claudesec:@1.%286"}
        ]
        with mock.patch("sys.argv", [
            "claudesec", "--restart", "-d", "--verbose",
        ]):
            self.cs.main()
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertTrue(respawn[-1].endswith(" run --replace --wait-pid 1234 -- --verbose"), respawn)

    def test_run_parses_double_dash_extra_and_appends_to_claude_argv(self):
        (self.home / "config.json").write_text(json.dumps({"claude_args": []}))
        started = []

        class Child:
            def __init__(self, argv, **kw):
                started.append(argv)

            def wait(self):
                return 0

        with mock.patch("sys.argv", [
            "claudesec", "run", "--new", "--", "--verbose", "--debug-file", "/tmp/a b.log",
        ]), mock.patch.object(self.cs.subprocess, "Popen", Child), \
                mock.patch.object(self.cs, "detach", lambda job: None), \
                mock.patch.object(self.cs, "memory_settings", lambda d: {}), \
                mock.patch.object(self.cs.signal, "signal", lambda *a: None), \
                mock.patch.object(self.cs.os, "chdir", lambda d: None), \
                mock.patch.object(self.cs, "in_secretary_pane", lambda sess: True), \
                mock.patch.object(self.cs.shutil, "which", lambda name: "/x/claude"), \
                mock.patch.dict(os.environ, {"TMUX_PANE": ""}):
            self.cs.main()
        self.assertEqual(started[0][-3:], ["--verbose", "--debug-file", "/tmp/a b.log"])

    def test_help_documents_claude_args_and_passthrough(self):
        for argv in (["claudesec", "--help"], ["claudesec", "start", "--help"]):
            out = io.StringIO()
            with mock.patch("sys.argv", argv), contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as cm:
                    self.cs.main()
            self.assertEqual(cm.exception.code, 0)
            text = out.getvalue()
            self.assertIn("claude_args", text, argv)
            self.assertIn("--claude-arg", text, argv)
            self.assertIn("--", text, argv)


if __name__ == "__main__":
    unittest.main()
