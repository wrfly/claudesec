"""Shelved progress workers share the decision queue's nested folding and click mapping."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_external_sessions import load


GROUP = ("sgroup", "shelved")


def plain(line):
    return "".join(text for _, text in line)


class ShelvedFold(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        self.cs.alive_windows = lambda: {"@2"}
        self.cs.worker_usage = lambda workers: {name: None for name in workers}
        self.cs.worker_moneys = lambda workers: {name: "" for name in workers}
        self.cs.spend_today_line = lambda: "today $1"

    def tearDown(self):
        self.tmp.cleanup()

    def language(self, lang):
        (self.home / "config.json").write_text(json.dumps({"language": lang}))
        self.cs.lang.cache_clear()
        self.assertEqual(self.cs.lang(), lang)

    def seed(self, count, summary="稍后继续 later", active=True):
        workers = {"busy": {"status": "PROGRESS", "task": "active work", "window": "@2"}} if active else {}
        for n in range(count):
            workers[f"shelf{n}"] = {
                "status": "SHELVED", "dir": f"/work/项目{n}",
                "shelved_at": "2026-12-10T13:00:00+08:00", "note": f"{summary} {n}",
                "shelf_summary": "old summary", "window": "@2",
            }
        source = json.dumps({"focus": None, "workers": workers})
        (self.home / "registry.json").write_text(source)
        return workers, source

    def test_group_defaults_to_one_row_and_opens_one_row_per_worker(self):
        for lang in ("zh", "en", "zh"):
            self.language(lang)
            for count in (1, 4, 30):
                with self.subTest(lang=lang, count=count):
                    _, source = self.seed(count)
                    title, blocks, footer = self.cs.status_blocks(100)
                    body, keys = self.cs.unfold(blocks, set())
                    group_at = keys.index(GROUP)
                    self.assertEqual(keys.count(GROUP), 1)
                    self.assertEqual(len(body), 3)  # active worker, separator, group heading
                    label = self.cs.tr("搁置", "Shelved") + f" ({count})"
                    self.assertTrue(plain(body[group_at]).startswith(f"▸ {label}"))
                    self.assertIn("shelf0", plain(body[group_at]))
                    opened, open_keys = self.cs.unfold(blocks, {GROUP})
                    self.assertTrue(plain(opened[group_at]).startswith(f"▾ {label}"))
                    self.assertEqual(len(opened), len(body) + count)
                    self.assertEqual(open_keys[group_at + 1:], [("shelved", f"shelf{n}") for n in range(count)])
                    for n, line in enumerate(opened[group_at + 1:]):
                        self.assertEqual(plain(line), f"shelf{n} /work/项目{n} 2026-12-10 13:00 稍后继续 later {n}")
                    self.assertEqual(self.cs.unfold(blocks, set()), (body, keys))
                    self.assertEqual(footer, [[(self.cs.DIM, "today $1")]])
                    self.assertLessEqual(self.cs.width(plain(title)), 100)
                    self.assertEqual((self.home / "registry.json").read_text(), source)

    def test_empty_and_shelved_only_panes_do_not_show_empty_groups(self):
        for lang in ("zh", "en"):
            self.language(lang)
            for active in (False, True):
                for count in (0, 1, 3):
                    with self.subTest(lang=lang, active=active, count=count):
                        self.seed(count, active=active)
                        title, blocks, _ = self.cs.status_blocks(48)
                        body, keys = self.cs.unfold(blocks, set())
                        self.assertEqual(GROUP in keys, bool(count))
                        self.assertEqual(GROUP in self.cs.block_keys(blocks), bool(count))
                        self.assertEqual(len(body), 3 if count else 1)
                        self.assertIn(f"{self.cs.tr('搁置', 'shelved')} {count}", plain(title))
                        if not active:
                            self.assertEqual(plain(body[0]), self.cs.tr(
                                "没有在跑的 worker。", "No workers running."))

    def test_long_items_expand_individually_and_stay_hidden_under_a_folded_parent(self):
        word = "abcdefghij" * 10
        summary = "中英文 mixed " + word
        for lang in ("zh", "en"):
            self.language(lang)
            self.seed(2, summary, active=False)
            for cols in (12, 20, 39, 80):
                with self.subTest(lang=lang, cols=cols):
                    title, blocks, _ = self.cs.status_blocks(cols)
                    children = next(full[1:] for key, _, full in blocks if key == GROUP)
                    self.assertEqual(len(children), 2)
                    group_body, _ = self.cs.unfold(blocks, {GROUP})
                    for key, folded, full in children:
                        self.assertEqual(len(folded), 1)
                        self.assertTrue(plain(folded[0]).endswith("…"))
                        self.assertGreater(len(full), 1)
                        text = "".join(plain(line).lstrip() for line in full)
                        self.assertIn(word, text)
                        self.assertIn("/work/项目", text)
                        self.assertNotIn("old summary", text)
                        self.assertTrue(all(self.cs.width(plain(line)) <= cols for line in full + folded))
                        body, keys = self.cs.unfold(blocks, {GROUP, key})
                        self.assertEqual(len(body), len(group_body) + len(full) - 1)
                        self.assertEqual(keys.count(key), len(full))
                        sibling = next(child[0] for child in children if child[0] != key)
                        self.assertEqual(keys.count(sibling), 1)
                        self.assertNotIn(key, self.cs.unfold(blocks, {key})[1])
                    self.assertLessEqual(self.cs.width(plain(title)), cols)

    def test_older_shelved_records_use_available_summary_fields(self):
        self.language("zh")
        workers = {
            "note": {"status": "SHELVED", "note": "explicit\nnote", "shelf_summary": "ignored"},
            "shelf": {"status": "SHELVED", "shelf_summary": "last turn", "last_summary": "ignored"},
            "last": {"status": "SHELVED", "last_summary": "old report", "task": "ignored"},
            "task": {"status": "SHELVED", "task": "old task"},
            "bare": {"status": "SHELVED"},
        }
        (self.home / "registry.json").write_text(json.dumps({"workers": workers}))
        blocks = self.cs.status_blocks(80)[1]
        text = [plain(line) for line in self.cs.unfold(blocks, {GROUP})[0]]
        self.assertEqual(text[3:], ["note explicit note", "shelf last turn", "last old report",
                                    "task old task", "bare"])

    def test_group_and_item_clicks_match_scrolled_rows_and_never_jump_to_windows(self):
        for lang in ("zh", "en"):
            self.language(lang)
            self.seed(4, "mixed 中文 " * 20, active=False)
            for cols in (12, 48):
                title, blocks, footer = self.cs.status_blocks(cols)
                every = self.cs.block_keys(blocks)
                item = ("shelved", "shelf0")
                self.assertEqual(every, {GROUP} | {("shelved", f"shelf{n}") for n in range(4)})
                for opened in (set(), {GROUP}, {GROUP, item}, every, {item}):
                    body, keys = self.cs.unfold(blocks, opened)
                    starts = self.cs.block_starts(blocks, opened)
                    self.assertEqual(len(body), len(keys))
                    self.assertEqual(starts, {key: keys.index(key) for key in keys if key})
                    for rows in (4, 9, 80):
                        for requested_top in (0, 1, 9999):
                            with self.subTest(lang=lang, cols=cols, rows=rows,
                                              opened=opened, top=requested_top):
                                view, top, rowmap = self.cs.dash_view(title, body, rows, requested_top, footer)
                                self.assertLessEqual(len(view), rows)
                                self.assertGreaterEqual(top, 0)
                                for row, at in enumerate(rowmap):
                                    _, clicks, _ = self.cs.dash_input(
                                        f"\x1b[<0;1;{row + 1}M".encode(), rows - 3)
                                    action = self.cs.click_action(clicks[0], rowmap, keys, blocks, opened)
                                    if row == 0:
                                        self.assertEqual(action, ("focus", None))
                                    elif at is None or keys[at] is None:
                                        self.assertIsNone(action)
                                    else:
                                        self.assertEqual(action, ("fold", keys[at]))
                                for row in (-1, len(rowmap), 9999):
                                    self.assertIsNone(self.cs.click_action(row, rowmap, keys, blocks, opened))
                # Actual parent clicks retain the child's state but hide all of its lines.
                opened = {GROUP, item}
                original = self.cs.unfold(blocks, opened)
                for _ in range(2):
                    body, keys = self.cs.unfold(blocks, opened)
                    starts = self.cs.block_starts(blocks, opened)
                    _, _, rowmap = self.cs.dash_view(title, body, len(body) + 1, 0)
                    row = rowmap.index(starts[GROUP])
                    action = self.cs.click_action(row, rowmap, keys, blocks, opened)
                    self.assertEqual(action, ("fold", GROUP))
                    opened ^= {action[1]}
                    if GROUP not in opened:
                        self.assertNotIn(item, self.cs.unfold(blocks, opened)[1])
                self.assertEqual(self.cs.unfold(blocks, opened), original)

    def test_dashboard_loop_tab_opens_hidden_workers_and_scrolls_then_folds_all(self):
        for lang in ("zh", "en"):
            self.language(lang)
            self.seed(3, "long text 中文 " * 20)
            renders, views = [], []
            unfold, dash_view = self.cs.unfold, self.cs.dash_view

            def capture(blocks, opened):
                body, keys = unfold(blocks, opened)
                renders.append((frozenset(opened), body, keys))
                return body, keys

            def view(*args):
                result = dash_view(*args)
                views.append((args, result))
                return result

            # Run the real input loop, without a real terminal, tmux pane or state changes.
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
                self.cs.show_dashboard("status")
            self.assertEqual(len(renders), 5)
            self.assertEqual(renders[0][0], frozenset())
            self.assertEqual(len(renders[1][0]), 5)  # active worker, group, three hidden workers
            self.assertTrue(all(key in renders[1][0] for key in renders[1][2] if key))
            self.assertGreater(len(renders[1][1]), 20)
            self.assertEqual([result[1] for _, result in views], [0, 0, 1, 0, 0])
            self.assertEqual(renders[-1], renders[0])
            # The j/k-generated viewport must still map mouse clicks to the right child.
            _, (_, _, rowmap) = views[2]
            blocks = self.cs.status_blocks(48)[1]
            opened, _, keys = renders[2]
            for row, at in enumerate(rowmap):
                if at is not None and keys[at] and keys[at][0] == "shelved":
                    self.assertEqual(self.cs.click_action(row, rowmap, keys, blocks, opened),
                                     ("fold", keys[at]))
            self.assertTrue(any(at is not None and keys[at] and keys[at][0] == "shelved" for at in rowmap))


if __name__ == "__main__":
    unittest.main()
