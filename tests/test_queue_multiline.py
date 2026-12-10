"""Passive decision queues remain readable, without taking space ahead of active questions."""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_external_sessions import load


def plain(line):
    return "".join(text for _, text in line)


class QueueMultiline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        self.cs.cmd_status = lambda *a, **kw: print("state")
        self.cs.plugin_daily_context = lambda event: []

    def tearDown(self):
        self.tmp.cleanup()

    def language(self, lang):
        (self.home / "config.json").write_text(json.dumps({"language": lang}))
        self.cs.lang.cache_clear()
        self.assertEqual(self.cs.lang(), lang)

    def seed(self, count, text="later item", active=True):
        # File order intentionally puts passive items first; the pane must put questions first.
        groups = {
            "ideas": [f"- #{200 + n} [idea] {text} {n}" for n in range(count)],
            "backlog": [f"- #{100 + n} [later] {text} {n}" for n in range(count)],
            "todo": ["- #1 [ask] first question", "- #2 [ask] second question"] if active else [],
            "doing": ["- #3 [wait] answer one", "- #4 [wait] answer two"] if active else [],
            "done": ["- #999 closed item"],
        }
        source = "\n\n".join("## " + self.cs.section_name(key) + "\n\n" + "\n".join(items)
                             for key, items in groups.items())
        (self.home / "queue.md").write_text(source)
        return groups, source

    def test_groups_default_to_one_row_and_open_independently_in_both_languages(self):
        for lang in ("zh", "en"):
            self.language(lang)
            for count in (0, 1, 4):
                with self.subTest(lang=lang, count=count):
                    groups, source = self.seed(count)
                    title, blocks = self.cs.queue_blocks(48)
                    body, keys = self.cs.unfold(blocks, set())
                    text = [plain(line) for line in body]
                    self.assertIn(self.cs.section_name("todo") + " 2", plain(title))
                    self.assertIn(self.cs.section_name("doing") + " 2", plain(title))
                    self.assertFalse(any(line.startswith("#") for line in text))
                    self.assertEqual(len({key for key in keys if key}), 4 + (2 if count else 0))
                    for section in ("backlog", "ideas"):
                        heading = f"▸ {self.cs.section_name(section)} ({count})"
                        heads = [n for n, line in enumerate(text) if line.startswith(heading)]
                        if not count:
                            self.assertEqual(heads, [])
                            continue
                        self.assertEqual(len(heads), 1)
                        opened, open_keys = self.cs.unfold(blocks, {("qgroup", section)})
                        open_text = [plain(line) for line in opened]
                        self.assertTrue(open_text[heads[0]].startswith(heading.replace("▸", "▾")))
                        self.assertEqual(open_text[heads[0] + 1:heads[0] + 1 + count],
                                         [line[2:] for line in groups[section]])
                        self.assertEqual(len(opened), len(body) + count)
                        self.assertEqual(len({key for key in open_keys if key}), 6 + count)
                        self.assertEqual(self.cs.unfold(blocks, set()), (body, keys))
                        self.assertGreater(heads[0], text.index("4 wait answer two"))
                    if count:
                        self.assertEqual([line.split(" ─", 1)[0] for line in text[-2:]],
                                         [f"▸ {self.cs.section_name(s)} ({count})"
                                          for s in ("backlog", "ideas")])
                    self.assertFalse(any("closed item" in line for line in text))
                    self.assertEqual((self.home / "queue.md").read_text(), source)

    def test_passive_only_and_empty_queues_do_not_become_questions(self):
        for lang in ("zh", "en"):
            self.language(lang)
            for count in (0, 1, 3):
                with self.subTest(lang=lang, count=count):
                    self.seed(count, active=False)
                    title, blocks = self.cs.queue_blocks(48)
                    text = [plain(line) for line in self.cs.unfold(blocks, set())[0]]
                    self.assertIn(self.cs.section_name("todo") + " 0", plain(title))
                    self.assertIn(self.cs.section_name("doing") + " 0", plain(title))
                    self.assertEqual(text[0], self.cs.tr("没有要你定的事。", "Nothing for you to decide."))
                    self.assertEqual(sum(line.startswith("#") for line in text), 0)
                    opened = [plain(line) for line in self.cs.unfold(
                        blocks, {("qgroup", "backlog"), ("qgroup", "ideas")})[0]]
                    self.assertEqual(sum(line.startswith("#") for line in opened), 2 * count)

    def test_narrow_items_truncate_and_expand_individually(self):
        long_word = "abcdefghij" * 10
        text = "中英文 mixed " + long_word
        for lang in ("zh", "en"):
            self.language(lang)
            self.seed(2, text=text, active=False)
            for cols in (12, 20, 39, 80):
                with self.subTest(lang=lang, cols=cols):
                    title, blocks = self.cs.queue_blocks(cols)
                    passive = [block for key, _, children in blocks if key and key[0] == "qgroup"
                               for block in children[1:]]
                    self.assertEqual(len(passive), 4)
                    for key, folded, full in passive:
                        self.assertEqual(len(folded), 1)
                        self.assertTrue(plain(folded[0]).endswith("…"))
                        self.assertGreater(len(full), 1)
                        self.assertIn(long_word, "".join(plain(line).lstrip() for line in full))
                        self.assertEqual(key[0], "q")
                        self.assertTrue(all(self.cs.width(plain(line)) <= cols for line in full + folded))
                    group = {("qgroup", "backlog")}
                    folded_body, _ = self.cs.unfold(blocks, group)
                    key, folded, full = passive[0]
                    opened, keys = self.cs.unfold(blocks, group | {key})
                    self.assertEqual(len(opened), len(folded_body) + len(full) - 1)
                    self.assertEqual(keys.count(key), len(full))
                    self.assertEqual(keys.count(passive[1][0]), 1)
                    # Remembering an item's state must not expose it through a folded parent.
                    self.assertNotIn(key, self.cs.unfold(blocks, {key})[1])
                    self.assertLessEqual(self.cs.width(plain(title)), cols)

    def test_many_passive_items_leave_the_core_first_and_remain_scrollable(self):
        for lang in ("zh", "en"):
            self.language(lang)
            self.seed(0)
            core, _ = self.cs.unfold(self.cs.queue_blocks(48)[1], set())
            self.seed(30)
            title, blocks = self.cs.queue_blocks(48)
            body, _ = self.cs.unfold(blocks, set())
            self.assertEqual(body[:len(core)], core)
            self.assertEqual(len(body), len(core) + 3)  # one separator, two group headings
            # At the normal 37-row window size, the four-pane queue budget is nine rows.
            rows = self.cs.dash_heights(37, ("notices", "queue", "status", "reminders"))[1]
            view, top, _ = self.cs.dash_view(title, body, rows, 0)
            self.assertEqual((len(view), top), (9, 0))
            self.assertEqual(view[1:-1], core)
            self.assertIn("↓", plain(view[-1]))
            body, _ = self.cs.unfold(blocks, self.cs.block_keys(blocks))
            for height in (4, 5, 9, 31):
                with self.subTest(lang=lang, height=height):
                    bottom, top, _ = self.cs.dash_view(title, body, height, 9999)
                    self.assertEqual(len(bottom), height)
                    self.assertGreater(top, 0)
                    self.assertEqual(plain(bottom[-1]), "#229 [idea] later item 29")

    def test_group_item_clicks_and_scrolled_row_indexes_stay_aligned(self):
        for lang in ("zh", "en"):
            self.language(lang)
            self.seed(3, text="mixed 中文 " * 20, active=False)
            for cols in (12, 48):
                title, blocks = self.cs.queue_blocks(cols)
                groups = {("qgroup", "backlog"), ("qgroup", "ideas")}
                every = self.cs.block_keys(blocks)
                self.assertEqual(len(every), 8)  # two groups plus all six hidden items
                item = next(key for key in every if key[0] == "q" and key[1] == 100)
                for opened in (set(), {("qgroup", "ideas")}, {("qgroup", "backlog")},
                               {("qgroup", "backlog"), item}, every, {item}):
                    body, keys = self.cs.unfold(blocks, opened)
                    starts = self.cs.block_starts(blocks, opened)
                    self.assertEqual(len(body), len(keys))
                    self.assertEqual(starts, {key: keys.index(key) for key in keys if key})
                    for rows in (4, 9, 80):
                        for requested_top in (0, 1, 9999):
                            with self.subTest(lang=lang, cols=cols, rows=rows,
                                              opened=opened, top=requested_top):
                                view, top, rowmap = self.cs.dash_view(title, body, rows, requested_top)
                                self.assertLessEqual(len(view), rows)
                                self.assertGreaterEqual(top, 0)
                                for row, at in enumerate(rowmap):
                                    _, clicks, _ = self.cs.dash_input(
                                        f"\x1b[<0;1;{row + 1}M".encode(), rows - 3)
                                    action = self.cs.click_action(
                                        clicks[0], rowmap, keys, blocks, opened)
                                    if row == 0:
                                        self.assertEqual(action, ("focus", None))
                                    elif at is None or keys[at] is None:
                                        self.assertIsNone(action)
                                    else:
                                        self.assertEqual(action, ("fold", keys[at]))
                                for row in (-1, len(rowmap), 9999):
                                    self.assertIsNone(self.cs.click_action(
                                        row, rowmap, keys, blocks, opened))
                # Folding a parent preserves its child's expansion without exposing that child.
                body, keys = self.cs.unfold(blocks, groups | {item})
                opened = groups | {item}
                for _ in range(2):
                    starts = self.cs.block_starts(blocks, opened)
                    view, _, rowmap = self.cs.dash_view(title, body, len(body) + 1, 0)
                    row = rowmap.index(starts[("qgroup", "backlog")])
                    action = self.cs.click_action(row, rowmap, keys, blocks, opened)
                    self.assertEqual(action, ("fold", ("qgroup", "backlog")))
                    opened ^= {action[1]}
                    body, keys = self.cs.unfold(blocks, opened)
                    self.assertIn(("qgroup", "ideas"), keys)
                self.assertGreater(keys.count(item), 1)

    def test_dashboard_loop_tab_opens_hidden_items_and_folds_everything_again(self):
        self.seed(3, text="long text 中文 " * 20, active=False)
        renders, tops = [], []
        unfold, dash_view = self.cs.unfold, self.cs.dash_view

        def capture(blocks, opened):
            body, keys = unfold(blocks, opened)
            renders.append((frozenset(opened), body, keys))
            return body, keys

        def view(*args):
            result = dash_view(*args)
            tops.append(result[1])
            return result

        # Exercise the actual terminal loop without a tmux pane or real terminal state changes.
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"TMUX_PANE": ""}))
            for obj, name, value in (
                (self.cs.sys, "stdin", SimpleNamespace(fileno=lambda: 0)),
                (self.cs.sys, "stdout", io.StringIO()),
            ):
                stack.enter_context(patch.object(obj, name, value))
            for obj, name, kwargs in (
                (self.cs.termios, "tcgetattr", {"return_value": [0]}),
                (self.cs.termios, "tcsetattr", {}),
                (self.cs.tty, "setcbreak", {}),
                (self.cs.os, "pipe", {"return_value": (10, 11)}),
                (self.cs.os, "set_blocking", {}),
                (self.cs.signal, "signal", {}),
                (self.cs.signal, "set_wakeup_fd", {}),
                (self.cs.shutil, "get_terminal_size", {"return_value": os.terminal_size((49, 9))}),
                (self.cs, "code_changed", {"return_value": False}),
                (self.cs.select, "select", {"return_value": ([0], [], [])}),
                (self.cs.os, "read", {"side_effect": [b"\t", b"j", b"k", b"\t", b""]}),
                (self.cs, "unfold", {"side_effect": capture}),
                (self.cs, "dash_view", {"side_effect": view}),
            ):
                stack.enter_context(patch.object(obj, name, **kwargs))
            self.cs.show_dashboard("queue")
        self.assertEqual(len(renders), 5)
        self.assertEqual(renders[0][0], frozenset())
        self.assertEqual(len(renders[1][0]), 8)
        self.assertTrue(all(key in renders[1][0] for key in renders[1][2] if key))
        self.assertGreater(len(renders[1][1]), 20)  # Tab opened the long items, not just groups
        self.assertEqual(tops, [0, 0, 1, 0, 0])
        self.assertEqual(renders[-1], renders[0])

    def test_cli_list_keeps_one_row_per_item(self):
        for lang in ("zh", "en"):
            self.language(lang)
            for count in (0, 1, 3):
                with self.subTest(lang=lang, count=count):
                    groups, source = self.seed(count, active=False)
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        self.cs.cmd_queue(SimpleNamespace(action="list", older=None))
                    rows = [line for line in buf.getvalue().splitlines() if re.match(r"#\d+\s", line)]
                    self.assertEqual(len(rows), 2 * count)
                    for section in ("backlog", "ideas"):
                        for item in groups[section]:
                            number = item.split()[1]
                            row, = [line for line in rows if line.split()[0] == number]
                            self.assertIn(self.cs.section_name(section), row)
                            self.assertIn(item.split("] ", 1)[1], row)
                    self.assertEqual((self.home / "queue.md").read_text(), source)

    def test_startup_lists_passive_items_below_their_own_headings(self):
        for lang in ("zh", "en"):
            self.language(lang)
            for count in (0, 1, 3):
                with self.subTest(lang=lang, count=count):
                    groups, source = self.seed(count)
                    brief = self.cs.secretary_startup_briefing()
                    lines = brief.splitlines()
                    self.assertIn(self.cs.tr("还有 4 件没定", "has 4 undecided"), brief)
                    self.assertNotIn("closed item", brief)
                    for section in ("backlog", "ideas"):
                        name = self.cs.section_name(section)
                        heads = [n for n, line in enumerate(lines) if name in line]
                        if not count:
                            self.assertEqual(heads, [])
                            continue
                        self.assertEqual(len(heads), 1)
                        self.assertEqual(lines[heads[0] + 1:heads[0] + 1 + count], groups[section])
                    self.assertEqual((self.home / "queue.md").read_text(), source)

    def test_startup_budgets_sections_without_merging_or_cutting_later_items(self):
        for lang in ("zh", "en"):
            self.language(lang)
            groups, _ = self.seed(20, text="x" * 100)
            brief = self.cs.secretary_startup_briefing()
            lines = brief.splitlines()
            self.assertEqual(brief.count("claudesec queue list"), 2)
            for section in ("backlog", "ideas"):
                shown = [line for line in lines if line in groups[section]]
                self.assertGreater(len(shown), 1)
                self.assertLess(len(shown), 20)
                self.assertLessEqual(sum(len(line) + 1 for line in shown), 600)
                self.assertEqual(shown, groups[section][:len(shown)])
                omitted = 20 - len(shown)
                self.assertIn(self.cs.tr(f"另有 {omitted} 条", f"{omitted} more"), brief)
            self.assertLess(len(brief), 9500)

    def test_legacy_numbering_and_overlong_first_items_survive_startup(self):
        for lang in ("zh", "en"):
            self.language(lang)
            # Old numbering and headings from the other language remain supported.
            source = "## 搁置\n\n0d. [old] later\n\n## Ideas\n\n1. #7 [long] " + "x" * 800 + "\n- #8 next idea\n"
            (self.home / "queue.md").write_text(source)
            brief = self.cs.secretary_startup_briefing()
            self.assertIn("\n0d. [old] later\n", brief)
            long_line, = [line for line in brief.splitlines() if line.startswith("1. #7 ")]
            self.assertEqual(len(long_line), 600)
            self.assertTrue(long_line.endswith("…"))
            self.assertIn(self.cs.tr("另有 1 条", "1 more"), brief)
            self.assertNotIn("- #8 next idea", brief)
            _, blocks = self.cs.queue_blocks(48)
            rows = [plain(line) for line in self.cs.unfold(
                blocks, {("qgroup", "backlog"), ("qgroup", "ideas")})[0]]
            self.assertIn("· [old] later", rows)
            self.assertTrue(any(line.startswith("#7 [long] ") for line in rows))
            self.assertIn("#8 next idea", rows)


if __name__ == "__main__":
    unittest.main()
