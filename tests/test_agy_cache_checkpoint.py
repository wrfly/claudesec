"""Agy prompt cache protection, CHECKPOINT compaction self-heal, and soft context reminders:
1. PreInvocation deduplicates full secretary rules by conversation ID (persisted across restarts in
   agy-secretary-sessions.json): resuming the same conversation injects only a lightweight briefing,
   not the 58 KB rules again.
2. GEMINI.md is treated as a static read-only pointer; agy long-term memory index lives in
   memory/INDEX.md, and existing GEMINI.md files are never overwritten.
3. Lightweight CHECKPOINT detection (`agy_latest_checkpoint`) re-injects full secretary rules +
   briefing on the secretary and `prompt.md` + `after_compact(name)` on agy workers (merged into a
   single JSON reply).
4. Soft context reminders (>= 200k or overnight >= 100k) surface in both `claudesec-agy-statusline`
   and secretary PreInvocation without ever auto-rotating sessions.

    env -u ANTIGRAVITY_CONVERSATION_ID -u CLAUDESEC_WORKER PYTHONPATH=tests python3 -m unittest tests/test_agy_cache_checkpoint.py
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

from test_agy import make_agy_db
from test_external_sessions import load


class AgyCacheAndCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "state"
        self.home.mkdir()
        self.saved_env = {k: os.environ.get(k) for k in (
            "CLAUDESEC_WORKER", "CLAUDESEC_SECRETARY", "CLAUDESEC_SECRETARY_AGENT",
            "ANTIGRAVITY_CONVERSATION_ID", "CURSOR_CONVERSATION_ID", "CLAUDE_CONFIG_DIR",
            "CLAUDESEC_CTX_WARN_TOKENS",
        )}
        for k in self.saved_env:
            os.environ.pop(k, None)
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "claude")
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "zh", "secretary_agent": "agy"}))
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.secretary_pane = lambda sess: "%0"
        self.cs.ensure_reminder_checker = lambda: ""
        self.cs.secretary_alive = lambda: True
        self.cs.watcher_armed = lambda who=None: True
        self.alerts = []
        self.cs.raise_alert = self.alerts.append
        (self.home / "user-seen.date").write_text(dt.date.today().isoformat() + "\n")

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _run_hook(self, fn, payload, env_extra=None):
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

    def _write_transcript(self, sid, entries):
        p = self.cs.agy_dir() / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n")
        return p

    # ---- 1. PreInvocation resume dedup across restarts ----

    def test_resume_same_session_after_restart_injects_briefing_only_not_full_rules(self):
        self.cs.update_agy_secretary_state(run_pid=1001, session_id="sec-r1", status="idle", briefing_injected_run=0)
        # 1) Initial SessionStart injects full rules + briefing and persists sid record
        s_out = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_session_start,
            {"conversationId": "sec-r1"}, {"CLAUDESEC_SECRETARY": "1"},
        ))
        s_text = "\n\n".join(s["systemMessage"]["systemMessage"] for s in s_out["injectSteps"])
        self.assertIn("Antigravity CLI（agy）秘书模式说明", s_text)
        self.assertIn("当前状态（来自 registry", s_text)
        self.assertIn("sec-r1", self.cs.read_agy_secretary_sessions())

        # 2) Simulate secretary exit (AGY_SEC_STATE removed) and restart --resume sec-r1 with new run_pid
        (self.home / self.cs.AGY_SEC_STATE).unlink()
        self.cs.update_agy_secretary_state(run_pid=2002, session_id="sec-r1", status="idle", briefing_injected_run=0)
        p1 = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-r1", "invocationNum": 0, "initialNumSteps": 10, "lastUserInput": "继续"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        p1_text = "\n\n".join(s["systemMessage"]["systemMessage"] for s in p1["injectSteps"])
        self.assertNotIn("Antigravity CLI（agy）秘书模式说明", p1_text)  # no +19k token rule duplication
        self.assertIn("当前状态（来自 registry", p1_text)  # lightweight briefing still injected

        # 3) Next turn on the same resumed run injects neither rules nor briefing
        self.cs.update_agy_secretary_state(status="idle")
        p2 = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-r1", "invocationNum": 0, "initialNumSteps": 14, "lastUserInput": "好"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        self.assertEqual(p2, {})

        # 4) Switching to a brand-new conversation ID injects full rules again
        self.cs.update_agy_secretary_state(status="idle")
        p3 = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-r2", "invocationNum": 0, "initialNumSteps": 1, "lastUserInput": "新会话"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        p3_text = "\n\n".join(s["systemMessage"]["systemMessage"] for s in p3["injectSteps"])
        self.assertIn("Antigravity CLI（agy）秘书模式说明", p3_text)
        self.assertIn("当前状态（来自 registry", p3_text)

    # ---- 2. Static GEMINI.md & memory/INDEX.md ----

    def test_static_gemini_md_seeding_preserves_existing_and_prompts_use_index_md(self):
        # Fresh home gets static pointer GEMINI.md
        gpath = self.cs.ensure_agy_gemini_md()
        self.assertTrue(gpath.is_file())
        seeded = gpath.read_text()
        self.assertIn("INDEX.md", seeded)
        self.assertIn("do not edit mid-session", seeded.lower())

        # Existing GEMINI.md is never overwritten
        custom = "# Custom existing GEMINI.md\nKeep me intact.\n"
        gpath.write_text(custom)
        self.cs.ensure_agy_gemini_md()
        self.assertEqual(gpath.read_text(), custom)

        # Secretary prompt for agy forbids mid-session GEMINI.md edits and points to memory/INDEX.md
        prompt_text = self.cs.secretary_prompt(agent="agy").read_text()
        self.assertIn(str(self.cs.secretary_memory_dir("agy").resolve() / "INDEX.md"), prompt_text)
        self.assertIn("不要在会话中途编辑它", prompt_text)
        review_text = (self.cs.PROMPTS / "review.md").read_text()
        self.assertIn("INDEX.md", review_text)
        self.assertIn("GEMINI.md", review_text)

    # ---- 3. CHECKPOINT detection & self-heal (secretary + worker) ----

    def test_agy_latest_checkpoint_reads_transcript_tail_head_and_sqlite_fallback(self):
        # No transcript, no DB -> None
        self.assertIsNone(self.cs.agy_latest_checkpoint("missing-sid"))

        # Transcript with multiple CHECKPOINT steps
        sid = "conv-cp-1"
        self._write_transcript(sid, [
            {"step_index": 1, "type": "USER_INPUT", "content": "hi"},
            {"step_index": 25, "type": "CHECKPOINT", "content": "summary 1"},
            {"step_index": 40, "type": "PLANNER_RESPONSE", "input_tokens": 12000, "cache_read_tokens": 80000},
            {"step_index": 72, "type": "CHECKPOINT", "content": "summary 2"},
        ])
        self.assertEqual(self.cs.agy_latest_checkpoint(sid), 72)

        # Checkpoint before a >size tail is still found even if a later message mentions "CHECKPOINT"
        big_sid = "conv-cp-big"
        self._write_transcript(big_sid, [
            {"step_index": 15, "type": "CHECKPOINT", "content": "early"},
            {"step_index": 16, "type": "USER_INPUT", "content": 'let us discuss "CHECKPOINT" handling'},
            {"step_index": 17, "type": "GENERIC", "content": "x" * 2000},
        ])
        self.assertEqual(self.cs.agy_latest_checkpoint(big_sid, size=256), 15)

        # SQLite fallback when transcript.jsonl does not exist
        db_sid = "conv-cp-db"
        db_path = self.cs.agy_dir() / "conversations" / f"{db_sid}.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE steps (idx integer primary key, step_type text)")
        conn.execute("INSERT INTO steps(idx, step_type) VALUES (5, 'USER_INPUT'), (33, 'CHECKPOINT')")
        conn.commit()
        conn.close()
        self.assertEqual(self.cs.agy_latest_checkpoint(db_sid), 33)

    def test_secretary_checkpoint_triggers_full_rules_self_heal_even_mid_turn(self):
        sid = "sec-cp"
        self.cs.update_agy_secretary_state(run_pid=3003, session_id=sid, status="idle", briefing_injected_run=0)
        self._run_hook(
            self.cs.hook_agy_secretary_session_start,
            {"conversationId": sid}, {"CLAUDESEC_SECRETARY": "1"},
        )
        # Normal turn before any CHECKPOINT -> no rule re-injection
        self.cs.update_agy_secretary_state(status="idle")
        p0 = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 5, "lastUserInput": "hi"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        self.assertEqual(p0, {})

        # agy compacts context mid-turn (adds CHECKPOINT step 95) -> next PreInvocation (even invocationNum=2) heals
        self._write_transcript(sid, [
            {"step_index": 94, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 505000},
            {"step_index": 95, "type": "CHECKPOINT", "content": "compacted summary"},
        ])
        p_cp = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 2, "initialNumSteps": 96, "lastUserInput": "hi"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        cp_text = "\n\n".join(s["systemMessage"]["systemMessage"] for s in p_cp["injectSteps"])
        self.assertIn("CHECKPOINT", cp_text)
        self.assertIn("Antigravity CLI（agy）秘书模式说明", cp_text)
        self.assertIn("当前状态（来自 registry", cp_text)
        self.assertEqual(self.cs.read_agy_secretary_sessions()[sid]["checkpoint_step"], 95)

        # Next invocation after handling step 95 does NOT re-inject rules again
        p_after = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 3, "initialNumSteps": 98, "lastUserInput": "hi"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        self.assertEqual(p_after, {})

        # A second CHECKPOINT at step 180 heals again
        self._write_transcript(sid, [
            {"step_index": 95, "type": "CHECKPOINT", "content": "summary 1"},
            {"step_index": 180, "type": "CHECKPOINT", "content": "summary 2"},
        ])
        p_cp2 = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 181, "lastUserInput": "next"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        cp2_text = "\n\n".join(s["systemMessage"]["systemMessage"] for s in p_cp2["injectSteps"])
        self.assertIn("Antigravity CLI（agy）秘书模式说明", cp2_text)
        self.assertEqual(self.cs.read_agy_secretary_sessions()[sid]["checkpoint_step"], 180)

    def test_agy_worker_checkpoint_injects_rules_and_after_compact_in_single_reply(self):
        sid = "wrk-cp"
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w1": {"status": "PROGRESS", "agent": "agy", "window": "@1", "dir": "/tmp", "task": "fix cache"},
        }}))
        wd = self.cs.worker_dir("w1")
        (wd / "prompt.md").write_text("# Worker w1 Rules\nReport with claudesec report.\n")
        (wd / "task.md").write_text("Fix cache invalidation bug.\n")
        self.cs.append_log("w1", "secretary→worker", "请修缓存 bug")

        # SessionStart records session & baseline checkpoint (-1)
        self._run_hook(
            lambda: self.cs.hook_agent_start("agy"),
            {"conversationId": sid}, {"CLAUDESEC_WORKER": "w1"},
        )
        self.assertEqual((wd / "checkpoint-step").read_text().strip(), "-1")

        # Normal PreInvocation with armed watch -> empty output
        out0 = self._run_hook(
            lambda: self.cs.hook_agent_prompt("agy"),
            {"conversationId": sid, "invocationNum": 0}, {"CLAUDESEC_WORKER": "w1"},
        )
        self.assertEqual(out0, "")

        # CHECKPOINT occurs + watch is unarmed -> single valid JSON reply containing rules, after_compact, AND watch hint
        self._write_transcript(sid, [
            {"step_index": 60, "type": "CHECKPOINT", "content": "compacted"},
        ])
        self.cs.watcher_armed = lambda who=None: False
        (wd / "busy").unlink(missing_ok=True)
        out1 = self._run_hook(
            lambda: self.cs.hook_agent_prompt("agy"),
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 61},
            {"CLAUDESEC_WORKER": "w1"},
        )
        parsed = json.loads(out1)  # single JSON object, never concatenated double JSON
        joined = "\n\n".join(s["systemMessage"]["systemMessage"] for s in parsed["injectSteps"])
        self.assertIn("# Worker w1 Rules", joined)
        self.assertIn("上下文刚被压缩", joined)
        self.assertIn("请修缓存 bug", joined)
        self.assertIn("claudesec watch", joined)
        self.assertEqual((wd / "checkpoint-step").read_text().strip(), "60")
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("CHECKPOINT", self.alerts[0])

        # Subagent PreInvocation does not touch worker's checkpoint state
        self._write_transcript(sid, [
            {"step_index": 60, "type": "CHECKPOINT", "content": "compacted"},
            {"step_index": 90, "type": "CHECKPOINT", "content": "compacted again"},
        ])
        sub_out = self._run_hook(
            lambda: self.cs.hook_agent_prompt("agy"),
            {"conversationId": "sub-conv", "rootConversationId": sid, "invocationNum": 0},
            {"CLAUDESEC_WORKER": "w1"},
        )
        self.assertEqual(json.loads(sub_out), {})
        self.assertEqual((wd / "checkpoint-step").read_text().strip(), "60")

    # ---- 4. Soft reminders (PreInvocation + statusline, never auto-rotates) ----

    def test_secretary_preinvocation_soft_ctx_and_overnight_reminders(self):
        sid = "sec-soft"
        self.cs.update_agy_secretary_state(run_pid=4004, session_id=sid, status="idle", briefing_injected_run=0)
        self._run_hook(
            self.cs.hook_agy_secretary_session_start,
            {"conversationId": sid}, {"CLAUDESEC_SECRETARY": "1"},
        )

        # Below 200k on same day -> no soft reminder
        self._write_transcript(sid, [
            {"step_index": 10, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 120000},
        ])
        self.cs.update_agy_secretary_state(status="idle")
        out_small = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 11, "lastUserInput": "hi"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        self.assertEqual(out_small, {})

        # Below 300k (e.g. 225k) -> no soft reminder under the new 300k default
        self._write_transcript(sid, [
            {"step_index": 18, "type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 215000},
        ])
        self.cs.update_agy_secretary_state(status="idle")
        out_225k = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 19, "lastUserInput": "still ok"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        self.assertEqual(out_225k, {})

        # Crosses 300k -> soft reminder once, mentions start --new -d and /compact, never auto-switches
        self._write_transcript(sid, [
            {"step_index": 20, "type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 315000},
        ])
        self.cs.update_agy_secretary_state(status="idle")
        out_325k = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 21, "lastUserInput": "next"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        txt_325k = "\n\n".join(s["systemMessage"]["systemMessage"] for s in out_325k["injectSteps"])
        self.assertIn("325k", txt_325k)
        self.assertIn("300k", txt_325k)
        self.assertIn("claudesec start --new -d", txt_325k)
        self.assertIn("/compact", txt_325k)
        self.assertIn("不会自动切换", txt_325k)

        # Next turn at 340k (< +100k growth) -> does NOT spam again
        self._write_transcript(sid, [
            {"step_index": 25, "type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 330000},
        ])
        self.cs.update_agy_secretary_state(status="idle")
        out_340k = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 26, "lastUserInput": "ok"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        self.assertEqual(out_340k, {})

        # Overnight first wake with ctx=130k (<300k but >=100k overnight threshold) -> overnight soft reminder once
        yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        self.cs.update_agy_secretary_session(sid, last_active_date=yesterday, ctx_warned_tokens=0, overnight_warned_date="")
        self._write_transcript(sid, [
            {"step_index": 30, "type": "PLANNER_RESPONSE", "input_tokens": 10000, "cache_read_tokens": 120000},
        ])
        self.cs.update_agy_secretary_state(status="idle")
        out_overnight = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 31, "lastUserInput": "[claudesec notice]\nhi"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        txt_ov = "\n\n".join(s["systemMessage"]["systemMessage"] for s in out_overnight["injectSteps"])
        self.assertIn("隔夜首次唤醒", txt_ov)
        self.assertIn("130k", txt_ov)
        self.assertIn("claudesec start --new -d", txt_ov)

        # Second turn same day -> no repeat overnight reminder
        self.cs.update_agy_secretary_state(status="idle")
        out_same_day = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid, "invocationNum": 0, "initialNumSteps": 33, "lastUserInput": "[claudesec notice]\nhi2"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        self.assertEqual(out_same_day, {})

    def test_statusline_soft_ctx_threshold_hint_and_narrow_fallback(self):
        sl_bin = Path(__file__).resolve().parent.parent / "bin" / "claudesec-agy-statusline"
        color_env = {
            **{k: v for k, v in os.environ.items()
               if k not in ("CLAUDESEC_WORKER", "CLAUDESEC_BRIDGE_SOCK", "CLAUDESEC_CTX_WARN_TOKENS", "NO_COLOR")},
            "AGY_DATA_DIR": str(self.cs.agy_dir()),
            "CLAUDESEC_HOME": str(self.home),
        }
        base_env = {**color_env, "NO_COLOR": "1"}
        # Below 300k (290k / 29%) -> green, no soft warning hint
        payload_low = {
            "conversation_id": "sl-low",
            "cycle_mode": "auto",
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {
                "used_percentage": 29.0,
                "current_usage": {"input_tokens": 10_000, "cache_read_input_tokens": 280_000, "output_tokens": 1000},
            },
            "terminal_width": 140,
        }
        r_low = subprocess.run([str(sl_bin)], input=json.dumps(payload_low), capture_output=True, text=True, env=color_env)
        self.assertEqual(r_low.returncode, 0, r_low.stderr)
        self.assertIn("\033[32m29%\033[0m", r_low.stdout)
        self.assertNotIn("⚠", r_low.stdout)

        # >= 300k and < 450k (e.g. 390k / 39%, 98% cache hit) -> YELLOW (not red), shows /compact·--new
        payload_yellow = {
            **payload_low,
            "conversation_id": "sl-yellow",
            "context_window": {
                "used_percentage": 39.0,
                "current_usage": {"input_tokens": 7_800, "cache_read_input_tokens": 382_200, "output_tokens": 2000},
            },
        }
        r_sec_c = subprocess.run([str(sl_bin)], input=json.dumps(payload_yellow), capture_output=True, text=True, env=color_env)
        self.assertEqual(r_sec_c.returncode, 0, r_sec_c.stderr)
        self.assertIn("\033[33m39%\033[0m", r_sec_c.stdout)
        self.assertIn("\033[33m⚠390k /compact·--new\033[0m", r_sec_c.stdout)
        self.assertNotIn("\033[31m39%", r_sec_c.stdout)
        self.assertNotIn("\033[31m⚠390k", r_sec_c.stdout)

        # >= 450k (45% on 1M window, near 512k auto-compact) -> RED
        payload_red = {
            **payload_low,
            "conversation_id": "sl-red",
            "context_window": {
                "used_percentage": 45.0,
                "current_usage": {"input_tokens": 10_000, "cache_read_input_tokens": 440_000, "output_tokens": 2000},
            },
        }
        r_red = subprocess.run([str(sl_bin)], input=json.dumps(payload_red), capture_output=True, text=True, env=color_env)
        self.assertEqual(r_red.returncode, 0, r_red.stderr)
        self.assertIn("\033[31m45%\033[0m", r_red.stdout)
        self.assertIn("\033[31m⚠450k /compact·--new\033[0m", r_red.stdout)

        # Custom warn=200k keeps red at max(450k, 1.5*warn) = 450k; custom warn=400k scales red to 600k
        r_custom_low = subprocess.run(
            [str(sl_bin)], input=json.dumps(payload_yellow), capture_output=True, text=True,
            env={**color_env, "CLAUDESEC_CTX_WARN_TOKENS": "200000"},
        )
        self.assertIn("\033[33m⚠390k /compact·--new\033[0m", r_custom_low.stdout)
        r_custom_hi_y = subprocess.run(
            [str(sl_bin)], input=json.dumps(payload_red), capture_output=True, text=True,
            env={**color_env, "CLAUDESEC_CTX_WARN_TOKENS": "400000"},
        )
        self.assertIn("\033[33m⚠450k /compact·--new\033[0m", r_custom_hi_y.stdout)
        payload_600k = {
            **payload_low,
            "conversation_id": "sl-600k",
            "context_window": {
                "used_percentage": 60.0,
                "current_usage": {"input_tokens": 20_000, "cache_read_input_tokens": 580_000, "output_tokens": 2000},
            },
        }
        r_custom_hi_r = subprocess.run(
            [str(sl_bin)], input=json.dumps(payload_600k), capture_output=True, text=True,
            env={**color_env, "CLAUDESEC_CTX_WARN_TOKENS": "400000"},
        )
        self.assertIn("\033[31m⚠600k /compact·--new\033[0m", r_custom_hi_r.stdout)

        # Worker mode shows /compact only (not --new)
        r_wrk = subprocess.run([str(sl_bin)], input=json.dumps(payload_yellow), capture_output=True, text=True,
                               env={**base_env, "CLAUDESEC_WORKER": "w1"})
        self.assertIn("⚠390k /compact", r_wrk.stdout)
        self.assertNotIn("--new", r_wrk.stdout)

        # Narrow width drops ctx_hint while preserving head + ctx + cache
        r_narrow = subprocess.run([str(sl_bin)], input=json.dumps({**payload_yellow, "terminal_width": 60}),
                                  capture_output=True, text=True, env=base_env)
        self.assertIn("ctx 39%", r_narrow.stdout)
        self.assertIn("⛁ 98%", r_narrow.stdout)
        self.assertNotIn("⚠390k", r_narrow.stdout)

        # DB last_ctx fallback when current_usage is omitted
        make_agy_db(self.cs.agy_dir() / "conversations" / "sl-db-hi.db", [
            (1527, "gemini-4-neon-high", time.time(), 20_000, 5_000, 330_000, "r-hi"),
        ])
        payload_db = {
            "conversation_id": "sl-db-hi",
            "cycle_mode": "auto",
            "model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
            "context_window": {"used_percentage": 35.0},
            "terminal_width": 140,
        }
        r_db = subprocess.run([str(sl_bin)], input=json.dumps(payload_db), capture_output=True, text=True, env=base_env)
        self.assertIn("⚠350k /compact·--new", r_db.stdout)

        # Threshold = 0 disables soft hint and custom red override
        r_off = subprocess.run([str(sl_bin)], input=json.dumps(payload_red), capture_output=True, text=True,
                               env={**color_env, "CLAUDESEC_CTX_WARN_TOKENS": "0"})
        self.assertNotIn("⚠", r_off.stdout)
        self.assertIn("\033[32m45%\033[0m", r_off.stdout)

    # ---- 5. Review-fix regressions (rv-cs20) ----

    def test_checkpoint_straddling_chunk_boundary_and_oversized_line_and_cache(self):
        # Exact boundary repro: CHECKPOINT line straddles `start = end - size`
        sid = "conv-straddle"
        p = self.cs.agy_dir() / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        head_line = json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "a" * 100}) + "\n"
        cp_line = json.dumps({"step_index": 42, "type": "CHECKPOINT", "content": "b" * 180}) + "\n"
        tail_line = json.dumps({"step_index": 43, "type": "GENERIC", "content": "c" * 100}) + "\n"
        raw = head_line + cp_line + tail_line
        # Verify the CHECKPOINT line genuinely straddles `end - 256`
        start_cut = len(raw.encode()) - 256
        cp_start = len(head_line.encode())
        cp_end = cp_start + len(cp_line.encode())
        self.assertLess(cp_start, start_cut)
        self.assertLess(start_cut, cp_end)
        p.write_text(raw)
        self.assertEqual(self.cs.agy_latest_checkpoint(sid, size=256), 42)

        # Single line longer than chunk size (size=64) is also reassembled whole
        self.cs._AGY_CHECKPOINT_CACHE.clear()
        self.assertEqual(self.cs.agy_latest_checkpoint(sid, size=64), 42)

        # Appending a newer CHECKPOINT invalidates stat cache and returns new step
        with open(p, "a") as f:
            f.write(json.dumps({"step_index": 99, "type": "CHECKPOINT", "content": "newer"}) + "\n")
        self.assertEqual(self.cs.agy_latest_checkpoint(sid, size=64), 99)

    def test_corrupt_sessions_file_partial_record_and_brief_only_backfill(self):
        # 1) Corrupt JSON values (non-dict entry + non-numeric injected_at) never crash read/update/prune
        sessions_data = {
            "bad-str": "not-a-dict",
            "bad-ts": {"injected_at": "corrupt-float", "checkpoint_step": 1},
        }
        for i in range(self.cs.AGY_SEC_SESSIONS_MAX + 5):
            sessions_data[f"s-{i}"] = {"injected_at": float(i + 1), "checkpoint_step": -1}
        (self.home / self.cs.AGY_SEC_SESSIONS).write_text(json.dumps({"sessions": sessions_data}))
        cleaned = self.cs.read_agy_secretary_sessions()
        self.assertNotIn("bad-str", cleaned)
        self.assertIn("bad-ts", cleaned)
        rec = self.cs.update_agy_secretary_session("s-new", injected_at=9999.0, checkpoint_step=2)
        self.assertEqual(rec["checkpoint_step"], 2)
        self.assertLessEqual(len(self.cs.read_agy_secretary_sessions()), self.cs.AGY_SEC_SESSIONS_MAX)

        # 2) Partial session record WITHOUT injected_at does NOT suppress full-rule injection
        (self.home / self.cs.AGY_SEC_SESSIONS).write_text(json.dumps({
            "sessions": {"sec-partial": {"last_active_date": "2026-12-06"}},
        }))
        self.cs.update_agy_secretary_state(run_pid=5005, session_id="sec-partial", status="idle", briefing_injected_run=0)
        out = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-partial", "invocationNum": 0, "initialNumSteps": 1, "lastUserInput": "hi"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        joined = "\n\n".join(s["systemMessage"]["systemMessage"] for s in out["injectSteps"])
        self.assertIn("Antigravity CLI（agy）秘书模式说明", joined)
        self.assertTrue(self.cs.read_agy_secretary_sessions()["sec-partial"].get("injected_at"))

        # 3) agy_ctx_soft_reminder never creates a partial record when sid was not yet injected
        self._write_transcript("sec-uninjected", [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 10_000, "cache_read_tokens": 320_000},
        ])
        tip = self.cs.agy_ctx_soft_reminder("sec-uninjected")
        self.assertIsNotNone(tip)
        self.assertNotIn("sec-uninjected", self.cs.read_agy_secretary_sessions())

        # 4) need_brief_only backfills injected_at/checkpoint_step into persistent sessions file
        self.cs.update_agy_secretary_state(
            run_pid=6006, session_id="sec-legacy", prompt_injected_sid="sec-legacy",
            briefing_injected_run=0, checkpoint_step=7, status="idle",
        )
        out_b = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-legacy", "invocationNum": 0, "initialNumSteps": 10, "lastUserInput": "ok"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        b_text = "\n\n".join(s["systemMessage"]["systemMessage"] for s in out_b["injectSteps"])
        self.assertNotIn("Antigravity CLI（agy）秘书模式说明", b_text)
        self.assertIn("当前状态（来自 registry", b_text)
        saved_legacy = self.cs.read_agy_secretary_sessions()["sec-legacy"]
        self.assertTrue(saved_legacy.get("injected_at"))
        self.assertEqual(saved_legacy.get("checkpoint_step"), 7)

    def test_run_agy_secretary_preregisters_resumed_session_before_popen(self):
        sid = "sec-prereg"
        (self.home / "secretary.session").write_text(sid + "\n")
        make_agy_db(self.cs.agy_dir() / "conversations" / f"{sid}.db", [
            (1527, "gemini-4-neon-high", time.time(), 1000, 100, 0, "r1"),
        ])
        seen_at_popen = {}

        class FakeChild:
            def __init__(self, argv, preexec_fn=None, env=None):
                seen_at_popen["sessions"] = cs.read_agy_secretary_sessions()
                self.pid = os.getpid() + 777777

            def wait(self):
                return 0

            def terminate(self):
                pass

        cs = self.cs
        orig_cwd = os.getcwd()
        orig_which = cs.shutil.which
        orig_popen = cs.subprocess.Popen
        orig_signal = cs.signal.signal
        orig_lacking = cs.AGENTS["agy"].lacking
        cs.shutil.which = lambda c: "/usr/bin/agy" if c == "agy" else orig_which(c)
        cs.subprocess.Popen = FakeChild
        cs.signal.signal = lambda *a, **kw: None
        cs.AGENTS["agy"].lacking = lambda: ""
        cs.install_agy_secretary_hooks = lambda: None
        cs.stop_stale_event_watches = lambda *a, **kw: []
        cs.has_session = lambda sess: False
        cs.detach = lambda *a, **kw: None
        try:
            cs.run_agy_secretary(type("Args", (), {"new": False, "claude_extra": []})(), cs.config())
        finally:
            os.chdir(orig_cwd)
            cs.shutil.which = orig_which
            cs.subprocess.Popen = orig_popen
            cs.signal.signal = orig_signal
            cs.AGENTS["agy"].lacking = orig_lacking

        self.assertIn(sid, seen_at_popen["sessions"])
        self.assertTrue(seen_at_popen["sessions"][sid].get("injected_at"))

    def test_dangling_gemini_symlink_new_sid_checkpoint_isolation_overnight_user_turn_and_null_config(self):
        # 1) Dangling symlink GEMINI.md is not written through
        dangling_target = self.root / "never-create-me.md"
        (self.home / "GEMINI.md").symlink_to(dangling_target)
        self.cs.ensure_agy_gemini_md()
        self.assertFalse(dangling_target.exists())

        # 2) New session does NOT inherit previous session's high checkpoint_step from AGY_SEC_STATE
        self.cs.update_agy_secretary_state(
            run_pid=7007, session_id="sec-old", prompt_injected_sid="sec-old",
            briefing_injected_run=7007, checkpoint_step=500, status="idle",
        )
        self._write_transcript("sec-fresh-cp", [
            {"step_index": 12, "type": "CHECKPOINT", "content": "fresh compact"},
        ])
        out_new_cp = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "sec-fresh-cp", "invocationNum": 0, "initialNumSteps": 13, "lastUserInput": "hi"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        txt_new_cp = "\n\n".join(s["systemMessage"]["systemMessage"] for s in out_new_cp["injectSteps"])
        self.assertIn("CHECKPOINT", txt_new_cp)
        self.assertEqual(self.cs.read_agy_secretary_sessions()["sec-fresh-cp"]["checkpoint_step"], 12)

        # 3) by_user=True overnight fallback still works even though first_sight_today() overwrites user-seen.date
        sid_ov = "sec-ov-user"
        yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
        (self.home / "user-seen.date").write_text(yesterday + "\n")
        self.cs.update_agy_secretary_session(sid_ov, injected_at=time.time(), checkpoint_step=-1)
        self.cs.update_agy_secretary_state(
            run_pid=8008, session_id=sid_ov, prompt_injected_sid=sid_ov,
            briefing_injected_run=8008, checkpoint_step=-1, status="idle",
        )
        self._write_transcript(sid_ov, [
            {"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 10_000, "cache_read_tokens": 130_000},
        ])
        out_ov = json.loads(self._run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": sid_ov, "invocationNum": 0, "initialNumSteps": 6, "lastUserInput": "早上好"},
            {"CLAUDESEC_SECRETARY": "1"},
        ))
        txt_ov = "\n\n".join(s["systemMessage"]["systemMessage"] for s in out_ov["injectSteps"])
        self.assertIn("隔夜首次唤醒", txt_ov)
        self.assertEqual((self.home / "user-seen.date").read_text().strip(), dt.date.today().isoformat())

        # 4) null config falls back to default 300k; explicit 0 disables and skips reading transcript
        (self.home / "config.json").write_text(json.dumps({
            "language": "zh", "secretary_agent": "agy",
            "agy_ctx_warn_tokens": None, "agy_overnight_ctx_warn_tokens": None,
        }))
        self._write_transcript("sec-null-cfg", [
            {"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 10_000, "cache_read_tokens": 240_000},
        ])
        self.cs.update_agy_secretary_session("sec-null-cfg", injected_at=time.time(), checkpoint_step=-1,
                                             last_active_date=dt.date.today().isoformat(), ctx_warned_tokens=0)
        self.assertIsNone(self.cs.agy_ctx_soft_reminder("sec-null-cfg"))
        self._write_transcript("sec-null-cfg", [
            {"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 10_000, "cache_read_tokens": 310_000},
        ])
        self.assertIsNotNone(self.cs.agy_ctx_soft_reminder("sec-null-cfg"))

        (self.home / "config.json").write_text(json.dumps({
            "language": "zh", "secretary_agent": "agy",
            "agy_ctx_warn_tokens": 0, "agy_overnight_ctx_warn_tokens": 0,
        }))
        orig_ctx_fn = self.cs.agy_latest_context_tokens
        called = []
        self.cs.agy_latest_context_tokens = lambda *a, **k: called.append(a) or 999_999
        try:
            self.assertIsNone(self.cs.agy_ctx_soft_reminder("sec-null-cfg"))
        finally:
            self.cs.agy_latest_context_tokens = orig_ctx_fn
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
