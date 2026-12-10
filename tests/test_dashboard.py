"""The queue and progress panes beside the secretary (layout, line breaking, scrolling) and
the decision queue's item numbers.

    python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from test_external_sessions import BIN, load

QUEUE = """# 决策队列

## 待问（按优先级）

- #12 [web] landing-private 提交开 PR？A 现在提交（推荐）/B 等闲鱼链接一起。（中）
1. [web] 上游「Claude Max (local)」(id local-check-claude)，默认组和 test 组各分 50%，要不要删？（低，可选）
- #3 [sshpw] PermitRootLogin 现为 yes，要不要改？（高）
0d. [telegram] 接 Telegram，用户说以后再聊。

## 已问未答

- #9 [projmerge] {asked} 已问：接管原生 claude 到什么程度：A/B/C。

## 已处理

- #14 [old] 早就定了。
- [older] 更早，没编号。
"""


def plain(segs):
    return "".join(text for _, text in segs)


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": getattr(self, "LANG", "zh")}))
        self.calls = []
        self.cs.tmux = self.fake_tmux
        self.window_width = 126
        self.window_height = 37
        self.pane_options = {}
        self.panes = [("%1", "secretary", "0")]

    def tearDown(self):
        self.tmp.cleanup()

    def fake_tmux(self, *args, check=True):
        self.calls.append(args)
        if args[0] == "list-panes":  # a pane is (id, role, index[, start command[, layout stamp]])
            return "".join(f"{p[0]}|{p[1]}|{p[2]}|{p[3] if len(p) > 3 else ''}\n" for p in self.panes)
        if args[0] == "set-option" and "-p" in args and "-t" in args:
            target = args[args.index("-t") + 1]
            self.pane_options[(target, args[-2])] = args[-1]
            return ""
        if args[0] == "show-options":
            target = args[args.index("-t") + 1]
            opt = args[-1]
            if (target, opt) in self.pane_options:
                return self.pane_options[(target, opt)] + "\n"
            if opt == "@claudesec-dash-focus":
                return "\n"
            pane = next(p for p in self.panes if p[0] == target)
            return (pane[4] if len(pane) > 4 else "") + "\n"
        if args[0] == "display":
            if "#{window_height}" in args:
                return f"{self.window_height}\n"
            return f"{self.window_width}\n"
        if args[0] == "split-window":
            return f"%{len(self.calls) + 10}\n"
        if args[0] == "list-windows":
            return "@1\n@2\n"
        return ""

    def roles_made(self):
        return [a[a.index("@claudesec-role") + 1] for a in self.calls
                if a[0] == "set-option" and "@claudesec-role" in a and a[a.index("-t") + 1] != "%1"]

    # ---- layout

    def test_four_panes_whenever_the_window_is_wide_enough(self):
        for cols in (110, 126, 200):
            self.calls, self.window_width = [], cols
            self.cs.arrange_dashboard("claudesec")
            self.assertEqual(self.roles_made(), ["notices", "queue", "status", "reminders"], cols)
        splits = [a for a in self.calls if a[0] == "split-window"]
        self.assertEqual([a[a.index("-l") + 1] for a in splits], ["36%", "75%", "66%", "50%"])  # quarters
        self.assertNotIn("-b", splits[0])  # right of the secretary

    def test_the_column_goes_left_when_configured(self):
        (self.home / "config.json").write_text(json.dumps({"language": getattr(self, "LANG", "zh"),
                                                            "dashboard_side": "left"}))
        self.cs.arrange_dashboard("claudesec")
        self.assertIn("-b", [a for a in self.calls if a[0] == "split-window"][0])

    def test_panes_from_before_become_the_four(self):
        self.panes += [("%5", "queue", "1"), ("%6", "status", "2")]
        self.cs.arrange_dashboard("claudesec")
        self.assertIn(("kill-pane", "-t", "%5"), self.calls)
        self.assertEqual(self.roles_made(), ["notices", "queue", "status", "reminders"])

    def test_none_in_a_narrow_window(self):
        self.window_width = 109
        self.cs.arrange_dashboard("claudesec")
        self.assertFalse([a for a in self.calls if a[0] == "split-window"])

    def test_the_old_combined_pane_is_replaced(self):
        self.panes.append(("%5", "both", "1"))
        self.cs.arrange_dashboard("claudesec")
        self.assertIn(("kill-pane", "-t", "%5"), self.calls)
        self.assertEqual(self.roles_made(), ["notices", "queue", "status", "reminders"])

    def current(self, *roles):
        layout = self.cs.dash_layout(self.cs.config())
        return [(f"%{5 + i}", role, str(1 + i), f"claudesec dashboard show {role}", layout)
                for i, role in enumerate(roles)]

    def test_nothing_changes_when_all_panes_are_there(self):
        self.panes += self.current("notices", "queue", "status", "reminders")
        self.cs.arrange_dashboard("claudesec")
        self.assertFalse([a for a in self.calls if a[0] in ("kill-pane", "split-window")])

    def test_panes_an_older_version_laid_out_are_rebuilt(self):
        # the right roles, but no layout stamp: built before panes carried one
        self.panes += [(p, role, i, cmd) for p, role, i, cmd, _ in self.current("notices", "queue", "status", "reminders")]
        self.cs.arrange_dashboard("claudesec")
        self.assertEqual([a[2] for a in self.calls if a[0] == "kill-pane"], ["%5", "%6", "%7", "%8"])
        self.assertEqual(self.roles_made(), ["notices", "queue", "status", "reminders"])
        stamps = [a for a in self.calls if a[0] == "set-option" and "@claudesec-layout" in a]
        self.assertEqual(len(stamps), 4)

    def test_an_unmarked_dashboard_pane_is_still_one(self):
        # what the user hit: a lone `dashboard show queue` pane without its role mark survived
        # `dashboard off` and sat next to the new column after `on`
        self.panes.append(("%9", "", "1", "CLAUDESEC_HOME=/h /x/bin/claudesec dashboard show queue"))
        self.assertEqual(self.cs.secretary_pane("claudesec"), "%1")
        (self.home / "config.json").write_text(json.dumps({"language": "zh", "dashboard": False}))
        self.cs.arrange_dashboard("claudesec")
        self.assertEqual([a[2] for a in self.calls if a[0] == "kill-pane"], ["%9"])
        self.assertFalse([a for a in self.calls if a[0] == "split-window"])

    def test_an_unmarked_dashboard_pane_is_not_taken_for_the_secretary(self):
        self.panes = [("%9", "", "0", "claudesec dashboard show queue"), ("%1", "", "1", "claudesec run")]
        self.assertEqual(self.cs.secretary_pane("claudesec"), "%1")

    def test_short_model_names(self):
        self.assertEqual(self.cs.short_model("claude-opus-5-5"), "opus-5-5")
        self.assertEqual(self.cs.short_model("gpt-5.6-sol-high"), "5.6-sol-high")
        self.assertEqual(self.cs.short_model("gpt-5.6-sol[context=1m,reasoning=high,fast=false]"), "5.6-sol 1m")
        self.assertEqual(self.cs.short_model(None), "")

    def test_status_line_gives_up_tokens_then_model_before_the_name_and_status(self):
        args = (False, "plan-scale", "!", "卡住了", "", "等用户定 v1 去掉 runEvery", " 1m", "357M", "opus-5-5", (10, 6, 4, 8))
        wide = plain(self.cs.status_line(80, *args))
        self.assertIn("(等用户定 v1 去掉 runEvery)", wide)
        self.assertTrue(wide.rstrip().endswith("357M  opus-5-5"), wide)
        mid = plain(self.cs.status_line(52, *args))
        self.assertNotIn("357M", mid)
        self.assertIn("opus-5-5", mid)
        narrow = plain(self.cs.status_line(30, *args))
        self.assertIn("plan-scale", narrow)
        self.assertIn("卡住了", narrow)
        for line in (wide, mid, narrow):
            self.assertLessEqual(self.cs.width(line), 80)

    # ---- line breaking

    def test_wrap_keeps_latin_words_whole(self):
        text = "上游「Claude Max (local)」(id local-check-claude)，默认组和 test 组各分 50%"
        for cols in (22, 24, 30):
            lines = [plain(l) for l in self.cs.wrap([("", text)], cols)]
            for word in ("Claude", "(local)」(id", "local-check-claude)，", "test", "50%"):
                self.assertTrue(any(word in l for l in lines), (cols, word, lines))
            self.assertTrue(all(self.cs.width(l) <= cols for l in lines), lines)

    def test_wrap_keeps_closing_marks_off_a_line_start(self):
        for cols in range(6, 30):
            lines = [plain(l) for l in self.cs.wrap([("", "要不要删，现在就删。好的（低）")], cols)]
            self.assertFalse([l for l in lines[1:] if l and l[0] in "，。）"], (cols, lines))
            self.assertFalse([l for l in lines if l[-1:] == "（"], (cols, lines))

    def test_wrap_cuts_a_word_longer_than_a_line(self):
        lines = [plain(l) for l in self.cs.wrap([("", "x " + "a" * 25)], 10, 8)]
        self.assertEqual(lines, ["x", "aaaaaaaa", "aaaaaaaa", "aaaaaaaa", "a"])

    # ---- the queue pane

    def write_queue(self):
        asked = (dt.date.today() - dt.timedelta(days=2)).isoformat()
        (self.home / "queue.md").write_text(QUEUE.replace("{asked}", asked))

    def test_queue_items_with_any_numbering(self):
        self.write_queue()
        items = self.cs.queue_items((self.home / "queue.md").read_text())
        self.assertEqual([(s, n, tag) for s, n, tag, _, _ in items],
                         [("todo", 12, "web"), ("todo", None, "web"), ("todo", 3, "sshpw"),
                          ("todo", None, "telegram"), ("doing", 9, "projmerge")])
        self.assertEqual([note for *_, note in items][:4], ["中", "低，可选", "高", None])
        self.assertTrue(items[0][3].startswith("landing-private"))
        self.assertTrue(items[0][3].endswith("等闲鱼链接一起。"))

    def test_queue_pane_folded_and_unfolded(self):
        self.write_queue()
        title, blocks = self.cs.queue_blocks(40)
        self.assertIn("待问 4  待答 1", plain(title))
        self.assertEqual(self.cs.width(plain(title)), 40)
        body, keys = self.cs.unfold(blocks, set())
        text = [plain(l) for l in body]
        items = [l for l in body if l and re.fullmatch(r" *(\d+|·)", l[0][1])]
        self.assertEqual([l[0][1] for l in items], ["12", " ·", " 3", " ·", " 9"])  # numbers line up
        self.assertEqual(len(text), 5 + 3)  # one line an item, two headings, a blank line between
        self.assertTrue(all(self.cs.width(l) <= 40 for l in text), text)
        self.assertFalse([l for l in text if "早就定了" in l])
        Y, R, D, B = self.cs.YELLOW, self.cs.RED, self.cs.DIM, self.cs.BOLD
        self.assertEqual([l[0][0] for l in items], [f"{B};{Y}", f"{B};{D}", f"{B};{R}", B, f"{B};{D}"])
        every = {k for k in keys if k}
        full = [plain(l) for l in self.cs.unfold(blocks, every)[0]]
        self.assertGreater(len(full), len(text))
        self.assertTrue(all(self.cs.width(l) <= 40 for l in full), full)
        self.assertTrue(any(l.endswith("（2 天前问的）") for l in full), full)
        self.assertTrue(any(l.endswith("（低，可选）") for l in full), full)

    # ---- item numbers

    def queue(self, action, *words, asked=False, later=False, to=None, note=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cs.cmd_queue(SimpleNamespace(action=action, words=list(words), asked=asked, later=later,
                                              number=words[0] if words else None, to=to, note=note))
        return out.getvalue().strip()

    def numbers(self):
        return [(s, n) for s, n, *_ in self.cs.queue_items((self.home / "queue.md").read_text())]

    def test_number_gives_open_items_one_past_any_in_the_file(self):
        self.write_queue()
        out = self.queue("number")
        self.assertEqual([l.split()[1] for l in out.splitlines()], ["#15", "#16"])
        self.assertEqual(self.numbers(), [("todo", 12), ("todo", 15), ("todo", 3), ("todo", 16), ("doing", 9)])
        text = (self.home / "queue.md").read_text()
        self.assertIn("- #16 [telegram] 接 Telegram", text)
        self.assertIn("- [older] 更早，没编号。", text)  # 已处理 is left as it is
        self.assertEqual(self.queue("number"), "未定的条目都有编号了")
        self.assertEqual((self.home / "queue.md").read_text(), text)

    def test_add_never_hands_out_a_number_twice(self):
        self.write_queue()
        self.assertEqual(self.queue("add", "[web]", "再问一件（低）"), "#15")
        self.assertEqual(self.numbers()[-2:], [("todo", 15), ("doing", 9)])  # end of 待问
        # the item is dealt with and 已处理 cleared out: its number still isn't reused
        path = self.home / "queue.md"
        path.write_text(path.read_text().split("## 已处理")[0].replace("- #15 [web] 再问一件（低）\n", ""))
        self.assertEqual(self.queue("add", "下一件"), "#16")

    def test_add_to_a_new_queue(self):
        self.assertEqual(self.queue("add", "[a] 第一件"), "#1")
        self.assertEqual(self.queue("add", "[b] 问过了", asked=True), "#2")
        self.assertEqual(self.queue("add", "[c] 第二件"), "#3")
        text = (self.home / "queue.md").read_text()
        today = dt.date.today().isoformat()
        self.assertIn("## 搁置\n\n## 待问（按优先级）\n\n- #1 [a] 第一件\n- #3 [c] 第二件\n\n## 待答\n\n"
                      f"- #2 [b] {today} 已问：问过了\n\n## 已处理", text)

    def test_an_old_file_gets_the_new_sections_and_keeps_every_item(self):
        self.write_queue()
        before = (self.home / "queue.md").read_text()
        self.assertEqual(self.queue("add", "[t] 以后再聊", later=True), "#15")
        text = (self.home / "queue.md").read_text()
        heads = [l for l in text.splitlines() if l.startswith("## ")]
        self.assertEqual(heads, ["## 记录", "## 搁置", "## 待问（按优先级）", "## 待答", "## 已处理"])
        self.assertNotIn("已问未答", text)
        self.assertEqual(self.numbers(), [("backlog", 15), ("todo", 12), ("todo", None), ("todo", 3),
                                          ("todo", None), ("doing", 9)])
        for line in before.split("## 已处理")[1].splitlines():  # 已处理 untouched
            self.assertIn(line, text)
        self.queue("add", "再加一件")  # once is enough: nothing changes a second time
        self.assertEqual(text.replace("\n\n## 待答", "\n- #16 再加一件\n\n## 待答"),
                         (self.home / "queue.md").read_text())

    def test_move_through_the_flow(self):
        today = dt.date.today().isoformat()
        self.queue("add", "[w] 要不要做（中）")
        self.assertEqual(self.queue("move", "1", to="backlog"), "#1 待问 → 搁置")
        self.assertEqual(self.numbers(), [("backlog", 1)])
        self.queue("move", "#1", to="todo")
        self.queue("move", "1", to="doing")
        text = (self.home / "queue.md").read_text()
        self.assertIn(f"- #1 [w] {today} 已问：要不要做（中）", text)
        self.queue("move", "1", to="todo")  # not asked after all: the date goes
        self.assertIn("- #1 [w] 要不要做（中）", (self.home / "queue.md").read_text())
        self.queue("move", "1", to="doing")
        self.queue("add", "[v] 早先定的")
        self.queue("move", "2", to="done")
        self.assertEqual(self.queue("move", "1", to="done", note="用户答：A"), "#1 待答 → 已处理")
        done = (self.home / "queue.md").read_text().split("## 已处理")[1]
        self.assertEqual(done.strip().splitlines(),  # newest first, the answer in place of the question
                         [f"- #1 [w] {today} 用户答：A", "", f"- #2 [v] {today} 早先定的"])
        self.assertEqual(self.numbers(), [])
        with self.assertRaises(SystemExit):
            self.queue("move", "9", to="todo")

    def test_the_pane_gives_each_backlog_item_its_own_line(self):
        self.queue("add", "[a] 现在问")
        for i in range(3):
            self.queue("add", f"[t] 以后再说 {i}", later=True)
        title, blocks = self.cs.queue_blocks(40)
        self.assertIn(self.cs.tr("待问 1  待答 0", "To ask 1  Waiting 0"), plain(title))
        text = [plain(l) for l in self.cs.unfold(blocks, set())[0]]
        self.assertTrue(text[-1].startswith(self.cs.tr("▸ 搁置 (3)", "▸ Backlog (3)")))
        self.assertFalse(any(l.startswith("#") for l in text))
        text = [plain(l) for l in self.cs.unfold(blocks, {("qgroup", "backlog")})[0]]
        self.assertTrue(text[-4].startswith(self.cs.tr("▾ 搁置 (3)", "▾ Backlog (3)")))
        self.assertEqual(text[-3:], [f"#{i + 2} [t] 以后再说 {i}" for i in range(3)])
        self.assertFalse([l for l in text if l.startswith(self.cs.section_name("doing"))], text)

    def test_only_the_backlog_left(self):
        self.queue("add", "[t] 以后再说", later=True)
        body = [plain(l) for l in self.cs.unfold(self.cs.queue_blocks(40)[1], set())[0]]
        self.assertEqual(body[0], self.cs.tr("没有要你定的事。", "Nothing for you to decide."))
        self.assertTrue(body[-1].startswith("▸ " + self.cs.section_name("backlog") + " (1)"))
        self.assertNotIn("#1 [t] 以后再说", body)
        body = [plain(l) for l in self.cs.unfold(
            self.cs.queue_blocks(40)[1], {("qgroup", "backlog")})[0]]
        self.assertEqual(body[-1], "#1 [t] 以后再说")

    def test_add_asked_dates_it_once(self):
        today = dt.date.today().isoformat()
        self.queue("add", "没有 tag（中）", asked=True)
        self.queue("add", "[b] 2026-10-01 已问：早就问了", asked=True)
        items = self.cs.queue_items((self.home / "queue.md").read_text())
        self.assertEqual([(tag, body, note) for _, _, tag, body, note in items],
                         [(None, "没有 tag（中）", today), ("b", "早就问了", "2026-10-01")])

    def test_add_takes_asked_before_or_after_the_text(self):
        for argv in (["queue", "add", "--asked", "[w] x（中）"], ["queue", "add", "[w]", "x（中）", "--asked"]):
            out = subprocess.run([sys.executable, str(BIN), *argv], capture_output=True, text=True,
                                 env=dict(os.environ, CLAUDESEC_HOME=str(self.home)))
            self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.numbers(), [("doing", 1), ("doing", 2)])

    def test_an_asked_item_without_a_date_doesnt_break_the_pane(self):
        # written by hand, or by an older `queue add --asked`: the （中） is taken for the note
        (self.home / "queue.md").write_text(QUEUE.replace("- #9 [projmerge] {asked} 已问：", "- #9 [projmerge] ")
                                            .replace("A/B/C。", "A/B/C。（中）"))
        title, blocks = self.cs.queue_blocks(40)
        full = [plain(l) for l in self.cs.unfold(blocks, {k for k, *_ in blocks if k})[0]]
        self.assertTrue(any(l.endswith("A/B/C。（中）") for l in full), full)
        (self.home / "queue.md").write_text(QUEUE.replace("{asked}", "2026-13-45"))  # not a date at all
        self.cs.queue_blocks(40)

    def test_empty_queue(self):
        title, blocks = self.cs.queue_blocks(40)
        self.assertIn("待问 0", plain(title))
        self.assertEqual([plain(l) for l in self.cs.unfold(blocks, set())[0]], ["没有要你定的事。"])

    # ---- the progress pane

    def test_progress_title_omits_spend_marker_but_preserves_the_spend_footer(self):
        spend = self.cs.tr("今天花费：秘书 $1.0 · 全部 $3.0", "Spent today: secretary $1.0 · total $3.0")
        self.cs.spend_today_line = lambda: spend
        for cols in (48, 100):
            with self.subTest(cols=cols):
                title, blocks, footer = self.cs.status_blocks(cols)
                self.assertEqual(plain(title).split(), self.cs.tr(
                    ["任务进展", "搁置", "0"], ["Workers", "shelved", "0"]))
                self.assertNotIn("$今天", plain(title))
                self.assertNotIn("$today", plain(title))
                self.assertEqual(footer, [[(self.cs.DIM, spend)]])
                body, _ = self.cs.unfold(blocks, set())
                lines, _, rowmap = self.cs.dash_view(title, body, 8, 0, footer)
                self.assertEqual(plain(lines[-1]), spend)
                self.assertIsNone(rowmap[-1])

    def test_progress_pane_lists_what_needs_the_user_first(self):
        now = dt.datetime.now().astimezone()
        at = lambda mins: (now - dt.timedelta(minutes=mins)).isoformat()
        workers = {
            "done": {"status": "DONE", "task": "t", "last_summary": "finished", "window": "@1",
                     "last_report_at": at(1)},
            "busy": {"status": "PROGRESS", "task": "t", "last_summary": "working", "window": "@9",
                     "last_report_at": at(5)},
            "asks": {"status": "NEED_DECISION", "task": "t", "last_summary": "s",
                     "pending_ask": "A or B?", "window": "@2", "last_report_at": at(90)},
            "talk": {"status": "PROGRESS", "mode": "discuss", "task": "t", "window": "@2"},
            "broke": {"status": "API_ERROR", "task": "t", "pending_ask": "529", "window": "@1",
                      "last_report_at": at(3000)},
            "zz": {"status": "SHELVED", "task": "t"},
        }
        (self.home / "registry.json").write_text(json.dumps({"focus": "busy", "workers": workers}))
        title, blocks, _ = self.cs.status_blocks(48)
        self.assertEqual(plain(title).rstrip(), " 等你 1  出错 1  在做 2  做完 1  搁置 1")
        self.assertEqual(self.cs.width(plain(title)), 48)
        self.assertEqual(plain(self.cs.status_blocks(60)[0]).split()[0], "任务进展")
        body, keys = self.cs.unfold(blocks, set())
        heads = [plain(l) for l in body]
        # one line a worker, a blank line between groups, then the shelved
        self.assertEqual([h.split()[1] if h else "" for h in heads[:9]],
                         ["asks", "", "broke", "", "busy", "talk", "", "done", ""])
        self.assertTrue(heads[0].endswith(" 1h  -") and heads[2].endswith(" 2d  -"), heads)  # no session: no tokens
        self.assertIn("(A or B?)", heads[0])  # the question, in brackets after the name
        self.assertIn("窗口关了", heads[4])
        self.assertIn("讨论中", heads[5])
        self.assertTrue(heads[9].startswith("▸ 搁置 (1)"))
        body, _ = self.cs.unfold(blocks, {("s", "asks")})
        self.assertEqual(plain(body[1]).strip(), "A or B?")
        self.assertTrue(all(self.cs.width(plain(l)) <= 48 for l in body))

    # ---- scrolling and clicks

    def test_view_fits_and_scrolls(self):
        title, body = [("", "T")], [[("", str(i))] for i in range(30)]
        lines, top, rowmap = self.cs.dash_view(title, body, 10, 0)
        self.assertEqual(len(lines), 10)
        self.assertEqual([plain(l) for l in lines[1:3]], ["0", "1"])
        self.assertIn("↓ 还有 22 行", plain(lines[-1]))
        self.assertEqual(rowmap, [None, 0, 1, 2, 3, 4, 5, 6, 7, None])
        lines, top, rowmap = self.cs.dash_view(title, body, 10, 999)
        self.assertEqual(top, 22)
        self.assertIn("↑ 还有 22 行", plain(lines[1]))
        self.assertEqual(plain(lines[-1]), "29")
        self.assertEqual(rowmap, [None, None] + list(range(22, 30)))
        self.assertEqual(len(lines), 10)
        lines, top, rowmap = self.cs.dash_view(title, body[:5], 10, 7)
        self.assertEqual((len(lines), top, rowmap), (6, 0, [None, 0, 1, 2, 3, 4]))

    def test_input(self):
        di = lambda data: self.cs.dash_input(data, 8)
        self.assertEqual(di(b"\x1b[<65;10;5M\x1b[<65;10;5M"), (6, [], False))   # wheel down twice
        self.assertEqual(di(b"\x1b[<64;10;5M"), (-3, [], False))                # wheel up
        self.assertEqual(di(b"\x1b[<68;10;5M"), (-3, [], False))                # with shift
        self.assertEqual(di(b"\x1b[<0;10;5M\x1b[<0;10;5m"), (0, [4], False))   # a click on row 4
        self.assertEqual(di(b"\x1b[<2;10;5M"), (0, [], False))                  # right button
        self.assertEqual(di(b"\x1b[B\x1b[Bjk\x1b[A"), (1, [], False))
        self.assertEqual(di(b"\x1b[6~"), (8, [], False))
        self.assertEqual(di(b"\t"), (0, [], True))
        self.assertLess(di(b"g")[0], -1000)
        self.assertGreater(di(b"\x1b[F")[0], 1000)

    def test_a_click_on_a_workers_title_opens_it_and_on_its_content_goes_there(self):
        # (the user, 2026-11-18): the title unfolds a worker, its content goes to its window
        now = dt.datetime.now().astimezone().isoformat()
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "busy": {"status": "PROGRESS", "task": "t", "last_summary": "working", "window": "@2",
                     "last_report_at": now},
            "gone": {"status": "DONE", "task": "t", "last_summary": "bye", "window": "@9",
                     "last_report_at": now}}}))
        title, blocks, footer = self.cs.status_blocks(60)
        busy, gone = ("s", "busy"), ("s", "gone")
        opened = {busy, gone}
        body, keys = self.cs.unfold(blocks, opened)
        lines, _, rowmap = self.cs.dash_view(title, body, 40, 0, footer)
        starts = self.cs.block_starts(blocks, opened)
        click = lambda line: self.cs.click_action(
            next(r for r, b in enumerate(rowmap) if b == line), rowmap, keys, blocks, opened)
        self.assertEqual(click(starts[busy]), ("fold", busy))
        self.assertEqual(click(starts[busy] + 1), ("jump", "@2"))
        self.assertEqual(click(starts[gone]), ("fold", gone))
        self.assertEqual(click(starts[gone] + 1), ("fold", gone))  # its window is gone
        self.assertEqual(self.cs.click_action(0, rowmap, keys, blocks, opened), ("focus", None))
        short, _, shortmap = self.cs.dash_view(title, body, 5, 0, footer)
        self.assertIn(self.cs.tr("↓ 还有", "↓ "), plain(short[-1]))
        self.assertIsNone(self.cs.click_action(len(short) - 1, shortmap, keys, blocks, opened))
        # only the workers pane goes anywhere: a queue item's content still just folds
        self.assertIsNone(self.cs.jump_window(("q", 12, "web", "提交开 PR？")))

    def test_dash_heights_focus_and_equal(self):
        roles = ("notices", "queue", "status", "reminders")
        self.assertEqual(self.cs.dash_heights(37, roles), [9, 9, 8, 8])
        self.assertEqual(self.cs.dash_heights(37, roles, "notices"), [31, 1, 1, 1])
        self.assertEqual(self.cs.dash_heights(37, roles, "queue"), [1, 31, 1, 1])
        self.assertEqual(self.cs.dash_heights(37, roles, "status"), [1, 1, 31, 1])
        self.assertEqual(self.cs.dash_heights(37, roles, "reminders"), [1, 1, 1, 31])
        self.assertIsNone(self.cs.dash_heights(6, roles, "status"))

    def test_toggle_dashboard_focus_maximize_switch_and_restore(self):
        self.panes += self.current("notices", "queue", "status", "reminders")
        resizes = lambda: [(a[a.index("-t") + 1], a[a.index("-y") + 1])
                           for a in self.calls if a[0] == "resize-pane"]
        # 1. Click status title: maximize status, collapse others to 1 row
        self.calls = []
        self.assertEqual(self.cs.toggle_dashboard_focus("status", "%1"), "status")
        self.assertEqual(self.pane_options[("%1", "@claudesec-dash-focus")], "status")
        self.assertEqual(resizes(), [("%5", "1"), ("%6", "1"), ("%7", "31")])
        # 2. Click queue title while status is focused: switch directly to queue
        self.calls = []
        self.assertEqual(self.cs.toggle_dashboard_focus("queue", "%1"), "queue")
        self.assertEqual(self.pane_options[("%1", "@claudesec-dash-focus")], "queue")
        self.assertEqual(resizes(), [("%5", "1"), ("%6", "31"), ("%7", "1")])
        # 3. Click queue title again: restore equal 4-pane heights
        self.calls = []
        self.assertEqual(self.cs.toggle_dashboard_focus("queue", "%1"), "")
        self.assertEqual(self.pane_options[("%1", "@claudesec-dash-focus")], "")
        self.assertEqual(resizes(), [("%5", "9"), ("%6", "9"), ("%7", "8")])

    def test_arrange_dashboard_preserves_focus_on_resize_and_rebuild(self):
        self.panes += self.current("notices", "queue", "status", "reminders")
        self.pane_options[("%1", "@claudesec-dash-focus")] = "status"
        self.window_height = 49
        self.calls = []
        self.cs.arrange_dashboard("claudesec")
        # Kept existing panes without killing/recreating, and re-applied focused heights (49-3-3=43)
        self.assertFalse([a for a in self.calls if a[0] in ("kill-pane", "split-window")])
        resizes = [(a[a.index("-t") + 1], a[a.index("-y") + 1])
                   for a in self.calls if a[0] == "resize-pane"]
        self.assertEqual(resizes, [("%5", "1"), ("%6", "1"), ("%7", "43")])
        # Rebuilding panes from scratch (e.g. narrow -> wide) also restores focus
        self.panes = [("%1", "secretary", "0")]
        self.calls = []
        self.cs.arrange_dashboard("claudesec")
        self.assertEqual(self.roles_made(), ["notices", "queue", "status", "reminders"])
        resizes = [a[a.index("-y") + 1] for a in self.calls if a[0] == "resize-pane"]
        self.assertEqual(resizes, ["1", "1", "43"])

    def test_collapsed_pane_renders_only_title_bar_and_click_focuses(self):
        title, body = [("", " 任务进展 ")], [[("", "w1")], [("", "w2")]]
        lines, top, rowmap = self.cs.dash_view(title, body, 1, 0, [[("", "spend")]])
        self.assertEqual((len(lines), top, rowmap), (1, 0, [None]))
        self.assertEqual(plain(lines[0]), " 任务进展 ")
        self.assertEqual(self.cs.click_action(0, rowmap, [], [], set()), ("focus", None))

    def test_an_unfolded_worker_says_its_content_goes_to_its_window(self):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "busy": {"status": "PROGRESS", "task": "t", "last_summary": "s", "window": "@2"},
            "gone": {"status": "DONE", "task": "t", "last_summary": "s", "window": "@9"}}}))
        blocks = self.cs.status_blocks(60)[1]
        body = [plain(l) for l in self.cs.unfold(blocks, {("s", "busy"), ("s", "gone")})[0]]
        hint = self.cs.tr("→ 点这里去它的窗口", "→ click to open its window")
        self.assertEqual(len([l for l in body if "→" in l]), 1)  # the one whose window is open
        self.assertIn(hint, body[2])


class SidePanes(unittest.TestCase):
    """The column from the top: to-dos, decisions, progress, scheduled tasks; today's spend on
    the progress pane's last row (the user, 2026-10-27)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "zh"}))

    def tearDown(self):
        self.tmp.cleanup()

    def workers(self, n):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            f"w{i}": {"status": "PROGRESS", "task": "t", "last_summary": "s", "window": "@1"} for i in range(n)}}))

    def test_todays_spend_is_pinned_to_the_last_row_of_the_progress_pane(self):
        self.cs.spend_today_line = lambda: "今天花费：秘书 $1.0 · 全部 $3.0"
        for n in (0, 2, 40):  # none, a few, more than fit: the footer stays below the scroll note
            self.workers(n)
            title, blocks, footer = self.cs.status_blocks(80)
            body, _ = self.cs.unfold(blocks, set())
            lines, _, rowmap = self.cs.dash_view(title, body, 20, 0, footer)
            self.assertEqual(len(lines), 20)
            self.assertEqual(plain(lines[-1]), "今天花费：秘书 $1.0 · 全部 $3.0")
            self.assertIsNone(rowmap[-1])  # a click there opens nothing
            if n == 40:
                self.assertIn("↓", plain(lines[-2]))
        self.cs.spend_today_line = lambda: ""
        self.assertEqual(self.cs.status_blocks(80)[2], [])

    def reminders(self):
        now = dt.datetime.now().astimezone()
        due = lambda h: (now + dt.timedelta(hours=h)).isoformat()
        items = [{"id": "r3", "due": due(5), "target": "secretary", "text": "看 !344", "status": "pending"},
                 {"id": "r1", "due": due(1), "target": "plan-scale", "text": "复核", "status": "pending",
                  "every": 86400},
                 {"id": "r2", "due": due(2), "target": "secretary", "text": "旧的", "status": "fired"}]
        (self.home / "reminders.json").write_text(json.dumps({"next": 4, "items": items}))

    def test_scheduled_tasks_have_their_own_pane_soonest_first(self):
        self.reminders()
        title, blocks = self.cs.reminders_blocks(60)
        self.assertEqual(plain(title).split(), ["定时任务", "2", "个"])
        body = [plain(l) for l in self.cs.unfold(blocks, set())[0]]
        self.assertEqual(len(body), 2)
        self.assertIn("每 1d plan-scale 复核", body[0])
        self.assertIn("secretary 看 !344", body[1])
        self.workers(1)  # and the progress pane no longer lists them
        status = "".join(plain(l) for l in self.cs.unfold(self.cs.status_blocks(60)[1], set())[0])
        self.assertNotIn("复核", status)

    def test_no_scheduled_tasks(self):
        title, blocks = self.cs.reminders_blocks(60)
        self.assertEqual(plain(title).split(), ["定时任务", "0", "个"])
        self.assertEqual([plain(l) for l in self.cs.unfold(blocks, set())[0]], ["没有定时任务。"])


class English(Dashboard):
    """The same panes and commands with "language": "en"; Chinese queue files still read."""
    LANG = "en"

    def test_number_gives_open_items_one_past_any_in_the_file(self):
        self.write_queue()
        self.queue("number")
        self.assertEqual(self.queue("number"), "every open item has a number")

    def test_queue_pane_folded_and_unfolded(self):
        self.write_queue()  # a Chinese file
        title, blocks = self.cs.queue_blocks(40)
        self.assertIn("To ask 4  Waiting 1", plain(title))
        full = [plain(l) for l in self.cs.unfold(blocks, {k for k, *_ in blocks if k})[0]]
        self.assertTrue(any(l.endswith("(asked 2 days ago)") for l in full), full)
        self.assertTrue(any(l.startswith("To ask 4") for l in full), full)

    def test_add_to_a_new_queue(self):
        today = dt.date.today().isoformat()
        self.queue("add", "[a] first (high)")
        self.queue("add", "[b] asked one", asked=True)
        self.queue("add", "[c] some day", later=True)
        text = (self.home / "queue.md").read_text()
        self.assertTrue(text.startswith("# Decision queue"))
        self.assertIn("## Backlog\n\n- #3 [c] some day\n\n## To ask (by priority)\n\n- #1 [a] first (high)\n\n"
                      f"## Waiting\n\n- #2 [b] {today} asked: asked one\n\n## Done", text)
        items = self.cs.queue_items(text)
        self.assertEqual([(sec, n, note) for sec, n, _, _, note in items],
                         [("backlog", 3, None), ("todo", 1, "high"), ("doing", 2, today)])
        moved = self.queue("move", "2", to="done", note="answered: A").splitlines()
        self.assertEqual(moved[0], "#2 Waiting → Done")
        self.assertTrue(moved[1].startswith("Ask the user next: #1 [a] first"), moved)  # what is next
        title, blocks = self.cs.queue_blocks(40)
        body = [plain(l) for l in self.cs.unfold(blocks, set())[0]]
        self.assertTrue(body[-1].startswith("▸ Backlog (1)"))
        self.assertNotIn("#3 [c] some day", body)
        body = [plain(l) for l in self.cs.unfold(blocks, {("qgroup", "backlog")})[0]]
        self.assertEqual(body[-1], "#3 [c] some day")
        self.assertEqual(blocks[1][1][0][0][0], f"{self.cs.BOLD};{self.cs.RED}")  # (high) is red

    def test_a_chinese_file_gets_chinese_headings(self):
        self.write_queue()
        self.queue("add", "x", later=True)
        heads = [l for l in (self.home / "queue.md").read_text().splitlines() if l.startswith("## ")]
        self.assertEqual(heads, ["## 记录", "## 搁置", "## 待问（按优先级）", "## 待答", "## 已处理"])

    def test_progress_pane_lists_what_needs_the_user_first(self):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "asks": {"status": "NEED_DECISION", "task": "t", "pending_ask": "A or B?", "window": "@1"},
            "zz": {"status": "SHELVED", "task": "t"}}}))
        title, blocks, _ = self.cs.status_blocks(48)
        self.assertEqual(plain(title).split(), ["Workers", "you", "1", "shelved", "1"])
        body = [plain(l) for l in self.cs.unfold(blocks, set())[0]]
        self.assertIn("needs your call", body[0])
        self.assertTrue(body[-1].startswith("▸ Shelved (1)"))

    def test_view_fits_and_scrolls(self):
        body = [[("", str(i))] for i in range(30)]
        self.assertIn("↓ 22 more", plain(self.cs.dash_view([("", "T")], body, 10, 0)[0][-1]))
        self.assertIn("↑ 22 more", plain(self.cs.dash_view([("", "T")], body, 10, 999)[0][1]))

    # Chinese text throughout; covered by the base class
    test_queue_items_with_any_numbering = test_add_never_hands_out_a_number_twice = None
    test_an_old_file_gets_the_new_sections_and_keeps_every_item = test_move_through_the_flow = None
    test_empty_queue = test_add_asked_dates_it_once = test_an_asked_item_without_a_date_doesnt_break_the_pane = None


if __name__ == "__main__":
    unittest.main()
