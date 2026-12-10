"""Passive decision queues remain readable, without taking space ahead of active questions."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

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

    def test_zero_one_and_many_items_have_separate_rows_in_both_languages(self):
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
                    for section in ("backlog", "ideas"):
                        heading = self.cs.section_name(section) + f" {count}"
                        heads = [n for n, line in enumerate(text) if line.startswith(heading)]
                        if not count:
                            self.assertEqual(heads, [])
                            continue
                        self.assertEqual(len(heads), 1)
                        self.assertEqual(text[heads[0] + 1:heads[0] + 1 + count],
                                         [line[2:] for line in groups[section]])
                        self.assertGreater(heads[0], text.index("4 wait answer two"))
                    self.assertEqual(len({key for key in keys if key}), 4 + 2 * count)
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
                    self.assertEqual(sum(line.startswith("#") for line in text), 2 * count)

    def test_narrow_items_truncate_and_expand_individually(self):
        long_word = "abcdefghij" * 10
        text = "中英文 mixed " + long_word
        for lang in ("zh", "en"):
            self.language(lang)
            self.seed(2, text=text, active=False)
            for cols in (12, 20, 39, 80):
                with self.subTest(lang=lang, cols=cols):
                    title, blocks = self.cs.queue_blocks(cols)
                    passive = [block for block in blocks if block[0]]
                    self.assertEqual(len(passive), 4)
                    for key, folded, full in passive:
                        self.assertEqual(len(folded), 1)
                        self.assertTrue(plain(folded[0]).endswith("…"))
                        self.assertGreater(len(full), 1)
                        self.assertIn(long_word, "".join(plain(line).lstrip() for line in full))
                        self.assertEqual(key[0], "q")
                        self.assertTrue(all(self.cs.width(plain(line)) <= cols for line in full + folded))
                    folded_body, _ = self.cs.unfold(blocks, set())
                    key, folded, full = passive[0]
                    opened, keys = self.cs.unfold(blocks, {key})
                    self.assertEqual(len(opened), len(folded_body) + len(full) - 1)
                    self.assertEqual(keys.count(key), len(full))
                    self.assertEqual(keys.count(passive[1][0]), 1)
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
            # At the normal 37-row window size, the four-pane queue budget is nine rows.
            rows = self.cs.dash_heights(37, ("notices", "queue", "status", "reminders"))[1]
            view, top, _ = self.cs.dash_view(title, body, rows, 0)
            self.assertEqual((len(view), top), (9, 0))
            self.assertEqual(view[1:-1], core)
            self.assertIn("↓", plain(view[-1]))
            for height in (4, 5, 9, 31):
                with self.subTest(lang=lang, height=height):
                    bottom, top, _ = self.cs.dash_view(title, body, height, 9999)
                    self.assertEqual(len(bottom), height)
                    self.assertGreater(top, 0)
                    self.assertEqual(plain(bottom[-1]), "#229 [idea] later item 29")

    def test_cli_list_keeps_one_row_per_item(self):
        for lang in ("zh", "en"):
            self.language(lang)
            for count in (0, 1, 3):
                with self.subTest(lang=lang, count=count):
                    groups, source = self.seed(count, active=False)
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        self.cs.cmd_queue(SimpleNamespace(action="list", older=None))
                    rows = [line for line in buf.getvalue().splitlines() if line.startswith("#")]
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
            rows = [plain(line) for line in self.cs.unfold(blocks, set())[0]]
            self.assertIn("· [old] later", rows)
            self.assertTrue(any(line.startswith("#7 [long] ") for line in rows))
            self.assertIn("#8 next idea", rows)


if __name__ == "__main__":
    unittest.main()
