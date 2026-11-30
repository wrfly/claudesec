"""Copied secretary settings must not consume the real secretary's state or alerts."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_external_sessions import load


class SecretaryHookGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w": {"status": "NEED_DECISION", "pending_ask": "which?"}}}))
        (self.home / self.cs.PROGRESS_INBOX).write_text(json.dumps({"name": "w", "text": "TYPE: PROGRESS"}) + "\n")
        for filename in ("secretary.session", self.cs.USER_TURN, self.cs.IDLE_NUDGES, "user-seen.date"):
            (self.home / filename).write_text("original\n")
        (self.home / "alerts" / "delivered").mkdir(parents=True)
        (self.home / "alerts" / "pending.txt").write_text("keep pending\n")
        (self.home / "alerts" / "delivered" / "old.txt").write_text("keep delivered\n")
        (self.home / "alerts" / "inflight.json").write_text('["old.txt"]')
        self.cs.in_secretary_pane = lambda sess: False
        self.cs.ensure_reminder_checker = mock.Mock(return_value=None)
        self.cs.watch_secretary_alerts = mock.Mock()

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self):
        return {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}

    def test_every_secretary_hook_ignores_foreign_panes_before_reading_or_changing_state(self):
        hooks = ["session_start", "watch", "watch_failed", "prompt", "stop", "send", "ask", "answered"]
        before = self.snapshot()
        for name in hooks:
            with self.subTest(hook=name), \
                    mock.patch.object(self.cs, "hook_input", side_effect=AssertionError("foreign hook input")), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                getattr(self.cs, "hook_secretary_" + name)()
                self.assertEqual(out.getvalue(), "")
                self.assertEqual(self.snapshot(), before)
        self.cs.ensure_reminder_checker.assert_not_called()
        self.cs.watch_secretary_alerts.assert_not_called()

    def test_the_real_pane_can_still_run_watch_and_stop_hooks(self):
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.claude_sessions = lambda: []
        with mock.patch.object(sys, "stdin", io.StringIO('{"session_id":"s"}')):
            self.cs.hook_secretary_watch()
        self.cs.watch_secretary_alerts.assert_called_once()
        self.cs.hook_secretary_stop()
        self.assertFalse((self.home / self.cs.USER_TURN).exists())


if __name__ == "__main__":
    unittest.main()
