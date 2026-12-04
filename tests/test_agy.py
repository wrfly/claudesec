"""Antigravity CLI (`agy`) integration: worker adapter, dual-mode secretary (`claude` / `agy`),
background alert watcher, protobuf usage parsing, cache hit rate, weekly quota, and USD cost.

    python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from test_external_sessions import load


def _pb_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_f_varint(fn, val):
    return _pb_varint((fn << 3) | 0) + _pb_varint(val)


def _pb_f_bytes(fn, data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return _pb_varint((fn << 3) | 2) + _pb_varint(len(data)) + data


def make_agy_db(path, entries):
    """Build a minimal agy conversation SQLite DB with gen_metadata and steps.
    entries: list of (enum_id, slug, ts_sec, inp, out, cache_read, resp_id)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE gen_metadata (idx integer primary key, data blob, size integer default 0)")
    conn.execute("CREATE TABLE steps (idx integer primary key, metadata blob)")
    seen_enum = {}
    for i, (enum_id, slug, ts_sec, inp, out, cache_read, resp_id) in enumerate(entries):
        usage = (_pb_f_varint(1, enum_id) + _pb_f_varint(2, inp) + _pb_f_varint(3, out)
                 + (_pb_f_varint(5, cache_read) if cache_read else b"")
                 + (_pb_f_bytes(7, resp_id) if resp_id else b""))
        if enum_id not in seen_enum:
            seen_enum[enum_id] = slug
            f1 = _pb_f_bytes(4, usage) + _pb_f_bytes(19, slug.rsplit("-", 1)[0])
            f3 = _pb_f_bytes(28, slug)
            conn.execute("INSERT INTO gen_metadata(idx, data) VALUES (?, ?)",
                         (len(seen_enum) - 1, _pb_f_bytes(1, f1) + _pb_f_bytes(3, f3)))
        meta = _pb_f_bytes(1, _pb_f_varint(1, int(ts_sec))) + _pb_f_bytes(9, usage)
        conn.execute("INSERT INTO steps(idx, metadata) VALUES (?, ?)", (i, meta))
    conn.commit()
    conn.close()


class AgyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "state"
        self.home.mkdir()
        self.saved_env = {k: os.environ.get(k) for k in (
            "CLAUDESEC_WORKER", "CLAUDESEC_SECRETARY", "CLAUDESEC_SECRETARY_AGENT",
            "ANTIGRAVITY_CONVERSATION_ID", "CURSOR_CONVERSATION_ID", "CLAUDE_CONFIG_DIR",
        )}
        for k in self.saved_env:
            os.environ.pop(k, None)
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "claude")
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.alerts = []
        self.cs.raise_alert = self.alerts.append

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def run_hook(self, fn, payload, env_extra=None):
        saved = {}
        for k, v in (env_extra or {}).items():
            saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        out, old_in = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(json.dumps(payload))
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


class AgyWorker(AgyBase):
    def workers(self, **workers):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": workers}))

    def test_named_group_hooks_preserve_user_and_secretary_groups(self):
        agy = self.cs.AGENTS["agy"]
        path = agy.hooks_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        user_group = {"Stop": [{"type": "command", "command": "echo mine"}]}
        path.write_text(json.dumps({"my-hook": user_group}))
        agy.install()
        self.cs.install_agy_secretary_hooks()
        conf = json.loads(path.read_text())
        self.assertEqual(conf["my-hook"], user_group)
        self.assertIn("claudesec-worker", conf)
        self.assertIn("claudesec-secretary", conf)
        self.assertEqual(sorted(conf["claudesec-worker"]), ["PreInvocation", "SessionStart", "Stop"])
        self.assertEqual(sorted(conf["claudesec-secretary"]), ["PreInvocation", "PreToolUse", "SessionStart", "Stop"])
        # Idempotent second install does not create an extra backup
        backups_before = list(path.parent.glob(path.name + ".bak-claudesec-*"))
        agy.install()
        self.cs.install_agy_secretary_hooks()
        self.assertEqual(list(path.parent.glob(path.name + ".bak-claudesec-*")), backups_before)
        # Guarded commands exit 0 with empty output outside worker/secretary
        for group_name in ("claudesec-worker", "claudesec-secretary"):
            cmd = conf[group_name]["Stop"][0]["command"].replace(str(self.cs.SELF), "/bin/false")
            r = subprocess.run(["sh", "-c", cmd], env={k: v for k, v in os.environ.items()
                                                       if k not in ("CLAUDESEC_WORKER", "CLAUDESEC_SECRETARY")},
                               capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout), (0, ""), group_name)

    def test_worker_command_and_hooks_lifecycle(self):
        cfg = self.cs.config()
        d = self.root / "work"
        d.mkdir()
        cmd = self.cs.AGENTS["agy"].command("w", "gemini-4-hydrogen-high", d, cfg, resume="conv-1", prompt=True)
        self.assertTrue(cmd.startswith("CLAUDESEC_WORKER=w "))
        self.assertIn("--model gemini-4-hydrogen-high", cmd)
        self.assertIn("--mode auto", cmd)
        self.assertIn("--resume conv-1", cmd)
        self.assertIn("-i ", cmd)
        self.assertIn(str(d / "initial.md"), cmd)

        self.cs.secretary_alive = lambda: True
        self.workers(w={"status": "STARTING", "agent": "agy", "window": "@1", "dir": str(d), "task": "t"})
        self.cs.worker_dir("w").mkdir(parents=True, exist_ok=True)
        (self.cs.worker_dir("w") / "prompt.md").write_text("AGY WORKER RULES")

        start_out = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_start("agy"), {"conversationId": "conv-42"}, {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(start_out["injectSteps"][0]["systemMessage"]["systemMessage"], "AGY WORKER RULES")
        self.assertEqual(self.cs.read_registry()[1]["w"]["session"], "conv-42")

        # Stop without report nags once with decision: continue; second stop (continuationActive) stops
        stop1 = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_stop("agy"),
            {"terminationReason": "NO_TOOL_CALL", "continuationActive": False}, {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(stop1["decision"], "continue")
        stop2 = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_stop("agy"),
            {"terminationReason": "NO_TOOL_CALL", "continuationActive": True}, {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(stop2, {})

        # Error termination marks API_ERROR and alerts secretary
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"terminationReason": "ERROR", "continuationActive": False}, {"CLAUDESEC_WORKER": "w"})
        self.assertEqual(self.cs.read_registry()[1]["w"]["status"], "API_ERROR")
        self.assertTrue(any("Antigravity" in a for a in self.alerts))

    def test_report_refuses_agy_subagent_conversation(self):
        self.workers(w={"status": "PROGRESS", "agent": "agy", "session": "parent-conv", "dir": "/tmp", "task": "t"})
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "child-subagent-conv"
        old_in = sys.stdin
        sys.stdin = io.StringIO("TYPE: DONE\nDID: x\nRESULT: y\nDECISIONS: none\n")
        try:
            with self.assertRaises(SystemExit) as cm:
                self.cs.cmd_report(SimpleNamespace(name="w"))
            self.assertIn("subagent", str(cm.exception))
        finally:
            sys.stdin = old_in


class DualModeSecretary(AgyBase):
    def setUp(self):
        super().setUp()
        (self.home / "config.json").write_text(json.dumps({
            "language": "en", "secretary_agent": "agy", "agy_secretary_model": "gemini-4-hydrogen-high"}))
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.secretary_pane = lambda sess: "%0"
        self.cs.ensure_reminder_checker = lambda: ""

    def test_dual_mode_selection_and_argv(self):
        self.assertEqual(self.cs.secretary_agent(), "agy")
        self.assertEqual(self.cs.secretary_agent(override="claude"), "claude")
        self.assertEqual(self.cs.secretary_memory_dir(), self.home / "memory")
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.assertEqual(self.cs.secretary_agent(), "claude")
        self.assertNotEqual(self.cs.secretary_memory_dir(), self.home / "memory")

        (self.home / "config.json").write_text(json.dumps({
            "language": "en", "secretary_agent": "agy", "agy_secretary_model": "gemini-4-hydrogen-high"}))
        orig_which = self.cs.shutil.which
        self.cs.shutil.which = lambda c: "/usr/bin/agy" if c == "agy" else orig_which(c)
        try:
            exe, argv = self.cs.agy_secretary_argv(self.cs.config(), sid="conv-9", extra_args=["--sandbox"])
        finally:
            self.cs.shutil.which = orig_which
        self.assertEqual(exe, "/usr/bin/agy")
        self.assertEqual(argv, ["/usr/bin/agy", "--mode", "auto", "--model", "gemini-4-hydrogen-high",
                                "--resume", "conv-9", "--sandbox"])

    def test_agy_secretary_resume_liveness_and_hooks(self):
        make_agy_db(self.cs.agy_dir() / "conversations" / "sec-conv.db",
                    [(1527, "gemini-4-hydrogen-low", time.time(), 1000, 10, 3000, "r1")])
        (self.home / "secretary.session").write_text("sec-conv\n")
        self.assertEqual(self.cs.secretary_resume_id("secretary"), ("sec-conv", None))

        # Holder & session identity
        self.cs.update_agy_secretary_state(pid=os.getpid() + 999999, session_id="sec-conv",
                                           status="idle", updated_at=time.time() - 600, pane="%0")
        self.cs.process_alive = lambda pid: True
        self.cs.process_stat = lambda pid: ("S", "12345")
        self.assertTrue(self.cs.secretary_alive())
        self.assertGreaterEqual(self.cs.secretary_idle_minutes(), 9.5)

        # SessionStart injects rules + agy addendum + briefing
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_session_start,
            {"conversationId": "sec-conv"}, {"CLAUDESEC_SECRETARY": "1"}))
        sys_msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Antigravity CLI（agy）秘书模式说明", sys_msg)
        self.assertIn("claudesec send", sys_msg)

        # PreInvocation injects PROGRESS once on invocationNum=1, not on invocationNum=2
        (self.home / self.cs.PROGRESS_INBOX).write_text(
            json.dumps({"name": "w1", "at": "2026-12-04T14:00:00+08:00", "text": "TYPE: PROGRESS\nDID: built\nNEXT: test"}) + "\n")
        p1 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-conv", "invocationNum": 1, "initialNumSteps": 2, "lastUserInput": "status?"},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertIn("built", p1["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertTrue((self.home / self.cs.USER_TURN).exists())

        p2 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-conv", "invocationNum": 2, "initialNumSteps": 2, "lastUserInput": "status?"},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertEqual(p2, {})

        # PreToolUse on ask_question: first time gives heads-up, second time allows & moves queue #1 to doing
        (self.home / "queue.md").write_text("# Queue\n\n## 待问\n- #1 pick A or B\n\n## 待答\n\n## 已处理\n")
        ask1 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_ask,
            {"toolCall": {"name": "ask_question", "args": {"questions": [{"header": "#1", "question": "pick"}]}}},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertEqual(ask1["decision"], "deny")
        ask2 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_ask,
            {"toolCall": {"name": "ask_question", "args": {"questions": [{"header": "#1", "question": "pick"}]}}},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertEqual(ask2["decision"], "allow")
        self.assertEqual(self.cs.queue_item_section("1"), "doing")

        # Stop clears USER_TURN, marks idle; ERROR requeues inflight alerts with backoff
        alerts = self.home / "alerts"
        (alerts / "delivered").mkdir(parents=True, exist_ok=True)
        (alerts / "delivered" / "a1.txt").write_text("worker w1 DONE")
        (alerts / "inflight.json").write_text(json.dumps(["a1.txt"]))
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"terminationReason": "ERROR"}, {"CLAUDESEC_SECRETARY": "1"})
        self.assertFalse((self.home / self.cs.USER_TURN).exists())
        self.assertEqual(self.cs.read_agy_secretary_state()["status"], "idle")
        self.assertTrue((alerts / "a1.txt").exists())
        self.assertGreater(self.cs.read_agy_secretary_state()["quiet_until"], time.time())

        # Non-user turn (alert message) denies ask_question
        self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-conv", "invocationNum": 1, "initialNumSteps": 5, "lastUserInput": "[claudesec notice]\nfoo"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.assertFalse((self.home / self.cs.USER_TURN).exists())
        ask_denied = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_ask,
            {"toolCall": {"name": "ask_question", "args": {"questions": [{"header": "#1", "question": "pick"}]}}},
            {"CLAUDESEC_SECRETARY": "1"}))
        self.assertEqual(ask_denied["decision"], "deny")

    def test_agy_prompt_box_detection_and_alert_batching(self):
        idle_screen = "────────────────\n>\n────────────────\n? for shortcuts        auto · Gemini 4 Hydrogen · low\n"
        draft_screen = "────────────────\n> hello world\n────────────────\n? for shortcuts\n"
        busy_screen = "────────────────\n>\n────────────────\n? for shortcuts   ctrl+c to interrupt\n"
        busy_esc_screen = "────────────────\n>\n────────────────\nesc to cancel     auto · Gemini 4 Hydrogen · low\n"
        dialog_screen = "Do you trust this folder?\nEnter to confirm\n? for shortcuts\n>\n"
        self.assertTrue(self.cs.agy_prompt_box_empty(idle_screen))
        self.assertFalse(self.cs.agy_prompt_box_empty(draft_screen))
        self.assertFalse(self.cs.agy_prompt_box_empty(busy_screen))
        self.assertFalse(self.cs.agy_prompt_box_empty(busy_esc_screen))
        self.assertFalse(self.cs.agy_prompt_box_empty(dialog_screen))

        alerts = self.home / "alerts"
        alerts.mkdir()
        (alerts / "1.txt").write_text("worker a DONE")
        payload = self.cs.format_and_take_alert_batch(sorted(alerts.glob("*.txt")))
        self.assertTrue(payload.startswith("[claudesec notice]\n"))
        self.assertIn("worker a DONE", payload)
        self.assertFalse((alerts / "1.txt").exists())
        self.assertTrue((alerts / "delivered" / "1.txt").exists())
        self.assertEqual(json.loads((alerts / "inflight.json").read_text()), ["1.txt"])

    def test_alert_batch_prefixes_notice_and_error_by_what_each_one_is(self):
        alerts = self.home / "alerts"
        alerts.mkdir()
        (alerts / "1.txt").write_text("[定时任务 r7] due 09:00Z, for w: check the build")
        (alerts / "2.txt").write_text("worker w is stuck on a confirmation dialog, waiting for the user")
        (alerts / "3.txt").write_text("[budget] the window is frozen")
        payload = self.cs.format_and_take_alert_batch(sorted(alerts.glob("*.txt")))
        # errors first, then notices, each group under one prefix
        self.assertTrue(payload.startswith("[claudesec error]\n"), payload)
        lines = payload.splitlines()
        self.assertIn("stuck on a confirmation dialog", lines[1])
        self.assertEqual(lines[2], "")
        self.assertEqual(lines[3], "[claudesec notice]")
        self.assertIn("[定时任务 r7]", lines[4])
        self.assertIn("[budget]", lines[5])

    def test_a_batch_of_only_errors_takes_the_error_prefix(self):
        alerts = self.home / "alerts"
        alerts.mkdir()
        (alerts / "1.txt").write_text("worker w 卡在一个确认对话框上，等用户在窗口 w 里处理：Bash rm -rf build")
        payload = self.cs.format_and_take_alert_batch(sorted(alerts.glob("*.txt")))
        self.assertTrue(payload.startswith("[claudesec error]\n"))
        self.assertIn("Bash rm -rf build", payload)

    def test_kinds_fall_back_to_notice_when_unsure(self):
        self.assertEqual(self.cs.alert_kind("worker a DONE"), "notice")
        self.assertEqual(self.cs.alert_kind(""), "notice")
        self.assertEqual(self.cs.alert_kind("[闲置] 窗口闲置 15 分钟"), "notice")
        self.assertEqual(self.cs.alert_kind("[claudesec 预算] 已恢复"), "notice")
        self.assertEqual(self.cs.alert_kind("[残留] w 没在跑，但它留下的东西还在"), "error")
        self.assertEqual(self.cs.alert_kind("[claudesec watchdog] heartbeat failed"), "error")
        self.assertEqual(self.cs.alert_kind("worker w 这一轮因 API 错误中断"), "error")
        self.assertEqual(self.cs.alert_kind("worker w 卡住 12 分钟以上了"), "error")

    def test_send_and_report_work_for_claude_workers_under_agy_secretary(self):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "cw": {"status": "PROGRESS", "agent": "claude", "model": "claude-sonnet-5-5",
                   "window": "@2", "dir": "/tmp", "task": "t"}}}))
        self.cs.agent_running = lambda w: True
        self.cs.worker_busy = lambda n, w: False
        sent = []
        self.cs.send_text = lambda n, w, text, by="secretary": sent.append((n, text))
        old_in = sys.stdin
        sys.stdin = io.StringIO("please check tests")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.cs.cmd_send(SimpleNamespace(name="cw"))
        finally:
            sys.stdin = old_in
        self.assertEqual(sent, [("cw", "please check tests")])

        # Claude worker can also report DONE via `claudesec report` when secretary is agy
        self.cs.secretary_alive = lambda: True
        old_in = sys.stdin
        sys.stdin = io.StringIO("TYPE: DONE\nDID: fixed\nRESULT: green\nDECISIONS: none\n")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.cs.cmd_report(SimpleNamespace(name="cw"))
        finally:
            sys.stdin = old_in
        self.assertTrue(any("cw" in a for a in self.alerts))

    def test_rollback_from_agy_to_claude_recovers_claude_session_and_inflight_alerts(self):
        # Prior Claude Code secretary transcript exists under claude_project(HOME)
        proj = self.cs.claude_project(self.home.resolve())
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "claude-sec-old.jsonl").write_text(
            json.dumps({"type": "custom-title", "customTitle": "secretary"}, separators=(",", ":")) + "\n"
            + json.dumps({"type": "user", "message": {"content": "hi"}}, separators=(",", ":")) + "\n"
        )
        # Active agy secretary session recorded in secretary.session + mid-turn inflight alert
        make_agy_db(self.cs.agy_dir() / "conversations" / "agy-sec-1.db",
                    [(1527, "gemini-4-hydrogen-low", time.time(), 1000, 10, 0, "r1")])
        (self.home / "secretary.session").write_text("agy-sec-1\n")
        alerts = self.home / "alerts"
        (alerts / "delivered").mkdir(parents=True, exist_ok=True)
        (alerts / "delivered" / "pending-w.txt").write_text("worker w DONE")
        (alerts / "inflight.json").write_text(json.dumps(["pending-w.txt"]))

        # Switch config back to claude: secretary_resume_id must recover claude-sec-old instead of exiting
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "claude"}))
        sid, stale = self.cs.secretary_resume_id("secretary")
        self.assertEqual(sid, "claude-sec-old")
        self.assertEqual(stale, "agy-sec-1")

        # Requeueing inflight alerts restores them to alerts/ without backoff
        self.assertTrue(self.cs.requeue_inflight_alerts(backoff=0))
        self.assertTrue((alerts / "pending-w.txt").exists())
        self.assertFalse((alerts / "inflight.json").exists())

    def test_cmd_status_prints_spend_and_reminders_in_default_claude_mode(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.spend_today_line = lambda **kw: "Spent today: secretary $1.2 · everything $3.4"
        (self.home / "reminders.json").write_text(json.dumps({
            "next_id": 2,
            "items": [{"id": "r1", "due": "2099-01-01T09:00:00+00:00", "target": "secretary",
                       "text": "check release", "every": None, "status": "pending",
                       "created_at": "2026-12-04T00:00:00+00:00"}],
        }))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cs.cmd_status(None)
        text = out.getvalue()
        self.assertIn("Spent today: secretary $1.2 · everything $3.4", text)
        self.assertIn("check release", text)


class AgyUsageQuotaAndCost(AgyBase):
    def test_protobuf_usage_cache_hit_rate_quota_and_usd(self):
        now_ts = time.time()
        # Secretary agy session: 250k uncached input + 750k cache read (75% hit) + 100k output on gemini-4-hydrogen-high
        # Duplicate resp_id "r1" must be counted once!
        make_agy_db(self.cs.agy_dir() / "conversations" / "sec-agy.db", [
            (1527, "gemini-4-hydrogen-high", now_ts, 250_000, 100_000, 750_000, "r1"),
            (1527, "gemini-4-hydrogen-high", now_ts, 250_000, 100_000, 750_000, "r1"),
        ])
        # Worker agy session: 100k input + 900k cache read (90% hit) + 200k output on gemini-4-neon-high
        make_agy_db(self.cs.agy_dir() / "conversations" / "w-agy.db", [
            (1528, "gemini-4-neon-high", now_ts, 100_000, 200_000, 900_000, "r2"),
        ])
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "agy"}))
        (self.home / "secretary.session").write_text("sec-agy\n")
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w1": {"status": "PROGRESS", "agent": "agy", "session": "w-agy", "dir": "/tmp", "task": "t"},
            "c1": {"status": "PROGRESS", "agent": "cursor", "session": "cur-1", "dir": "/tmp", "task": "t"},
        }}))

        # Pricing: hydrogen [1.50, ..., 0.075, 7.50] => 0.25*1.5 + 0.75*0.075 + 0.1*7.5 = 0.375 + 0.05625 + 0.75 = 1.18125
        # neon [3.00, ..., 0.15, 15.00] => 0.1*3 + 0.9*0.15 + 0.2*15 = 0.3 + 0.135 + 3.0 = 3.435
        usage = self.cs.worker_usage(self.cs.read_registry()[1])
        self.assertEqual(usage["w1"], [100_000, 0, 900_000, 200_000])
        self.assertIsNone(usage["c1"])
        self.assertIn("cache 90%", self.cs.usage_detail(usage["w1"]))

        costs = self.cs.worker_cost(self.cs.read_registry()[1])
        self.assertAlmostEqual(costs["w1"], 3.435, places=4)
        self.assertIsNone(costs["c1"])

        # Weekly + 5h quota parsing & epoch-0 inactive group filtering
        sample_usage_json = json.dumps({
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly", "window": "weekly",
                            "remaining_fraction": 0.708,
                            "reset_time": "2026-12-11T04:28:48Z",
                        },
                        {
                            "id": "gemini-5h", "window": "5h",
                            "remaining_fraction": 0.98,
                            "reset_time": "2026-12-04T11:13:48Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [{
                        "id": "3p-weekly", "window": "weekly",
                        "remaining_fraction": 1.0,
                        "reset_time": "1970-01-01T00:00:00Z",
                    }],
                },
            ]}},
        })
        buckets = self.cs.parse_agy_usage_json(sample_usage_json)
        self.assertEqual(len(buckets), 3)
        now_dt = dt.datetime(2026, 12, 4, 6, 28, 48, tzinfo=dt.timezone.utc)
        self.assertEqual(self.cs.agy_quota_summary({"buckets": buckets}, now_dt=now_dt),
                         "5h 98% (4h45m) / 7d 71% (6d22h)")

        # Stub cached quota and verify spend_today_line() and `claudesec cost`
        self.cs.agy_quota = lambda *a, **kw: {"fetched_at": time.time(), "buckets": buckets}
        self.cs.format_reset_left = lambda iso, now_dt=None: "4h45m" if "11:13" in iso else ("6d22h" if "2026-12-11" in iso else "")
        line = self.cs.spend_today_line()
        self.assertIn("secretary $1.2", line)
        self.assertIn("everything $4.6", line)
        self.assertIn("2.3M tok", line)
        self.assertIn("cache 82%", line)
        self.assertIn("agy quota 5h 98% (4h45m) / 7d 71% (6d22h)", line)

        out, saved_argv = io.StringIO(), sys.argv
        sys.argv = ["claudesec", "cost"]
        try:
            with contextlib.redirect_stdout(out):
                self.cs.main()
        finally:
            sys.argv = saved_argv
        text = out.getvalue()
        self.assertIn("gemini-4-hydrogen-high", text)
        self.assertIn("gemini-4-neon-high", text)
        self.assertIn("75%", text)
        self.assertIn("90%", text)
        self.assertIn("82%", text)
        self.assertIn("$4.6", text)
        self.assertIn("agy weekly quota remaining: 5h 98% (4h45m) / 7d 71% (6d22h)", text)


if __name__ == "__main__":
    unittest.main()
