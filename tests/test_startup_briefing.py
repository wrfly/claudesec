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
from unittest import mock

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

    def test_startup_instructions_require_a_report_even_without_events_in_both_languages(self):
        for language, report, boot, required in (
            ("zh", self.cs.SECRETARY_STARTUP_REPORT, self.cs.AGY_NEW_WATCH_BOOT,
             ("无论有无待处理事件", "主动", "极简几行", "worker", "待问 / 待答", "待办事项", "最近节点")),
            ("en", self.cs.SECRETARY_STARTUP_REPORT_EN, self.cs.AGY_NEW_WATCH_BOOT_EN,
             ("whether or not there are pending events", "proactively", "few short lines",
              "workers", "To ask / Waiting", "to-dos", "recent milestones")),
        ):
            with self.subTest(language=language):
                (self.home / "config.json").write_text(json.dumps({"language": language}))
                self.cs.lang.cache_clear()
                brief = self.cs.secretary_startup_briefing()
                self.assertIn(report, brief)
                self.assertTrue(report.startswith(self.cs.NOT_USER))
                for phrase in required:
                    self.assertIn(phrase, report)
                self.assertLess(boot.index("claudesec watch"), boot.index(report))
                self.assertNotIn("不要汇报或寒暄", boot)
                self.assertNotIn("say nothing extra", boot)

    def test_claude_startup_report_wakes_an_idle_session_once_per_run(self):
        cs = self.cs
        data = {"hook_event_name": "SessionStart", "session_id": "sec-start", "source": "startup"}
        with mock.patch.object(cs, "in_secretary_pane", return_value=True), \
                mock.patch.object(cs, "hook_input", side_effect=lambda: dict(data)), \
                mock.patch.object(cs, "ensure_reminder_checker", return_value=""), \
                mock.patch.object(cs, "record_secretary_session"), \
                mock.patch.object(cs, "claude_sessions", return_value=[]), \
                mock.patch.object(cs, "current_run", return_value=123) as run, \
                mock.patch.object(cs, "process_stat", return_value=("S", "456")) as stat:
            with contextlib.redirect_stdout(io.StringIO()):
                cs.hook_secretary_session_start()
            alerts = self.home / "alerts"
            files = list(alerts.glob("*.txt"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_text().strip(), cs.SECRETARY_STARTUP_REPORT)
            # SessionStart's existing asyncRewake watcher must actually deliver this notice,
            # including on startup with no user input, worker events, or queue items.
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
                cs.hook_secretary_watch()
            self.assertEqual(exc.exception.code, 2)
            self.assertIn(cs.SECRETARY_STARTUP_REPORT, err.getvalue())
            self.assertEqual(list(alerts.glob("*.txt")), [])
            # /compact and /clear can run SessionStart again (with a different conversation).
            data.update(source="compact", session_id="sec-cleared")
            with contextlib.redirect_stdout(io.StringIO()):
                cs.hook_secretary_session_start()
            self.assertEqual(list(alerts.glob("*.txt")), [])
            # --restart / recovery may resume the same conversation but launch a new process.
            data.update(source="resume")
            run.return_value = 789
            with contextlib.redirect_stdout(io.StringIO()):
                cs.hook_secretary_session_start()
            self.assertEqual(len(list(alerts.glob("*.txt"))), 1)
            # PID reuse must not suppress a later startup report.
            stat.return_value = ("S", "999")
            with contextlib.redirect_stdout(io.StringIO()):
                cs.hook_secretary_session_start()
            self.assertEqual(len(list(alerts.glob("*.txt"))), 2)

    def test_claude_startup_report_in_english_also_applies_to_ttadk(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "ttadk"}))
        with mock.patch.object(self.cs, "in_secretary_pane", return_value=True), \
                mock.patch.object(self.cs, "hook_input", return_value={"source": "resume"}), \
                mock.patch.object(self.cs, "ensure_reminder_checker", return_value=""), \
                mock.patch.object(self.cs, "current_run", return_value=123), \
                mock.patch.object(self.cs, "process_stat", return_value=("S", "456")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.cs.hook_secretary_session_start()
        alert, = (self.home / "alerts").glob("*.txt")
        self.assertEqual(alert.read_text().strip(), self.cs.SECRETARY_STARTUP_REPORT_EN)

    def test_work_manual_requires_startup_reports_for_both_engines(self):
        for agent in ("claude", "ttadk", "agy"):
            with self.subTest(agent=agent):
                text = self.cs.secretary_prompt(agent=agent).read_text()
                self.assertIn("每次启动、新建会话、重启或自动恢复后都主动报告当前状态", text)
                self.assertIn("无论有无待处理事件都要报告", text)
                self.assertNotIn("换新会话，不用告诉用户", text)


if __name__ == "__main__":
    unittest.main()
