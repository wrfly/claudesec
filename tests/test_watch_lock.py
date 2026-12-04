"""watch.lock is never left held by a watcher that can no longer deliver.

12-04 17:15 a leftover process kept watch.lock for four hours; every new watcher found the lock
taken and returned 0 at once, the backlog grew with nothing delivered, and the watchdog could only
type a line into the window whose turn end armed a watcher that was locked out in turn.

    python3 -m unittest discover -s tests
"""
import contextlib
import fcntl
import io
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_external_sessions import load

NOW = 1794538000.0  # 11-13 10:46:40 +08:00, the same fixture the other watch tests use


class LockRelease(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.alerts = self.home / "alerts"
        (self.alerts / "delivered").mkdir(parents=True)
        self.keys = []
        self.cs.tmux = lambda *a, check=True, timeout=None: self.keys.append((a, check, timeout)) or ""

    def tearDown(self):
        self.tmp.cleanup()

    def alert(self, text, at):
        f = self.alerts / f"{int(at * 1e9)}.txt"
        f.write_text(text + "\n")
        os.utime(f, (at, at))

    def test_a_hook_that_returns_leaves_the_lock_to_the_next_watcher(self):
        """A watcher whose work is done closes its descriptor, so the next one takes the lock."""
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.claude_sessions = lambda: []
        self.alert("r14 → latency", NOW)
        saved, err = sys.stdin, io.StringIO()
        sys.stdin = io.StringIO(json.dumps({"hook_event_name": "Stop", "session_id": "s"}))
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as e:
                self.cs.hook_secretary_watch()
        finally:
            sys.stdin = saved
        self.assertEqual(e.exception.code, 2)  # delivered, and woke the secretary
        self.assertFalse(list(self.alerts.glob("*.txt")))
        with open(self.home / "watch.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free: the hook gave it back on exit

    def test_a_leaked_fd_blocks_the_next_watcher_until_closed(self):
        leaked = open(self.home / "watch.lock", "a")
        fcntl.flock(leaked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with open(self.home / "watch.lock", "a") as probe:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        leaked.close()
        with open(self.home / "watch.lock", "a") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_the_hook_closes_the_lock_even_when_the_loop_dies(self):
        """A crash inside the loop unwinds the hook's ExitStack, so the lock is free before the
        next watcher asks for it."""
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.claude_sessions = lambda: []

        def die(data, owner, delay, handles):
            f = handles.enter_context(open(self.home / "watch.lock", "a"))
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise RuntimeError("the loop died")

        self.cs.watch_secretary_alerts = die
        saved, err = sys.stdin, io.StringIO()
        sys.stdin = io.StringIO(json.dumps({"hook_event_name": "Stop", "session_id": "s"}))
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(RuntimeError):
                self.cs.hook_secretary_watch()
        finally:
            sys.stdin = saved
        with open(self.home / "watch.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the hook's ExitStack closed it

    def test_unwritable_watch_beat_does_not_block_alert_delivery(self):
        """An OSError from watch_beat() (e.g. ENOSPC) must never prevent polling or delivering alerts."""
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.claude_sessions = lambda: []
        beat_calls = []

        def fail_beat(delivered=False):
            beat_calls.append(delivered)
            raise OSError("No space left on device")

        self.cs.watch_beat = fail_beat
        self.alert("r14 → still delivered", NOW)
        saved, err = sys.stdin, io.StringIO()
        sys.stdin = io.StringIO(json.dumps({"hook_event_name": "Stop", "session_id": "s"}))
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as e:
                self.cs.hook_secretary_watch()
        finally:
            sys.stdin = saved
        self.assertEqual(e.exception.code, 2)
        self.assertIn("r14 → still delivered", err.getvalue())
        self.assertFalse(list(self.alerts.glob("*.txt")))
        self.assertEqual(beat_calls, [False, True])


class StaleHolder(unittest.TestCase):
    """The watchdog's side: a lock holder that cannot deliver is freed — and only a lock holder,
    only on monotonic evidence, and never one whose heartbeat cannot be read."""

    HOLDER = 4242

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.alerts = self.home / "alerts"
        (self.alerts / "delivered").mkdir(parents=True)
        self.killed = []
        self.notes = []
        self.typed = []
        self.mono = 1000.0
        self.cs.os = SimpleNamespace(kill=lambda pid, sig: self.killed.append((pid, sig)),
                                     getpid=os.getpid)
        self.addCleanup(setattr, self.cs, "os", os)
        self.cs.lifecycle_note = lambda text: self.notes.append(text)
        self.cs.current_run = lambda: 777
        self.cs.process_stat = lambda pid: ("S", "1000")
        self.cs.raise_alert = lambda text, key=None: self.alerts.joinpath(f"{time.time_ns()}.txt").write_text(text)
        self.cs.tmux = lambda *a, check=True, timeout=None: self.typed.append(a) or ""
        self.cs.pane_text = lambda target, suggestion="mark", timeout=None: "❯ \n"
        self.cs.watcher_armed = lambda: not self.killed
        self.session = {"sessionId": "sec", "status": "idle", "statusUpdatedAt": NOW * 1000,
                        "tmux": "claudesec:@0.%0"}
        self.cs.secretary_session = lambda: self.session
        self.cs.secretary_pane = lambda s: "%0"
        self.cs.time = SimpleNamespace(monotonic=lambda: self.mono, time=lambda: NOW,
                                       sleep=lambda s: self.tick(s or 0))
        self.addCleanup(setattr, self.cs, "time", time)

    def tearDown(self):
        self.tmp.cleanup()

    def alert(self, text="r14 → latency", at=NOW - 3600):
        f = self.alerts / f"{int(at * 1e9)}.txt"
        f.write_text(text + "\n")
        os.utime(f, (at, at))

    def beat(self, pid=None, start="1000", mono=None, **extra):
        """What the holder last wrote. `mono` is a value in the heartbeat, not this test's clock."""
        pid = self.HOLDER if pid is None else pid
        beat = {"pid": pid, "start": start, "beat": NOW, "delivered": NOW,
                "mono": (self.mono if mono is None else mono)}
        beat.update(extra)
        (self.home / "watch-beat.json").write_text(json.dumps(beat))

    def holding(self, pid=HOLDER, cmd=b"python3\0/data00/x/claudesec\0hook\0secretary-watch\0",
                beat=True, start="1000"):
        self.HOLDER = pid if pid != 4242 else self.HOLDER
        self.cs.watch_lock_holder = lambda: (pid, start)
        self.cs.watch_cmdline = lambda p: cmd
        self.cs.process_alive = lambda p, s=None: int(p) != 4242 or not self.killed
        self.cs.is_claudesec_run = lambda p: b"claudesec\0run\0" in cmd
        self.cs.handing_over = lambda p, s=None: False
        if beat:
            self.beat(pid)
        else:
            (self.home / "watch-beat.json").unlink(missing_ok=True)

    def setUp_seen(self):
        self.seen = {}

    def tick(self, seconds):
        self.mono += seconds

    def round(self):
        """One watchdog round at the current monotonic time."""
        return self.cs.reclaim_stale_watch(True, self.seen)

    def test_a_stale_hook_holder_with_a_backlog_is_stopped_and_the_lock_freed(self):
        self.setUp_seen()
        self.alert("r14 → latency")
        self.holding()
        self.assertIsNone(self.round())  # first sighting: never judged at once
        self.assertEqual(self.killed, [])
        self.tick(self.cs.WATCH_STALL_SECS)
        self.assertEqual(self.round(), ("killed", 4242))
        self.assertEqual([k[0] for k in self.killed], [4242])  # SIGTERM was enough
        self.assertTrue(any("stopped stale alert watcher pid 4242" in n for n in self.notes))

    def test_a_watcher_that_beat_one_second_ago_is_not_stopped_when_the_wall_clock_jumps(self):
        self.setUp_seen()
        self.alert()
        self.holding()
        self.beat(mono=self.mono - 1)
        self.assertIsNone(self.round())
        self.tick(60)
        self.assertIsNone(self.round())
        self.tick(59)
        self.assertIsNone(self.round())
        self.assertEqual(self.killed, [])
        self.tick(1)
        self.assertEqual(self.round(), ("killed", 4242))

    def test_a_new_heartbeat_restarts_the_clock(self):
        self.setUp_seen()
        self.alert()
        self.holding()
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS - 10)
        self.beat(mono=self.mono + 5)
        self.assertIsNone(self.round())
        self.tick(60)
        self.assertIsNone(self.round())
        self.assertEqual(self.killed, [])
        self.tick(self.cs.WATCH_STALL_SECS)
        self.assertEqual(self.round(), ("killed", 4242))

    def test_a_beat_that_cannot_be_written_costs_it_no_signal(self):
        self.setUp_seen()
        self.alert()
        self.holding(beat=False)
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS * 4)
        self.assertIsNone(self.round())
        self.assertEqual(self.killed, [])

    def test_the_beat_file_alone_never_authorises_a_signal(self):
        self.setUp_seen()
        self.alert()
        self.beat(pid=2956202)
        self.cs.watch_lock_holder = lambda: None
        self.cs.watch_cmdline = lambda p: b"python3\0/data00/x/claudesec\0run\0"
        self.cs.process_alive = lambda p, s=None: True
        self.cs.is_claudesec_run = lambda p: True
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS * 4)
        self.assertIsNone(self.round())
        self.assertEqual(self.killed, [])

    def test_a_beat_from_a_reused_pid_is_not_this_holders(self):
        self.setUp_seen()
        self.alert()
        self.holding(start="1000")
        self.beat(start="555")
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS * 4)
        self.assertIsNone(self.round())
        self.assertEqual(self.killed, [])

    def test_a_leftover_run_waiting_for_nothing_is_freed(self):
        self.setUp_seen()
        self.alert("r14 → latency")
        self.holding(2956202, cmd=b"python3\0/data00/x/claudesec\0run\0")
        self.cs.process_alive = lambda p, s=None: int(p) != 2956202 or not self.killed
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS)
        self.assertEqual(self.round(), ("killed", 2956202))

    def test_a_run_waiting_for_the_old_process_to_exit_is_a_restart_not_a_leftover(self):
        self.setUp_seen()
        self.alert()
        self.holding(2956202, cmd=b"python3\0/data00/x/claudesec\0run\0")
        self.cs.process_alive = lambda p, s=None: True
        self.cs.is_claudesec_run = lambda pid: pid == 2956202
        self.cs.handing_over = lambda pid, start=None: True
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS * 2)
        self.assertIsNone(self.round())
        self.assertEqual(self.killed, [])

    def test_a_holder_that_ignores_sigterm_gets_sigkill(self):
        self.setUp_seen()
        self.alert()
        self.holding()
        self.cs.process_alive = lambda p, s=None: int(p) != 4242 or len(self.killed) < 2
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS)
        self.assertEqual(self.round(), ("killed", 4242))
        self.assertEqual([k[1] for k in self.killed], [15, 9])

    def test_each_signal_re_checks_pid_start_and_cmdline(self):
        self.setUp_seen()
        self.alert()
        self.holding()
        sent = []

        def kill(pid, sig):
            sent.append(sig)
            self.cs.watch_cmdline = lambda p: b"python3\0/somebody/else.py\0"
            self.cs.is_claudesec_run = lambda p: False
            self.cs.process_alive = lambda p, s=None: True

        self.cs.os = SimpleNamespace(kill=kill, getpid=os.getpid)
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS)
        self.assertIsNone(self.round())
        self.assertEqual(sent, [signal.SIGTERM])

    def test_the_current_run_is_reported_not_killed(self):
        self.setUp_seen()
        self.alert()
        self.holding(777, cmd=b"python3\0/data00/x/claudesec\0run\0")
        self.cs.process_alive = lambda p, s=None: True
        self.cs.is_claudesec_run = lambda p: p == 777
        self.cs.current_run = lambda: 777
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS)
        self.assertEqual(self.round(), ("stuck", 777))
        self.assertEqual(self.killed, [])
        self.assertEqual(self.typed, [])

    def test_a_stranger_s_process_is_never_stopped(self):
        self.setUp_seen()
        self.alert()
        self.holding(cmd=b"python3\0/somebody/else.py\0")
        self.cs.is_claudesec_run = lambda p: False
        self.cs.process_alive = lambda p, s=None: True
        self.assertIsNone(self.round())
        self.tick(self.cs.WATCH_STALL_SECS * 2)
        self.assertIsNone(self.round())
        self.assertEqual(self.killed, [])

    def test_a_stale_hook_with_nothing_to_deliver_is_idle_not_broken(self):
        self.setUp_seen()
        (self.alerts / "delivered" / "old.txt").write_text("x")
        self.holding()
        self.cs.reclaim_stale_watch(False, self.seen)
        self.tick(self.cs.WATCH_STALL_SECS * 2)
        self.assertIsNone(self.cs.reclaim_stale_watch(False, self.seen))
        self.assertEqual(self.killed, [])


class AfterFreeing(unittest.TestCase):
    """Through check_watch: freeing the lock must re-arm the window on the next round, not after
    the old ten-minute backoff, so delivery resumes at once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.alerts = self.home / "alerts"
        (self.alerts / "delivered").mkdir(parents=True)
        self.alert = self.alerts / f"{int(NOW * 1e9)}.txt"
        self.alert.write_text("r14 → latency\n")
        os.utime(self.alert, (NOW - 3600, NOW - 3600))
        self.killed, self.typed, self.mono = [], [], 1000.0
        self.cs.os = SimpleNamespace(kill=lambda pid, sig: self.killed.append((pid, sig)),
                                     getpid=os.getpid, environ=os.environ)
        self.addCleanup(setattr, self.cs, "os", os)
        self.cs.time = SimpleNamespace(monotonic=lambda: self.mono, time=lambda: NOW,
                                       time_ns=time.time_ns,
                                       sleep=lambda s: setattr(self, "mono", self.mono + (s or 0)))
        self.addCleanup(setattr, self.cs, "time", time)
        self.cs.secretary_session = lambda: {"sessionId": "sec", "status": "idle",
                                             "statusUpdatedAt": (NOW - 3600) * 1000,
                                             "tmux": "claudesec:@0.%0"}
        self.cs.secretary_pane = lambda s: "%0"
        self.cs.watcher_armed = lambda: not self.killed
        self.cs.tmux = lambda *a, check=True, timeout=None: self.typed.append(a) or ""
        self.cs.pane_text = lambda target, suggestion="mark", timeout=None: "❯ \n"
        self.cs.lifecycle_note = lambda text: None
        self.cs.watch_lock_holder = lambda: (4242, "1000")
        self.cs.watch_cmdline = lambda p: b"python3\0/data00/x/claudesec\0hook\0secretary-watch\0"
        self.cs.process_alive = lambda p, s=None: int(p) != 4242 or not self.killed
        self.cs.is_claudesec_run = lambda p: False
        beat = {"pid": 4242, "start": "1000", "beat": NOW, "delivered": NOW, "mono": self.mono}
        (self.home / "watch-beat.json").write_text(json.dumps(beat))
        (self.home / "watch-rescue.json").write_text(
            json.dumps({"typed": NOW - self.cs.RESCUE_RETRY_SECS // 2}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_after_freeing_the_lock_it_re_arms_at_once_instead_of_waiting_out_the_backoff(self):
        self.cs.check_watch(NOW)  # first sighting
        self.mono += self.cs.WATCH_STALL_SECS
        self.assertEqual(self.cs.check_watch(NOW), "killed")
        self.assertEqual(json.loads((self.home / "watch-rescue.json").read_text())["typed"], 0)
        self.cs.watcher_armed = lambda: False
        self.assertEqual(self.cs.check_watch(NOW + 1), "typed")
        self.assertEqual(json.loads((self.home / "watch-rescue.json").read_text())["typed"], NOW + 1)

    def test_a_beat_that_says_nothing_about_this_holder_leaves_it_alone(self):
        (self.home / "watch-beat.json").unlink()
        self.cs.check_watch(NOW)
        self.mono += self.cs.WATCH_STALL_SECS * 3
        self.assertIsNone(self.cs.check_watch(NOW + 1))
        self.assertEqual(self.killed, [])

    def test_clearing_holder_persists_reset_to_watch_rescue_json(self):
        """A transient unreadable beat must clear holder/holder_mono on disk so the timer resets."""
        self.cs.check_watch(NOW)  # records holder at mono=1000
        saved = json.loads((self.home / "watch-rescue.json").read_text())
        self.assertIn("holder", saved)
        self.mono += self.cs.WATCH_STALL_SECS - 10
        (self.home / "watch-beat.json").unlink()
        self.assertIsNone(self.cs.check_watch(NOW + 1))
        saved = json.loads((self.home / "watch-rescue.json").read_text())
        self.assertNotIn("holder", saved)
        self.assertNotIn("holder_mono", saved)
        # Re-appearing with the same beat starts a fresh stall window rather than killing immediately.
        beat = {"pid": 4242, "start": "1000", "beat": NOW, "delivered": NOW, "mono": 1000.0}
        (self.home / "watch-beat.json").write_text(json.dumps(beat))
        self.mono += 20  # would exceed 120s from the old 1000.0 timestamp if not cleared
        self.assertIsNone(self.cs.check_watch(NOW + 2))
        self.assertEqual(self.killed, [])

    def test_stuck_current_run_cooldown_returns_none_until_retry_window(self):
        self.cs.watch_lock_holder = lambda: (777, "1000")
        self.cs.watch_cmdline = lambda p: b"python3\0/data00/x/claudesec\0run\0"
        self.cs.process_alive = lambda p, s=None: True
        self.cs.is_claudesec_run = lambda p: p == 777
        self.cs.current_run = lambda: 777
        beat = {"pid": 777, "start": "1000", "beat": NOW, "delivered": NOW, "mono": self.mono}
        (self.home / "watch-beat.json").write_text(json.dumps(beat))
        self.assertIsNone(self.cs.check_watch(NOW))
        self.mono += self.cs.WATCH_STALL_SECS
        self.assertEqual(self.cs.check_watch(NOW), "stuck")
        # Within RESCUE_RETRY_SECS: returns None so check_reminders does not spam lifecycle.log
        self.assertIsNone(self.cs.check_watch(NOW + 30))
        # After RESCUE_RETRY_SECS: alerts again
        self.assertEqual(self.cs.check_watch(NOW + self.cs.RESCUE_RETRY_SECS + 1), "stuck")


class LockProbe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)

    def tearDown(self):
        self.tmp.cleanup()

    def test_lock_holder_is_read_from_proc_locks(self):
        f = open(self.home / "watch.lock", "a")
        fcntl.flock(f, fcntl.LOCK_EX)
        self.addCleanup(f.close)
        holder = self.cs.watch_lock_holder()
        self.assertEqual(holder[0], os.getpid())
        self.assertEqual(holder[1], self.cs.process_start(os.getpid()))

    def test_lock_holder_falls_back_to_proc_fd_when_dev_differs_on_overlayfs(self):
        f = open(self.home / "watch.lock", "a")
        fcntl.flock(f, fcntl.LOCK_EX)
        self.addCleanup(f.close)
        st = (self.home / "watch.lock").stat()
        # Simulate /proc/locks reporting a different major:minor for the same inode (overlayfs).
        fake_locks = f"1: FLOCK ADVISORY WRITE {os.getpid()} 00:99:{st.st_ino} 0 EOF\n"
        orig_read_text = Path.read_text

        def read_text(path, *a, **k):
            if str(path) == "/proc/locks":
                return fake_locks
            return orig_read_text(path, *a, **k)

        with mock.patch.object(Path, "read_text", read_text):
            holder = self.cs.watch_lock_holder()
        self.assertEqual(holder[0], os.getpid())
        self.assertEqual(holder[1], self.cs.process_start(os.getpid()))

    def test_no_holder_when_the_file_is_only_sitting_there(self):
        f = open(self.home / "watch.lock", "a")
        self.addCleanup(f.close)
        self.assertIsNone(self.cs.watch_lock_holder())

    def test_a_beat_names_its_holder_and_when_it_last_delivered(self):
        self.cs.watch_beat(delivered=True)
        beat = json.loads((self.home / self.cs.WATCH_BEAT).read_text())
        self.assertEqual(beat["pid"], os.getpid())
        self.assertGreater(beat["delivered"], 0)
        self.cs.watch_beat()  # a plain beat keeps the delivery time it had
        self.assertEqual(json.loads((self.home / self.cs.WATCH_BEAT).read_text())["delivered"], beat["delivered"])


if __name__ == "__main__":
    unittest.main()
