"""An agy secretary is woken by a blocking `claudesec watch` in the background, not by pasting
"[claudesec 告警]" into its tmux pane: one unread event per watch, its heading says whether it is
a worker's report or a real alarm, nothing is handed over twice (acked on the turn's normal end,
requeued after an API error), and what is waiting survives a restart or a switch of
secretary_agent. A Claude Code secretary keeps its asyncRewake watcher and alerts/ files.

    python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from test_external_sessions import load


class EventsBase(unittest.TestCase):
    LANG = "en"

    def setUp(self):
        self.saved_env = {k: os.environ.get(k) for k in (
            "CLAUDESEC_WORKER", "CLAUDESEC_SECRETARY", "CLAUDESEC_SECRETARY_AGENT",
            "ANTIGRAVITY_CONVERSATION_ID", "CURSOR_CONVERSATION_ID",
        )}
        for k in self.saved_env:
            os.environ.pop(k, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": self.LANG, "secretary_agent": "agy"}))
        self.cs.lang.cache_clear()
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.secretary_pane = lambda sess: "%0"
        self.cs.ensure_reminder_checker = lambda: ""
        self.events = self.home / "events"
        self.alerts = self.home / "alerts"

    def tearDown(self):
        self.cs.lang.cache_clear()
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def records(self):
        return self.cs.all_events()

    def watch_once(self, timeout=5):
        """Run cmd_watch as the secretary's background command would; its stdout, or None."""
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                self.cs.cmd_watch(SimpleNamespace(timeout=timeout, once=True))
        except SystemExit as e:
            if e.code not in (0, 1, None):
                raise
        return out.getvalue() or None

    def run_hook(self, fn, payload, env_extra=None):
        saved = {k: os.environ.get(k) for k in (env_extra or {})}
        for k, v in (env_extra or {}).items():
            os.environ[k] = v
        out, old = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(json.dumps(payload))
        try:
            with contextlib.redirect_stdout(out):
                fn()
        finally:
            sys.stdin = old
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return out.getvalue()


class EventQueue(EventsBase):
    def test_an_alert_is_an_event_not_a_tmux_paste(self):
        raised = []
        real = self.cs.raise_alert

        def spy(text, key=None):
            raised.append(text)
            return real(text, key=key)
        self.cs.raise_alert = spy
        self.cs.raise_alert("worker w 卡在一个确认对话框上")
        self.assertFalse(self.alerts.exists())  # nothing for a Claude watcher: there is none
        events = self.records()
        self.assertEqual([e["kind"] for e in events], ["error"])  # it broke; someone must deal with it
        self.assertEqual(events[0]["status"], "new")
        self.assertIn("确认对话框", events[0]["text"])

    def test_a_worker_report_is_a_notice_event(self):
        self.cs.raise_alert(self.cs.CURSOR_REPORT.format("Cursor") + '"name":\nTYPE: DONE\nDID: x\nRESULT: y\n')
        self.assertEqual([e["kind"] for e in self.records()], ["notice"])

    def test_the_prefix_says_error_or_notice(self):
        self.cs.raise_alert("worker w is stuck on a confirmation dialog")
        self.cs.raise_alert(self.cs.CURSOR_REPORT.format("Cursor") + '"w":\nTYPE: DONE\nDID: x\n')
        first = self.watch_once()
        second = self.watch_once()
        self.assertTrue(first.startswith("[claudesec error]"), first)
        self.assertTrue(second.startswith("[claudesec notice]"), second)
        self.assertIn("TYPE: DONE", second)

    def test_watch_prints_one_event_and_exits(self):
        for text in ("first alarm", "second alarm"):
            self.cs.raise_alert(text)
        out = self.watch_once()
        self.assertIn("first alarm", out)
        self.assertNotIn("second alarm", out)
        self.assertIn("1 more unread", out)
        self.assertIn("second alarm", self.watch_once())  # one per watch, in order
        self.assertIsNone(self.watch_once(timeout=0))  # nothing left: a timeout, no output

    def test_a_duplicate_raise_is_one_event(self):
        self.cs.raise_alert("worker w is stuck")
        self.cs.raise_alert("worker w is stuck")
        self.assertEqual(len(self.records()), 1)

    def test_a_keyed_alert_fires_once_however_often_delivered(self):
        self.cs.raise_alert("[reminder r1] check the release", key="reminder-abc")
        out = self.watch_once()
        self.assertIn("check the release", out)
        self.cs.record_event("[reminder r1] check the release", key="reminder-abc")
        self.assertEqual(len(self.records()), 1)  # an outbox retry does not re-fire it

    def test_an_acked_event_is_never_handed_over_again(self):
        self.cs.raise_alert("worker w is stuck")
        self.assertIsNotNone(self.watch_once())
        self.run_hook(self.cs.hook_agy_secretary_stop, {"terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["acked"])
        self.assertIsNone(self.watch_once(timeout=0))

    def test_a_failed_turn_requeues_events_with_a_backoff(self):
        self.cs.raise_alert("worker w is stuck")
        self.watch_once()
        self.run_hook(self.cs.hook_agy_secretary_stop, {"terminationReason": "ERROR"},
                      {"CLAUDESEC_SECRETARY": "1"})
        ev = self.records()[0]
        self.assertEqual(ev["status"], "new")
        self.assertEqual(ev["redelivered"], 1)
        self.assertGreater(self.cs.event_hold_until(), time.time())
        self.assertIsNone(self.watch_once(timeout=0))  # held: nothing handed over during the backoff
        self.cs.hold_events(0)
        out = self.watch_once()
        self.assertIn("worker w is stuck", out)
        self.assertIn("may have been shown once already", out)

    def test_unread_events_survive_a_restart(self):
        self.cs.raise_alert("waiting for a new secretary")
        reloaded = load(self.home)  # a fresh process, same state directory
        reloaded.config()
        self.assertEqual([e["status"] for e in reloaded.all_events()], ["new"])

    def test_one_watcher_at_a_time(self):
        self.assertEqual(self.cs.watcher_armed(), False)
        self.cs.raise_alert("one alarm")
        (self.home / self.cs.EVENT_WATCH).write_text("live")
        with open(self.home / self.cs.EVENT_WATCH, "a") as held:
            import fcntl
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # as the live watcher holds it
            self.assertEqual(self.cs.wait_event(0.2)[0], "held")
            self.assertTrue(self.cs.watcher_armed())
        self.assertFalse(self.cs.watcher_armed())  # nothing holds it now
        self.assertIn("one alarm", self.watch_once())

    def test_an_old_acked_event_is_pruned_but_a_delivered_one_is_kept(self):
        self.cs.raise_alert("old alarm")
        self.watch_once()
        self.run_hook(self.cs.hook_agy_secretary_stop, {"terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.cs.raise_alert("owed alarm")
        self.watch_once()  # delivered, never acked
        old = time.time() - self.cs.EVENT_KEEP_SECS - 60
        for path in self.events.glob("*.json"):
            os.utime(path, (old, old))
        self.cs.prune_events()
        self.assertEqual([e["text"] for e in self.records()], ["owed alarm"])

    def test_watch_does_not_mark_delivered_when_flush_fails(self):
        self.cs.raise_alert("must not be lost on broken pipe")

        class BrokenStdout:
            def write(self, s):
                return len(s)

            def flush(self):
                raise BrokenPipeError("pipe closed")

        with contextlib.redirect_stdout(BrokenStdout()):
            with self.assertRaises(SystemExit) as cm:
                self.cs.cmd_watch(SimpleNamespace(timeout=1, once=True))
        self.assertEqual(cm.exception.code, 1)
        # Event remained "new" because flush never succeeded
        self.assertEqual([e["status"] for e in self.records()], ["new"])
        # A subsequent normal Stop cannot ack it
        self.run_hook(self.cs.hook_agy_secretary_stop, {"terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["new"])
        # Next healthy watch delivers it
        self.assertIn("must not be lost on broken pipe", self.watch_once())

    def test_stop_without_conv_does_not_ack_event_with_conv(self):
        self.cs.raise_alert("belongs to conv-own")
        ev, _ = self.cs.pending_events()
        self.cs.take_event(ev, conv="conv-own")
        # Stop missing conversationId must NOT ack an event bound to conv-own
        self.run_hook(self.cs.hook_agy_secretary_stop, {"terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["delivered"])
        # Matching conversationId settles it
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "conv-own", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["acked"])

    def test_user_canceled_stop_requeues_instead_of_acking(self):
        self.cs.raise_alert("interrupted by ctrl-c")
        self.watch_once()
        self.run_hook(self.cs.hook_agy_secretary_stop, {"terminationReason": "USER_CANCELED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["new"])
        self.assertEqual(self.cs.event_hold_until(), 0.0)
        self.assertIn("interrupted by ctrl-c", self.watch_once())

    def test_stop_only_acks_events_claimed_or_injected_in_this_turn(self):
        # Turn 1 starts with an empty queue
        self.run_hook(self.cs.hook_agy_secretary_prompt,
                      {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 1, "lastUserInput": "hi"},
                      {"CLAUDESEC_SECRETARY": "1"})
        # Before Turn 1 stops, a watch flushes a brand-new event (not seen by Turn 1)
        self.cs.raise_alert("arrived right before turn 1 stopped")
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "c1"
        try:
            self.assertIn("arrived right before turn 1 stopped", self.watch_once())
        finally:
            os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        # Turn 1 stops normally: must NOT ack the unseen event
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["delivered"])
        # Turn 2 starts (woken by that watch output): claims it without re-injecting a duplicate
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 2, "lastUserInput": "wake"},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertNotIn("arrived right before turn 1 stopped", msg)
        # Turn 2 stops normally: now it IS acked
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["acked"])

    def test_unflushed_or_dead_delivered_event_is_requeued_and_injected(self):
        self.cs.raise_alert("left delivered by dead process")
        ev, _ = self.cs.pending_events()
        # Simulate an unflushed delivered event from a dead PID
        ev.update(status="delivered", conv="c1", flushed=False, delivered_pid=999999999)
        self.cs.write_event(ev)
        # Normal Stop must not ack an unflushed event
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["delivered"])
        # Next turn's PreInvocation (no live watch) requeues and injects it
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 3, "lastUserInput": "hi"},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("left delivered by dead process", msg)
        # And now that this turn saw it, Stop acks it
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["acked"])

    def test_stale_flushed_dead_watch_event_is_injected_on_user_and_rescue_turns(self):
        # 1) User turn: an old flushed watch event from a dead PID must NOT be acked by a stray
        # Stop before injection, and MUST be requeued + injected into the user turn's systemMessage.
        old_ts = (dt.datetime.now().astimezone() - dt.timedelta(seconds=60)).isoformat(timespec="seconds")
        self.cs.raise_alert("stale flushed alert for user turn")
        ev, _ = self.cs.pending_events()
        ev.update(status="delivered", conv="c1", delivered_via="watch", flushed=True,
                  delivered_pid=999999999, delivered_at=old_ts)
        self.cs.write_event(ev)
        # Stray Stop without a prior claim must NOT ack the stale dead-process event
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["delivered"])
        # User turn (no live watch): must inject the event body (not claim-without-inject)
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 10, "lastUserInput": "status?"},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("stale flushed alert for user turn", msg)
        # Once injected into this turn and the turn completes, Stop acks it
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["acked"])

        # 2) Rescue turn (120s AGY_WATCH_LOST): same guarantee — must inject the body
        older_ts = (dt.datetime.now().astimezone() - dt.timedelta(seconds=150)).isoformat(timespec="seconds")
        self.cs.raise_alert("stale flushed alert for rescue turn")
        ev2, _ = self.cs.pending_events()
        ev2.update(status="delivered", conv="c1", delivered_via="watch", flushed=True,
                   delivered_pid=999999999, delivered_at=older_ts, at=older_ts)
        self.cs.write_event(ev2)
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records() if e["id"] == ev2["id"]], ["delivered"])
        out2 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 11,
             "lastUserInput": self.cs.AGY_WATCH_LOST_EN},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg2 = out2["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("stale flushed alert for rescue turn", msg2)
        self.assertFalse((self.home / self.cs.USER_TURN).exists())
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records() if e["id"] == ev2["id"]], ["acked"])

    def test_fresh_flushed_dead_watch_event_is_claimed_without_duplicate_injection(self):
        # A real `claudesec watch` exits right after flushing + take_event, so delivered_pid is
        # already dead seconds later when the woken turn starts. Because delivered_at is fresh
        # (within WATCH_CLAIM_WINDOW_SECS), PreInvocation claims it without duplicating its body.
        self.cs.raise_alert("just flushed by exiting watch")
        ev, _ = self.cs.pending_events()
        ev.update(status="delivered", conv="c1", delivered_via="watch", flushed=True,
                  delivered_pid=999999999, delivered_at=self.cs.now())
        self.cs.write_event(ev)
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 20, "lastUserInput": "wake"},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertNotIn("just flushed by exiting watch", msg)
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c1", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["acked"])

    def test_claimed_event_without_stop_is_requeued_and_delivered_by_armed_watch(self):
        # Turn 1 claims an event (turn_claimed=True, events-turn.json recorded), then dies without
        # reaching Stop while a live watch holds events-watch.lock. Turn 2's first_in_turn must
        # reset that event back to "new" (without injecting it into Turn 2) so the armed watch
        # prints it on its next loop; any freshly claimed event in the same prepare stays claimed.
        self.cs.raise_alert("stuck from crashed turn")
        ev1, _ = self.cs.pending_events()
        ev1.update(status="delivered", conv="c1", delivered_via="watch", flushed=True,
                   delivered_pid=999999999, delivered_at=self.cs.now(), turn_claimed=True)
        self.cs.write_event(ev1)
        (self.home / self.cs.EVENT_TURN).write_text(json.dumps({"c1": [ev1["id"]]}))
        # Also create a fresh unclaimed watch event that just woke Turn 2: must stay claimed
        self.cs.raise_alert("fresh wake event")
        ev2, _ = self.cs.pending_events()
        ev2.update(status="delivered", conv="c1", delivered_via="watch", flushed=True,
                   delivered_pid=999999999, delivered_at=self.cs.now())
        self.cs.write_event(ev2)

        env = {**os.environ, "CLAUDESEC_HOME": str(self.home), "ANTIGRAVITY_CONVERSATION_ID": "c1"}
        env.pop("CLAUDESEC_WORKER", None)
        proc = subprocess.Popen(
            [sys.executable, str(self.cs.SELF), "watch", "--timeout", "15"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not self.cs.watcher_armed():
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            self.assertTrue(
                self.cs.watcher_armed(),
                f"watch did not arm (poll={proc.poll()}, err={proc.stderr.read() if proc.poll() is not None else ''})",
            )
            # Turn 2 starts while the watch is armed: does not inject either event into Turn 2
            out = json.loads(self.run_hook(
                self.cs.hook_agy_secretary_prompt,
                {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 30, "lastUserInput": "hi"},
                {"CLAUDESEC_SECRETARY": "1"}))
            msg = "".join(s.get("systemMessage", {}).get("systemMessage", "") for s in out.get("injectSteps", []))
            self.assertNotIn("stuck from crashed turn", msg)
            self.assertNotIn("fresh wake event", msg)
            self.assertNotIn("No event watch", msg)
            # Fresh ev2 stayed delivered + turn_claimed and in events-turn.json
            turn_map = json.loads((self.home / self.cs.EVENT_TURN).read_text())
            self.assertEqual(turn_map.get("c1"), [ev2["id"]])
            rec2 = [e for e in self.records() if e["id"] == ev2["id"]][0]
            self.assertEqual(rec2["status"], "delivered")
            self.assertTrue(rec2.get("turn_claimed"))
            # Armed watch receives the requeued ev1 and exits with its text on stdout
            stdout, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertIn("stuck from crashed turn", stdout)
            self.assertNotIn("fresh wake event", stdout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_empty_conv_user_canceled_does_not_requeue_other_conv_and_next_turn_recovers(self):
        # Secretary event bound to c1 (turn_claimed) + an empty-conv event
        self.cs.raise_alert("belongs to c1")
        ev1, _ = self.cs.pending_events()
        ev1.update(status="delivered", conv="c1", delivered_via="turn", flushed=True,
                   delivered_pid=999999999, delivered_at=self.cs.now(), turn_claimed=True)
        self.cs.write_event(ev1)
        self.cs.raise_alert("belongs to empty conv")
        ev2, _ = self.cs.pending_events()
        ev2.update(status="delivered", delivered_via="watch", flushed=True,
                   delivered_pid=999999999, delivered_at=self.cs.now())
        self.cs.write_event(ev2)
        (self.home / self.cs.EVENT_TURN).write_text(json.dumps({"c1": [ev1["id"]], "": [ev2["id"]]}))

        # USER_CANCELED with missing conversationId only requeues empty-conv and pops "" key
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"terminationReason": "USER_CANCELED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        by_id = {e["id"]: e for e in self.records()}
        self.assertEqual(by_id[ev1["id"]]["status"], "delivered")
        self.assertEqual(by_id[ev2["id"]]["status"], "new")
        self.assertEqual(json.loads((self.home / self.cs.EVENT_TURN).read_text()), {"c1": [ev1["id"]]})

        # Next turn of c1 (no live watch) recovers ev1 via prepare_turn_events instead of silently acking it
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "invocationNum": 1, "initialNumSteps": 40, "lastUserInput": "continue"},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("belongs to c1", msg)

    def test_record_event_syncs_seq_from_disk_and_never_overwrites(self):
        # Simulate a crash window where 000001.json is on disk while events-state.json still says seq=0
        self.cs.save_event_state(0, 0)
        self.cs.write_event({"id": 1, "at": self.cs.now(), "kind": "notice", "status": "new",
                             "fp": self.cs.event_fingerprint("first surviving event"),
                             "text": "first surviving event"})
        eid = self.cs.record_event("second distinct event")
        self.assertEqual(eid, "000002")
        recs = self.records()
        self.assertEqual([r["id"] for r in recs], [1, 2])
        self.assertEqual([r["text"] for r in recs], ["first surviving event", "second distinct event"])
        self.assertEqual(self.cs.event_state()[0], 2)

    def test_record_event_commits_seq_before_writing_event_file(self):
        order = []
        real_save = self.cs.save_event_state
        real_write = self.cs.write_event

        def spy_save(*a, **kw):
            order.append("save_state")
            return real_save(*a, **kw)

        def spy_write(*a, **kw):
            order.append("write_event")
            return real_write(*a, **kw)

        self.cs.save_event_state = spy_save
        self.cs.write_event = spy_write
        self.cs.record_event("ordered commit")
        self.assertEqual(order, ["save_state", "write_event"])

    def test_record_event_skips_preexisting_file_with_different_fingerprint(self):
        # Even if _event_disk_max_id were bypassed and target id already exists with a different fp,
        # record_event must advance to the next id and never overwrite it.
        self.cs.save_event_state(0, 0)
        self.cs.write_event({"id": 1, "at": self.cs.now(), "kind": "notice", "status": "acked",
                             "fp": "other-fp", "text": "existing file"})
        orig_max = self.cs._event_disk_max_id
        self.cs._event_disk_max_id = lambda who=None, existing=None: 0
        try:
            eid = self.cs.record_event("new text")
        finally:
            self.cs._event_disk_max_id = orig_max
        self.assertEqual(eid, "000002")
        self.assertEqual([r["text"] for r in self.records()], ["existing file", "new text"])

    def test_stop_stale_event_watches_kills_orphan_and_keeps_current_agy_child(self):
        env = {**os.environ, "CLAUDESEC_HOME": str(self.home)}
        env.pop("CLAUDESEC_WORKER", None)
        proc = subprocess.Popen(
            [sys.executable, str(self.cs.SELF), "watch", "--timeout", "60"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            deadline = time.time() + 5
            while time.time() < deadline and not self.cs.watcher_armed():
                time.sleep(0.05)
            self.assertTrue(self.cs.watcher_armed(), "watch process did not acquire lock")
            # Keeping descendants of our own PID (the watch's parent) must NOT kill it
            self.assertEqual(self.cs.stop_stale_event_watches(keep_root_pid=os.getpid()), [])
            self.assertIsNone(proc.poll())
            # Restart (no current agy parent) MUST kill it and release the lock
            stopped = self.cs.stop_stale_event_watches(keep_root_pid=None)
            self.assertIn(proc.pid, stopped)
            proc.wait(timeout=5)
            self.assertFalse(self.cs.watcher_armed())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_watch_lock_dedupes_same_conversation_and_takes_over_foreign_conversation(self):
        base_env = {**os.environ, "CLAUDESEC_HOME": str(self.home)}
        base_env.pop("CLAUDESEC_WORKER", None)
        base_env.pop("CLAUDESEC_BRIDGE_SOCK", None)
        proc_old = subprocess.Popen(
            [sys.executable, str(self.cs.SELF), "watch", "--timeout", "60"],
            env={**base_env, "ANTIGRAVITY_CONVERSATION_ID": "conv-old-111"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        proc_new = None
        try:
            deadline = time.time() + 5
            meta_old = {}
            while time.time() < deadline:
                if self.cs.watcher_armed():
                    meta_old = self.cs._read_watch_lock_meta(self.home / self.cs.EVENT_WATCH)
                    if meta_old.get("pid") == proc_old.pid:
                        break
                time.sleep(0.05)
            self.assertTrue(self.cs.watcher_armed(), "initial watch did not acquire lock")
            self.assertTrue(self.cs.watcher_armed(None, conv="conv-old-111"))
            self.assertFalse(self.cs.watcher_armed(None, conv="conv-new-222"))
            self.assertEqual(meta_old.get("pid"), proc_old.pid)
            self.assertEqual(meta_old.get("conv"), "conv-old-111")

            # Duplicate watch in the SAME conversation must exit 0 without disturbing the holder
            dup = subprocess.run(
                [sys.executable, str(self.cs.SELF), "watch", "--timeout", "5"],
                env={**base_env, "ANTIGRAVITY_CONVERSATION_ID": "conv-old-111"},
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(dup.returncode, 0, dup.stderr)
            self.assertEqual(dup.stdout, "")
            self.assertIsNone(proc_old.poll(), "same-conversation duplicate must not kill holder")

            # Watch from a NEW conversation must terminate the stale old watch and take over the lock
            proc_new = subprocess.Popen(
                [sys.executable, str(self.cs.SELF), "watch", "--timeout", "60"],
                env={**base_env, "ANTIGRAVITY_CONVERSATION_ID": "conv-new-222"},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            proc_old.wait(timeout=5)
            self.assertNotEqual(proc_old.returncode, 0)
            deadline = time.time() + 5
            while time.time() < deadline:
                meta_new = self.cs._read_watch_lock_meta(self.home / self.cs.EVENT_WATCH)
                if meta_new.get("pid") == proc_new.pid:
                    break
                time.sleep(0.05)
            self.assertEqual(meta_new.get("pid"), proc_new.pid)
            self.assertEqual(meta_new.get("conv"), "conv-new-222")
            self.assertIsNone(proc_new.poll())

            # Events now deliver to the new conversation's watch cleanly, without leaking takeover log to stdout
            self.cs.raise_alert("worker w1 DONE after rotate")
            out, err = proc_new.communicate(timeout=5)
            self.assertEqual(proc_new.returncode, 0, err)
            self.assertIn("worker w1 DONE after rotate", out)
            self.assertNotIn("replaced stale watch", out)
            lifecycle_log = (self.home / "lifecycle.log").read_text()
            self.assertIn("replaced stale watch", lifecycle_log)
            self.assertIn("conv-old-111", lifecycle_log)
            self.assertIn("conv-new-222", lifecycle_log)
        finally:
            for p in (proc_old, proc_new):
                if p is None:
                    continue
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=5)
                if p.stdout:
                    p.stdout.close()
                if p.stderr:
                    p.stderr.close()

    def test_foreign_conv_watch_lock_does_not_blind_preinvocation_or_stop_hook(self):
        import fcntl
        # Simulate `/new` inside the same agy process: old conversation's watch still holds
        # events-watch.lock while the secretary is now in `conv-new`.
        lock_path = self.home / self.cs.EVENT_WATCH
        lock_path.write_text(json.dumps({
            "pid": os.getpid(), "proc_start": None, "ppid": os.getppid(),
            "who": None, "conv": "conv-old",
        }) + "\n")
        with open(lock_path, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            try:
                self.assertTrue(self.cs.watcher_armed(None))
                self.assertTrue(self.cs.watcher_armed(None, conv="conv-old"))
                self.assertFalse(self.cs.watcher_armed(None, conv="conv-new"))

                # 1) PreInvocation for conv-new must see watch as unarmed and inject waiting events
                self.cs.raise_alert("worker w-slash-new DONE")
                self.cs.update_agy_secretary_state(run_pid=0, session_id="conv-new", status="idle")
                out_pre = json.loads(self.run_hook(
                    self.cs.hook_agy_secretary_prompt,
                    {"conversationId": "conv-new", "invocationNum": 0, "initialNumSteps": 1, "lastUserInput": "hi"},
                    {"CLAUDESEC_SECRETARY": "1"},
                ))
                pre_msg = "\n\n".join(s["systemMessage"]["systemMessage"] for s in out_pre.get("injectSteps", []))
                self.assertIn("worker w-slash-new DONE", pre_msg)

                # 2) Stop hook for conv-new must still trigger missed-watch self-heal despite conv-old's lock
                out_stop_new = json.loads(self.run_hook(
                    self.cs.hook_agy_secretary_stop,
                    {"conversationId": "conv-new", "terminationReason": "COMPLETE", "executionNum": 0},
                    {"CLAUDESEC_SECRETARY": "1"},
                ))
                self.assertEqual(out_stop_new.get("decision"), "continue")
                self.assertIn("watch", out_stop_new.get("reason", ""))

                # 3) Next PreInvocation for conv-new with no pending events injects the arm-watch reminder
                self.cs.update_agy_secretary_state(run_pid=0, session_id="conv-new", status="idle")
                out_pre2 = json.loads(self.run_hook(
                    self.cs.hook_agy_secretary_prompt,
                    {"conversationId": "conv-new", "invocationNum": 0, "initialNumSteps": 3, "lastUserInput": "ok"},
                    {"CLAUDESEC_SECRETARY": "1"},
                ))
                pre_msg2 = "\n\n".join(s["systemMessage"]["systemMessage"] for s in out_pre2.get("injectSteps", []))
                self.assertIn("claudesec watch", pre_msg2)

                # 4) Stop hook for conv-old (the actual lock holder) sees its watch as armed -> no self-heal nag
                out_stop_old = json.loads(self.run_hook(
                    self.cs.hook_agy_secretary_stop,
                    {"conversationId": "conv-old", "terminationReason": "COMPLETE", "executionNum": 0},
                    {"CLAUDESEC_SECRETARY": "1"},
                ))
                self.assertEqual(out_stop_old, {})
            finally:
                fcntl.flock(held, fcntl.LOCK_UN)


class ModeSwitch(EventsBase):
    def test_switching_to_agy_turns_waiting_alerts_into_events(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "claude"}))
        self.cs.lang.cache_clear()
        self.alerts.mkdir()
        (self.alerts / "1.txt").write_text("claude never delivered this\n")
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "agy"}))
        self.cs.lang.cache_clear()
        self.assertEqual(self.cs.alerts_to_events(), 1)
        self.assertEqual([e["text"] for e in self.records()], ["claude never delivered this"])
        self.assertFalse((self.alerts / "1.txt").exists())  # moved, so a switch back can't double it

    def test_switching_to_agy_recovers_claude_inflight_alerts_in_delivered(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "claude"}))
        self.cs.lang.cache_clear()
        self.alerts.mkdir()
        (self.alerts / "1.txt").write_text("inflight alert one\n")
        (self.alerts / "2.txt").write_text("inflight alert two\n")
        # Claude watcher took them into delivered/ and recorded inflight.json, then turn never finished
        self.cs.format_and_take_alert_batch(sorted(self.alerts.glob("*.txt")))
        self.assertEqual(list(self.alerts.glob("*.txt")), [])
        self.assertTrue((self.alerts / "inflight.json").exists())
        self.assertTrue((self.alerts / "delivered" / "1.txt").exists())
        # Switch to agy: alerts_to_events must restore inflight alerts before unlinking the receipt
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "agy"}))
        self.cs.lang.cache_clear()
        self.assertEqual(self.cs.alerts_to_events(), 2)
        self.assertEqual([e["text"] for e in self.records()], ["inflight alert one", "inflight alert two"])
        self.assertFalse((self.alerts / "inflight.json").exists())
        self.assertEqual(list(self.alerts.glob("*.txt")), [])

    def test_switching_back_to_claude_puts_unread_events_in_alerts(self):
        self.cs.raise_alert("the agy secretary never read this")
        self.assertEqual(self.cs.events_to_alerts(), 1)
        (alert,) = self.alerts.glob("*.txt")
        self.assertIn("never read this", alert.read_text())
        self.assertEqual([e["status"] for e in self.records()], ["acked"])
        self.assertEqual(self.cs.event_hold_until(), 0)

    def test_a_claude_secretary_keeps_the_alert_files(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "claude"}))
        self.cs.lang.cache_clear()
        self.cs.raise_alert("for the claude watcher")
        self.assertTrue(list(self.alerts.glob("*.txt")))
        self.assertEqual(self.records(), [])

    def test_watch_refuses_under_a_claude_secretary(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "claude"}))
        self.cs.lang.cache_clear()
        with self.assertRaises(SystemExit) as cm:
            self.cs.cmd_watch(SimpleNamespace(timeout=1, once=True))
        self.assertIn("agy session", str(cm.exception))


class AgyWorkerMessages(EventsBase):
    """`claudesec send` to an agy worker is not pasted into its window: it is an event of its own
    queue, which the worker's background `claudesec watch` prints into its next turn. Every other
    agent keeps the paste, and a Claude Code secretary keeps exactly what it had."""

    LANG = "zh"

    def setUp(self):
        super().setUp()
        self.pasted, self.panes, self._watch_lock = [], [], None
        # Only the paste and the tmux calls are watched. `subprocess` is the real module, shared with
        # every other test file, so its run is put back when the test ends; real commands (git, sh)
        # still run.
        real_run = self.cs.subprocess.run

        def run(cmd, *a, **kw):
            if "load-buffer" in cmd:
                self.pasted.append(kw.get("input"))
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return real_run(cmd, *a, **kw)
        self.cs.subprocess.run = run
        self.addCleanup(setattr, self.cs.subprocess, "run", real_run)
        real_tmux = self.cs.tmux
        self.cs.tmux = lambda *a, **kw: self.panes.append(a) or ""
        self.addCleanup(setattr, self.cs, "tmux", real_tmux)
        self.cs.worker_dir("w").mkdir(parents=True, exist_ok=True)

    def worker(self, **w):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w": {"status": "STARTING", "agent": "agy", "window": "@1", "dir": str(self.home),
                  "task": "t", **w}}}))
        d = self.cs.worker_dir("w")
        if not (d / "prompt.md").exists():  # the rules a spawned agy worker really gets
            (d / "prompt.md").write_text(self.cs.agy_worker_addendum("w"))

    def armed(self):
        """As the live `claudesec watch` has it: it holds this lock for as long as it waits."""
        import fcntl
        path = self.home / "workers" / "w" / self.cs.EVENT_WATCH
        path.parent.mkdir(parents=True, exist_ok=True)
        self._watch_lock = open(path, "a")
        fcntl.flock(self._watch_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(self._watch_lock.close)
        return self._watch_lock

    def disarm(self):
        """The watch exits with the event that woke the turn: the lock is let go."""
        import fcntl
        fcntl.flock(self._watch_lock, fcntl.LOCK_UN)

    def watch_as(self, worker):
        out = io.StringIO()
        saved = os.environ.get("CLAUDESEC_WORKER")
        os.environ["CLAUDESEC_WORKER"] = worker
        try:
            with contextlib.redirect_stdout(out):
                self.cs.cmd_watch(SimpleNamespace(timeout=5, once=True))
        finally:
            os.environ.pop("CLAUDESEC_WORKER", None)
            if saved is not None:
                os.environ["CLAUDESEC_WORKER"] = saved
        return out.getvalue()

    def test_send_to_an_agy_worker_is_an_event_not_a_paste(self):
        self.worker()
        self.armed()
        self.assertEqual(self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A", by="secretary"),
                         "queued")
        self.assertEqual(self.pasted, [])  # nothing loaded into tmux, no keys sent
        self.assertEqual(self.panes, [])
        queued = self.cs.all_events(who="w")
        self.assertEqual([e["kind"] for e in queued], [self.cs.MESSAGE_KIND])
        self.assertIn("用户决策：A", queued[0]["text"])
        self.assertIn("不是用户在你窗口里打的字", queued[0]["text"])
        # The secretary's own queue is untouched: a worker's messages are not its events
        self.assertEqual(self.cs.all_events(), [])

    def test_the_worker_watch_prints_the_message_without_a_heading(self):
        self.worker()
        self.armed()
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        self.disarm()
        text = self.watch_as("w")
        self.assertTrue(text.startswith("[claudesec] 秘书转来的消息"), text)  # its own opening line
        self.assertNotIn("[claudesec 告警]", text)
        self.assertNotIn("[claudesec 汇报]", text)
        self.assertIn("用户决策：A", text)

    def test_a_message_is_queued_even_between_turns_when_no_watch_is_armed(self):
        # Between two turns there is no watch (it exits with the message that woke the turn); the
        # next turn's PreInvocation hook hands over what nobody was waiting for. Never a paste into
        # a turn that is under way.
        self.worker()
        d = self.cs.prepare_worker("w", self.cs.config(), "task", str(self.home), agent=self.cs.AGENTS["agy"])
        self.assertIn("claudesec watch", (d / "prompt.md").read_text())
        self.assertEqual(self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A"), "queued")
        self.assertEqual(self.pasted, [])
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["new"])

    def test_a_worker_older_rules_than_the_watch_still_gets_the_paste(self):
        self.worker()
        (self.cs.worker_dir("w") / "prompt.md").write_text("old rules, no watch\n")
        self.assertEqual(self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A"), "pasted")
        self.assertTrue(self.pasted and "用户决策：A" in self.pasted[0])
        self.assertEqual(self.cs.all_events(who="w"), [])

    def test_a_cursor_worker_still_gets_the_paste(self):
        self.worker(agent="cursor")
        self.armed()
        self.assertEqual(self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A"), "pasted")
        self.assertEqual(self.cs.all_events(who="w"), [])

    def test_the_switch_turns_the_queue_off_and_the_paste_back_on(self):
        self.worker()
        self.armed()
        (self.home / "config.json").write_text(json.dumps(
            {"language": "en", "secretary_agent": "agy", "agy_worker_events": False}))
        self.cs.lang.cache_clear()
        self.assertFalse(self.cs.agy_worker_events())
        self.assertEqual(self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A"), "pasted")
        self.assertEqual(self.cs.all_events(who="w"), [])

    def test_a_subagents_stop_does_not_ack_the_workers_messages(self):
        # An agy subagent inherits CLAUDESEC_WORKER and runs the same hooks; its Stop must not settle
        # what the worker's own turn has not read yet. Each event remembers the conversation it was
        # handed to, and only that turn settles it.
        self.worker(status="PROGRESS", session="conv-own")
        self.armed()
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        self.cs.take_event(self.cs.pending_events(who="w")[0], who="w", conv="conv-own")
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"conversationId": "conv-subagent", "terminationReason": "NO_TOOL_CALL",
                       "continuationActive": False}, {"CLAUDESEC_WORKER": "w"})
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["delivered"])
        # Even a subagent Stop missing conversationId must NOT ack an event bound to conv-own
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"terminationReason": "NO_TOOL_CALL", "continuationActive": False},
                      {"CLAUDESEC_WORKER": "w"})
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["delivered"])
        # The worker's own turn then settles it.
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"conversationId": "conv-own", "terminationReason": "NO_TOOL_CALL",
                       "continuationActive": False}, {"CLAUDESEC_WORKER": "w"})
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["acked"])

    def test_the_worker_watch_records_the_conversation_it_serves(self):
        self.worker(status="PROGRESS", session="conv-own")
        self.armed()
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        self.disarm()
        saved = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "conv-own"
        try:
            self.watch_as("w")
        finally:
            os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            if saved is not None:
                os.environ["ANTIGRAVITY_CONVERSATION_ID"] = saved
        self.assertEqual(self.cs.all_events(who="w")[0].get("conv"), "conv-own")

    def test_a_subagents_prompt_takes_no_message_into_its_own_turn(self):
        # A subagent's own conversation gets nothing out of the worker's queue even when no watch is
        # armed: what it took would be settled by the subagent's turn, and the worker would never see it.
        self.worker(status="PROGRESS", session="conv-own")
        self.cs.record_event("for the worker", kind=self.cs.MESSAGE_KIND, who="w")
        out = self.run_hook(lambda: self.cs.hook_agent_prompt("agy"),
                            {"conversationId": "conv-subagent", "invocationNum": 1},
                            {"CLAUDESEC_WORKER": "w"})
        self.assertEqual(out, "")
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["new"])

    def test_subagent_missing_conv_cannot_take_or_ack_worker_queue(self):
        # Once the worker has recorded its session, a PreInvocation missing both conversationId and
        # ANTIGRAVITY_CONVERSATION_ID must be treated as not-the-worker and leave the queue untouched.
        self.worker(status="PROGRESS", session="conv-own")
        self.cs.record_event("for worker conv-own only", kind=self.cs.MESSAGE_KIND, who="w")
        out = self.run_hook(lambda: self.cs.hook_agent_prompt("agy"),
                            {"invocationNum": 1},
                            {"CLAUDESEC_WORKER": "w"})
        self.assertEqual(out, "")
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["new"])
        self.assertFalse((self.home / "workers" / "w" / self.cs.EVENT_TURN).exists())
        # Empty-conv Stop afterwards also leaves the event untouched
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"terminationReason": "NO_TOOL_CALL", "continuationActive": False},
                      {"CLAUDESEC_WORKER": "w"})
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["new"])

    def test_worker_first_turn_without_session_still_injects_unread_messages(self):
        # Before the worker's session has been recorded on turn 1, missing conv is still allowed.
        self.worker(status="STARTING")
        self.cs.record_event("first turn message", kind=self.cs.MESSAGE_KIND, who="w")
        out = json.loads(self.run_hook(lambda: self.cs.hook_agent_prompt("agy"),
                                       {"invocationNum": 1},
                                       {"CLAUDESEC_WORKER": "w"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("first turn message", msg)

    def test_subagent_missing_conv_user_canceled_does_not_requeue_worker_delivered_event(self):
        # A subagent USER_CANCELED without conversationId must NOT requeue the worker's delivered
        # event, wipe its events-turn.json entry, or clear the worker's hold backoff.
        self.worker(status="PROGRESS", session="conv-own")
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        ev = self.cs.take_event(self.cs.pending_events(who="w")[0], who="w", conv="conv-own")
        turn_path = self.home / "workers" / "w" / self.cs.EVENT_TURN
        turn_path.write_text(json.dumps({"conv-own": [ev["id"]]}))
        self.cs.hold_events(60, who="w")

        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"terminationReason": "USER_CANCELED", "continuationActive": False},
                      {"CLAUDESEC_WORKER": "w"})
        rec = self.cs.all_events(who="w")[0]
        self.assertEqual(rec["status"], "delivered")
        self.assertEqual(rec.get("conv"), "conv-own")
        self.assertFalse(rec.get("redelivered"))
        self.assertEqual(json.loads(turn_path.read_text()), {"conv-own": [ev["id"]]})
        self.assertGreater(self.cs.event_hold_until(who="w"), time.time())

        # Same for subagent ERROR without conversationId
        self.cs.hold_events(0, who="w")
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"terminationReason": "ERROR", "continuationActive": False},
                      {"CLAUDESEC_WORKER": "w"})
        rec = self.cs.all_events(who="w")[0]
        self.assertEqual(rec["status"], "delivered")
        self.assertEqual(json.loads(turn_path.read_text()), {"conv-own": [ev["id"]]})
        self.assertEqual(self.cs.event_hold_until(who="w"), 0.0)

    def test_a_canceled_worker_turn_requeues_instead_of_acking(self):
        self.worker(status="PROGRESS", session="conv-1")
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        self.cs.take_event(self.cs.pending_events(who="w")[0], who="w", conv="conv-1")
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"conversationId": "conv-1", "terminationReason": "USER_CANCELED",
                       "continuationActive": False}, {"CLAUDESEC_WORKER": "w"})
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["new"])
        self.assertEqual(self.cs.event_hold_until(who="w"), 0.0)

    def test_prepare_worker_stops_stale_worker_watch_before_requeue(self):
        self.worker(status="PROGRESS", session="conv-1")
        env = {**os.environ, "CLAUDESEC_HOME": str(self.home), "CLAUDESEC_WORKER": "w"}
        proc = subprocess.Popen(
            [sys.executable, str(self.cs.SELF), "watch", "--timeout", "60"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            deadline = time.time() + 5
            while time.time() < deadline and not self.cs.watcher_armed("w"):
                time.sleep(0.05)
            self.assertTrue(self.cs.watcher_armed("w"))
            self.cs.prepare_worker("w", self.cs.config(), "task", str(self.home), fresh_log=False,
                                   agent=self.cs.AGENTS["agy"])
            proc.wait(timeout=5)
            self.assertFalse(self.cs.watcher_armed("w"))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_an_agy_workers_stop_acks_what_its_watch_handed_it(self):
        self.worker(status="PROGRESS", session="conv-1")
        self.armed()
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        taken, _ = self.cs.pending_events(who="w")
        self.cs.take_event(taken, who="w")  # its watch printed it into that turn
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"terminationReason": "NO_TOOL_CALL", "continuationActive": False},
                      {"CLAUDESEC_WORKER": "w"})
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["acked"])

    def test_an_agy_workers_failed_turn_requeues_the_message(self):
        self.worker(status="PROGRESS", session="conv-1")
        self.armed()
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        self.cs.take_event(self.cs.pending_events(who="w")[0], who="w")
        self.run_hook(lambda: self.cs.hook_agent_stop("agy"),
                      {"terminationReason": "ERROR", "continuationActive": False},
                      {"CLAUDESEC_WORKER": "w"})
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["new"])
        self.assertGreater(self.cs.event_hold_until(who="w"), time.time())
        self.cs.hold_events(0, who="w")
        self.assertIn("用户决策：A", self.cs.format_event(self.cs.all_events(who="w")[0]))

    def test_a_restart_requeues_what_the_old_process_was_handed(self):
        self.worker(status="PROGRESS", session="conv-1")
        self.armed()
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        self.cs.take_event(self.cs.pending_events(who="w")[0], who="w")
        self.cs.prepare_worker("w", self.cs.config(), "task", str(self.home), fresh_log=False,
                               agent=self.cs.AGENTS["agy"])
        self.assertEqual([e["status"] for e in self.cs.all_events(who="w")], ["new"])

    def test_a_reused_name_starts_with_an_empty_queue(self):
        self.worker(status="PROGRESS", session="conv-1")
        self.armed()
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "for the old worker")
        self.cs.prepare_worker("w", self.cs.config(), "task", str(self.home), fresh_log=True,
                               agent=self.cs.AGENTS["agy"])
        self.assertEqual(self.cs.all_events(who="w"), [])

    def test_the_worker_rules_say_to_arm_and_rearm_the_watch(self):
        self.worker()
        d = self.cs.prepare_worker("w", self.cs.config(), "task", str(self.home), agent=self.cs.AGENTS["agy"])
        text = (d / "prompt.md").read_text()
        self.assertIn("claudesec watch", text)
        self.assertIn("再挂一次", text)

    def test_a_claude_workers_rules_have_no_watch_step(self):
        # Claude Code's own worker rules, as prepare_worker renders them, carry no watch step
        text = self.cs.render_prompt((self.cs.PROMPTS / "worker.md").read_text())
        self.assertNotIn("claudesec watch", text)

    def test_unarmed_messages_reach_the_workers_turn_by_its_prompt_hook(self):
        self.worker(status="PROGRESS", session="conv-1")
        self.armed()
        self.cs.send_text("w", self.cs.read_registry()[1]["w"], "用户决策：A")
        self.disarm()  # the watch that brought it exited
        out = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_prompt("agy"),
            {"conversationId": "conv-1", "invocationNum": 1, "lastUserInput": "hi"},
            {"CLAUDESEC_WORKER": "w"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("用户决策：A", msg)
        self.assertIn("claudesec watch", msg)

    def test_a_turn_with_nothing_waiting_is_told_to_arm_the_watch(self):
        self.worker(status="PROGRESS", session="conv-1")
        out = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_prompt("agy"),
            {"conversationId": "conv-1", "invocationNum": 1, "lastUserInput": "hi"},
            {"CLAUDESEC_WORKER": "w"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("claudesec watch", msg)
        self.assertIn("没有", msg)


class ClaudeModeUnchanged(EventsBase):
    """With the default secretary_agent (claude), nothing new happens: no events/ at all, alerts
    still go to alerts/, send still pastes, and the hooks a worker already had answer as before."""

    LANG = "en"

    def test_a_claude_secretary_and_its_workers_create_no_events(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.lang.cache_clear()
        self.assertEqual(self.cs.secretary_agent(), "claude")
        self.cs.raise_alert("for the claude watcher")
        self.assertTrue(list((self.home / "alerts").glob("*.txt")))
        self.assertFalse((self.home / "events").exists())
        self.assertEqual(self.cs.pending_events(), (None, 0))
        self.assertFalse(self.cs.event_hold_until())

    def test_a_claude_workers_prompt_hook_answers_nothing(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w": {"status": "PROGRESS", "agent": "cursor", "window": "@1", "dir": str(self.home),
                  "task": "t", "session": "c1"}}}))
        out = self.run_hook(lambda: self.cs.hook_agent_prompt("cursor"),
                            {"conversationId": "c1", "invocationNum": 1}, {"CLAUDESEC_WORKER": "w"})
        self.assertEqual(out, "")
        self.assertFalse((self.home / "workers" / "w" / "events").exists())

    def test_a_claude_workers_stop_hook_creates_no_queue(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w": {"status": "PROGRESS", "agent": "cursor", "window": "@1", "dir": str(self.home),
                  "task": "t", "session": "c1"}}}))
        self.cs.secretary_alive = lambda: False  # nothing to report to: no nag, no alert
        self.run_hook(lambda: self.cs.hook_agent_stop("cursor"),
                      {"status": "success", "conversation_id": "c1"}, {"CLAUDESEC_WORKER": "w"})
        self.assertFalse((self.home / "workers" / "w" / "events").exists())
        self.assertFalse((self.home / "events").exists())


class RescuedWorker(EventsBase):
    """A message waiting with nothing armed to hand it over gets a turn that takes it in: the
    worker may have ended a turn without re-arming its watch, and then nothing would wake it."""

    def setUp(self):
        super().setUp()
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w": {"status": "PROGRESS", "agent": "agy", "window": self.arm_window(), "dir": str(self.home),
                  "task": "t"}}}))
        self.screen = "● done\n────\n❯ \n────"
        self.cs.pane_text = lambda target, suggestion="mark": self.screen

    def arm_window(self):
        """A worker whose window counts as alive, without a tmux server."""
        self.cs.alive_windows = lambda: {"@1"}
        return "@1"

    def test_a_message_with_no_watch_gets_a_turn(self):
        self.cs.tmux = lambda *a, **kw: ""
        pasted = []
        self.cs.send_text = lambda n, w, text, by=None, force_paste=False: pasted.append((by, force_paste)) or "pasted"
        self.cs.record_event("nobody would hand this over", kind=self.cs.MESSAGE_KIND, who="w")
        self.age_worker_event(1)

        self.assertEqual(self.cs.check_agy_worker_watches(time.time()), "nudged")
        # Pasted, not queued: a queued line would wait on the very watch that is missing.
        self.assertEqual(pasted, [("claudesec", True)])

    def age_worker_event(self, ev_id, minutes=5):
        """As if the message had arrived that long ago."""
        old = (dt.datetime.now().astimezone() - dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
        path = self.home / "workers" / "w" / self.cs.EVENTS / f"{ev_id:06d}.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "at": old}))

    def test_a_fresh_message_is_left_for_the_next_turn(self):
        self.cs.record_event("just arrived", kind=self.cs.MESSAGE_KIND, who="w")
        self.assertIsNone(self.cs.check_agy_worker_watches(time.time()))

    def test_a_worker_with_a_watch_waiting_is_left_alone(self):
        import fcntl
        (self.home / "workers" / "w").mkdir(parents=True, exist_ok=True)
        lock = open(self.home / "workers" / "w" / self.cs.EVENT_WATCH, "a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.cs.record_event("handed over already", kind=self.cs.MESSAGE_KIND, who="w")
        self.age_worker_event(1)
        self.assertIsNone(self.cs.check_agy_worker_watches(time.time()))

    def test_the_same_rescue_is_not_repeated_at_once(self):
        self.cs.tmux = lambda *a, **kw: ""
        self.cs.send_text = lambda n, w, text, by=None, force_paste=False: "pasted"
        self.cs.record_event("waiting", kind=self.cs.MESSAGE_KIND, who="w")
        self.age_worker_event(1)
        now = time.time()
        self.assertEqual(self.cs.check_agy_worker_watches(now), "nudged")
        self.assertIsNone(self.cs.check_agy_worker_watches(now + 5))

    def test_a_claude_worker_is_not_touched(self):
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w": {"status": "PROGRESS", "agent": "cursor", "window": "@1", "dir": str(self.home), "task": "t"}}}))
        self.cs.record_event("for a cursor worker", who="w")
        self.assertIsNone(self.cs.check_agy_worker_watches(time.time() + 10_000))

    def test_failed_rescue_paste_does_not_record_cooldown_or_return_nudged(self):
        def boom(*a, **kw):
            raise RuntimeError("tmux transient failure")
        self.cs.send_text = boom
        self.cs.record_event("needs retry soon", kind=self.cs.MESSAGE_KIND, who="w")
        self.age_worker_event(1)
        now = time.time()
        self.assertIsNone(self.cs.check_agy_worker_watches(now))
        self.assertFalse((self.home / "workers" / "w" / "watch-rescue").exists())
        # Immediately retriable once tmux recovers (not blocked for 10 minutes)
        self.cs.send_text = lambda n, w, text, by=None, force_paste=False: "pasted"
        self.assertEqual(self.cs.check_agy_worker_watches(now + 1), "nudged")
        self.assertTrue((self.home / "workers" / "w" / "watch-rescue").exists())

    def test_idle_worker_rescue_skips_when_user_has_a_draft(self):
        self.screen = "────\n❯ user is typing a draft\n────"
        pasted = []
        self.cs.send_text = lambda *a, **kw: pasted.append(a) or "pasted"
        self.cs.record_event("waiting behind draft", kind=self.cs.MESSAGE_KIND, who="w")
        self.age_worker_event(1)
        self.assertIsNone(self.cs.check_agy_worker_watches(time.time()))
        self.assertEqual(pasted, [])
        self.assertFalse((self.home / "workers" / "w" / "watch-rescue").exists())


class Supervision(EventsBase):
    def test_a_turn_that_hangs_with_events_waiting_is_cut_off(self):
        self.cs.raise_alert("waiting for the hung turn")
        ev, _ = self.cs.pending_events()
        old = (dt.datetime.now().astimezone() - dt.timedelta(minutes=30)).isoformat(timespec="seconds")
        path = self.home / self.cs.EVENTS / f"{ev['id']:06d}.json"
        path.write_text(json.dumps({**ev, "at": old}))  # it has waited half an hour
        self.cs.take_event({**ev, "at": old})  # that turn was handed it, and hung
        self.cs.secretary_session = lambda: {"agent": "agy", "status": "busy", "sessionId": "s",
                                             "statusUpdatedAt": (time.time() - 3600) * 1000}
        self.cs.transcript_tail = lambda sid: (time.time() - 3600, False)
        self.cs.session_pane = lambda s: "%0"
        keys = []
        self.cs.tmux = lambda *a, **k: keys.append(a) or ""
        what = self.cs.check_watch(time.time())
        self.assertEqual(what, "escaped")
        self.assertIn(("send-keys", "-t", "%0", "C-c"), [(k[0], *k[1:4]) for k in keys])

    def age_secretary_event(self, ev_id, minutes=5):
        old = (dt.datetime.now().astimezone() - dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
        path = self.home / self.cs.EVENTS / f"{ev_id:06d}.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "at": old}))

    def test_idle_agy_secretary_with_empty_prompt_and_no_watch_starts_a_turn(self):
        self.cs.raise_alert("an event the secretary forgot to read")
        self.age_secretary_event(1, minutes=5)
        now = time.time()
        self.cs.secretary_session = lambda: {"agent": "agy", "status": "idle", "sessionId": "s",
                                             "statusUpdatedAt": (now - 3600) * 1000}
        self.cs.transcript_tail = lambda sid: (None, False)
        self.cs.session_pane = lambda s: "%0"
        self.cs.pane_text = lambda target, suggestion="mark": "● done\n────\n❯ \n────"
        self.cs.watcher_armed = lambda: False
        keys = []
        self.cs.tmux = lambda *a, **k: keys.append(a) or ""
        self.assertEqual(self.cs.check_watch(now), "typed")
        typed = [k for k in keys if k[:1] == ("send-keys",) and "-l" in k]
        self.assertEqual(len(typed), 1)
        self.assertEqual(typed[0][-1][:11], "[claudesec]")
        self.assertEqual(keys[-1], ("send-keys", "-t", "%0", "Enter"))

    def test_empty_prompt_box_handles_real_agy_gt_shapes_and_ignores_body_or_busy(self):
        def check(screen):
            self.cs.pane_text = lambda target, suggestion="mark": screen
            return self.cs.empty_prompt_box("%0")

        # 1) Real agy 1.5.24 idle empty `>` box (with previous user `>` turn in body)
        self.assertTrue(check(
            "> 请只回复 LIVE_OK\n"
            "  LIVE_OK\n"
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "? for shortcuts          auto · Gemini 4 Neon · medium\n"
        ))
        # Also when an unrelated background-task strip sits in a framed row below the input box
        self.assertTrue(check(
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "  ● [22:56:16] some-bg-task running\n"
            "────────────────────────\n"
            "? for shortcuts          auto · Gemini 4 Neon · medium · 1 task(s) · /tasks\n"
        ))

        # 2) Real agy 1.5.24 fresh idle `> Auto mode: ...` / Plan / Accept-edits placeholders
        #    (even with announcement banner `┃ esc to dismiss` above the box)
        self.assertTrue(check(
            " ┃ Gemini 4 Carbon now available!\n"
            " ┃ esc to dismiss\n"
            "────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────\n"
            "? for shortcuts          auto · Gemini 4 Neon · medium\n"
        ))
        self.assertTrue(check(
            "────────────────────────\n"
            "> Plan mode: research & plan only (shift+tab to cycle)\n"
            "────────────────────────\n"
            "? for shortcuts          plan · Gemini 4 Neon · medium\n"
        ))
        self.assertTrue(check(
            "────────────────────────\n"
            "> Accept-edits mode: file edits auto-approved (shift+tab to cycle)\n"
            "────────────────────────\n"
            "? for shortcuts          accept-edits · Gemini 4 Neon · medium\n"
        ))

        # 3) Real user drafts (including one starting with "Auto mode" or multi-line quote draft)
        self.assertFalse(check(
            "────────────────────────\n"
            "> 帮我看一下\n"
            "────────────────────────\n"
            "                         auto · Gemini 4 Neon · medium\n"
        ))
        self.assertFalse(check(
            "────────────────────────\n"
            "> Auto mode is broken\n"
            "────────────────────────\n"
            "? for shortcuts\n"
        ))
        self.assertFalse(check(
            "────────────────────────\n"
            ">\n"
            "> quoted continuation\n"
            "────────────────────────\n"
        ))

        # 4) `>` in body text (markdown blockquote / continuation), not a bottom framed prompt box
        self.assertFalse(check(
            "Here is the quoted excerpt:\n"
            "> line one\n"
            ">\n"
        ))
        self.assertFalse(check(
            "Markdown quote above:\n"
            ">\n"
            "────────────────────────\n"
            "> user draft\n"
            "────────────────────────\n"
            "? for shortcuts\n"
        ))

        # 5) agy actively generating: keeps showing `>` box, but footer says `esc to cancel` / spinner
        self.assertFalse(check(
            "> 请只回复 LIVE_OK\n"
            "⣯  Generating...\n"
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "esc to cancel            auto · Gemini 4 Neon · medium\n"
        ))
        # 5b) agy actively running with custom two-line statusLine (no `esc to cancel` in footer)
        #     and a `└ Tip: ...` line between the braille spinner and the top rule
        self.assertFalse(check(
            "● Bash(echo \"PATH=$PATH\") (ctrl+o to expand)\n"
            "⡿  Running command...\n"
            "└ Tip: You can switch conversations with /resume.\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "auto · Gemini 4 Neon (Medium) │ ctx 6% │ ⛁ 85%\n"
            "5h ▰▰▰▰▰▰▱▱ 71% ⟳3h19m │ 7d ▰▰▰▰▰▱▱▱ 58% ⟳6d12h │ ↑121.6k ↓16k ⛁677.3k │ $0.71\n"
        ))
        # 5c) agy idle with custom two-line statusLine (finished tool `└` output above, no spinner)
        self.assertTrue(check(
            "● Bash(echo \"PATH=$PATH\") (ctrl+o to expand)\n"
            "└ PATH=/usr/bin:/bin\n"
            "────────────────────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────────────────────\n"
            "auto · Gemini 4 Neon (Medium) │ ctx 6% │ ⛁ 85%\n"
            "5h ▰▰▰▰▰▰▱▱ 71% ⟳3h19m │ 7d ▰▰▰▰▰▱▱▱ 58% ⟳6d12h │ ↑121.6k ↓16k ⛁677.3k │ $0.71\n"
        ))
        # 5d) agy idle with user draft and custom two-line statusLine
        self.assertFalse(check(
            "────────────────────────────────────────\n"
            "> 帮我看一下这个报错\n"
            "────────────────────────────────────────\n"
            "auto · Gemini 4 Neon (Medium) │ ctx 6% │ ⛁ 85%\n"
            "5h ▰▰▰▰▰▰▱▱ 71% ⟳3h19m │ 7d ▰▰▰▰▰▱▱▱ 58% ⟳6d12h │ ↑121.6k ↓16k ⛁677.3k │ $0.71\n"
        ))

        # 6) Modal dialog open at bottom
        self.assertFalse(check(
            "Do you trust this folder?\n"
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "Enter to confirm · Esc to cancel\n"
        ))

    def test_idle_agy_secretary_with_real_gt_prompt_and_no_watch_is_rescued(self):
        self.cs.raise_alert("an event waiting while agy sits at >")
        self.age_secretary_event(1, minutes=5)
        now = time.time()
        self.cs.secretary_session = lambda: {"agent": "agy", "status": "idle", "sessionId": "s",
                                             "statusUpdatedAt": (now - 3600) * 1000}
        self.cs.transcript_tail = lambda sid: (None, False)
        self.cs.session_pane = lambda s: "%0"
        self.cs.pane_text = lambda target, suggestion="mark": (
            "────────────────────────\n"
            "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)\n"
            "────────────────────────\n"
            "? for shortcuts          auto · Gemini 4 Neon · medium\n"
        )
        self.cs.watcher_armed = lambda: False
        keys = []
        self.cs.tmux = lambda *a, **k: keys.append(a) or ""
        self.assertEqual(self.cs.check_watch(now), "typed")
        typed = [k for k in keys if k[:1] == ("send-keys",) and "-l" in k]
        self.assertEqual(len(typed), 1)
        self.assertTrue(typed[0][-1].startswith("[claudesec]"))
        self.assertEqual(keys[-1], ("send-keys", "-t", "%0", "Enter"))

    def test_idle_agy_secretary_does_not_type_over_draft_or_with_live_watch(self):
        self.cs.raise_alert("owed event")
        self.age_secretary_event(1, minutes=5)
        now = time.time()
        self.cs.secretary_session = lambda: {"agent": "agy", "status": "idle", "sessionId": "s",
                                             "statusUpdatedAt": (now - 3600) * 1000}
        self.cs.transcript_tail = lambda sid: (None, False)
        self.cs.session_pane = lambda s: "%0"
        keys = []
        self.cs.tmux = lambda *a, **k: keys.append(a) or ""
        # User draft in input box: do not type
        self.cs.pane_text = lambda target, suggestion="mark": "────\n❯ 正在打字\n────"
        self.cs.watcher_armed = lambda: False
        self.assertIsNone(self.cs.check_watch(now))
        # Armed watch: do not type even on empty box
        self.cs.pane_text = lambda target, suggestion="mark": "────\n❯ \n────"
        self.cs.watcher_armed = lambda: True
        self.assertIsNone(self.cs.check_watch(now))
        self.assertEqual(keys, [])

    def test_busy_agy_secretary_with_active_transcript_is_not_typed_into(self):
        self.cs.raise_alert("owed while busy")
        self.age_secretary_event(1, minutes=5)
        now = time.time()
        self.cs.secretary_session = lambda: {"agent": "agy", "status": "busy", "sessionId": "s",
                                             "statusUpdatedAt": (now - 3600) * 1000}
        self.cs.transcript_tail = lambda sid: (now - 10, False)  # transcript still moving
        self.cs.session_pane = lambda s: "%0"
        self.cs.pane_text = lambda target, suggestion="mark": "────\n❯ \n────"
        self.cs.watcher_armed = lambda: False
        keys = []
        self.cs.tmux = lambda *a, **k: keys.append(a) or ""
        self.assertIsNone(self.cs.check_watch(now))
        self.assertEqual(keys, [])
        # Also if state says idle but agy transcript just moved, do not type
        self.cs.secretary_session = lambda: {"agent": "agy", "status": "idle", "sessionId": "s",
                                             "statusUpdatedAt": (now - 3600) * 1000}
        self.assertIsNone(self.cs.check_watch(now))
        self.assertEqual(keys, [])

    def test_agy_secretary_rescue_failure_does_not_record_cooldown(self):
        self.cs.raise_alert("owed event")
        self.age_secretary_event(1, minutes=5)
        now = time.time()
        self.cs.secretary_session = lambda: {"agent": "agy", "status": "idle", "sessionId": "s",
                                             "statusUpdatedAt": (now - 3600) * 1000}
        self.cs.transcript_tail = lambda sid: (None, False)
        self.cs.session_pane = lambda s: "%0"
        self.cs.pane_text = lambda target, suggestion="mark": "────\n❯ \n────"
        self.cs.watcher_armed = lambda: False

        def fail_tmux(*a, **k):
            raise RuntimeError("tmux error")

        self.cs.tmux = fail_tmux
        self.assertIsNone(self.cs.check_watch(now))
        self.assertFalse((self.home / self.cs.WATCH_RESCUE).exists())

    def test_transcript_tail_reads_agy_db_and_wal_mtime(self):
        conv_dir = self.cs.agy_dir() / "conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        db = conv_dir / "agy-s1.db"
        wal = conv_dir / "agy-s1.db-wal"
        db.write_bytes(b"")
        wal.write_bytes(b"")
        os.utime(db, (1000.0, 1000.0))
        os.utime(wal, (2000.0, 2000.0))
        last, queued = self.cs.transcript_tail("agy-s1")
        self.assertEqual(last, 2000.0)
        self.assertFalse(queued)

    def test_a_restart_requeues_what_the_old_process_was_handed(self):
        self.cs.raise_alert("handed over just as it died")
        ev, _ = self.cs.pending_events()
        self.cs.take_event(ev, conv="old-conv")
        (self.home / self.cs.EVENT_TURN).write_text(json.dumps({"old-conv": [ev["id"]]}))
        self.cs.requeue_delivered_events(hold=0, all_convs=True)  # what run_agy_secretary does
        self.assertEqual(self.cs.pending_events()[1], 1)
        self.assertFalse((self.home / self.cs.EVENT_TURN).exists())
        self.assertIn("handed over just as it died", self.watch_once())

    def test_watchdog_shows_the_agy_queue(self):
        self.cs.raise_alert("one alarm")
        out = io.StringIO()
        self.cs.current_run = lambda: 12345
        self.cs.reminder_checker_running = lambda: True
        with contextlib.redirect_stdout(out):
            self.cs.cmd_watchdog(SimpleNamespace(repair=False))
        self.assertIn("1 unread", out.getvalue())


class Prompt(EventsBase):
    def test_the_agy_rules_tell_it_to_arm_and_rearm_the_watch(self):
        text = self.cs.secretary_prompt(agent="agy").read_text()
        self.assertIn("claudesec watch", text)
        self.assertIn("[claudesec 通知]", text)
        self.assertIn("[claudesec 异常]", text)
        self.assertIn("再挂一次", text)

    def test_the_claude_rules_have_no_watch_step(self):
        (self.home / "config.json").write_text(json.dumps({"language": "en", "secretary_agent": "claude"}))
        self.cs.lang.cache_clear()
        text = self.cs.secretary_prompt(agent="claude").read_text()
        self.assertNotIn("## 你是 agy 秘书", text)
        self.assertNotIn("claudesec watch", text)


class English(EventsBase):
    """With "language": "en" the headings and the re-arm line are English too."""
    LANG = "en"

    def test_english_headings(self):
        self.cs.raise_alert("worker w is stuck")
        self.cs.raise_alert(self.cs.CURSOR_REPORT.format("Cursor") + '"w":\nTYPE: DONE\nDID: x\n')
        import re
        cjk = re.compile(r"[　-〿一-鿿＀-￯]")
        for out in (self.watch_once(), self.watch_once()):
            self.assertIsNone(cjk.search(out.splitlines()[0]), out)
        self.assertTrue(self.watch_once(timeout=0) is None)


class UnarmedTurn(EventsBase):
    """Nothing was armed to wake it: the events go into the turn itself, and are not lost."""

    def test_unread_events_enter_the_turn_when_no_watch_waits(self):
        self.cs.raise_alert("an alarm nobody was waiting for")
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c", "invocationNum": 1, "initialNumSteps": 3, "lastUserInput": "hi"},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("an alarm nobody was waiting for", msg)
        self.assertIn("claudesec watch", msg)
        self.assertIsNone(self.watch_once(timeout=0))  # handed over in the turn, not again by a watch

    def test_a_lost_turn_requeues_what_the_turn_was_given(self):
        self.cs.raise_alert("given to a turn that then died")
        self.run_hook(self.cs.hook_agy_secretary_prompt,
                      {"conversationId": "c", "invocationNum": 1, "initialNumSteps": 3, "lastUserInput": "hi"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "c", "terminationReason": "ERROR"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.cs.hold_events(0)
        self.assertIn("given to a turn that then died", self.watch_once())

    def test_zero_based_invocation_num_multi_step_turn_acks_once_and_never_redelivers(self):
        # Exact repro of the agy 1.5.24 duplicate-delivery bug: agy sends 0-based invocationNum
        # (0, 1, 2, ...) and advances initialNumSteps on every step. Invocation 1 of the same turn
        # must NOT treat itself as a brand-new turn and requeue what invocation 0 just claimed.
        self.cs.raise_alert("proto DONE summary")
        ev, _ = self.cs.pending_events()
        self.cs.take_event(ev, conv="c1", via="watch", flushed=True)

        # Invocation 0: claims event, marks secretary busy
        out0 = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "rootConversationId": "c1",
             "invocationNum": 0, "initialNumSteps": 65, "lastUserInput": "prev"},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg0 = "".join(s.get("systemMessage", {}).get("systemMessage", "") for s in out0.get("injectSteps", []))
        self.assertNotIn("proto DONE summary", msg0)
        self.assertEqual([e["status"] for e in self.records()], ["delivered"])
        self.assertTrue(self.records()[0].get("turn_claimed"))

        # Mid-turn: secretary re-arms `claudesec watch`, then invocation 1 runs (e.g. after tool
        # call or exit_plan_mode) with a higher initialNumSteps.
        orig_armed = self.cs.watcher_armed
        self.cs.watcher_armed = lambda who=None: True
        try:
            out1 = json.loads(self.run_hook(
                self.cs.hook_agy_secretary_prompt,
                {"conversationId": "c1", "rootConversationId": "c1",
                 "invocationNum": 1, "initialNumSteps": 69, "lastUserInput": "prev"},
                {"CLAUDESEC_SECRETARY": "1"}))
        finally:
            self.cs.watcher_armed = orig_armed
        self.assertEqual(out1, {})
        rec = self.records()[0]
        self.assertEqual(rec["status"], "delivered")
        self.assertIsNone(rec.get("redelivered"))
        self.assertEqual(json.loads((self.home / self.cs.EVENT_TURN).read_text()), {"c1": [ev["id"]]})

        # Normal Stop acks the event; nothing left for a watch to redeliver
        self.run_hook(
            self.cs.hook_agy_secretary_stop,
            {"conversationId": "c1", "rootConversationId": "c1", "terminationReason": "NO_TOOL_CALL"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["acked"])
        self.assertIsNone(self.watch_once(timeout=0))

    def test_zero_based_multi_step_turn_with_api_error_still_redelivers(self):
        self.cs.raise_alert("must survive api error")
        ev, _ = self.cs.pending_events()
        self.cs.take_event(ev, conv="c1", via="watch", flushed=True)
        self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "rootConversationId": "c1",
             "invocationNum": 0, "initialNumSteps": 10, "lastUserInput": "prev"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "rootConversationId": "c1",
             "invocationNum": 1, "initialNumSteps": 12, "lastUserInput": "prev"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.run_hook(
            self.cs.hook_agy_secretary_stop,
            {"conversationId": "c1", "rootConversationId": "c1", "terminationReason": "ERROR"},
            {"CLAUDESEC_SECRETARY": "1"})
        rec = self.records()[0]
        self.assertEqual(rec["status"], "new")
        self.assertEqual(rec.get("redelivered"), 1)
        self.cs.hold_events(0)
        self.assertIn("must survive api error", self.watch_once())

    def test_watch_exiting_during_long_busy_turn_is_not_duplicated(self):
        # 1) Pure-text busy turn > 10s: watch exits mid-turn, agy holds its output until Stop,
        # then wakes the next turn right after Stop. Stop stamps turn_released_at without acking;
        # the woken turn claims it cleanly with no duplicate injection and no redelivered flag.
        self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "rootConversationId": "c1",
             "invocationNum": 0, "initialNumSteps": 20, "lastUserInput": "why slow?"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.cs.raise_alert("arrived during long user turn")
        ev, _ = self.cs.pending_events()
        old_ts = (dt.datetime.now().astimezone() - dt.timedelta(seconds=25)).isoformat(timespec="seconds")
        ev.update(status="delivered", conv="c1", delivered_via="watch", flushed=True,
                  delivered_pid=999999999, delivered_at=old_ts)
        self.cs.write_event(ev)

        # User turn finishes normally: must NOT ack ev, must stamp turn_released_at
        self.run_hook(
            self.cs.hook_agy_secretary_stop,
            {"conversationId": "c1", "rootConversationId": "c1", "terminationReason": "NO_TOOL_CALL"},
            {"CLAUDESEC_SECRETARY": "1"})
        rec = self.records()[0]
        self.assertEqual(rec["status"], "delivered")
        self.assertTrue(rec.get("turn_released_at"))

        # Next turn woken immediately by watch output: claims without duplicate injection
        out = json.loads(self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "rootConversationId": "c1",
             "invocationNum": 0, "initialNumSteps": 22, "lastUserInput": "why slow?"},
            {"CLAUDESEC_SECRETARY": "1"}))
        msg = "".join(s.get("systemMessage", {}).get("systemMessage", "") for s in out.get("injectSteps", []))
        self.assertNotIn("arrived during long user turn", msg)
        self.assertIsNone(self.records()[0].get("redelivered"))

        # Woken turn finishes: now ev IS acked
        self.run_hook(
            self.cs.hook_agy_secretary_stop,
            {"conversationId": "c1", "rootConversationId": "c1", "terminationReason": "NO_TOOL_CALL"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual([e["status"] for e in self.records()], ["acked"])

        # 2) Multi-step turn with a >10s tool call: watch exits mid-turn, inv=1 claims it so Stop acks it
        self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "rootConversationId": "c1",
             "invocationNum": 0, "initialNumSteps": 30, "lastUserInput": "run slow cmd"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.cs.raise_alert("arrived during slow tool call")
        ev2, _ = self.cs.pending_events()
        ev2.update(status="delivered", conv="c1", delivered_via="watch", flushed=True,
                   delivered_pid=999999999, delivered_at=old_ts)
        self.cs.write_event(ev2)
        self.run_hook(
            self.cs.hook_agy_secretary_prompt,
            {"conversationId": "c1", "rootConversationId": "c1",
             "invocationNum": 1, "initialNumSteps": 32, "lastUserInput": "run slow cmd"},
            {"CLAUDESEC_SECRETARY": "1"})
        self.run_hook(
            self.cs.hook_agy_secretary_stop,
            {"conversationId": "c1", "rootConversationId": "c1", "terminationReason": "NO_TOOL_CALL"},
            {"CLAUDESEC_SECRETARY": "1"})
        by_id = {e["id"]: e for e in self.records()}
        self.assertEqual(by_id[ev2["id"]]["status"], "acked")
        self.assertIsNone(by_id[ev2["id"]].get("redelivered"))

    def test_agy_subagent_hooks_ignored_via_root_conversation_id(self):
        # Worker: subagent SessionStart / PreInvocation / Stop must not overwrite session or nag
        d = self.home / "wdir"
        d.mkdir()
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "w": {"status": "PROGRESS", "agent": "agy", "session": "root-conv", "window": "@1", "dir": str(d), "task": "t"}
        }}))
        self.cs.worker_dir("w").mkdir(parents=True, exist_ok=True)
        (self.cs.worker_dir("w") / "prompt.md").write_text("WORKER RULES")
        sub_payload = {"conversationId": "sub-conv", "rootConversationId": "root-conv"}
        start_out = json.loads(self.run_hook(lambda: self.cs.hook_agent_start("agy"), sub_payload, {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(start_out, {})
        self.assertEqual(self.cs.read_registry()[1]["w"]["session"], "root-conv")
        stop_out = json.loads(self.run_hook(
            lambda: self.cs.hook_agent_stop("agy"),
            {**sub_payload, "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
            {"CLAUDESEC_WORKER": "w"}))
        self.assertEqual(stop_out, {})

        # Secretary: subagent SessionStart / Stop must not touch secretary session or ack events
        self.cs.update_agy_secretary_state(session_id="sec-root", status="busy")
        self.cs.raise_alert("sec event in flight")
        ev, _ = self.cs.pending_events()
        self.cs.take_event(ev, conv="sec-root", via="watch", flushed=True)
        sec_sub = {"conversationId": "sec-sub", "rootConversationId": "sec-root", "terminationReason": "NO_TOOL_CALL"}
        self.assertEqual(json.loads(self.run_hook(
            self.cs.hook_agy_secretary_session_start, sec_sub, {"CLAUDESEC_SECRETARY": "1"})), {})
        self.assertEqual(json.loads(self.run_hook(
            self.cs.hook_agy_secretary_stop, sec_sub, {"CLAUDESEC_SECRETARY": "1"})), {})
        self.assertEqual(self.cs.read_agy_secretary_state()["session_id"], "sec-root")
        self.assertEqual(self.records()[-1]["status"], "delivered")


class IdleBackoff(EventsBase):
    """`[闲置]` backs off 5, 15, 30 minutes on an agy secretary too.

    A `claudesec watch` handing over a nudge wakes a turn that still carries the user's *last*
    message in `lastUserInput`; taking that for the user speaking cleared idle-nudges.json every
    time, so the second nudge came 5 minutes after the first instead of 15 (12-07 10:39 then 10:45,
    #116 still waiting). Only a USER_INPUT step the user wrote, or words unlike the last turn's,
    is them speaking."""

    def setUp(self):
        super().setUp()
        (self.home / "queue.md").write_text(self.cs.queue_template())
        self.idle_min = 0
        self.cs.secretary_idle_minutes = lambda: self.idle_min
        self.last_input = ""
        self.step = 0
        self.conv = "sec"
        self.said = []

    def add(self, text):
        import argparse
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_queue(argparse.Namespace(action="add", words=[text], asked=False, later=False, idea=False))

    def write_transcript(self):
        """The USER_INPUT steps agy has written so far: one per message the user sent, numbered
        where agy put it (an empty list: no transcript at all)."""
        path = self.cs.agy_dir() / "brain" / self.conv / ".system_generated" / "logs" / "transcript.jsonl"
        if not self.said:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = [{"step_index": idx, "type": "USER_INPUT", "source": "USER_EXPLICIT",
                    "created_at": "2026-12-07T02:32:48Z",
                    "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>"
                               "The current local time is 2026-12-07 10:32.</ADDITIONAL_METADATA>"}
                   for idx, text in self.said]
        path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n")

    def turn(self, last_user_input, invocation=0, conv="sec"):
        """One PreInvocation, at the step agy is at, as agy sends it."""
        self.last_input, self.conv = last_user_input, conv
        self.run_hook(self.cs.hook_agy_secretary_prompt,
                      {"conversationId": conv, "invocationNum": invocation,
                       "initialNumSteps": self.step, "lastUserInput": last_user_input},
                      {"CLAUDESEC_SECRETARY": "1"})

    def say(self, text, landed=True):
        """The user typing `text`: agy appends a USER_INPUT step and starts a turn. `landed` False is
        the transcript a beat behind: the hook runs before the step is written."""
        if landed:
            self.said.append((self.step, text))
            self.write_transcript()
        self.step += 1
        self.turn(text, conv=self.conv)
        self.cs.update_agy_secretary_state(status="idle")

    def flush(self, idx, text=None):
        """The step agy writes a moment later for the words a turn already opened with."""
        self.said.append((idx, text if text is not None else self.last_input))
        self.write_transcript()

    def wake(self):
        """The turn a `claudesec watch` starts: no USER_INPUT step of its own, so agy still reports
        the user's older message; it ends normally, acking what the watch handed over."""
        self.step += 1
        self.turn(self.last_input, conv=self.conv)
        self.cs.update_agy_secretary_state(status="idle")
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "sec", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})

    def nudge(self, minutes):
        """What check_idle raises at this many idle minutes, and the turn that hands it over."""
        self.idle_min = minutes
        self.cs.check_idle()
        text = self.watch_once(timeout=0)
        if text:
            self.wake()
        return [text] if text else []

    def test_the_waits_back_off_to_15_and_30_though_the_nudge_turns_come_and_go(self):
        self.add("[w] 现在开 PR 吗？")
        self.say("你记得之前的历史记录吗")
        first = self.nudge(5)                        # the 1st, at 5 minutes
        self.assertEqual(len(first), 1)
        self.assertIn("5", first[0])
        for minutes in (6, 14):                      # the wakes don't start the waits over
            self.assertEqual(self.nudge(minutes), [], minutes)
        second = self.nudge(15)                      # the 2nd, at 15
        self.assertEqual(len(second), 1)
        self.assertIn("15", second[0])
        self.assertEqual(self.nudge(29), [])
        last = self.nudge(30)                        # the 3rd and last
        self.assertEqual(len(last), 1)
        self.assertIn("30", last[0])
        self.assertEqual(self.nudge(600), [])        # used up

    def test_the_user_speaking_again_starts_the_waits_over(self):
        self.add("[w] 一")
        self.say("第一句")
        self.assertEqual(len(self.nudge(5)), 1)
        self.say("第二句")                            # a new USER_INPUT step: them speaking
        self.assertEqual(len(self.nudge(5)), 1)
        self.assertEqual(self.nudge(5), [])

    def test_the_same_words_sent_again_are_still_the_user_speaking(self):
        self.add("[w] 一")
        self.say("继续")
        self.assertEqual(len(self.nudge(5)), 1)
        self.say("继续")                              # the step moved on: they typed it again
        self.assertEqual(len(self.nudge(5)), 1)

    def test_a_rescue_line_or_a_report_waking_it_is_not_the_user_speaking(self):
        self.add("[w] 一")
        self.say("第一句")
        self.assertEqual(len(self.nudge(5)), 1)
        for text in (self.cs.AGY_WATCH_LOST, "[claudesec notice]\nworker w DONE"):
            self.turn(text)
            self.cs.update_agy_secretary_state(status="idle")
            self.assertEqual(self.nudge(6), [], text)

    def test_without_a_transcript_the_words_still_tell(self):
        # An older agy, or a transcript not flushed yet: the same words twice over are not speech.
        self.add("[w] 一")
        self.say("第一句")
        self.assertEqual(len(self.nudge(5)), 1)
        self.assertEqual(self.nudge(6), [])
        self.say("第二句")
        self.assertEqual(len(self.nudge(5)), 1)

    def test_a_transcript_a_beat_behind_does_not_undo_the_next_turn(self):
        # The user's step is written a moment after the hook that opens the turn reads it: the
        # words still tell, and the turn after must not take that step for a new message.
        self.add("[w] 一")
        self.step = 3
        self.say("第一句", landed=False)               # no USER_INPUT on disk yet
        self.assertTrue((self.home / self.cs.USER_TURN).exists())
        self.flush(2)                                 # it lands right after
        self.assertEqual(len(self.nudge(5)), 1)
        self.assertEqual(self.nudge(6), [])           # that same step is not a second message

    def test_the_late_step_is_picked_up_without_a_nudge_in_between(self):
        # rvp16: a recorded baseline (a step from an earlier message) plus a late flush. The turn's
        # later PreInvocation / Stop must record the step itself, or the next watch turn reads the
        # flush as the user arriving again.
        self.add("[w] 一")
        self.say("第一句")                             # baseline: step 0
        self.assertEqual(len(self.nudge(5)), 1)
        self.step = 9
        self.say("第二句", landed=False)               # the transcript is behind again
        self.assertTrue((self.home / self.cs.USER_TURN).exists())
        self.flush(8)
        self.turn("第二句", invocation=1)              # a later step of the same turn: it settles
        self.assertEqual(self.cs.read_agy_secretary_state().get("last_user_step"), 8)
        self.assertEqual(len(self.nudge(5)), 1)       # a new message starts the waits over
        self.assertEqual(self.nudge(6), [])           # and the flush is not a third message

    def test_a_late_flush_settled_by_the_stop_hook_too(self):
        self.add("[w] 一")
        self.step = 3
        self.say("第一句", landed=False)
        self.flush(2)
        self.run_hook(self.cs.hook_agy_secretary_stop,
                      {"conversationId": "sec", "terminationReason": "COMPLETED"},
                      {"CLAUDESEC_SECRETARY": "1"})
        self.assertEqual(self.cs.read_agy_secretary_state().get("last_user_step"), 2)
        self.assertEqual(len(self.nudge(5)), 1)
        self.assertEqual(self.nudge(6), [])

    def test_a_message_longer_than_the_state_used_to_keep(self):
        # rvp16: the state kept a 500-character prefix but compared against the whole message, so
        # every turn after a long one looked like the user speaking and the waits never backed off.
        self.add("[w] 一")
        long_text = "这是一条很长的消息。" * 80            # ~800 characters
        self.assertGreater(len(long_text), 500)
        self.say(long_text)
        self.assertEqual(len(self.nudge(5)), 1)
        self.assertEqual(self.nudge(6), [])
        self.assertEqual(self.nudge(14), [])
        self.assertEqual(len(self.nudge(15)), 1)       # backed off, not stuck at 5

    def test_the_same_words_again_with_the_transcript_a_beat_behind_is_not_double_counted(self):
        # Words identical to the last message's, and no step on disk yet, cannot be told apart from a
        # watch-woken turn: it is not counted (the waits do not start over), and the step that lands
        # afterwards is recorded as that message so no later turn counts it either.
        self.add("[w] 一")
        self.say("继续")                               # step 0, counted
        self.assertEqual(len(self.nudge(5)), 1)
        self.step = 5
        self.say("继续", landed=False)                  # the second message, its step not written yet
        self.assertEqual(self.nudge(5), [])            # undecidable now: not counted, not reset
        self.flush(4)                                   # it lands
        self.assertEqual(self.cs.read_agy_secretary_state().get("user_pending"),
                         self.cs.agy_text_hash("继续"))   # still owed a settle
        self.assertEqual(self.nudge(6), [])             # and never counted as a third message

    def test_a_new_conversation_numbers_its_steps_from_one_again(self):
        # rvp16: a kept step of 50 in a conversation that has ended must not stop the same words
        # sent in a new one (whose steps start at 1) from counting as the user speaking.
        self.add("[w] 一")
        self.say("继续")                               # conversation sec, step 0
        self.assertEqual(len(self.nudge(5)), 1)
        self.flush(50, "旧会话里的一句")                 # an old, high step in the old conversation
        self.cs.update_agy_secretary_state(last_user_step=50)
        self.said, self.step = [], 0
        self.conv = "sec2"
        self.say("继续", landed=False)                  # a new conversation, the same words
        self.flush(1)
        self.assertEqual(len(self.nudge(5)), 1)        # counted: them speaking, not a flush

    def test_only_a_user_turn_may_open_a_choice_box(self):
        self.say("第一句")
        self.assertTrue((self.home / self.cs.USER_TURN).exists())
        self.wake()
        self.assertFalse((self.home / self.cs.USER_TURN).exists())
        self.turn("第一句")                           # a watch-woken turn, the same last message
        self.assertFalse((self.home / self.cs.USER_TURN).exists())
