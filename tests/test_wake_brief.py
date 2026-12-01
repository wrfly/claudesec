"""Shelving with --handoff writes a brief on disk; wake --brief starts a fresh conversation from
it instead of resuming the old (possibly hundreds of thousands of tokens) transcript.

    python3 -m unittest discover -s tests
"""
import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_external_sessions import load


class Stop(Exception):
    pass


class WakeBrief(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "state"
        self.home.mkdir()
        self.cs = load(self.home)
        self.cs.claude_dir = lambda: self.root / "claude"
        self.dir = self.root / "work"
        self.dir.mkdir()
        self.workers = {"w1": {"status": "DONE", "dir": str(self.dir), "session": "sid-1",
                               "task": "do the thing", "window": None}}
        self.save()
        self.cs.live_holder = lambda sid: None
        self.cs.worker_busy = lambda name, w: False
        self.cs.refuse_if_leftovers = lambda name, w: None
        self.transcript("sid-1", self.dir)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def tearDown(self):
        self.tmp.cleanup()

    def save(self):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": self.workers}))

    def transcript(self, sid, cwd):
        d = self.cs.claude_project(cwd)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{sid}.jsonl").write_text(json.dumps({"type": "user", "cwd": str(cwd)}) + "\n")

    def drop_old_transcript(self):
        for p in (self.root / "claude").rglob("sid-1.jsonl"):
            p.unlink()

    def shelve(self, handoff=True):
        return self.cs.cmd_shelve(argparse.Namespace(name="w1", note=None, force=False, by="exit",
                                                     handoff=handoff, as_name=None, place=None))

    def test_shelve_handoff_writes_a_brief_and_records_it(self):
        self.shelve()
        brief = self.home / "briefs" / "w1.md"
        self.assertTrue(brief.exists())
        self.assertIn("do the thing", brief.read_text())
        self.assertEqual(self.cs.read_registry()[1]["w1"]["handoff"], str(brief))

    def test_shelve_without_handoff_writes_no_brief(self):
        self.shelve(handoff=False)
        self.assertFalse((self.home / "briefs" / "w1.md").exists())

    def test_wake_brief_starts_fresh_from_the_file_even_with_no_old_transcript(self):
        self.shelve()
        self.drop_old_transcript()  # the old conversation is gone; --brief must still work
        brief = self.home / "briefs" / "w1.md"
        brief.write_text("## handoff\nfinish the report for MR !832\n")
        seen = {}

        def capture(name, cfg, initial, cwd, **kw):
            seen["initial"] = initial
            raise Stop()

        self.cs.prepare_worker = capture
        with self.assertRaises(Stop):
            self.cs.cmd_wake(argparse.Namespace(name="w1", model=None, dir=None, quiet=True,
                                                brief=str(brief), effort=None))
        self.assertIn("finish the report for MR !832", seen["initial"])
        self.assertIn("新会话", seen["initial"])  # says it is a fresh, not a resumed, conversation

    def test_wake_brief_keeps_the_instruction_on_stdin(self):
        """2026-12-01: `wake NAME --brief <<EOF ... EOF` dropped the heredoc; the worker got only
        the handoff summary and redid (or idled on) its old task."""
        self.shelve()
        brief = self.home / "briefs" / "w1.md"
        brief.write_text("## handoff\nold task: finish the report\n")
        seen = {}

        def capture(name, cfg, initial, cwd, **kw):
            seen["initial"] = initial
            raise Stop()

        self.cs.prepare_worker = capture
        self.cs.stdin_text = lambda wait=1.0: "fix the cursor model check instead"
        with self.assertRaises(Stop):
            self.cs.cmd_wake(argparse.Namespace(name="w1", model=None, dir=None, brief=str(brief), effort=None))
        text = seen["initial"]
        self.assertIn("old task: finish the report", text)
        self.assertIn("fix the cursor model check instead", text)
        self.assertIn("新指令", text)
        self.assertLess(text.index("old task"), text.index("fix the cursor model check"))  # after the summary

    def test_wake_brief_default_builds_a_brief_from_disk_on_demand(self):
        self.shelve(handoff=False)  # no brief written at shelve
        self.drop_old_transcript()
        self.assertFalse((self.home / "briefs" / "w1.md").exists())
        seen = {}

        def capture(name, cfg, initial, cwd, **kw):
            seen["initial"] = initial
            raise Stop()

        self.cs.prepare_worker = capture
        with self.assertRaises(Stop):
            self.cs.cmd_wake(argparse.Namespace(name="w1", model=None, dir=None, quiet=True,
                                                brief="", effort=None))
        self.assertTrue((self.home / "briefs" / "w1.md").exists())  # built now
        self.assertIn("do the thing", seen["initial"])

    def test_plain_wake_without_the_old_transcript_is_refused(self):
        self.shelve()
        self.drop_old_transcript()
        with self.assertRaises(SystemExit) as e:
            self.cs.cmd_wake(argparse.Namespace(name="w1", model=None, dir=None, quiet=True,
                                                brief=None, effort=None))
        self.assertIn("can't be resumed", str(e.exception.code))
        self.assertIn("--brief", str(e.exception.code))

    def test_confirm_fresh_waits_for_a_new_session_id(self):
        self.cs.pane_text = lambda pane, suggestion="": ""
        self.workers["w1"]["session"] = "sid-new"
        self.save()
        with mock.patch.object(self.cs.time, "sleep"):
            verdict, _screen, sid = self.cs.confirm_fresh("w1", "%1", self.dir, "sid-old")
        self.assertEqual((verdict, sid), ("ok", "sid-new"))


if __name__ == "__main__":
    unittest.main()
