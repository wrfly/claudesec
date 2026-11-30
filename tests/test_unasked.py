"""A 待问 item doesn't depend on the secretary remembering it. 11-30 17:4x #992 went into 待问 while
the user was answering other items; worker reports pushed it out of mind, the [闲置] nudges let the
secretary pick a 待答 item or a to-do each time, and the user had to ask "992 为什么不问我".

    python3 -m unittest discover -s tests
"""
import argparse
import contextlib
import datetime as dt
import io
import json
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_external_sessions import load

CJK = re.compile(r"[　-〿一-鿿＀-￯]")


class Unasked(unittest.TestCase):
    LANG = "zh"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": self.LANG}))
        self.cs.lang.cache_clear()
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.ensure_reminder_checker = lambda: None
        self.cs.claude_sessions = lambda: [self.session]
        self.cs.secretary_pane = lambda sess: "%0"
        self.session = {"pid": 1, "name": "secretary", "sessionId": "sec", "tmux": "claudesec:@0.%0",
                        "status": "idle", "statusUpdatedAt": time.time() * 1000}
        (self.home / "secretary.session").write_text("sec\n")
        (self.home / "queue.md").write_text(self.cs.queue_template())

    def tearDown(self):
        self.cs.lang.cache_clear()
        self.tmp.cleanup()

    # --- helpers ---

    def queue(self, action, *words, number=None, to=None, note=None, asked=False, later=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cs.cmd_queue(argparse.Namespace(action=action, words=list(words), asked=asked, later=later,
                                                 idea=False, number=number, to=to, note=note))
        return out.getvalue().strip()

    def add(self, text, **kw):
        return int(self.queue("add", text, **kw).lstrip("#"))

    def waited(self, num, minutes):
        """#num went into 待问 this many minutes ago."""
        meta = json.loads((self.home / "queue-meta.json").read_text())
        meta[str(num)]["todo_at"] = (dt.datetime.now().astimezone() - dt.timedelta(minutes=minutes)).isoformat()
        (self.home / "queue-meta.json").write_text(json.dumps(meta))

    def prompt(self, text):
        saved, out = sys.stdin, io.StringIO()
        sys.stdin = io.StringIO(json.dumps({"prompt": text}))
        try:
            with contextlib.redirect_stdout(out):
                self.cs.hook_secretary_prompt()
        finally:
            sys.stdin = saved
        got = out.getvalue().strip()
        return json.loads(got)["hookSpecificOutput"]["additionalContext"] if got else ""

    def worker_says(self):
        return self.prompt('<cross-session-message from="w">TYPE: DONE')

    def nudge(self, minutes):
        self.session.update(status="idle", statusUpdatedAt=(time.time() - minutes * 60) * 1000)
        self.cs.check_idle()
        alerts = sorted((self.home / "alerts").glob("*.txt")) if (self.home / "alerts").exists() else []
        out = [f.read_text() for f in alerts]
        for f in alerts:
            f.unlink()
        return out

    # --- tests ---

    def test_going_into_to_ask_starts_its_wait(self):
        n = self.add("[w] 一")
        meta = json.loads((self.home / "queue-meta.json").read_text())
        self.assertIn("todo_at", meta[str(n)])
        later = self.add("[w] 以后", later=True)
        self.assertNotIn("todo_at", json.loads((self.home / "queue-meta.json").read_text())[str(later)])
        self.queue("move", number=str(later), to="todo")
        self.assertIn("todo_at", json.loads((self.home / "queue-meta.json").read_text())[str(later)])
        self.assertEqual([i[0] for i in self.cs.to_ask()], [n, later])

    def test_the_night_of_11_30_a_worker_report_turn_names_the_unasked_item(self):
        asked = self.add("[a] 另一件", asked=True)
        n = self.add("[faas] SG 36 个未纳管 PSM，2 个要补开 watch？")
        self.waited(n, 20)
        self.assertNotIn("[漏问]", self.worker_says())  # not overdue yet
        self.waited(n, 52)
        note = self.worker_says()
        self.assertIn(f"[漏问] #{n} [faas] SG 36 个未纳管 PSM", note)
        self.assertIn("52 分钟", note)
        self.assertIn(f"「待答」还有 #{asked}", note)  # don't ask over the one being answered...
        self.assertIn("就紧接着问这件", note)        # ...but straight after it
        self.assertNotIn("[漏问]", self.worker_says())  # once per interval, not every turn
        self.assertNotIn("[漏问]", self.prompt("12 A"))
        state = json.loads((self.home / self.cs.OVERDUE_ASKS).read_text())
        state[str(n)]["at"] -= 31 * 60
        (self.home / self.cs.OVERDUE_ASKS).write_text(json.dumps(state))
        self.assertIn(f"[漏问] #{n}", self.worker_says())  # again, half an hour on

    def test_with_nothing_waiting_for_an_answer_it_says_ask_now_and_names_the_longest_waiting(self):
        top = self.add("[w] 重要的")
        old = self.add("[w] 等得久的")
        self.waited(top, 40)
        self.waited(old, 90)
        note = self.worker_says()
        self.assertIn(f"[漏问] #{old}", note)
        self.assertIn("1 小时 30 分", note)
        self.assertIn("现在就用文字问它", note)
        self.assertIn("另有 1 件", note)

    def test_asked_moved_or_dnd_and_it_stops(self):
        n = self.add("[w] 一")
        self.waited(n, 60)
        self.queue("move", number=str(n), to="doing")
        self.assertNotIn("[漏问]", self.worker_says())
        self.queue("move", number=str(n), to="todo")  # put back: its wait starts over
        self.assertNotIn("[漏问]", self.worker_says())
        self.waited(n, 60)
        (self.home / "dnd").write_text("x")
        self.assertNotIn("[漏问]", self.worker_says())
        (self.home / "dnd").unlink()
        self.cs.config = lambda: {**self.cs.DEFAULT_CONFIG, "ask_overdue_minutes": 0}
        self.assertNotIn("[漏问]", self.worker_says())

    def test_answering_one_says_which_to_ask_next(self):
        asked = self.add("[a] 问过的", asked=True)
        n = self.add("[faas] 补开 watch？")
        self.waited(n, 45)
        out = self.queue("move", number=str(asked), to="done", note="用户答：A").splitlines()
        self.assertEqual(out[0], f"#{asked} 待答 → 已处理")
        self.assertTrue(out[1].startswith(f"接着问用户：#{n} [faas] 补开 watch？（待问，已等 45 分钟）"), out)
        self.assertEqual(len(self.queue("move", number=str(n), to="done", note="不用了").splitlines()), 1)  # none left

    def test_a_choice_box_answer_says_which_to_ask_next(self):
        asked = self.add("[a] 开 PR 吗？", asked=True)
        n = self.add("[b] 下一件")
        (self.home / "user-turn").write_text("x")
        q = {"header": f"#{asked}", "question": "开 PR 吗？", "options": [{"label": "开"}, {"label": "不开"}]}
        saved, out = sys.stdin, io.StringIO()
        sys.stdin = io.StringIO(json.dumps({"tool_input": {"questions": [q], "answers": {"开 PR 吗？": "开"}}}))
        try:
            with contextlib.redirect_stdout(out):
                self.cs.hook_secretary_answered()
        finally:
            sys.stdin = saved
        context = json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"接着问用户：#{n} [b] 下一件", context)

    def test_an_idle_nudge_names_the_item_not_a_list_to_pick_from(self):
        top = self.add("[w] 重要的")
        old = self.add("[faas] 等得久的")
        nudge = self.nudge(5)[0]
        self.assertIn(f"这次问：#{top} [w] 重要的", nudge)  # nothing overdue: the top one
        self.waited(old, 75)
        self.queue("add", "[x] 再来一件")  # a new item starts the nudges over
        nudge = self.nudge(5)[0]
        self.assertIn(f"这次问：#{old} [faas] 等得久的（待问，已等 1 小时 15 分）", nudge)

    def test_an_idle_nudge_with_one_waiting_for_an_answer_still_names_the_overdue_one(self):
        asked = self.add("[a] 问过的", asked=True)
        n = self.add("[faas] 等得久的")
        self.waited(n, 75)
        nudge = self.nudge(5)[0]
        self.assertIn(f"「待答」#{asked} [a]", nudge)
        self.assertIn(f"接着问下一件：#{n} [faas] 等得久的", nudge)

    def test_an_idle_nudge_falls_back_to_a_to_do(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_notice(argparse.Namespace(action="add", words=["去 X 窗口说 push"], source="w"))
        self.assertIn("这次提醒待办 #1 [w] 去 X 窗口说 push", self.nudge(5)[0])

    def test_the_panel_shows_how_long_each_has_waited_and_marks_the_overdue(self):
        fresh = self.add("[w] 刚来的")
        late = self.add("[w] 等得久的")
        self.waited(fresh, 12)
        self.waited(late, 130)
        _, blocks = self.cs.queue_blocks(60)
        lines = {b[0][1]: b[1][0] for b in blocks if b[0] and b[0][0] == "q"}
        self.assertEqual(lines[fresh][-1], (self.cs.DIM, "12m"))
        self.assertEqual(lines[late][-1], (self.cs.YELLOW, "2h"))


class UnaskedEnglish(Unasked):
    LANG = "en"

    def test_the_night_of_11_30_a_worker_report_turn_names_the_unasked_item(self):
        n = self.add("[faas] watch the two unmanaged PSMs?")
        self.waited(n, 52)
        note = self.worker_says()
        self.assertIn(f"[unasked] #{n} [faas] watch the two", note)
        self.assertIn("52 min", note)
        self.assertEqual([l for l in note.splitlines() if CJK.search(l)], [])

    def test_with_nothing_waiting_for_an_answer_it_says_ask_now_and_names_the_longest_waiting(self):
        self.skipTest("wording checked in Chinese")

    def test_answering_one_says_which_to_ask_next(self):
        asked = self.add("[a] asked one", asked=True)
        n = self.add("[faas] next one")
        out = self.queue("move", number=str(asked), to="done", note="answered: A").splitlines()
        self.assertTrue(out[1].startswith(f"Ask the user next: #{n} [faas] next one"), out)
        self.assertEqual([l for l in out if CJK.search(l)], [])

    def test_a_choice_box_answer_says_which_to_ask_next(self):
        self.skipTest("wording checked in Chinese")

    def test_an_idle_nudge_names_the_item_not_a_list_to_pick_from(self):
        n = self.add("[w] the one")
        nudge = self.nudge(5)[0]
        self.assertIn(f"Ask this one now: #{n} [w] the one", nudge)
        self.assertEqual([l for l in nudge.splitlines() if CJK.search(l)], [])

    def test_an_idle_nudge_with_one_waiting_for_an_answer_still_names_the_overdue_one(self):
        self.skipTest("wording checked in Chinese")

    def test_an_idle_nudge_falls_back_to_a_to_do(self):
        self.skipTest("wording checked in Chinese")


if __name__ == "__main__":
    unittest.main()
