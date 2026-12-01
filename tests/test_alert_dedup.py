"""An alert already pasted in full once is not pasted again after a failed turn: it comes back as
one compact line with its file path (12-01 the same ~13 KB batch was redelivered seven times).

    python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load


class AlertDedup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.claude_sessions = lambda: []
        self.alerts = self.home / "alerts"
        (self.alerts / "delivered").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, fn, event):
        saved, err = sys.stdin, io.StringIO()
        sys.stdin = io.StringIO(json.dumps({"hook_event_name": event, "session_id": "s"}))
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as e:
                fn()
        finally:
            sys.stdin = saved
        return e.exception.code, err.getvalue()

    def test_a_redelivered_alert_comes_back_compact_not_in_full(self):
        body = "r14 → latency\n" + ("x" * 50 + "\n") * 40 + "MIDDLE-MARKER\n"
        (self.alerts / "1.txt").write_text(body)
        # first delivery: the whole thing, once
        code, out = self.run_hook(self.cs.hook_secretary_watch, "Stop")
        self.assertEqual(code, 2)
        self.assertIn("MIDDLE-MARKER", out)
        # the turn dies on a rate limit; the redelivery must not paste the body again
        self.cs.WATCH_RETRY = 0
        code, out = self.run_hook(self.cs.hook_secretary_watch_failed, "StopFailure")
        self.assertEqual(code, 2)
        self.assertNotIn("MIDDLE-MARKER", out)
        self.assertNotIn("x" * 50, out)
        self.assertIn("r14", out)            # still named, so it is not lost
        self.assertIn(str(self.alerts / "delivered"), out)  # full text is on disk
        # a second failed turn stays compact too
        code, out = self.run_hook(self.cs.hook_secretary_watch_failed, "StopFailure")
        self.assertEqual(code, 2)
        self.assertNotIn("MIDDLE-MARKER", out)
        self.assertIn("r14", out)

    def test_a_new_alert_alongside_a_redelivered_one_is_shown_in_full(self):
        (self.alerts / "1.txt").write_text("r14 → latency\n")
        self.run_hook(self.cs.hook_secretary_watch, "Stop")  # 1.txt delivered in full
        (self.alerts / "2.txt").write_text("r15 → new\n")
        self.cs.WATCH_RETRY = 0
        code, out = self.run_hook(self.cs.hook_secretary_watch_failed, "StopFailure")
        self.assertEqual(code, 2)
        self.assertIn("r15 → new", out)   # the new one, in full
        self.assertIn("r14", out)         # the old one, named only
        self.assertEqual(out.count("r14 → latency"), 1)  # not pasted whole a second time


if __name__ == "__main__":
    unittest.main()
