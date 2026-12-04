"""A secretary running Claude Code through ttadk (`secretary_agent: "ttadk"`): the launcher argv
(`ttadk claude -m MODEL --skip-check --`), model resolution, resume, and that it stays on the
Claude Code side (worker.md, SendMessage, `report` refused for DONE) while agy stays off it.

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


class TtadkSecretary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "state"
        self.home.mkdir()
        self.saved_env = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "CLAUDESEC_SECRETARY_AGENT")}
        for k in self.saved_env:
            os.environ.pop(k, None)
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "claude")
        self.cs = load(self.home)
        self.cs.fresh_prompt = lambda: []
        self.cs.has_session = lambda name: True
        self.cs.secretary_pane = lambda sess: "%286"
        self.cs.secretary_runs_claudesec = lambda sess, pane: True
        self.cs.arrange_dashboard = lambda sess: None
        self.cs.extended_keys = lambda: None
        self.cs.claude_sessions = lambda: []
        self.cs.current_run = lambda: None
        self.cs.process_stat = lambda pid: None
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.detach = lambda job: None
        self.cs.memory_settings = lambda d: {}
        self.calls = []
        self.cs.tmux = lambda *a, check=True: (self.calls.append(a), "")[1]
        self.config()

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def config(self, **cfg):
        conf = {"language": "en", "ttadk_pool": False, **cfg}
        (self.home / "config.json").write_text(json.dumps(conf))
        return self.cs.config()

    def secretary_argv(self, cli_extra=None, sessions=()):
        started = []

        class Child:
            def __init__(self, argv, **kw):
                started.append(argv)

            def wait(self):
                return 0

        where = lambda name: "/x/ttadk" if name == "ttadk" else "/x/claude"
        ns = argparse.Namespace(new=False, wait_pid=None, claude_extra=cli_extra or [], secretary_agent=None)
        with mock.patch.object(self.cs.subprocess, "Popen", Child), \
                mock.patch.object(self.cs.shutil, "which", where), \
                mock.patch.object(self.cs.signal, "signal", lambda *a: None), \
                mock.patch.object(self.cs.os, "chdir", lambda d: None), \
                mock.patch.object(self.cs, "claude_sessions", lambda: list(sessions)), \
                mock.patch.dict(os.environ, {"TMUX_PANE": ""}):
            self.cs.cmd_run(ns)
        return started[0]

    def resume_transcript(self, sid):
        proj = self.cs.claude_project(self.home.resolve())
        proj.mkdir(parents=True, exist_ok=True)
        (proj / f"{sid}.jsonl").write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
        (self.home / "secretary.session").write_text(sid + "\n")

    def test_secretary_agent_accepts_ttadk(self):
        self.assertIn("ttadk", self.cs.SECRETARY_AGENTS)
        self.config(secretary_agent="ttadk")
        self.assertEqual(self.cs.secretary_agent(), "ttadk")
        self.assertEqual(self.cs.secretary_agent(override="claude"), "claude")
        self.config(secretary_agent="claude")
        self.assertEqual(self.cs.secretary_agent(), "claude")
        os.environ["CLAUDESEC_SECRETARY_AGENT"] = "ttadk"
        self.assertEqual(self.cs.secretary_agent(), "ttadk")
        with self.assertRaises(SystemExit) as cm:
            self.cs.secretary_agent(override="nope")
        self.assertIn("unsupported secretary_agent", str(cm.exception))

    def test_ttadk_secretary_model_falls_back(self):
        cfg = self.config(secretary_agent="ttadk")
        self.assertEqual(self.cs.ttadk_secretary_model(cfg), "gemini-4-neon")
        cfg = self.config(secretary_agent="ttadk", secretary_model="gemini-4-neon-high")
        self.assertEqual(self.cs.ttadk_secretary_model(cfg), "gemini-4-neon-high")
        cfg = self.config(secretary_agent="ttadk", secretary_model="gemini-4-neon-high",
                          ttadk_secretary_model="gemini-4-hydrogen")
        self.assertEqual(self.cs.ttadk_secretary_model(cfg), "gemini-4-hydrogen")

    def test_ttadk_secretary_launcher_and_claude_arguments(self):
        self.config(secretary_agent="ttadk", claude_args=["--dangerously-skip-permissions"])
        argv = self.secretary_argv()
        self.assertEqual(argv[:6], ["ttadk", "claude", "-m", "gemini-4-neon", "--skip-check", "--"], argv)
        self.assertNotIn("--model", argv)  # the model went to ttadk, not to claude
        self.assertEqual(argv[argv.index("-n") + 1], "secretary")
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertIn("--settings", argv)
        self.assertEqual(argv[argv.index("--settings") + 1], str(self.home / "secretary-settings.json"))
        self.assertIn("--append-system-prompt-file", argv)
        self.assertIn("Bash(claudesec *)", argv)
        self.assertEqual(argv.index("-n"), 6)  # every claude argument follows the launcher's `--`

    def test_ttadk_secretary_resume_comes_after_the_separator(self):
        self.config(secretary_agent="ttadk")
        self.resume_transcript("sec-ttadk")
        argv = self.secretary_argv(cli_extra=["--verbose"])
        self.assertEqual(argv[:6], ["ttadk", "claude", "-m", "gemini-4-neon", "--skip-check", "--"])
        self.assertEqual(argv[-3:], ["--resume", "sec-ttadk", "--verbose"])
        self.assertGreater(argv.index("--resume"), argv.index("--"))

    def test_resume_follows_the_agent_override_not_the_config(self):
        self.config(secretary_agent="agy")  # an override to a Claude Code agent reads Claude transcripts
        self.resume_transcript("sec-claude")
        self.assertEqual(self.cs.secretary_resume_id("secretary", "ttadk"), ("sec-claude", None))

    def test_ttadk_secretary_keeps_worker_rules_and_sendmessage(self):
        cfg = self.config(secretary_agent="ttadk")
        self.assertTrue(self.cs.secretary_is_claude_code(cfg))
        d = self.cs.prepare_worker("w", cfg, "task", str(self.home), agent=self.cs.AGENTS["claude"])
        prompt = (d / "prompt.md").read_text()
        self.assertIn('SendMessage(to: "secretary"', prompt)
        self.assertNotIn("用 shell 执行下面的命令汇报", prompt)  # that is worker-external.md's way

        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w": {"status": "PROGRESS", "agent": "claude", "model": "claude-opus-5-5",
                  "session": "s", "dir": "/tmp", "task": "t", "window": "%1"},
        }}))
        old_in = os.sys.stdin
        os.sys.stdin = io.StringIO("TYPE: DONE\nDID: x\nRESULT: y\nDECISIONS: none\n")
        try:
            with self.assertRaises(SystemExit) as cm:
                self.cs.cmd_report(argparse.Namespace(name="w"))
            self.assertIn("SendMessage", str(cm.exception))
            with self.assertRaises(SystemExit) as cm:
                self.cs.cmd_send(argparse.Namespace(name="w"))
            self.assertIn("use SendMessage", str(cm.exception))
        finally:
            os.sys.stdin = old_in

    def test_agy_stays_the_only_non_claude_code_secretary(self):
        cfg = self.config(secretary_agent="claude")
        self.assertTrue(self.cs.secretary_is_claude_code(cfg))
        cfg = self.config(secretary_agent="ttadk")
        self.assertTrue(self.cs.secretary_is_claude_code(cfg))
        cfg = self.config(secretary_agent="agy")
        self.assertFalse(self.cs.secretary_is_claude_code(cfg))
        body = (self.home / "secretary-prompt.md")
        self.cs.secretary_prompt(agent="agy")
        self.assertIn("Antigravity CLI（agy）秘书模式说明", body.read_text())
        self.cs.secretary_prompt(agent="ttadk")
        self.assertNotIn("Antigravity CLI（agy）秘书模式说明", body.read_text())

    def test_secretary_agent_override_reaches_the_respawned_run(self):
        self.config(secretary_agent="claude")
        out = io.StringIO()
        with mock.patch("sys.argv", ["claudesec", "start", "--restart", "-d", "--secretary-agent", "ttadk"]), \
                contextlib.redirect_stdout(out):
            self.cs.main()
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertIn(" run --replace --secretary-agent ttadk", respawn[-1], respawn)


if __name__ == "__main__":
    unittest.main()
