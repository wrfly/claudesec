"""Worker right-side live plan/steps sidebar:
- agy transcript.jsonl `update_steps`, thinking, and recent tool actions extraction
- Claude Code transcript `TodoWrite` / `TaskCreate`+`TaskUpdate` and actions extraction
- Cursor/Codex fallback from PROGRESS NEXT and task.md
- `worker_sidebar_blocks` rendering in zh and en
- `arrange_worker_sidebar` width adaptation, toggle, and focus preservation
- `resolve_worker_pane` / `worker_pane` safety so `pane_text`, `peek`, `send_text`, `interrupt`,
  and `agent_running` never target the sidebar pane.

    PYTHONPATH=tests python3 -m unittest tests/test_worker_sidebar.py
"""
import contextlib
import io
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from test_external_sessions import load


def _plain_lines(blocks, cols=44):
    out = []
    for _, lines, _ in blocks:
        for segs in lines:
            out.append("".join(t for _, t in segs))
    return "\n".join(out)


class WorkerSidebarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "zh"}))
        self.agy_data = self.home / "agy-data"
        self._old_agy = os.environ.get("AGY_DATA_DIR")
        os.environ["AGY_DATA_DIR"] = str(self.agy_data)
        self.cs.worker_usage = lambda workers: {n: [12000, 0, 48000, 3500] for n in workers}
        self.cs.worker_moneys = lambda workers: {n: "$0.18" for n in workers}
        self.cs.worker_busy = lambda name, w: True
        self.cs.worker_git_summary = lambda d, cache=None, ttl=8.0: ("main", 2)

    def tearDown(self):
        if self._old_agy is None:
            os.environ.pop("AGY_DATA_DIR", None)
        else:
            os.environ["AGY_DATA_DIR"] = self._old_agy
        self.tmp.cleanup()

    def _write_agy_transcript(self, sid, entries):
        p = self.agy_data / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n")
        return p

    def test_agy_live_plan_extracts_update_steps_thinking_and_actions(self):
        sid = "conv-agy-1"
        steps_payload = json.dumps([
            {"status": "done", "title": "Inspect codebase"},
            {"status": "in_progress", "title": "Implement sidebar"},
            {"status": "pending", "title": "Run full test suite"},
        ])
        self._write_agy_transcript(sid, [
            {
                "step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE",
                "model": "gemini-4-neon-medium",
                "thinking": "Checking bin/claudesec dashboard layout first.",
                "tool_calls": [
                    {"name": "update_steps", "args": {"steps": steps_payload}},
                    {"name": "read_file", "args": {"Path": '"/repo/bin/claudesec"'}},
                ],
            },
            {
                "step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE",
                "model": "gemini-4-neon-medium",
                "thinking": "Running unit tests to verify sidebar rendering.",
                "tool_calls": [
                    {"name": "run_command", "args": {"toolSummary": '"Run unit tests"'}},
                ],
            },
            {"step_index": 6, "type": "GENERIC", "status": "RUNNING", "content": "running..."},
        ])
        plan = self.cs.agy_live_plan(sid)
        self.assertEqual(plan["source"], "update_steps")
        self.assertEqual(len(plan["steps"]), 3)
        self.assertEqual(plan["steps"][0], {"status": "done", "title": "Inspect codebase"})
        self.assertEqual(plan["steps"][1], {"status": "in_progress", "title": "Implement sidebar"})
        self.assertEqual(plan["steps"][2], {"status": "pending", "title": "Run full test suite"})
        self.assertIn("Running unit tests", plan["thinking"])
        self.assertEqual(plan["actions"][0]["tool"], "read_file")
        self.assertEqual(plan["actions"][0]["detail"], "claudesec")
        self.assertEqual(plan["actions"][-1]["tool"], "run_command")
        self.assertEqual(plan["actions"][-1]["detail"], "Run unit tests")
        self.assertEqual(plan["actions"][-1]["status"], "RUNNING")

    def test_claude_live_plan_extracts_todowrite_and_task_updates(self):
        # 1) TodoWrite
        claude_proj = Path(self.cs.claude_dir()) / "projects" / "test-proj"
        claude_proj.mkdir(parents=True, exist_ok=True)
        sid1 = "cc-todo-1"
        (claude_proj / f"{sid1}.jsonl").write_text("\n".join([
            json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "TodoWrite", "input": {"todos": [
                        {"content": "Read config", "status": "completed"},
                        {"content": "Patch handler", "status": "in_progress"},
                        {"content": "Add tests", "status": "pending"},
                    ]}},
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/app.py"}},
                ]},
            }),
        ]) + "\n")
        plan1 = self.cs.claude_live_plan(sid1)
        self.assertEqual(plan1["source"], "TodoWrite")
        self.assertEqual([(s["status"], s["title"]) for s in plan1["steps"]], [
            ("done", "Read config"), ("in_progress", "Patch handler"), ("pending", "Add tests"),
        ])
        self.assertEqual(plan1["actions"][-1]["tool"], "Edit")
        self.assertEqual(plan1["actions"][-1]["detail"], "app.py")

        # 2) TaskCreate + TaskUpdate
        sid2 = "cc-task-2"
        (claude_proj / f"{sid2}.jsonl").write_text("\n".join([
            json.dumps({
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "TaskCreate", "input": {"id": "1", "subject": "Audit tmux"}},
                    {"type": "tool_use", "name": "TaskCreate", "input": {"id": "2", "subject": "Ship PR"}},
                    {"type": "tool_use", "name": "TaskUpdate", "input": {"taskId": "1", "status": "completed"}},
                    {"type": "tool_use", "name": "TaskUpdate", "input": {"taskId": "2", "status": "in_progress"}},
                ]},
            }),
        ]) + "\n")
        plan2 = self.cs.claude_live_plan(sid2)
        self.assertEqual(plan2["source"], "TaskCreate")
        self.assertEqual([(s["status"], s["title"]) for s in plan2["steps"]], [
            ("done", "Audit tmux"), ("in_progress", "Ship PR"),
        ])

    def test_other_agent_fallback_plan_from_progress_and_task_md(self):
        # Fallback 1: PROGRESS NEXT steps
        self.cs.append_log("cur", "worker→secretary",
                           "TYPE: PROGRESS\nDID: analyzed repo\nNEXT: 1) patch parser; 2) run tests; 3) report done\n")
        plan = self.cs.worker_live_plan("cur", {"agent": "cursor", "session": None})
        self.assertEqual(plan["source"], "progress")
        self.assertEqual(len(plan["steps"]), 3)
        self.assertEqual(plan["steps"][0]["status"], "in_progress")
        self.assertEqual(plan["steps"][0]["title"], "patch parser")
        self.assertEqual(plan["steps"][1]["status"], "pending")

        # Fallback 2: task.md checklist when no PROGRESS
        wd = self.cs.worker_dir("codex-w")
        wd.mkdir(parents=True, exist_ok=True)
        (wd / "task.md").write_text("# Task\n- [x] Clone repo\n- [ ] Fix bug\n")
        plan2 = self.cs.worker_live_plan("codex-w", {"agent": "codex", "session": None})
        self.assertEqual(plan2["source"], "task.md")
        self.assertEqual([(s["status"], s["title"]) for s in plan2["steps"]], [
            ("done", "Clone repo"), ("pending", "Fix bug"),
        ])

    def test_worker_sidebar_blocks_renders_overview_steps_actions_reports_zh_and_en(self):
        sid = "conv-render"
        self._write_agy_transcript(sid, [{
            "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
            "thinking": "Building sidebar renderer.",
            "tool_calls": [
                {"name": "update_steps", "args": {"steps": json.dumps([
                    {"status": "done", "title": "Design layout"},
                    {"status": "in_progress", "title": "Write tests"},
                ])}},
                {"name": "edit_file", "args": {"Path": '"/repo/bin/claudesec"'}},
            ],
        }])
        (self.home / "registry.json").write_text(json.dumps({"focus": "w1", "workers": {
            "w1": {
                "status": "PROGRESS", "agent": "agy", "model": "gemini-4-neon-medium",
                "dir": "/tmp/claudesec", "task": "Add worker sidebar", "window": "@5",
                "session": sid, "started_at": self.cs.now(),
            },
        }}))
        self.cs.append_log("w1", "worker→secretary", "TYPE: PROGRESS\nDID: wired layout\nNEXT: tests\n")

        hdr, blocks, footer = self.cs.worker_sidebar_blocks("w1", 44)
        text = "".join(t for _, t in hdr) + "\n" + _plain_lines(blocks, 44)
        self.assertIn("w1", text)
        self.assertIn("Antigravity", text)
        self.assertIn("main · 2Δ", text)
        self.assertIn("计划与步骤 (1/2)", text)
        self.assertIn("✔", text)
        self.assertIn("Design layout", text)
        self.assertIn("▶", text)
        self.assertIn("Write tests", text)
        self.assertIn("edit_file", text)
        self.assertIn("wired layout", text)

        # English mode must not contain Chinese
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.lang.cache_clear()
        hdr_en, blocks_en, footer_en = self.cs.worker_sidebar_blocks("w1", 44)
        text_en = "".join(t for _, t in hdr_en) + "\n" + _plain_lines(blocks_en, 44) + "\n" + "".join(
            t for line in footer_en for _, t in line
        )
        self.assertIn("Plan & steps (1/2)", text_en)
        self.assertIn("Recent actions", text_en)
        self.assertIn("Recent reports", text_en)
        bad = [c for c in text_en if "\u4e00" <= c <= "\u9fff"]
        self.assertEqual(bad, [], f"unexpected Chinese in English sidebar: {text_en}")

    def test_arrange_worker_sidebar_respects_config_width_and_layout(self):
        calls = []

        def fake_tmux(*args, **kw):
            calls.append(args)
            cmd = args[0]
            if cmd == "list-panes":
                return "%10|worker|0|agy\n"
            if cmd == "display" and "#{window_width}" in args:
                return str(width_box[0])
            if cmd == "split-window":
                return "%11"
            return ""

        self.cs.tmux = fake_tmux
        # 1) Narrow terminal (< 110): should NOT split
        width_box = [90]
        self.cs.arrange_worker_sidebar("@5", "w1")
        self.assertFalse(any(c[0] == "split-window" for c in calls))

        # 2) Wide terminal (>= 110): should split and select back to %10
        calls.clear()
        width_box[0] = 160
        self.cs.arrange_worker_sidebar("@5", "w1")
        splits = [c for c in calls if c[0] == "split-window"]
        self.assertEqual(len(splits), 1)
        self.assertIn("-h", splits[0])
        self.assertIn("%10", splits[0])
        self.assertTrue(any("sidebar show w1" in str(a) for a in splits[0]))
        self.assertTrue(any(c[:4] == ("select-pane", "-t", "%10") or c[:3] == ("select-pane", "-t", "%10") for c in calls))

        # 3) Config disabled: kills existing sidebar pane
        calls.clear()
        (self.home / "config.json").write_text(json.dumps({"worker_sidebar": False}))

        def fake_tmux_with_sb(*args, **kw):
            calls.append(args)
            if args[0] == "list-panes":
                return "%10|worker|0|agy\n%11|worker-sidebar|1|claudesec sidebar show w1\n"
            if args[0] == "display" and "#{window_width}" in args:
                return "160"
            return ""

        self.cs.tmux = fake_tmux_with_sb
        self.cs.arrange_worker_sidebar("@5", "w1")
        self.assertTrue(any(c[:3] == ("kill-pane", "-t", "%11") for c in calls))
        self.assertFalse(any(c[0] == "split-window" for c in calls))

    def test_resolve_worker_pane_protects_peek_pane_text_send_text_interrupt(self):
        calls = []

        def fake_tmux(*args, **kw):
            calls.append(args)
            if args[0] == "list-panes":
                return "%10|worker|0|agy\n%11|worker-sidebar|1|claudesec sidebar show w1\n"
            if args[0] == "capture-pane":
                return "worker prompt >\n"
            if args[0] == "display" and "#{pane_dead}" in args:
                return "0"
            return ""

        self.cs.tmux = fake_tmux
        self.cs.alive_windows = lambda: {"@5"}

        # resolve_worker_pane resolves @5 -> %10
        self.assertEqual(self.cs.resolve_worker_pane("@5"), "%10")
        # pane_text captures %10, not @5 or %11
        txt = self.cs.pane_text("@5")
        self.assertIn("worker prompt", txt)
        cap = [c for c in calls if c[0] == "capture-pane"]
        self.assertEqual(cap[-1][cap[-1].index("-t") + 1], "%10")

        # agent_running checks %10
        w = {"window": "@5", "agent": "cursor", "status": "PROGRESS"}
        self.assertTrue(self.cs.agent_running(w))
        disp = [c for c in calls if c[0] == "display"]
        self.assertEqual(disp[-1][disp[-1].index("-t") + 1], "%10")

        # interrupt sends key to %10
        self.cs.agent_of(w).interrupt("w1", w)
        sk = [c for c in calls if c[0] == "send-keys"]
        self.assertEqual(sk[-1][sk[-1].index("-t") + 1], "%10")

        # send_text pastes to %10
        with mock.patch("subprocess.run"):
            self.cs.send_text("w1", w, "hello", force_paste=True)
        pb = [c for c in calls if c[0] == "paste-buffer"]
        self.assertEqual(pb[-1][pb[-1].index("-t") + 1], "%10")

        # Single-pane window (no sidebar) preserves @5 for compatibility
        self.cs.tmux = lambda *args, **kw: "%10||0|agy\n" if args[0] == "list-panes" else ""
        self.assertEqual(self.cs.resolve_worker_pane("@5"), "@5")

    def test_worker_sidebar_blocks_renders_remote_worker_plan_git_and_host_without_local_git(self):
        local_git_calls = []
        self.cs.worker_git_summary = lambda d, cache=None, ttl=8.0: local_git_calls.append(d) or ("wrong-local", 99)
        self.cs._REMOTE_SIDEBAR_CACHE.clear()
        self.cs._REMOTE_SIDEBAR_INFLIGHT.clear()

        (self.home / "registry.json").write_text(json.dumps({"focus": "rw1", "workers": {
            "rw1": {
                "status": "PROGRESS", "agent": "agy", "model": "default",
                "dir": "/home/dev/github/claudesec", "task": "Fix remote sidebar",
                "window": "@14", "local_window": "@local-4",
                "host": "dev@51.161.160.169", "host_alias": "syd",
                "session": "conv-remote-1", "started_at": self.cs.now(),
            },
        }}))
        self.cs.append_log("rw1", "worker→secretary", "TYPE: PROGRESS\nDID: synced statusline\nNEXT: 1) patch sidebar; 2) test\n")

        # 1) Before remote probe finishes, falls back cleanly to PROGRESS NEXT and never runs local git
        self.cs.remote_worker_sidebar_snapshot = lambda name, w, **kw: {}
        hdr0, blocks0, _ = self.cs.worker_sidebar_blocks("rw1", 46)
        text0 = "".join(t for _, t in hdr0) + "\n" + _plain_lines(blocks0, 46)
        self.assertEqual(local_git_calls, [])
        self.assertIn("[syd]", text0)
        self.assertIn("patch sidebar", text0)
        self.assertIn("synced statusline", text0)
        self.assertNotIn("wrong-local", text0)

        # 2) With remote probe snapshot, renders remote update_steps, thinking, actions, model, and remote git
        snap = {
            "plan": {
                "steps": [
                    {"status": "done", "title": "Audit remote spawn"},
                    {"status": "in_progress", "title": "Add remote sidebar"},
                ],
                "source": "update_steps",
                "thinking": "Wiring remote sidebar snapshot.",
                "actions": [{"tool": "edit_file", "detail": "remote_bridge.py", "status": "RUNNING"}],
                "model": "gemini-4-neon-high",
                "step_count": 7,
            },
            "git": ["fix/remote-ui", 3],
        }
        self.cs.remote_worker_sidebar_snapshot = lambda name, w, **kw: snap
        hdr, blocks, _ = self.cs.worker_sidebar_blocks("rw1", 46)
        text = "".join(t for _, t in hdr) + "\n" + _plain_lines(blocks, 46)
        self.assertEqual(local_git_calls, [])
        self.assertIn("gemini-4-neon-high", text)
        self.assertIn("[syd]", text)
        self.assertIn("fix/remote-ui · 3Δ", text)
        self.assertIn("计划与步骤 (1/2)", text)
        self.assertIn("Audit remote spawn", text)
        self.assertIn("Add remote sidebar", text)
        self.assertIn("edit_file", text)

        # 3) English mode contains no Chinese
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.lang.cache_clear()
        hdr_en, blocks_en, footer_en = self.cs.worker_sidebar_blocks("rw1", 46)
        text_en = "".join(t for _, t in hdr_en) + "\n" + _plain_lines(blocks_en, 46) + "\n" + "".join(
            t for line in footer_en for _, t in line
        )
        self.assertIn("Plan & steps (1/2)", text_en)
        self.assertIn("[syd]", text_en)
        bad = [c for c in text_en if "\u4e00" <= c <= "\u9fff"]
        self.assertEqual(bad, [], f"unexpected Chinese in English remote sidebar: {text_en}")

    def test_remote_worker_sidebar_busy_check_does_zero_sync_ssh_and_thread_error_clears_inflight(self):
        # Load a fresh module so real worker_busy / agent_running are active (not stubbed by setUp).
        cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "zh"}))
        cs._REMOTE_SIDEBAR_CACHE.clear()
        cs._REMOTE_SIDEBAR_INFLIGHT.clear()

        ssh_calls = []

        def fail_host_for(*a, **kw):
            ssh_calls.append(("host_for", a, kw))
            raise AssertionError("sync SSH via host_for must not be called in worker_sidebar_blocks")

        cs.host_for = fail_host_for
        cs.remote_worker_sidebar_snapshot = lambda name, w, **kw: {}

        w_entry = {
            "status": "PROGRESS", "agent": "agy", "model": "gemini-4-neon-high",
            "dir": "/home/dev/github/claudesec", "task": "Busy remote worker",
            "window": "@14", "local_window": "@local-4",
            "host": "dev@51.161.160.169", "host_alias": "syd",
            "session": "conv-busy-1", "started_at": cs.now(),
        }
        (self.home / "registry.json").write_text(json.dumps({"focus": "rw-busy", "workers": {"rw-busy": w_entry}}))
        wdir = self.home / "workers" / "rw-busy"
        wdir.mkdir(parents=True, exist_ok=True)
        (wdir / "busy").write_text("2026-12-07T14:00:00Z")

        # 1) With busy file present -> renders 运行中 with ZERO sync SSH / host_for / agent_running calls
        with mock.patch("subprocess.run", side_effect=AssertionError("subprocess.run must not be called")):
            hdr_busy, _, _ = cs.worker_sidebar_blocks("rw-busy", 46)
        self.assertIn("运行中", "".join(t for _, t in hdr_busy))
        self.assertEqual(ssh_calls, [])

        # 2) Without busy file -> renders 空闲 with ZERO sync SSH calls
        (wdir / "busy").unlink()
        with mock.patch("subprocess.run", side_effect=AssertionError("subprocess.run must not be called")):
            hdr_idle, _, _ = cs.worker_sidebar_blocks("rw-busy", 46)
        self.assertIn("空闲", "".join(t for _, t in hdr_idle))
        self.assertEqual(ssh_calls, [])

        # 3) Thread.start() failure in remote_worker_sidebar_snapshot clears _REMOTE_SIDEBAR_INFLIGHT
        cs2 = load(self.home)
        cs2._REMOTE_SIDEBAR_CACHE.clear()
        cs2._REMOTE_SIDEBAR_INFLIGHT.clear()
        with mock.patch("threading.Thread.start", side_effect=RuntimeError("cannot spawn thread")):
            snap = cs2.remote_worker_sidebar_snapshot("rw-busy", w_entry, blocking=False)
        self.assertEqual(snap, {})
        self.assertEqual(cs2._REMOTE_SIDEBAR_INFLIGHT, set())


if __name__ == "__main__":
    unittest.main()
