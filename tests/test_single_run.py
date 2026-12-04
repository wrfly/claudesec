"""One `claudesec run` per state directory, and a restart that really leaves only one.

12-04: the `claudesec run` that had started an earlier secretary survived a rollback, and the
`--restart` at 19:33 left it alive beside the new one. It kept watch.lock, so the new secretary
delivered nothing until the user killed the old process by hand — 24 alerts went out the moment it
died. Two causes, both fixed here:

- a restart only waited on the processes it could name (the secretary's holders and `run.pid`),
  and `run.pid` names only the newest run, so a leftover from an earlier secretary was invisible;
- nothing checked at startup, so a second run started beside the first without a word.

    python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_external_sessions import load


class OtherRuns(unittest.TestCase):
    """Which live processes count as "a secretary run for this home"."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"tmux_session": "claudesec"}))

    def tearDown(self):
        self.tmp.cleanup()

    def proc(self, pid, argv, env=None, alive=True, start="100"):
        """Record one /proc entry for the scan: its cmdline, its environ, and whether it is alive."""
        self.cs.is_claudesec_run = lambda p: int(p) in argv and alive
        self.cs.process_alive = lambda p, s=None: int(p) in argv and alive
        self.cs.process_stat = lambda p: ("S", start) if int(p) in argv else None
        self.cs.run_home_of = lambda p: env.get(int(p)) if env else None
        self.cs.Path = self.cs.Path  # the scan iterates Path("/proc"); patched below

    def scan(self, pids):
        """Make /proc show exactly these pids, and let the real cmdline/environ reads fail through
        the stubs above (a test must not depend on what is running on this machine)."""
        dirs = [SimpleNamespace(name=str(p), is_dir=lambda: True) for p in pids]
        with mock.patch.object(self.cs.Path, "iterdir", lambda path: iter(dirs) if str(path) == "/proc" else iter([])):
            return self.cs.other_runs()

    def test_a_run_for_this_home_is_found_and_one_for_another_home_is_not(self):
        argv = {111: True, 222: True, 333: True}
        env = {111: self.home, 222: Path("/somewhere/else/.claudesec"), 333: None}
        self.proc(0, argv, env)
        found = self.scan([111, 222, 333])
        # 111 is ours; 222 belongs to another state directory; 333 could not be told (another
        # user's process), so it is left alone rather than killed on a guess.
        self.assertEqual([p for p, _ in found], [111])

    def test_the_scan_skips_itself_and_the_dead(self):
        argv = {555: True, 666: True}
        env = {555: self.home, 666: self.home}
        self.proc(0, argv, env)
        with mock.patch.object(self.cs.os, "getpid", lambda: 555):
            found = self.scan([555, 666])
        self.assertEqual([p for p, _ in found], [666])
        self.proc(0, {666: True}, env, alive=False)
        self.assertEqual(self.scan([666]), [])

    def test_other_runs_skips_process_whose_stat_vanished(self):
        self.proc(0, {111: True}, {111: self.home})
        self.cs.process_stat = lambda p: None  # exited between process_alive and process_stat
        self.assertEqual(self.scan([111]), [])

    def test_is_claudesec_run_requires_run_subcommand(self):
        def check(raw):
            with mock.patch.object(self.cs.Path, "read_bytes", return_value=raw):
                return self.cs.is_claudesec_run(1234)

        self.assertTrue(check(b"python3\0/usr/local/bin/claudesec\0run\0--replace\0"))
        self.assertTrue(check(b"claudesec\0run\0"))
        # Another subcommand referencing a worker named "run" must never be misread as `claudesec run`.
        self.assertFalse(check(b"python3\0/usr/local/bin/claudesec\0wait\0run\0"))
        self.assertFalse(check(b"python3\0/usr/local/bin/claudesec\0send\0run\0hi\0"))
        self.assertFalse(check(b"python3\0/usr/local/bin/claudesec\0hook\0secretary-watch\0"))
        self.assertFalse(check(b"python3\0/usr/local/bin/myclaudesec\0run\0"))

    def test_a_home_from_the_environment_is_honoured_even_when_it_is_not_in_a_runs_cmdline(self):
        # CLAUDESEC_HOME lives in the environment, not argv: a run started without it set still
        # belongs to the default ~/.claudesec, and must not be mistaken for someone else's.
        with mock.patch.object(self.cs.Path, "read_bytes", return_value=b"HOME=/tmp/x\0PATH=/bin\0"):
            self.assertEqual(self.cs.run_home_of(1234), Path("/tmp/x/.claudesec"))
        with mock.patch.object(self.cs.Path, "read_bytes", return_value=b"CLAUDESEC_HOME=/a/b\0"):
            self.assertEqual(self.cs.run_home_of(1234), Path("/a/b"))
        with mock.patch.object(self.cs.Path, "read_bytes", side_effect=OSError("not ours")):
            self.assertIsNone(self.cs.run_home_of(1234))


class RestartStopsLeftovers(unittest.TestCase):
    """`claudesec --restart` must leave exactly one run, and a bare start must refuse to double."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"tmux_session": "claudesec"}))
        self.stopped, self.lived = [], set()
        # run_secretary chdirs to HOME, as the real one does; put it back or later tests inherit
        # a working directory that this test's tearDown then deletes.
        self.cwd = os.getcwd()
        self.addCleanup(os.chdir, self.cwd)

    def tearDown(self):
        self.tmp.cleanup()

    def runs(self, *pids):
        self.cs.other_runs = lambda: [(p, "100") for p in pids if p not in self.lived]

    def ours(self, *pids):
        """Which of these pids still look like this home's run at signal time (the re-check)."""
        self.cs.run_still_ours = lambda pid, start: pid in pids

    def signals(self):
        return self.stopped

    def test_a_leftover_run_is_terminated_and_the_lock_released_for_the_new_one(self):
        self.runs(2956202)
        self.ours(2956202)
        self.cs.os = SimpleNamespace(kill=lambda p, s: (self.stopped.append((p, s)), self.lived.add(p)),
                                     getpid=os.getpid)
        self.addCleanup(setattr, self.cs, "os", os)
        self.cs.wait_exit = lambda pid, secs, start=None: pid in self.lived
        self.assertEqual(self.cs.stop_other_runs(secs=0), [])
        self.assertEqual(self.stopped, [(2956202, signal.SIGTERM)])

    def test_a_leftover_that_ignores_sigterm_gets_sigkill(self):
        """The 12-04 run ignored SIGHUP; one that ignores SIGTERM must not survive either."""
        self.runs(2956202)
        self.ours(2956202)
        stubborn = {2956202}

        def kill(p, s):
            self.stopped.append((p, s))
            if s == signal.SIGKILL:
                stubborn.discard(p)
                self.lived.add(p)
            elif s == 0:
                raise AssertionError("stop_other_runs must not probe with signal 0")

        self.cs.os = SimpleNamespace(kill=kill, getpid=os.getpid)
        self.addCleanup(setattr, self.cs, "os", os)
        self.cs.wait_exit = lambda pid, secs, start=None: pid not in stubborn
        self.assertEqual(self.cs.stop_other_runs(secs=0), [])
        self.assertEqual([s for _, s in self.stopped], [signal.SIGTERM, signal.SIGKILL])

    def test_a_leftover_that_will_not_die_is_reported_not_ignored(self):
        self.runs(2956202)
        self.ours(2956202)
        self.cs.os = SimpleNamespace(kill=lambda p, s: self.stopped.append((p, s)), getpid=os.getpid)
        self.addCleanup(setattr, self.cs, "os", os)
        self.cs.wait_exit = lambda pid, secs, start=None: False  # it never exits
        self.assertEqual(self.cs.stop_other_runs(secs=0), [2956202])

    def test_nothing_to_do_leaves_everyone_alone(self):
        self.runs()
        self.cs.os = SimpleNamespace(kill=lambda p, s: self.stopped.append((p, s)), getpid=os.getpid)
        self.addCleanup(setattr, self.cs, "os", os)
        self.assertEqual(self.cs.stop_other_runs(secs=0), [])
        self.assertEqual(self.stopped, [])

    def test_a_run_for_another_state_directory_of_the_same_user_is_never_signalled(self):
        """A second claudesec home is a thing people run. Its run must be left alone even though it
        shares this uid and shows up in a /proc scan."""
        self.runs(1111, 2956202)
        self.cs.run_still_ours = lambda pid, start: pid == 2956202  # 1111 belongs to another home
        self.cs.os = SimpleNamespace(kill=lambda p, s: (self.stopped.append((p, s)), self.lived.add(p)),
                                     getpid=os.getpid)
        self.addCleanup(setattr, self.cs, "os", os)
        self.cs.wait_exit = lambda pid, secs, start=None: pid in self.lived
        self.cs.stop_other_runs(secs=0)
        self.assertEqual([p for p, _ in self.stopped], [2956202])  # never 1111, not even SIGKILL

    def test_a_pid_reused_between_the_scan_and_the_signal_is_not_signalled(self):
        self.runs(2956202)
        self.cs.run_still_ours = lambda pid, start: False  # the pid is someone else now
        self.cs.os = SimpleNamespace(kill=lambda p, s: self.stopped.append((p, s)), getpid=os.getpid)
        self.addCleanup(setattr, self.cs, "os", os)
        self.cs.wait_exit = lambda pid, secs, start=None: True
        self.cs.stop_other_runs(secs=0)
        self.assertEqual(self.stopped, [])

    def start(self, **kw):
        """A `claudesec run` on this home, stopped at the point where it would launch claude."""
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.secretary_agent = lambda cfg=None, override=None: "claude"
        self.cs.refuse_secretary_conflicts = lambda *a, **k: None
        self.cs.retire_secretary_jobs = lambda: []
        self.cs.detach = lambda *a, **k: None
        self.cs.has_session = lambda name: False
        # A real `claude` must never be launched by a test; this also marks that the start got
        # all the way to launching, which is what "it was not refused" means below.
        self.launched = False

        def popen(*a, **k):
            self.launched = True
            raise OSError("no claude in a test")

        real_run = self.cs.subprocess.run

        def run(argv, *a, **k):
            if argv and argv[0] == "tmux":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return real_run(argv, *a, **k)

        args = SimpleNamespace(**{"new": False, "replace": False, "wait_pid": None, "claude_extra": None,
                                  "secretary_agent": None, **kw})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sys, "stdin", io.StringIO("")), \
                mock.patch.object(self.cs.subprocess, "Popen", popen), \
                mock.patch.object(self.cs.subprocess, "run", run), \
                mock.patch.object(self.cs.shutil, "which", lambda name: "/usr/bin/false"):
            with self.assertRaises(SystemExit) as e:
                self.cs.run_secretary(args)
        return e.exception.code

    def test_a_second_start_refuses_instead_of_coexisting(self):
        self.runs(2956202)
        self.cs.stop_other_runs = mock.Mock(return_value=[])
        msg = self.start()
        self.assertIsInstance(msg, str)
        self.assertIn("another `claudesec run` (pid 2956202)", msg)
        self.assertIn("claudesec --restart", msg)
        self.cs.stop_other_runs.assert_not_called()  # an unasked-for start must not kill anything

    def test_a_restart_replaces_the_old_run_instead_of_refusing(self):
        self.runs(2956202)
        self.cs.stop_other_runs = mock.Mock(return_value=[])
        # The restart's own run is told to replace: it stops the old one and carries on.
        msg = self.start(replace=True)
        self.cs.stop_other_runs.assert_called_once()
        self.assertTrue(self.launched)  # it got as far as launching, so it was not refused
        self.assertNotIn("another `claudesec run`", str(msg))

    def test_a_restart_which_cannot_stop_the_old_run_says_so_and_starts_nothing(self):
        self.runs(2956202)
        self.cs.stop_other_runs = mock.Mock(return_value=[2956202])
        self.cs.secretary_run_argv = mock.Mock()  # never reached
        msg = self.start(replace=True)
        self.assertIsInstance(msg, str)
        self.assertIn("could not stop an old `claudesec run` (pid 2956202)", msg)
        self.assertIn("kill -KILL 2956202", msg)
        # The claim it made on run.pid is given back, so the state is not left half-switched.
        self.assertFalse((self.home / "run.pid").exists())

    def test_the_new_run_claims_run_pid_before_the_old_one_is_stopped(self):
        """A leaving run's shelve-all spares the workers when it sees a newer run in run.pid;
        stopping the old one first would let it shelve the workers this one just woke."""
        self.runs(2956202)
        seen = {}

        def stop():
            seen["run_pid"] = (self.home / "run.pid").read_text()
            return [2956202]  # fails the start, so nothing launches

        self.cs.stop_other_runs = stop
        self.start(replace=True)
        self.assertEqual(seen["run_pid"], str(os.getpid()))

    def test_restart_stops_other_runs_before_waiting_for_old_secretary_exit(self):
        """tmux respawn-pane -k sends SIGHUP which agy ignores; stop_other_runs() (SIGTERM) must
        run before wait_secretary_exit() so --restart doesn't hang 30s waiting on the old run."""
        self.runs(2956202)
        order = []
        self.cs.stop_other_runs = lambda: (order.append("stop_other_runs"), [])[1]
        self.cs.wait_secretary_exit = lambda ids, secs=30: (order.append("wait_secretary_exit"), True)[1]
        self.start(replace=True, wait_pid=["2956202:100"])
        self.assertEqual(order, ["stop_other_runs", "wait_secretary_exit"])
        self.assertTrue(self.launched)

    def test_fresh_home_directory_is_created_before_claiming_run_pid(self):
        """First-ever launch with a brand-new CLAUDESEC_HOME must create HOME before writing run.pid."""
        fresh = self.home / "brand-new-home"
        self.assertFalse(fresh.exists())
        self.cs = load(fresh)
        self.runs()
        self.start()
        self.assertTrue(fresh.is_dir())
        self.assertTrue(self.launched)

    def test_restart_passes_replace_even_when_session_is_missing(self):
        """If the tmux session was killed while an old run lingered, `claudesec --restart` must
        still pass --replace to `new-session` so it can actually replace the leftover."""
        calls = []
        self.cs.has_session = lambda name: False
        self.cs.refuse_secretary_conflicts = lambda *a, **k: None
        self.cs.extended_keys = lambda: None
        self.cs.arrange_dashboard = lambda sess: None
        self.cs.tmux = lambda *a, check=True, timeout=None: (calls.append(a), "%9")[1]
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_start(SimpleNamespace(new=False, restart=True, detach=True,
                                              claude_extra=[], secretary_agent=None))
        new_sess = next(c for c in calls if c[0] == "new-session")
        self.assertIn(" run --replace", new_sess[-1])
        calls.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            self.cs.cmd_start(SimpleNamespace(new=False, restart=False, detach=True,
                                              claude_extra=[], secretary_agent=None))
        new_sess = next(c for c in calls if c[0] == "new-session")
        self.assertNotIn("--replace", new_sess[-1])


class LockAndRestart(unittest.TestCase):
    """The two bugs together: a leftover run holds watch.lock, a restart replaces it, and the new
    secretary can deliver. This is the 12-04 sequence end to end, without real processes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en", "tmux_session": "claudesec"}))
        (self.home / "alerts" / "delivered").mkdir(parents=True)
        self.alerts = self.home / "alerts"

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_restart_clears_the_leftover_that_held_the_lock_so_the_next_watcher_delivers(self):
        import fcntl
        # The leftover run: holds watch.lock, and nothing in run.pid names it (that is what made
        # the 12-04 restart miss it).
        held = open(self.home / "watch.lock", "a")
        fcntl.flock(held, fcntl.LOCK_EX)
        self.addCleanup(held.close)
        (self.home / "run.pid").write_text("999999")  # some newer-named run; the leftover is unnamed
        self.alert("r999 → backlog", NOW)

        # A watcher now cannot deliver: the lock is taken, so the hook returns 0 with the backlog
        # untouched — the silent no-op the evidence showed.
        self.cs.in_secretary_pane = lambda sess: True
        self.cs.claude_sessions = lambda: []
        saved, err = sys.stdin, io.StringIO()
        sys.stdin = io.StringIO(json.dumps({"hook_event_name": "Stop", "session_id": "s"}))
        try:
            with contextlib.redirect_stderr(err):
                self.cs.hook_secretary_watch()  # returns at once: already armed
        finally:
            sys.stdin = saved
        self.assertTrue(list(self.alerts.glob("*.txt")))  # still waiting

        # The restart: the leftover is found in /proc (not via run.pid) and stopped, which closes
        # its descriptor and frees the lock.
        self.cs.other_runs = lambda: [(2956202, "100")]
        self.cs.run_still_ours = lambda pid, start: pid == 2956202
        self.cs.wait_exit = lambda pid, secs, start=None: True
        released = []

        def kill(pid, sig):
            if sig in (signal.SIGTERM, signal.SIGKILL):
                released.append((pid, sig))
                held.close()  # the kernel closing a stopped process's fd is what frees the flock

        with mock.patch.object(os, "kill", kill):
            self.assertEqual(self.cs.stop_other_runs(secs=0), [])
        self.assertEqual(released[0][0], 2956202)

        # A watcher armed after the restart delivers the backlog.
        saved, err = sys.stdin, io.StringIO()
        sys.stdin = io.StringIO(json.dumps({"hook_event_name": "Stop", "session_id": "s"}))
        try:
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as e:
                self.cs.hook_secretary_watch()
        finally:
            sys.stdin = saved
        self.assertEqual(e.exception.code, 2)
        self.assertIn("r999", err.getvalue())
        self.assertFalse(list(self.alerts.glob("*.txt")))

    def alert(self, text, at):
        f = self.alerts / f"{int(at * 1e9)}.txt"
        f.write_text(text + "\n")
        os.utime(f, (at, at))


NOW = 1794538000.0


if __name__ == "__main__":
    unittest.main()
