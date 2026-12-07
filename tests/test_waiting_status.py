"""WAITING status, optional NOTIFY milestone delivery, and agy background-task stop-hook detection:
- `TYPE: WAITING` lets an agy (or external / Claude) worker end a turn while waiting on CI /
  background commands without being forced into a fake `BLOCKED` ("卡住了" / "you? ← yes").
- `NOTIFY:` on WAITING / PROGRESS wakes the secretary immediately via the notice channel (not error)
  for milestones such as "PR #747 merged, ready to open PR #749" while keeping WAITING/PROGRESS status.
- Dashboard (`status_blocks`), `claudesec status` (`print_workers`), sidebar, `check_stuck`,
  `back_at_work`, `cmd_shelve`, `agy_busy`, delegated `wait`, and `agy_background_tasks` all handle
  WAITING consistently in both zh and en.

    env -u ANTIGRAVITY_CONVERSATION_ID -u CLAUDESEC_WORKER python3 -m unittest tests/test_waiting_status.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from test_external_sessions import load


def _plain(segs):
    return "".join(t for _, t in segs)


class WaitingStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "state"
        self.home.mkdir()
        self.agy_data = self.home / "agy-data"
        self.saved_env = {k: os.environ.get(k) for k in (
            "CLAUDESEC_WORKER", "CLAUDESEC_SECRETARY", "CLAUDESEC_SECRETARY_AGENT",
            "ANTIGRAVITY_CONVERSATION_ID", "CURSOR_CONVERSATION_ID", "CLAUDE_CONFIG_DIR",
            "AGY_DATA_DIR",
        )}
        for k in self.saved_env:
            os.environ.pop(k, None)
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "claude")
        os.environ["AGY_DATA_DIR"] = str(self.agy_data)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "zh"}))
        self.alerts = []
        self.cs.raise_alert = self.alerts.append
        self.cs.secretary_alive = lambda: True
        self.cs.tmux = lambda *a, **k: ""
        self.cs.alive_windows = lambda: {"@1", "@2"}
        self.cs.worker_usage = lambda workers, buckets=None: {n: None for n in workers}
        self.cs.worker_moneys = lambda workers, buckets=None: {n: "" for n in workers}
        self.cs.spend_today_line = lambda: ""

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _workers(self, **workers):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": workers}))

    def _run_io(self, fn, stdin_text, env_extra=None):
        saved = {}
        for k, v in (env_extra or {}).items():
            saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        out, old_in = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(stdin_text)
        try:
            with contextlib.redirect_stdout(out):
                fn()
        finally:
            sys.stdin = old_in
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return out.getvalue()

    def _report(self, name, text):
        return self._run_io(lambda: self.cs.cmd_report(SimpleNamespace(name=name)), text)

    def _stop_agy(self, name, payload):
        raw = self._run_io(
            lambda: self.cs.hook_agent_stop("agy"),
            json.dumps(payload),
            {"CLAUDESEC_WORKER": name},
        )
        return json.loads(raw) if raw.strip() else {}

    def _write_agy_transcript(self, sid, entries):
        p = self.agy_data / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n")
        return p

    # ---- 1. WAITING report + stop hook + progress inbox + back_at_work ----

    def test_waiting_report_satisfies_stop_hook_silently_and_resumes_on_next_turn(self):
        self._workers(**{
            "dep-pr749": {
                "status": "PROGRESS", "agent": "agy", "session": "conv-749",
                "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high",
                "task": "upgrade deps",
            },
        })
        self.cs.watcher_armed = lambda who=None: True
        out = self._report(
            "dep-pr749",
            "TYPE: WAITING\nDID: 已推送 PR #749，后台挂了 gh run watch 等 CI\nNEXT: CI 通过后合并并汇报 DONE\n",
        )
        self.assertIn("recorded: status set to WAITING", out)
        self.assertEqual(self.alerts, [])  # silent: does not wake secretary or alarm user

        focus, workers = self.cs.read_registry()
        self.assertIsNone(focus)  # WAITING does not steal focus
        w = workers["dep-pr749"]
        self.assertEqual(w["status"], "WAITING")
        self.assertIn("PR #749", w["last_summary"])
        self.assertIsNone(w["pending_ask"])
        self.assertTrue((self.cs.worker_dir("dep-pr749") / "reported").exists())
        self.assertNotIn("dep-pr749", self.cs.agy_busy())  # does not consume active LLM concurrency

        # Stop hook lets the turn end cleanly without nagging for BLOCKED
        stop_out = self._stop_agy(
            "dep-pr749",
            {"conversationId": "conv-749", "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
        )
        self.assertEqual(stop_out, {})
        self.assertFalse((self.cs.worker_dir("dep-pr749") / "ended-unreported").exists())
        self.assertEqual(self.alerts, [])

        # Secretary sees WAITING in progress inbox on its next turn
        progress_lines = self.cs.take_progress()
        self.assertEqual(len(progress_lines), 1)
        self.assertIn("（等待中）", progress_lines[0])
        self.assertIn("PR #749", progress_lines[0])
        self.assertIn("CI 通过后合并并汇报 DONE", progress_lines[0])

        # When background `gh run watch` finishes and wakes the next turn, back_at_work resumes to PROGRESS
        self.cs.back_at_work("dep-pr749", new_turn=True)
        w_after = self.cs.read_registry()[1]["dep-pr749"]
        self.assertEqual(w_after["status"], "PROGRESS")
        self.assertTrue(w_after["last_summary"].startswith("等待结束，继续处理"), w_after["last_summary"])
        self.assertIn("dep-pr749", self.cs.agy_busy())

    def test_waiting_with_watch_stop_heal_still_arms_watch(self):
        self._workers(w={
            "status": "PROGRESS", "agent": "agy", "session": "conv-1",
            "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high", "task": "t",
        })
        self.cs.worker_dir("w").mkdir(parents=True, exist_ok=True)
        (self.cs.worker_dir("w") / "prompt.md").write_text("rules with claudesec watch")
        self.cs.watcher_armed = lambda who=None: False

        self._report("w", "TYPE: WAITING\nDID: 等 CI\nNEXT: CI 绿后收尾\n")
        stop1 = self._stop_agy(
            "w", {"conversationId": "conv-1", "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
        )
        self.assertEqual(stop1["decision"], "continue")
        self.assertIn("watch", stop1["reason"])

        # After arming watch, second stop finishes cleanly
        self.cs.watcher_armed = lambda who=None: True
        stop2 = self._stop_agy(
            "w", {"conversationId": "conv-1", "terminationReason": "NO_TOOL_CALL", "executionNum": 1},
        )
        self.assertEqual(stop2, {})

    # ---- 2. NOTIFY milestone delivery ----

    def test_waiting_and_progress_with_notify_wake_secretary_as_notice_not_error(self):
        self._workers(w={
            "status": "PROGRESS", "agent": "agy", "session": "conv-747",
            "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high", "task": "t",
        })
        out = self._report(
            "w",
            "TYPE: WAITING\n"
            "DID: PR #747 已合并，后台等 post-merge CI\n"
            "NEXT: CI 绿后汇报 DONE\n"
            "NOTIFY: PR #747 已合并，可串行开启 PR #749\n",
        )
        self.assertIn("reported to", out)
        self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "WAITING")
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("PR #747 已合并，可串行开启 PR #749", self.alerts[0])
        self.assertEqual(self.cs.alert_kind(self.alerts[0]), "notice")
        # Not duplicated in progress inbox since secretary was already notified
        self.assertEqual(self.cs.take_progress(), [])

        # PROGRESS with NOTIFY also wakes secretary immediately while staying PROGRESS
        out2 = self._report(
            "w",
            "TYPE: PROGRESS\n"
            "DID: 镜像构建完成\n"
            "NEXT: 跑集成测试\n"
            "NOTIFY: 镜像已推送，依赖它的下游任务可以开始了\n",
        )
        self.assertIn("reported to", out2)
        self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "PROGRESS")
        self.assertEqual(len(self.alerts), 2)
        self.assertEqual(self.cs.alert_kind(self.alerts[1]), "notice")

        # NOTIFY: 无 / false / none stays silent
        for inert in ("无", "none", "false", "no"):
            self._report("w", f"TYPE: WAITING\nDID: 等构建\nNEXT: 汇报\nNOTIFY: {inert}\n")
        self.assertEqual(len(self.alerts), 2)

        # Long report digest preserves NOTIFY
        long_text = (
            "TYPE: WAITING\nDID: PR #747 已合并\nNEXT: 等 CI\n"
            "NOTIFY: 可开下一个 PR #749\n" + ("x" * 4500)
        )
        digest = self.cs.report_digest("w", long_text, "WAITING", self.cs.parse_report(long_text))
        self.assertIn("NOTIFY: 可开下一个 PR #749", digest)

    # ---- 3. Status table, dashboard pane, sidebar, check_stuck ----

    def test_status_dashboard_sidebar_and_stuck_check_for_waiting_zh_and_en(self):
        self._workers(**{
            "dep-pr749": {
                "status": "WAITING", "agent": "agy", "session": "conv-749",
                "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high",
                "task": "PR 749", "last_summary": "等 PR #749 CI 完成",
                "last_report_at": self.cs.now(),
            },
            "really-stuck": {
                "status": "BLOCKED", "agent": "agy", "session": "conv-stk",
                "window": "@2", "dir": "/tmp", "model": "gemini-4-neon-high",
                "task": "blocked task", "last_summary": "缺少 prod 凭据",
                "last_report_at": self.cs.now(),
            },
        })

        # Chinese: claudesec status (`print_workers`)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.cs.print_workers(None, self.cs.read_registry()[1])
        table_zh = buf.getvalue()
        wait_line = next(l for l in table_zh.splitlines() if "dep-pr749" in l)
        blk_line = next(l for l in table_zh.splitlines() if "really-stuck" in l)
        self.assertIn("等待中", wait_line)
        self.assertNotIn("卡住", wait_line)
        self.assertNotIn("← 是", wait_line)
        self.assertIn("← 是", blk_line)

        # Chinese: dashboard progress pane (`status_blocks`)
        title_zh, blocks_zh, _ = self.cs.status_blocks(80)
        title_txt = _plain(title_zh)
        self.assertIn("等你 1", title_txt)   # only really-stuck
        self.assertIn("在做 1", title_txt)   # dep-pr749 counts as working, not waiting-on-user
        body_zh = [_plain(l) for l in self.cs.unfold(blocks_zh, set())[0]]
        dep_row = next(l for l in body_zh if "dep-pr749" in l)
        self.assertIn("等待中", dep_row)
        self.assertIn("◌", dep_row)
        self.assertNotIn("卡住了", dep_row)

        # Chinese: worker sidebar
        self.cs.worker_busy = lambda name, w: False
        self.cs.worker_git_summary = lambda d, cache=None, ttl=8.0: None
        hdr_zh, _, _ = self.cs.worker_sidebar_blocks("dep-pr749", 44)
        self.assertIn("等待中", _plain(hdr_zh))

        # check_stuck must not fire on WAITING
        self.cs.pane_text = lambda *a, **k: "> \n? for shortcuts"
        self.cs.user_watching = lambda w: False
        self.assertEqual(self.cs.check_stuck(now_t=1000), [])
        self.assertEqual(self.cs.check_stuck(now_t=2000), [])
        self.assertEqual(self.alerts, [])

        # English rendering
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.lang.cache_clear()
        buf_en = io.StringIO()
        with contextlib.redirect_stdout(buf_en):
            self.cs.print_workers(None, self.cs.read_registry()[1])
        wait_line_en = next(l for l in buf_en.getvalue().splitlines() if "dep-pr749" in l)
        self.assertIn("waiting", wait_line_en)
        self.assertNotIn("← yes", wait_line_en)
        title_en, blocks_en, _ = self.cs.status_blocks(80)
        self.assertIn("you 1", _plain(title_en))
        self.assertIn("working 1", _plain(title_en))
        dep_row_en = next(_plain(l) for l in self.cs.unfold(blocks_en, set())[0] if "dep-pr749" in _plain(l))
        self.assertIn("waiting", dep_row_en)
        hdr_en, _, _ = self.cs.worker_sidebar_blocks("dep-pr749", 44)
        self.assertIn("waiting", _plain(hdr_en))

    # ---- 4. Shelve protection, delegated wait, Claude Code worker WAITING ----

    def test_shelve_protects_waiting_and_delegated_wait_keeps_waiting(self):
        self._workers(w={
            "status": "WAITING", "agent": "agy", "session": "conv-1",
            "window": None, "dir": str(self.home), "model": "gemini-4-neon-high",
            "task": "t", "started_at": "2026-12-07T01:00:00+00:00",
        })
        self.cs.conversation_exists = lambda w: True
        self.cs.append_log("w", "worker→secretary", "TYPE: WAITING\nDID: 等 CI\nNEXT: 合并 PR\n")

        with self.assertRaises(SystemExit) as cm:
            self.cs.cmd_shelve(SimpleNamespace(name="w", note="n", as_name=None, force=False))
        self.assertIn("last report is a WAITING", str(cm.exception))
        self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "WAITING")

        # --force still shelves it, storing status_before="PROGRESS" (settled)
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_shelve(SimpleNamespace(name="w", note="n", as_name=None, force=True))
        w = self.cs.read_registry()[1]["w"]
        self.assertEqual(w["status"], "SHELVED")
        self.assertEqual(w["status_before"], "PROGRESS")

        # Delegated worker reporting WAITING is NOT treated as a final report by final_report()
        self._workers(sub={
            "status": "PROGRESS", "agent": "agy", "session": "conv-sub",
            "window": "@1", "dir": "/tmp", "task": "t", "delegated_by": "boss",
        })
        out = self._report("sub", "TYPE: WAITING\nDID: 等子任务 CI\nNEXT: 收集结果\n")
        self.assertIn("not final for boss", out)
        self.assertIsNone(self.cs.final_report("sub", start=0))

    def test_claude_worker_waiting_via_report_and_sendmessage_hook(self):
        self._workers(cc={
            "status": "PROGRESS", "dir": "/tmp", "task": "t", "session": "s-cc",
            "window": "@1", "model": "claude-opus-5-5",
        })
        # Silent WAITING via `claudesec report` is allowed for Claude Code worker
        out = self._report("cc", "TYPE: WAITING\nDID: 等外部审批\nNEXT: 获批后部署\n")
        self.assertIn("recorded: status set to WAITING", out)
        self.assertEqual(self.cs.read_registry()[1]["cc"]["status"], "WAITING")
        self.assertEqual(self.alerts, [])

        # Silent WAITING via SendMessage is intercepted and recorded (same as PROGRESS)
        raw_deny = self._run_io(
            lambda: self.cs.hook_worker_send("cc"),
            json.dumps({"tool_name": "SendMessage", "tool_input": {
                "to": "secretary", "message": "TYPE: WAITING\nDID: 等 CI\nNEXT: 收尾\n",
            }}),
        )
        self.assertEqual(json.loads(raw_deny)["hookSpecificOutput"]["permissionDecision"], "deny")

        # WAITING with NOTIFY via SendMessage is allowed through to wake secretary
        raw_pass = self._run_io(
            lambda: self.cs.hook_worker_send("cc"),
            json.dumps({"tool_name": "SendMessage", "tool_input": {
                "to": "secretary",
                "message": "TYPE: WAITING\nDID: PR #747 已合\nNEXT: 等 post-merge CI\nNOTIFY: 可开 PR #749\n",
            }}),
        )
        self.assertEqual(raw_pass.strip(), "")

    # ---- 5. agy background task auto-detection (transcript + payload) ----

    def test_agy_background_tasks_ignores_watch_daemon_finished_and_old_tasks(self):
        sid = "conv-bg-1"
        self._write_agy_transcript(sid, [
            # Old task before worker started_at -> ignored
            {
                "step_index": 1, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T00:00:00Z",
                "content": "Tool is running as a background task with task id: conv-bg-1/task-old\nTask Description: sleep 999\n",
            },
            # Planner starts daemon + watch + gh run watch + another task that later finishes
            {
                "step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE",
                "tool_calls": [
                    {"name": "run_command", "args": {"CommandLine": '"npm run dev"', "IsDaemon": "true"}},
                    {"name": "run_command", "args": {"CommandLine": '"/usr/local/bin/claudesec watch"'}},
                    {"name": "run_command", "args": {"CommandLine": '"gh run watch 12345"'}},
                    {"name": "run_command", "args": {"CommandLine": '"pytest -q"'}},
                    {"name": "run_command", "args": {"CommandLine": '"sleep 300"'}},
                ],
            },
            {
                "step_index": 3, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:00Z",
                "content": "Tool is running as a background task with task id: conv-bg-1/task-daemon\nTask Description: npm run dev\n",
            },
            {
                "step_index": 4, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:01Z",
                "content": "Tool is running as a background task with task id: conv-bg-1/task-watch\nTask Description: /usr/local/bin/claudesec watch\n",
            },
            {
                "step_index": 5, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:02Z",
                "content": "Tool is running as a background task with task id: conv-bg-1/task-ci\nTask Description: gh run watch 12345\n",
            },
            {
                "step_index": 6, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:03Z",
                "content": "Tool is running as a background task with task id: conv-bg-1/task-test\nTask Description: pytest -q\n",
            },
            {
                "step_index": 7, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:04Z",
                "content": "Tool is running as a background task with task id: conv-bg-1/task-killed\nTask Description: sleep 300\n",
            },
            # task-test finishes via SYSTEM_MESSAGE
            {
                "step_index": 8, "type": "SYSTEM_MESSAGE", "status": "DONE",
                "content": '[Message] sender=conv-bg-1/task-test content=Task id "conv-bg-1/task-test" finished with result:\nOK',
            },
            # task-killed is killed via manage_task
            {
                "step_index": 9, "type": "PLANNER_RESPONSE", "status": "DONE",
                "tool_calls": [
                    {"name": "manage_task", "args": {"Action": '"kill"', "TaskId": '"conv-bg-1/task-killed"'}},
                ],
            },
        ])
        tasks = self.cs.agy_background_tasks(sid, since_iso="2026-12-07T01:05:00+00:00")
        self.assertEqual(tasks, ["gh run watch 12345"])

    def test_agy_stop_hook_auto_allows_active_bg_task_and_sets_waiting(self):
        sid = "conv-auto-wait"
        self._workers(**{
            "dep-pr749": {
                "status": "PROGRESS", "agent": "agy", "session": sid,
                "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high",
                "task": "PR 749", "last_summary": "已推 PR #749，等待 CI",
                "started_at": "2026-12-07T01:00:00+00:00",
            },
        })
        self.cs.watcher_armed = lambda who=None: True
        self._write_agy_transcript(sid, [
            {
                "step_index": 1, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:05:00Z",
                "content": "Tool is running as a background task with task id: conv-auto-wait/task-1\nTask Description: claudesec watch\n",
            },
            {
                "step_index": 2, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:06:00Z",
                "content": "Tool is running as a background task with task id: conv-auto-wait/task-2\nTask Description: gh run watch 99999\n",
            },
        ])

        # Turn ends without an explicit report while gh run watch is running -> allowed and marked WAITING
        out = self._stop_agy(
            "dep-pr749",
            {"conversationId": sid, "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
        )
        self.assertEqual(out, {})
        self.assertFalse((self.cs.worker_dir("dep-pr749") / "ended-unreported").exists())
        w = self.cs.read_registry()[1]["dep-pr749"]
        self.assertEqual(w["status"], "WAITING")
        self.assertEqual(w["last_summary"], "已推 PR #749，等待 CI")  # keeps worker's own summary
        self.assertEqual(self.alerts, [])

        # Next turn automatically resumes to PROGRESS
        self.cs.back_at_work("dep-pr749", new_turn=True)
        self.assertEqual(self.cs.read_registry()[1]["dep-pr749"]["status"], "PROGRESS")

    def test_agy_stop_hook_still_nags_when_only_watch_is_running_and_mentions_waiting(self):
        sid = "conv-only-watch"
        self._workers(w={
            "status": "PROGRESS", "agent": "agy", "session": sid,
            "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high",
            "task": "t", "started_at": "2026-12-07T01:00:00+00:00",
        })
        self._write_agy_transcript(sid, [
            {
                "step_index": 1, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:05:00Z",
                "content": "Tool is running as a background task with task id: conv-only-watch/task-1\nTask Description: /home/dev/.claudesec-remote/bin/claudesec watch\n",
            },
        ])
        out = self._stop_agy(
            "w",
            {"conversationId": sid, "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
        )
        self.assertEqual(out["decision"], "continue")
        self.assertIn("TYPE: WAITING", out["reason"])
        self.assertIn("BLOCKED", out["reason"])

    def test_agy_stop_hook_payload_background_tasks_auto_allows(self):
        self._workers(w={
            "status": "STARTING", "agent": "agy", "session": "conv-payload",
            "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high", "task": "t",
        })
        self.cs.watcher_armed = lambda who=None: True
        out = self._stop_agy(
            "w",
            {
                "conversationId": "conv-payload",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
                "background_tasks": [
                    {"command": "claudesec watch", "status": "running"},
                    {"command": "gh run watch 777", "status": "running"},
                ],
            },
        )
        self.assertEqual(out, {})
        w = self.cs.read_registry()[1]["w"]
        self.assertEqual(w["status"], "WAITING")
        self.assertIn("gh run watch 777", w["last_summary"])

    def test_agy_auto_waiting_still_triggers_watch_stop_heal_and_peek_shows_waiting(self):
        sid = "conv-heal"
        self._workers(w={
            "status": "PROGRESS", "agent": "agy", "session": sid,
            "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high",
            "task": "t", "started_at": "2026-12-07T01:00:00+00:00",
        })
        self.cs.worker_dir("w").mkdir(parents=True, exist_ok=True)
        (self.cs.worker_dir("w") / "prompt.md").write_text("rules with claudesec watch")
        self.cs.watcher_armed = lambda who=None: False
        self._write_agy_transcript(sid, [{
            "step_index": 1, "type": "GENERIC", "status": "RUNNING",
            "created_at": "2026-12-07T01:05:00Z",
            "content": "Tool is running as a background task with task id: conv-heal/task-1\nTask Description: gh run watch 888\n",
        }])
        stop1 = self._stop_agy(
            "w", {"conversationId": sid, "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
        )
        self.assertEqual(stop1["decision"], "continue")
        self.assertIn("watch", stop1["reason"])
        self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "WAITING")

        # cmd_peek reports waiting with active bg task count
        self.cs.agent_running = lambda w: True
        self.cs.worker_busy = lambda name, w: False
        fake_host = SimpleNamespace(capture_screen=lambda *a, **k: "> \n")
        self.cs.host_for = lambda w: fake_host
        out = self._run_io(lambda: self.cs.cmd_peek(SimpleNamespace(name="w", n=5)), "")
        self.assertIn("等待中（后台任务×1）", out)

    def test_log_and_task_plan_parses_waiting_next_steps(self):
        self.cs.append_log(
            "w", "worker→secretary",
            "TYPE: WAITING\nDID: 等 CI\nNEXT: 1) 合并 PR #749; 2) 验证部署; 3) 汇报 DONE\n",
        )
        plan = self.cs.log_and_task_plan("w")
        self.assertEqual(plan["source"], "progress")
        self.assertEqual(len(plan["steps"]), 3)
        self.assertEqual(plan["steps"][0], {"status": "in_progress", "title": "合并 PR #749"})

    def test_agy_background_tasks_clears_fired_oneshot_timers_and_excludes_cron(self):
        sid = "conv-timer-1"
        base_entries = [
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "tool_calls": [
                    {"name": "schedule", "args": {"DurationSeconds": "60", "Prompt": '"检查 PR #749 CI 状态"'}},
                    {"name": "schedule", "args": {"CronExpression": '"*/5 * * * *"', "Prompt": '"每 5 分钟巡检"'}},
                    {"name": "schedule", "args": {
                        "DurationSeconds": "120", "TimerCondition": '"any"', "Prompt": '"等待超时提醒"',
                    }},
                ],
            },
            {
                "step_index": 2, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:00Z",
                "content": "Tool is running as a background task with task id: conv-timer-1/task-t1\nTask Description: 检查 PR #749 CI 状态\n",
            },
            {
                "step_index": 3, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:01Z",
                "content": "Tool is running as a background task with task id: conv-timer-1/task-cron\nTask Description: 每 5 分钟巡检\n",
            },
            {
                "step_index": 4, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:02Z",
                "content": "Tool is running as a background task with task id: conv-timer-1/task-t2\nTask Description: 等待超时提醒\n",
            },
        ]
        # Before timers fire: pending one-shot timers count; recurring cron is excluded
        self._write_agy_transcript(sid, base_entries)
        self.assertEqual(
            self.cs.agy_background_tasks(sid, since_iso="2026-12-07T01:05:00+00:00"),
            ["检查 PR #749 CI 状态", "等待超时提醒"],
        )

        # Real agy timer wakeup shape: sender=<task-id> content=<original prompt>, NO "finished" word.
        # Firing task-t1 clears task-t1 AND cancels task-t2 (TimerCondition="any").
        fired = base_entries + [{
            "step_index": 5, "type": "SYSTEM_MESSAGE", "status": "DONE",
            "content": (
                "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-12-07T01:11:00Z sender=conv-timer-1/task-t1 "
                "priority=MESSAGE_PRIORITY_HIGH content=检查 PR #749 CI 状态\n"
                "</SYSTEM_MESSAGE>"
            ),
        }]
        self._write_agy_transcript(sid, fired)
        self.assertEqual(self.cs.agy_background_tasks(sid, since_iso="2026-12-07T01:05:00+00:00"), [])

        # Stop hook must NOT treat the fired timer as bg_waiting; it must still nag for a report
        self._workers(w={
            "status": "PROGRESS", "agent": "agy", "session": sid,
            "window": "@1", "dir": "/tmp", "model": "gemini-4-neon-high",
            "task": "t", "started_at": "2026-12-07T01:05:00+00:00",
        })
        stop_out = self._stop_agy(
            "w", {"conversationId": sid, "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
        )
        self.assertEqual(stop_out["decision"], "continue")
        self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "PROGRESS")

    def test_agy_background_tasks_fallback_clears_timer_without_planner_response(self):
        sid = "conv-timer-fallback"
        self._write_agy_transcript(sid, [
            {
                "step_index": 1, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:00Z",
                "content": "Tool is running as a background task with task id: conv-timer-fallback/task-9\nTask Description: 5分钟后检查部署\n",
            },
            {
                "step_index": 2, "type": "SYSTEM_MESSAGE", "status": "DONE",
                "content": "[Message] timestamp=2026-12-07T01:15:00Z sender=conv-timer-fallback/task-9 priority=MESSAGE_PRIORITY_HIGH content=5分钟后检查部署\n",
            },
        ])
        self.assertEqual(self.cs.agy_background_tasks(sid, since_iso="2026-12-07T01:05:00+00:00"), [])

    def test_agy_background_tasks_keeps_still_running_task_even_if_log_says_finished_or_failed(self):
        sid = "conv-still-running"
        entries = [
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                "tool_calls": [
                    {"name": "run_command", "args": {
                        "CommandLine": '"gh run watch 55555"', "NotificationTimeoutSeconds": "300",
                    }},
                ],
            },
            {
                "step_index": 2, "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-12-07T01:10:00Z",
                "content": "Tool is running as a background task with task id: conv-still-running/task-ci\nTask Description: gh run watch 55555\n",
            },
            # Still-running heartbeat whose log body mentions both "finished" and "failed"
            {
                "step_index": 3, "type": "SYSTEM_MESSAGE", "status": "DONE",
                "content": (
                    "<SYSTEM_MESSAGE>\n"
                    '[Message] timestamp=2026-12-07T01:15:00Z sender=conv-still-running/task-ci '
                    'priority=MESSAGE_PRIORITY_HIGH content=Task id "conv-still-running/task-ci" is still running after 5m.\n'
                    "Recent output:\n"
                    "lint job finished (0 failed)\n"
                    "build job still in progress...\n"
                    "</SYSTEM_MESSAGE>"
                ),
            },
        ]
        self._write_agy_transcript(sid, entries)
        self.assertEqual(
            self.cs.agy_background_tasks(sid, since_iso="2026-12-07T01:05:00+00:00"),
            ["gh run watch 55555"],
        )

        # Server restart notice clears all previously running background tasks
        self._write_agy_transcript(sid, entries + [{
            "step_index": 4, "type": "SYSTEM_MESSAGE", "status": "DONE",
            "content": (
                "[Message] timestamp=2026-12-07T01:18:00Z sender=system priority=MESSAGE_PRIORITY_LOW "
                "content=[Notice] All your subagents and background tasks have been stopped due to server restart.\n"
            ),
        }])
        self.assertEqual(self.cs.agy_background_tasks(sid, since_iso="2026-12-07T01:05:00+00:00"), [])

        # Once the real terminal completion arrives, the task is cleared
        self._write_agy_transcript(sid, entries + [{
            "step_index": 4, "type": "SYSTEM_MESSAGE", "status": "DONE",
            "content": (
                '[Message] timestamp=2026-12-07T01:22:00Z sender=conv-still-running/task-ci '
                'priority=MESSAGE_PRIORITY_HIGH content=Task id "conv-still-running/task-ci" finished with result:\n'
                "Command exited with code 0.\n"
            ),
        }])
        self.assertEqual(self.cs.agy_background_tasks(sid, since_iso="2026-12-07T01:05:00+00:00"), [])

    def test_cmd_shelve_protects_registry_waiting_even_after_earlier_done_log(self):
        self._workers(w={
            "status": "WAITING", "agent": "agy", "session": "conv-auto",
            "window": None, "dir": str(self.home), "model": "gemini-4-neon-high",
            "task": "PR 749", "last_summary": "等待后台任务：gh run watch 749",
            "started_at": "2026-12-07T01:00:00+00:00",
        })
        self.cs.conversation_exists = lambda w: True
        # Earlier turn ended with DONE; current turn was auto-marked WAITING without a new log entry
        self.cs.append_log("w", "worker→secretary", "TYPE: DONE\nDID: 上一轮完成\nRESULT: ok\nDECISIONS: 无\n")

        with self.assertRaises(SystemExit) as cm:
            self.cs.cmd_shelve(SimpleNamespace(name="w", note="n", as_name=None, force=False))
        self.assertIn("waiting on a background task", str(cm.exception))
        self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "WAITING")

        # --force and by="exit" / by="model" are still allowed
        for kwargs in ({"by": "exit"}, {"by": "model"}, {"force": True}):
            self._workers(w={
                "status": "WAITING", "agent": "agy", "session": "conv-auto",
                "window": None, "dir": str(self.home), "model": "gemini-4-neon-high",
                "task": "PR 749", "last_summary": "等待后台任务：gh run watch 749",
                "started_at": "2026-12-07T01:00:00+00:00",
            })
            with contextlib.redirect_stdout(io.StringIO()):
                self.cs.cmd_shelve(SimpleNamespace(**{"name": "w", "note": "n", "as_name": None, "force": False, **kwargs}))
            self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "SHELVED", kwargs)

    def test_claude_worker_stop_hook_reminder_mentions_waiting(self):
        self._workers(
            cc={"status": "PROGRESS", "dir": "/tmp", "task": "t", "session": "s1", "window": "@1", "model": "claude-opus-5-5"},
            sub={"status": "PROGRESS", "dir": "/tmp", "task": "t", "session": "s2", "window": "@2",
                 "model": "claude-opus-5-5", "delegated_by": "cc"},
        )
        for name in ("cc", "sub"):
            raw = self._run_io(lambda n=name: self.cs.hook_worker_stop(n), json.dumps({}))
            reply = json.loads(raw)
            self.assertEqual(reply["decision"], "block")
            self.assertIn("TYPE: WAITING", reply["reason"], name)
            self.assertIn("BLOCKED", reply["reason"], name)


if __name__ == "__main__":
    unittest.main()
