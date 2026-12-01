"""A long external report reaches the secretary as a short gist plus a path, not as thousands of
tokens of tables; and a "no new changes" DONE after an earlier final report does not wake it again.

    python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

from test_external_sessions import load


class ReportDigest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "cur": {"status": "STARTING", "dir": "/tmp", "task": "t", "agent": "cursor", "window": "@2"}}}))
        self.alerts = []
        self.cs.raise_alert = self.alerts.append
        self.cs.secretary_alive = lambda: True

    def tearDown(self):
        self.tmp.cleanup()

    def report(self, text):
        out, saved = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(text)
        try:
            with contextlib.redirect_stdout(out):
                self.cs.cmd_report(types.SimpleNamespace(name="cur"))
        finally:
            sys.stdin = saved
        return out.getvalue()

    def test_a_long_report_goes_to_a_file_and_only_a_gist_to_the_alert(self):
        body = "TYPE: DONE\nDID: reviewed MR !832\nRESULT:\n" + ("row | detail | 12345\n" * 400) + \
               "MIDDLE-MARKER-SHOULD-NOT-TRAVEL\nTODO: merge it\n"
        self.assertGreater(len(body), self.cs.REPORT_INLINE_MAX)
        self.report(body)
        self.assertEqual(len(self.alerts), 1)
        alert = self.alerts[0]
        self.assertIn("reviewed MR !832", alert)
        self.assertIn("TODO: merge it", alert)
        self.assertNotIn("MIDDLE-MARKER-SHOULD-NOT-TRAVEL", alert)  # the bulk stayed on disk
        files = list((self.home / "reports").glob("cur-report-*.md"))
        self.assertEqual(len(files), 1)
        self.assertIn("MIDDLE-MARKER-SHOULD-NOT-TRAVEL", files[0].read_text())

    def test_a_short_report_is_delivered_whole(self):
        body = "TYPE: DONE\nDID: small\nRESULT: ok\nDECISIONS: none\n"
        self.report(body)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("RESULT: ok", self.alerts[0])

    def test_a_long_need_decision_keeps_its_ask_whole(self):
        ask = "ASK: which tier?\n1) T1 (cheap)\n2) T2 (safer, recommended)\n" + ("- option detail\n" * 300)
        body = "TYPE: NEED_DECISION\nDID: blocked on a choice\n" + ask
        self.report(body)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("which tier?", self.alerts[0])
        self.assertIn("T2 (safer, recommended)", self.alerts[0])  # the decision's options are whole

    def test_a_no_new_done_after_a_final_report_does_not_wake_again(self):
        self.report("TYPE: DONE\nDID: fixed the queue\nRESULT: shipped MR !834\nDECISIONS: none\n")
        self.assertEqual(len(self.alerts), 1)
        out = self.report("TYPE: DONE\nDID: 确认后台任务均已结束，无新增变更\nRESULT: 已包含在 MR !834\nDECISIONS: none\n")
        self.assertEqual(len(self.alerts), 1)  # not woken a second time
        self.assertIn("not woken", out)
        # both reports are still on disk for the secretary
        self.assertEqual(sum(1 for h, _ in self.cs.read_log("cur") if h.endswith("worker→secretary")), 2)

    def test_the_first_no_new_done_is_still_delivered(self):
        self.report("TYPE: DONE\nDID: nothing changed, 无新增变更\nRESULT: ok\nDECISIONS: none\n")
        self.assertEqual(len(self.alerts), 1)  # no earlier final to repeat, so it must be delivered


if __name__ == "__main__":
    unittest.main()
