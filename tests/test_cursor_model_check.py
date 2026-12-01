"""A Cursor model string the agent doesn't take is refused before a worker starts on it (it used to
fall back to GPT-5.6 Sol unnoticed), and `claudesec status` shows the model a Cursor worker's
window says it runs, flagged when it isn't the one asked for.

    python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load

LISTED = {"gemini-4-neon-high": "Gemini 4 Neon High", "gemini-4-neon-xhigh": "Gemini 4 Neon Extra High",
          "gpt-5.6-sol-high": "GPT-5.6 Sol 1M High", "gpt-5.6-sol-medium": "GPT-5.6 Sol 1M"}
GOOD = "gemini-4-neon[context=1m,reasoning_effort=high]"
BAD = "gemini-4-neon[context=1m,effort=high]"


class CursorModelCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.lang.cache_clear()
        self.cs.cursor_models = lambda: LISTED
        self.probed = []

        def probe(model, wait=45):
            self.probed.append(model)
            if model == GOOD:
                return "ok", "Gemini 4 Neon 1M High"
            return "refused", f"Cannot use this model: {model}"

        self.cs.cursor_probe = probe
        self.cs.time.sleep = lambda s: None
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def tearDown(self):
        self.cs.lang.cache_clear()
        self.tmp.cleanup()

    def test_a_listed_id_passes_without_trying_it(self):
        self.assertIsNone(self.cs.cursor_model_problem("gemini-4-neon-high"))
        self.assertEqual(self.probed, [])

    def test_a_parameterized_string_the_agent_takes_passes_and_is_remembered(self):
        self.assertIsNone(self.cs.cursor_model_problem(GOOD))
        self.assertIsNone(self.cs.cursor_model_problem(GOOD))
        self.assertEqual(self.probed, [GOOD])  # the second time from cursor-model-probes.json

    def test_a_refused_string_is_tried_twice_then_refused_with_the_closest_ids(self):
        self.cs.cursor_model_problem(GOOD)  # known good: offered as the example
        problem = self.cs.cursor_model_problem(BAD)
        self.assertEqual(self.probed.count(BAD), 2)
        self.assertIn(BAD, problem)
        self.assertIn("gemini-4-neon-high", problem)
        self.assertIn(GOOD, problem)
        self.assertIn("gpt-5.6-sol-high", problem)  # what it would have run instead

    def test_an_unlisted_plain_id_is_refused(self):
        problem = self.cs.cursor_model_problem("gemini-4-neo-high")
        self.assertIn("gemini-4-neon-high", problem)

    def test_unknown_when_it_cant_be_told(self):
        self.cs.cursor_probe = lambda model, wait=45: ("unknown", "no answer within 45s")
        self.assertIsNone(self.cs.cursor_model_problem(BAD))
        self.cs.cursor_models = lambda: {}
        self.assertIsNone(self.cs.cursor_model_problem("anything"))

    def test_preflight_refuses_the_start(self):
        cursor = self.cs.agent_named("cursor")
        with self.assertRaises(SystemExit) as e:
            cursor.preflight(BAD)
        self.assertIn("Closest IDs", str(e.exception.code))
        cursor.preflight("gemini-4-neon-high")  # no exit

    def test_the_bottom_bar_is_read(self):
        read = self.cs.unstubbed["cursor_running_model"]  # load() stubs it for the other tests
        self.cs.pane_text = lambda target, suggestion="mark": (
            "    Waited for shell\n ⠰⠰ Waiting  39.47k tokens\n"
            "  → Add a follow-up                                  ctrl+c to stop\n  1 task\n"
            "  Gemini 4 Neon 300K High · MAX · 57.9% · 1 file edited          Run Everything\n"
            "  /data00/home/shaun.fu/projects/alert-refactor\n")
        self.assertEqual(read("@1"), "Gemini 4 Neon 300K High")
        self.cs.pane_text = lambda target, suggestion="mark": "  Cursor Agent\n  loading · please wait\n"
        self.assertIsNone(read("@1"))  # no prompt line yet: nothing to read
        self.assertIsNone(read(None))

    def test_status_flags_a_worker_on_another_model(self):
        self.cs.cursor_running_model = lambda window: {"@1": "GPT-5.6 Sol 1M High",
                                                       "@2": "Gemini 4 Neon 300K High"}[window]
        self.cs.alive_windows = lambda: {"@1", "@2"}
        self.cs.worker_usage = lambda workers: {n: None for n in workers}
        self.cs.worker_moneys = lambda workers: {n: "-" for n in workers}
        self.cs.to_wrap_up = lambda workers: set()
        workers = {"wrong": {"agent": "cursor", "status": "PROGRESS", "window": "@1", "model": BAD, "task": "t"},
                   "right": {"agent": "cursor", "status": "PROGRESS", "window": "@2",
                             "model": "gemini-4-neon-high", "task": "t"}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cs.print_workers(None, workers)
        text = out.getvalue()
        self.assertIn("⚠ GPT-5.6 Sol 1M High", text)
        self.assertIn(f"wrong was asked to run {BAD}", text)
        self.assertIn("Gemini 4 Neon 300K High", text)
        self.assertNotIn("right was asked", text)

    def test_matching(self):
        m = self.cs.cursor_model_matches
        self.assertTrue(m("gemini-4-neon-high", "Gemini 4 Neon 300K High"))
        self.assertFalse(m("gemini-4-neon-high", "Gemini 4 Neon 300K Extra High"))
        self.assertTrue(m("gpt-5.6-sol-medium", "GPT-5.6 Sol 1M"))
        self.assertFalse(m("gemini-4-neon-high", "GPT-5.6 Sol 1M High"))
        self.cs.cursor_model_problem(GOOD)  # its display name is known now
        self.assertTrue(m(GOOD, "Gemini 4 Neon 1M High"))
        self.assertFalse(m(GOOD, "GPT-5.6 Sol 1M High"))
        # nothing known of it: the family must match
        self.assertFalse(m(BAD, "GPT-5.6 Sol 1M High"))
        self.assertTrue(m("gemini-4-neon[context=300k,reasoning_effort=low]", "Gemini 4 Neon 300K Low"))


if __name__ == "__main__":
    unittest.main()
