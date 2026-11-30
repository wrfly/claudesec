"""The sweep: open queue items and to-dos that may be out of date are pointed out to the secretary,
never removed (the user, 2026-10-27).

    python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load

QUEUE = """# 决策队列

## 记录

- #7 [gone] 一个想法

## 搁置

- #4 [gone] 先放着的（低）

## 待问（按优先级）

- #1 [gone] 它关掉之前问的（中）
- #2 [live] 等 svc !12 合了再说（中）
- #3 [live] svc !12 和 svc !13 一起看（中）
- #5 [live] 很久以前的问题（低）

## 待答

## 已处理
"""


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


class Stale(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.ensure_reminder_checker = lambda: None  # health is covered separately; no real run here
        (self.home / "config.json").write_text(json.dumps({"language": "zh"}))
        # a workspace with two repositories in it, svc and svc-proxy: svc has MRs !12 and !3
        # merged, svc-proxy none (its !3 is still open)
        work = self.home / "work"
        work.mkdir()
        self.make_repo(work, "svc", merged=(12, 3))
        self.make_repo(work, "svc-proxy")
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "live": {"status": "PROGRESS", "task": "t", "dir": str(work), "window": "@1"}}}))
        hist = self.home / "history" / "2026-10"
        hist.mkdir(parents=True)
        (hist / "2026-10-20-gone.md").write_text(
            self.cs.frontmatter(date="2026-10-20", project=str(work), worker="gone", session=None, status="DONE")
            + "## 任务\nt\n")
        (self.home / "queue.md").write_text(QUEUE)
        old = (dt.date.today() - dt.timedelta(days=9)).isoformat()
        (self.home / "queue-meta.json").write_text(json.dumps({"5": {"added": old}, "4": {"added": "2020-01-01"}}))
        (self.home / "notices.md").write_text("# 待办事项\n\n## 待办\n\n- #6 [gone] 去它窗口说 push\n\n## 已完成\n")

    def make_repo(self, work, name, merged=()):
        """A checkout of team/<name> under work, with an MR !N merged for each N in merged."""
        repo = work / name
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "commit", "-q", "--allow-empty", "-m", "start")
        for n in merged:
            git(repo, "checkout", "-q", "-b", f"feat{n}")
            git(repo, "commit", "-q", "--allow-empty", "-m", f"feat{n}")
            git(repo, "checkout", "-q", "main")
            git(repo, "merge", "-q", "--no-ff", f"feat{n}", "-m",
                f"Merge 'feat{n}' into 'main'\n\nSee merge request: !{n}")
        git(repo, "remote", "add", "origin", f"git@example.com:team/{name}.git")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        return repo

    def tearDown(self):
        self.tmp.cleanup()

    def found(self):
        return {(where, n): [key for key, _ in reasons] for where, n, _, _, reasons in self.cs.stale_items()}

    def alerts(self):
        d = self.home / "alerts"
        texts = [p.read_text() for p in sorted(d.glob("*.txt"))] if d.exists() else []
        for p in d.glob("*.txt") if d.exists() else []:
            p.unlink()
        return texts

    def test_what_can_be_told_mechanically(self):
        self.assertEqual(self.found(), {
            ("queue", 1): ["closed"],      # its worker was closed
            ("queue", 2): ["merged:12"],   # every MR it names is merged
            ("queue", 5): ["age:1"],       # waited past stale_days
            ("notice", 6): ["closed"],
        })  # #3 names an unmerged !13; backlog (#4) and ideas (#7) are left alone

    def test_the_secretary_is_told_once_and_nothing_is_removed(self):
        self.cs.check_stale()
        (alert,) = self.alerts()
        self.assertTrue(alert.startswith("[巡检]"))
        for line in ("决策队列 #1 [gone]", "已关闭（2026-10-20 归档）", "!12 都已合入（svc）", "放了 9 天",
                     "待办事项 #6 [gone]", "claudesec queue move 编号 done"):
            self.assertIn(line, alert)
        self.assertEqual((self.home / "queue.md").read_text(), QUEUE)
        self.cs.check_stale()
        self.assertEqual(self.alerts(), [])  # the same reasons aren't repeated
        old = (dt.date.today() - dt.timedelta(days=14)).isoformat()
        (self.home / "queue-meta.json").write_text(json.dumps({"5": {"added": old}}))
        self.cs.check_stale()
        (alert,) = self.alerts()
        self.assertIn("#5", alert)  # another stale_days on: said again
        self.assertNotIn("#1", alert)

    def test_an_item_gone_from_the_files_is_forgotten(self):
        self.cs.check_stale()
        self.alerts()
        (self.home / "notices.md").write_text("# 待办事项\n\n## 待办\n\n## 已完成\n")
        self.cs.check_stale()
        self.assertNotIn("notice:6", json.loads((self.home / "stale.json").read_text()))

    def test_an_mr_is_looked_up_in_the_repository_the_item_names(self):
        # 2026-11-18: "alert-atlas-proxy MR !3" was reported merged because alert-atlas's !3 was
        (self.home / "queue.md").write_text("""# 决策队列

## 待问（按优先级）

- #8 [live] 等 svc-proxy MR !3 合了再说（低）
- #9 [live] 等 svc MR !3 合了再说（低）
- #10 [live] 等 svc !12 和 !13 一起看（低）
- #11 [live] 等 wallet_recharge/svc!12 合了再说（低）
- #12 [live] 等 svc-proxy 的 MR !3 合了再说（低）
- #13 [live] 等 elsewhere MR !3 合了再说（低）
- #14 [live] 等 !12 合了再说（低）

## 待答

## 已处理
""")
        self.assertEqual(self.found(), {("queue", 9): ["merged:3"], ("queue", 11): ["merged:12"],
                                        ("notice", 6): ["closed"]})
        # #8 #12: svc-proxy's !3 is open; #10 #14: a number with no repository named (or one of
        # them without one) can't be told apart from another repository's; #13: not a checkout here

    def test_stale_days_zero_turns_the_age_off(self):
        (self.home / "config.json").write_text(json.dumps({"language": "zh", "stale_days": 0}))
        self.assertNotIn(("queue", 5), self.found())

    def prompt(self, text):
        out, saved = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(json.dumps({"prompt": text}))
        try:
            with contextlib.redirect_stdout(out):
                self.cs.hook_secretary_prompt()
        finally:
            sys.stdin = saved
        return out.getvalue()

    def test_the_first_message_of_the_day_brings_them_all(self):
        context = json.loads(self.prompt("早"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("claudesec review", context)
        self.assertIn("[巡检]", context)
        self.assertIn("决策队列 #2 [live]", context)
        self.assertEqual(self.prompt("再说一句"), "")  # once a day
        self.cs.check_stale()
        self.assertEqual(self.alerts(), [])  # already told

    def test_a_done_or_a_close_has_the_sweep_look_soon(self):
        (self.home / "workers" / "live").mkdir(parents=True)
        self.cs.record_report("live", "TYPE: PROGRESS\nDID: x\nNEXT: y")
        self.assertFalse((self.home / "stale-due").exists())
        self.cs.record_report("live", "TYPE: DONE\nDID: x\nRESULT: y\nDECISIONS: 无")
        self.assertTrue((self.home / "stale-due").exists())
        (self.home / "stale-due").unlink()
        self.cs.tmux = lambda *a, **k: ""
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_close(type("Args", (), {"name": "live"})())
        self.assertTrue((self.home / "stale-due").exists())

    def test_a_to_do_records_when_it_was_added(self):
        saved = sys.argv
        sys.argv = ["claudesec", "notice", "add", "装扩展"]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.cs.main()
        finally:
            sys.argv = saved
        meta = json.loads((self.home / "queue-meta.json").read_text())
        self.assertEqual(meta["8"]["added"], dt.date.today().isoformat())
        self.assertEqual(meta["8"]["at"][:10], dt.date.today().isoformat())

    def test_an_item_added_after_its_worker_closed_isnt_waiting_on_it(self):
        # #200 [deploy], 2026-10-27: asked a day after a worker called deploy was archived
        (self.home / "config.json").write_text(json.dumps({"language": "zh", "stale_days": 0}))
        (self.home / "queue-meta.json").write_text(json.dumps({
            "1": {"added": "2026-10-21"},   # the day after gone's record: a later use of the name
            "6": {"added": "2026-10-20"}}))  # the same day, no time: can't tell, still pointed out
        self.assertEqual(self.found()[("notice", 6)], ["closed"])
        self.assertNotIn(("queue", 1), self.found())

    def test_to_the_second_when_both_times_are_known(self):
        (self.home / "config.json").write_text(json.dumps({"language": "zh", "stale_days": 0}))
        hist = self.home / "history" / "2026-10"
        (hist / "2026-10-20-gone-2.md").write_text(  # the name used again, archived later that day
            self.cs.frontmatter(date="2026-10-20", archived="2026-10-20T15:00:00+08:00", project="",
                                worker="gone", session=None, status="DONE") + "## 任务\nt\n")
        (self.home / "queue-meta.json").write_text(json.dumps({
            "1": {"added": "2026-10-20", "at": "2026-10-20T16:00:00+08:00"},
            "6": {"added": "2026-10-20", "at": "2026-10-20T14:00:00+08:00"}}))
        self.assertEqual(self.found()[("notice", 6)], ["closed"])  # added while it was open
        self.assertNotIn(("queue", 1), self.found())


if __name__ == "__main__":
    unittest.main()
