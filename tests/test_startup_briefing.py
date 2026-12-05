"""Startup briefing compression: active workers stay in full, shelved workers are capped to
the most recent N with total count and a hint to run `claudesec status`, manual `claudesec status`
still prints every shelved worker, and `secretary-notes.md` summary + queue + notices are preserved
without being truncated away by a huge shelved table.

    PYTHONPATH=tests python3 -m unittest tests/test_startup_briefing.py
"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load


class StartupBriefing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "zh"}))
        self.cs.external_sessions = lambda: []
        self.cs.alive_windows = lambda: {"@1"}
        self.cs.spend_today_line = lambda **kw: ""
        self.cs.worker_usage = lambda workers: {n: None for n in workers}
        self.cs.worker_moneys = lambda workers: {n: "" for n in workers}

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_many_shelved(self, count=40):
        workers = {
            "active-w": {
                "status": "PROGRESS",
                "dir": "/tmp/proj-active",
                "model": "sonnet",
                "task": "active task",
                "last_summary": "doing active work",
                "window": "@1",
            },
        }
        for i in range(1, count + 1):
            workers[f"old-{i:03d}"] = {
                "status": "SHELVED",
                "dir": f"/tmp/proj-{i:03d}",
                "model": "sonnet",
                "shelved_at": f"2026-11-{(i % 28) + 1:02d}T{i % 24:02d}:00:00+08:00",
                "shelf_summary": f"shelved summary #{i:03d} " + ("detail " * 8),
                "window": None,
            }
        # Make the last 5 clearly the newest when count >= 5
        if count >= 5:
            for offset, day in enumerate(("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05")):
                idx = count - 4 + offset
                workers[f"old-{idx:03d}"]["shelved_at"] = f"{day}T12:00:00+08:00"
        (self.home / "registry.json").write_text(json.dumps({"focus": "active-w", "workers": workers}))

    def test_briefing_caps_shelved_and_preserves_notes_queue_notices(self):
        self._seed_many_shelved(60)
        (self.home / "secretary-notes.md").write_text("# 当前局面\n- 重点推进侧边栏与上下文压缩\n")
        (self.home / "queue.md").write_text(
            "# 决策队列\n\n## 待问\n\n- #1 [active-w] 要不要开启默认边栏？（推荐开启）\n\n## 已定\n"
        )
        (self.home / "notices.md").write_text(
            "# 待办事项\n\n## 待办\n\n- #1 验收新功能\n\n## 已办\n"
        )

        brief = self.cs.secretary_startup_briefing()
        # Active worker is present
        self.assertIn("active-w", brief)
        # Most recent 5 shelved workers are present, older ones are omitted
        for idx in (56, 57, 58, 59, 60):
            self.assertIn(f"old-{idx:03d}", brief)
        self.assertNotIn("old-001", brief)
        self.assertNotIn("old-010", brief)
        # Total count + status hint present
        self.assertIn("共 60 个", brief)
        self.assertIn("claudesec status", brief)
        # Notes, queue, notices survive intact (not truncated by shelved table)
        self.assertIn("秘书备忘摘要", brief)
        self.assertIn("重点推进侧边栏与上下文压缩", brief)
        self.assertIn("#1 [active-w] 要不要开启默认边栏", brief)
        self.assertIn("#1 验收新功能", brief)
        # Notices should only appear once (not duplicated from cmd_status)
        self.assertEqual(brief.count("#1 验收新功能"), 1)
        self.assertLess(len(brief), 9500)

    def test_manual_cmd_status_still_prints_all_shelved(self):
        self._seed_many_shelved(15)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.cs.cmd_status(None)
        out = buf.getvalue()
        self.assertIn("active-w", out)
        for idx in range(1, 16):
            self.assertIn(f"old-{idx:03d}", out)
        self.assertNotIn("仅列最近", out)

    def test_notes_summary_truncates_large_notes_cleanly(self):
        self._seed_many_shelved(2)
        long_notes = "\n".join(f"- 备忘条目 {i}: " + ("x" * 60) for i in range(60))
        (self.home / "secretary-notes.md").write_text(long_notes)
        brief = self.cs.secretary_startup_briefing()
        self.assertIn("秘书备忘摘要", brief)
        self.assertIn("备忘条目 0", brief)
        self.assertIn("已截断", brief)
        self.assertNotIn("备忘条目 59", brief)

    def test_english_briefing_has_no_chinese(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self._seed_many_shelved(10)
        (self.home / "secretary-notes.md").write_text("# Notes\n- Focus on sidebar\n" + ("line\n" * 400))
        brief = self.cs.secretary_startup_briefing()
        self.assertIn("10 total", brief)
        self.assertIn("Secretary notes summary", brief)
        self.assertIn("truncated", brief)
        bad = [c for c in brief if "\u4e00" <= c <= "\u9fff"]
        self.assertEqual(bad, [], f"unexpected Chinese in English briefing: {brief}")


if __name__ == "__main__":
    unittest.main()
