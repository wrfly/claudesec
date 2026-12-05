"""Tests for dashboard/sidebar CPU optimizations:
- single-pass mtime-cached transcript index (`_transcript_map`)
- in-memory `usage.json` cache (`_load_usage_cache` / `session_buckets`)
- stat-cached `managed_sessions()` history scan
- `status_blocks()` single `session_buckets()` fetch, `spend_cache` throttling, and no SSH calls
- `_dash_pane_sig()` change detection for queue/notices/reminders
- `worker_busy()` short-circuiting before `agent_running()`
- `agy_live_plan()` / `claude_live_plan()` stat caching
- `to_wrap_up()` skipping `queue.md` when no DONE workers exist
"""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load


def _assistant_usage(mid, inp=100, out=50, model="claude-sonnet-4-6"):
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "id": mid,
            "model": model,
            "usage": {
                "input_tokens": inp,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": out,
            },
        },
    }


class DashboardPerf(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.cs = load(self.state)
        self.saved_claude = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "claude")
        self.proj_a = self.root / "claude" / "projects" / "-proj-a"
        self.proj_b = self.root / "claude" / "projects" / "-proj-b"
        self.proj_a.mkdir(parents=True)
        self.proj_b.mkdir(parents=True)

    def tearDown(self):
        if self.saved_claude is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = self.saved_claude
        self.tmp.cleanup()

    def _write_jsonl(self, path, *entries):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def test_transcript_map_indexes_and_invalidates_on_change(self):
        p1 = self.proj_a / "s1.jsonl"
        p2 = self.proj_b / "s2.jsonl"
        self._write_jsonl(p1, _assistant_usage("m1"))
        self._write_jsonl(p2, _assistant_usage("m2"))

        m1 = self.cs._transcript_map(self.root / "claude")
        self.assertEqual(m1.get("s1"), p1)
        self.assertEqual(m1.get("s2"), p2)

        # Second call reuses cached dict object when mtimes are unchanged
        m2 = self.cs._transcript_map(self.root / "claude")
        self.assertIs(m1, m2)

        # Adding a new file updates subdir mtime and invalidates cache
        p3 = self.proj_b / "s3.jsonl"
        self._write_jsonl(p3, _assistant_usage("m3"))
        # Ensure mtime advances even on coarse filesystem clocks
        st = self.proj_b.stat()
        os.utime(self.proj_b, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        m3 = self.cs._transcript_map(self.root / "claude")
        self.assertEqual(m3.get("s3"), p3)

    def test_session_buckets_caches_usage_json_and_handles_empty(self):
        self.assertEqual(self.cs.session_buckets(set()), {})

        p1 = self.proj_a / "s1.jsonl"
        self._write_jsonl(p1, _assistant_usage("m1", inp=120, out=30))
        b1 = self.cs.session_buckets({"s1"})
        self.assertIn("s1", b1)
        self.assertIsNotNone(b1["s1"])

        # Subsequent call hits in-memory usage.json cache without re-parsing
        loads_calls = 0
        orig_loads = self.cs.json.loads

        def counting_loads(*a, **kw):
            nonlocal loads_calls
            loads_calls += 1
            return orig_loads(*a, **kw)

        self.cs.json.loads = counting_loads
        try:
            b2 = self.cs.session_buckets({"s1"})
        finally:
            self.cs.json.loads = orig_loads
        self.assertEqual(b1, b2)
        self.assertEqual(loads_calls, 0)

    def test_managed_sessions_caches_history_files(self):
        hdir = self.state / "history" / "2026-12-01"
        hdir.mkdir(parents=True)
        h1 = hdir / "w1.md"
        h1.write_text('---\nworker: "w1"\nsession: "sid-hist-1"\n---\nbody\n')

        owners1 = self.cs.managed_sessions()
        self.assertEqual(owners1.get("sid-hist-1"), "w1")

        # Second call uses stat cache (no re-read of h1)
        orig_read_text = Path.read_text
        reads = []

        def tracking_read(self_path, *a, **kw):
            reads.append(str(self_path))
            return orig_read_text(self_path, *a, **kw)

        Path.read_text = tracking_read
        try:
            owners2 = self.cs.managed_sessions()
        finally:
            Path.read_text = orig_read_text
        self.assertEqual(owners2.get("sid-hist-1"), "w1")
        self.assertNotIn(str(h1), reads)

        # Adding a new history file is picked up immediately
        h2 = hdir / "w2.md"
        h2.write_text('---\nworker: "w2"\nsession: "sid-hist-2"\n---\nbody\n')
        owners3 = self.cs.managed_sessions()
        self.assertEqual(owners3.get("sid-hist-2"), "w2")

    def test_status_blocks_shares_buckets_throttles_spend_and_skips_ssh(self):
        self._write_jsonl(self.proj_a / "sid-local.jsonl", _assistant_usage("m1"))
        reg = {
            "focus": "w-local",
            "workers": {
                "w-local": {
                    "status": "PROGRESS",
                    "window": "@1",
                    "model": "claude-sonnet-4-6",
                    "session": "sid-local",
                    "task": "local work",
                    "budget_usd": 5.0,
                },
                "w-remote": {
                    "status": "PROGRESS",
                    "window": "@2",
                    "host": "ubuntu@10.0.0.1",
                    "host_alias": "gpu-box",
                    "model": "claude-sonnet-4-6",
                    "task": "remote work",
                },
            },
        }
        (self.state / "registry.json").write_text(json.dumps(reg))
        self.cs.alive_windows = lambda: {"@1"}

        def fail_host_for(*a, **kw):
            raise AssertionError("status_blocks must not invoke host_for / SSH")

        self.cs.host_for = fail_host_for

        bucket_calls = 0
        orig_sb = self.cs.session_buckets

        def counting_sb(sids):
            nonlocal bucket_calls
            bucket_calls += 1
            return orig_sb(sids)

        self.cs.session_buckets = counting_sb

        spend_calls = 0

        def counting_spend(**kw):
            nonlocal spend_calls
            spend_calls += 1
            return "Spent today: $1.23"

        self.cs.spend_today_line = counting_spend

        spend_cache = {}
        _, _, footer1 = self.cs.status_blocks(80, spend_cache=spend_cache)
        self.assertEqual(bucket_calls, 1)  # shared across worker_usage + worker_moneys (even with budget_usd!)
        self.assertEqual(spend_calls, 1)
        self.assertTrue(footer1)

        # Second call within TTL reuses spend_cache
        _, _, footer2 = self.cs.status_blocks(80, spend_cache=spend_cache)
        self.assertEqual(bucket_calls, 2)
        self.assertEqual(spend_calls, 1)
        self.assertEqual(footer1, footer2)

        # Expire TTL -> spend_today_line called again
        spend_cache["at"] -= self.cs.DASH_SPEND_REFRESH + 1
        self.cs.status_blocks(80, spend_cache=spend_cache)
        self.assertEqual(spend_calls, 2)

    def test_dash_pane_sig_detects_file_changes(self):
        self.assertIsNone(self.cs._dash_pane_sig("status"))

        q = self.state / "queue.md"
        q.write_text("# queue\n")
        sig1 = self.cs._dash_pane_sig("queue")
        self.assertEqual(sig1, self.cs._dash_pane_sig("queue"))

        q.write_text("# queue\n- #1 [w] item\n")
        sig2 = self.cs._dash_pane_sig("queue")
        self.assertNotEqual(sig1, sig2)

        n = self.state / "notices.md"
        n.write_text("# notices\n")
        nsig1 = self.cs._dash_pane_sig("notices")
        n.write_text("# notices\n- #2 item\n")
        self.assertNotEqual(nsig1, self.cs._dash_pane_sig("notices"))

    def test_worker_busy_short_circuits_external_without_busy_file(self):
        called = False

        def fail_running(w):
            nonlocal called
            called = True
            return True

        self.cs.agent_running = fail_running
        w = {"agent": "agy", "window": "@9"}
        self.assertFalse(self.cs.worker_busy("w-idle", w))
        self.assertFalse(called)

        bfile = self.state / "workers" / "w-idle" / "busy"
        bfile.parent.mkdir(parents=True, exist_ok=True)
        bfile.write_text("1")
        self.assertTrue(self.cs.worker_busy("w-idle", w))
        self.assertTrue(called)

    def test_claude_live_plan_caches_by_stat(self):
        p = self.proj_a / "sid-plan.jsonl"
        self._write_jsonl(p, {
            "type": "assistant",
            "message": {
                "content": [{
                    "type": "tool_use",
                    "name": "TodoWrite",
                    "input": {"todos": [{"content": "Step 1", "status": "in_progress"}]},
                }],
            },
        })
        plan1 = self.cs.claude_live_plan("sid-plan")
        self.assertEqual(len(plan1["steps"]), 1)
        self.assertEqual(plan1["steps"][0]["title"], "Step 1")

        # Mutating returned dict does not corrupt cache
        plan1["steps"].append({"title": "mutated", "status": "pending"})
        plan2 = self.cs.claude_live_plan("sid-plan")
        self.assertEqual(len(plan2["steps"]), 1)

        # Updating file invalidates cache
        self._write_jsonl(p, {
            "type": "assistant",
            "message": {
                "content": [{
                    "type": "tool_use",
                    "name": "TodoWrite",
                    "input": {"todos": [
                        {"content": "Step 1", "status": "completed"},
                        {"content": "Step 2", "status": "in_progress"},
                    ]},
                }],
            },
        })
        plan3 = self.cs.claude_live_plan("sid-plan")
        self.assertEqual(len(plan3["steps"]), 2)

    def test_to_wrap_up_skips_queue_when_no_done_candidates(self):
        called = False

        def fail_asked():
            nonlocal called
            called = True
            return set()

        self.cs._queue_asked_tags = fail_asked
        res = self.cs.to_wrap_up({"w1": {"status": "PROGRESS", "last_report_at": "2026-01-01T00:00:00+00:00"}})
        self.assertEqual(res, set())
        self.assertFalse(called)

    def test_agy_live_plan_caches_by_stat(self):
        if "agy_live_plan" not in vars(self.cs):
            self.skipTest("agy_live_plan not loaded")
        agy_dir = self.cs.agy_dir()
        sid = "conv-cache-1"
        tpath = agy_dir / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        self._write_jsonl(tpath, {
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-neon",
            "tool_calls": [{
                "name": "update_steps",
                "args": {"steps": json.dumps([{"title": "Init", "status": "in_progress"}])},
            }],
        })
        p1 = self.cs.agy_live_plan(sid)
        self.assertEqual(len(p1["steps"]), 1)
        p1["steps"].append({"title": "mutated", "status": "pending"})

        # Second call hits stat cache and returns a fresh copy
        p2 = self.cs.agy_live_plan(sid)
        self.assertEqual(len(p2["steps"]), 1)

        # Updating file invalidates cache
        self._write_jsonl(tpath, {
            "type": "PLANNER_RESPONSE",
            "model": "gemini-4-neon",
            "tool_calls": [{
                "name": "update_steps",
                "args": {"steps": json.dumps([
                    {"title": "Init", "status": "done"},
                    {"title": "Verify", "status": "in_progress"},
                ])},
            }],
        })
        st = tpath.stat()
        os.utime(tpath, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        p3 = self.cs.agy_live_plan(sid)
        self.assertEqual(len(p3["steps"]), 2)


if __name__ == "__main__":
    unittest.main()
