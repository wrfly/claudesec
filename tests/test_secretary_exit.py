"""What the secretary's exit may put away, and who counts as the secretary. 11-13 17:11 the secretary
exited and shelve-all killed worker disk: at its prompt, its background Bash was running paced
DELETEs on a production database, and Claude Code's status for that, "shell", was taken for idle.
17:18-17:27 a Claude session debugging the secretary's failed start ran `claudesec run` in scratch
tmux sessions against the real state directory; each run woke the shelved workers and, as its
claude exited, shelved them all again. That start had failed because Popen, given the name
`claude`, skipped a launcher script it could not exec ("# !/bin/sh") for the next claude on PATH.

    python3 -m unittest discover -s tests
"""
import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_external_sessions import load

SESS = "claudesec"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "real"
        self.home.mkdir()
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"tmux_session": SESS, "language": "en"}))
        (self.home / "claude").mkdir()
        self.cs.claude_dir = lambda: self.home / "claude"

    def tearDown(self):
        self.tmp.cleanup()


class Status(Base):
    def conv(self, status):
        return {"pid": 4242, "sessionId": "sid", "status": status, "startedAt": 1}

    def test_a_background_shell_is_working(self):
        self.assertEqual(self.cs.session_status(self.conv("shell")), ("background", ["bg command"]))
        self.assertIn("bg tasks", self.cs.status_label(self.conv("shell")))

    def test_busy_and_waiting_are_working_idle_is_not(self):
        for status, working in (("busy", True), ("waiting", True), ("shell", True), ("idle", False)):
            self.cs.live_holder = lambda sid, s=status: self.conv(s)
            self.assertEqual(self.cs.worker_busy("w", {"session": "sid"}), working, status)

    def test_shelve_refuses_a_shell_and_a_waiting_one(self):
        for status, said in (("shell", "background tasks are still running"), ("waiting", "permission prompt")):
            with self.assertRaises(SystemExit) as e:
                self.cs.refuse_if_working("w", self.conv(status))
            self.assertIn(said, str(e.exception.code))


class ShelveAll(Base):
    """The secretary is gone: a worker with a background shell is waited for, then put away."""

    def setUp(self):
        super().setUp()
        cs = self.cs
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "disk": {"status": "PROGRESS", "task": "t", "dir": str(self.home), "session": "sid-disk",
                     "window": "@8", "model": "claude-opus-5-5", "started_at": "2026-11-13T16:20:00+08:00"},
            "eu-pay": {"status": "DONE", "task": "t", "dir": str(self.home), "session": "sid-eu",
                       "window": "@9", "model": "claude-opus-5-5", "started_at": "2026-11-13T16:20:00+08:00"}}}))
        for name in ("disk", "eu-pay"):
            (self.home / "workers" / name).mkdir(parents=True)
        self.live = {"sid-disk": {"pid": 1, "sessionId": "sid-disk", "name": "disk", "status": "shell", "startedAt": 1},
                     "sid-eu": {"pid": 2, "sessionId": "sid-eu", "name": "eu-pay", "status": "idle", "startedAt": 1}}
        self.stopped = []
        cs.claude_sessions = lambda: list(self.live.values())
        cs.conversation_exists = lambda w: True
        cs.current_run = lambda: None
        cs.tmux = lambda *a, **k: ""
        cs.window_place = lambda sess, window: None
        cs.detached_jobs = lambda sid, pid: []
        cs.stop_foreground = lambda s: self.stopped.append(s["name"]) or self.live.pop(s["sessionId"])

    def test_the_shell_is_waited_for(self):
        def sleep(secs):  # the next look, 10 s on: disk's script is done
            self.live["sid-disk"]["status"] = "idle"
        with mock.patch.object(self.cs.time, "sleep", sleep), contextlib.redirect_stdout(io.StringIO()) as out:
            self.cs.shelve_all(1)
        self.assertEqual(self.stopped, ["eu-pay", "disk"], out.getvalue())
        workers = self.cs.read_registry()[1]
        self.assertEqual({n: w["status"] for n, w in workers.items()}, {"disk": "SHELVED", "eu-pay": "SHELVED"})

    def test_the_secretary_back_leaves_it_running(self):
        def sleep(secs):  # a new secretary started while disk's script ran
            self.live["sid-sec"] = {"pid": 3, "sessionId": "sid-sec", "name": "secretary", "status": "idle"}
        with mock.patch.object(self.cs.time, "sleep", sleep), contextlib.redirect_stdout(io.StringIO()):
            self.cs.shelve_all(1)
        self.assertEqual(self.stopped, ["eu-pay"])
        self.assertEqual(self.cs.read_registry()[1]["disk"]["status"], "PROGRESS")


class Run(Base):
    """cmd_run up to its claude, with what it detaches recorded."""

    def setUp(self):
        super().setUp()
        self.cs.fresh_prompt = lambda: []
        self.cs.memory_settings = lambda d: {}
        self.cs.arrange_dashboard = lambda sess: None
        self.detached = []

    def run_secretary(self, popen=None, pane=True, which="/x/claude", new=False, wait_pid=None):
        patches = [mock.patch.object(self.cs, "detach", self.detached.append),
                   mock.patch.object(self.cs, "in_secretary_pane", lambda sess: pane),
                   mock.patch.object(self.cs.signal, "signal", lambda *a: None),
                   mock.patch.object(self.cs.os, "chdir", lambda d: None),
                   mock.patch.object(self.cs.shutil, "which", lambda name: which),
                   mock.patch.object(sys, "stdin", io.StringIO()),
                   mock.patch.dict(os.environ, {"TMUX_PANE": ""})]
        if popen:
            patches.append(mock.patch.object(self.cs.subprocess, "Popen", popen))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            self.cs.cmd_run(argparse.Namespace(new=new, wait_pid=wait_pid))

    def child(self, on_wait=None):
        started = []

        class Child:
            def __init__(self, argv, **kw):
                started.append(argv)

            def wait(self):
                on_wait and on_wait()
                return 0

            def terminate(self):
                pass
        return Child, started

    def test_outside_the_secretary_pane_nothing_starts(self):
        Child, started = self.child()
        with self.assertRaises(SystemExit) as e:
            self.run_secretary(Child, pane=False)
        self.assertIn("runs only in the secretary's pane", str(e.exception.code))
        self.assertEqual((started, self.detached), ([], []))
        self.assertFalse((self.home / "run.pid").exists())

    def test_claude_is_started_by_its_path(self):
        Child, started = self.child()
        self.run_secretary(Child)
        self.assertEqual(started[0][0], "/x/claude")
        self.assertEqual(self.detached, ["wake-all", "reminders", "shelve-all"])

    def test_a_restart_leaves_the_workers_running(self):
        Child, _ = self.child(on_wait=lambda: (self.home / "restarting").write_text(str(__import__("time").time())))
        self.run_secretary(Child)
        self.assertEqual(self.detached, ["wake-all", "reminders"])
        self.assertFalse((self.home / "restarting").exists())

    def test_restart_waits_for_the_old_process_before_starting_anything(self):
        live = [{"pid": 1234, "name": "secretary", "sessionId": "old", "tmux": "claudesec:@1.%1"}]
        self.cs.claude_sessions = lambda: live
        events = []

        def wait(identities, secs):
            events.append(("wait", identities))
            live.clear()
            return True

        Child, started = self.child(on_wait=lambda: events.append(("child", None)))
        with mock.patch.object(self.cs, "wait_secretary_exit", wait):
            self.run_secretary(Child, wait_pid=[1234])
        self.assertEqual(events[0], ("wait", [1234]))
        self.assertEqual(len(started), 1)

    def test_restart_waits_for_a_real_process_and_its_reap(self):
        import threading
        old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        reaper = threading.Thread(target=old.wait)
        reaper.start()
        timer = threading.Timer(0.1, old.terminate)
        timer.start()
        try:
            Child, started = self.child(on_wait=lambda: self.assertIsNotNone(old.poll()))
            # Some older suites replace the shared time.sleep; use a real wait for this process test.
            with mock.patch.object(self.cs.time, "sleep", lambda secs: threading.Event().wait(secs)):
                self.run_secretary(Child, wait_pid=[old.pid])
            self.assertEqual(len(started), 1)
        finally:
            timer.cancel()
            timer.join()
            if old.poll() is None:
                old.terminate()
            reaper.join(timeout=5)
            old.wait(timeout=5)

    def test_restart_timeout_does_not_launch_a_second_secretary_or_wake_workers(self):
        Child, started = self.child()
        with mock.patch.object(self.cs, "wait_secretary_exit", return_value=False), \
                self.assertRaisesRegex(SystemExit, "previous secretary pid\\(s\\) 1234 have not exited"):
            self.run_secretary(Child, wait_pid=[1234])
        self.assertEqual((started, self.detached), ([], []))
        self.assertFalse((self.home / "run.pid").exists())

    def test_a_duplicate_live_secretary_prevents_starting_or_waking_workers(self):
        self.cs.claude_sessions = lambda: [{"pid": 1234, "name": "secretary", "sessionId": "other",
                                            "tmux": "elsewhere:@4.%8"}]
        Child, started = self.child()
        with self.assertRaisesRegex(SystemExit, "another live secretary"):
            self.run_secretary(Child)
        self.assertEqual((started, self.detached), ([], []))
        self.assertFalse((self.home / "run.pid").exists())

    def test_a_launcher_that_cannot_be_execd_is_not_passed_over(self):
        broken, good = self.home / "a", self.home / "b"
        for d, first in ((broken, "# !/bin/sh"), (good, "#!/bin/sh")):
            d.mkdir()
            (d / "claude").write_text(f"{first}\ntouch {self.home}/ran-{d.name}\n")
            (d / "claude").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{broken}:{good}:/usr/bin:/bin"}):
            import shutil
            exe = shutil.which("claude")
            with self.assertRaises(SystemExit) as e:
                self.run_secretary(which=exe)
        self.assertEqual(e.exception.code, 1)
        self.assertEqual(sorted(p.name for p in self.home.glob("ran-*")), [])
        self.assertFalse((self.home / "run.pid").exists())  # wake-all wakes nothing for a run that never ran
        self.assertNotIn("shelve-all", self.detached)


class Resume(Run):
    """11-15: secretary.session named a transcript of only a title and a name; `claude --resume` of it
    said "No conversation found" and exited, and every `claudesec` closed its window within seconds."""

    def setUp(self):
        super().setUp()
        self.project = self.cs.claude_project(self.home)
        self.project.mkdir(parents=True)

    def transcript(self, sid, name=None, messages=True, mtime=None):
        name = name or self.cs.config()["secretary_name"]
        lines = [{"type": "custom-title", "customTitle": name, "sessionId": sid},
                 {"type": "agent-name", "agentName": name, "sessionId": sid}]
        if messages:
            lines += [{"type": "user", "message": {"content": "hi"}}, {"type": "assistant", "message": {}}]
        p = self.project / f"{sid}.jsonl"
        p.write_text("".join(json.dumps(l, separators=(",", ":")) + "\n" for l in lines))
        if mtime:
            os.utime(p, (mtime, mtime))

    def resumed(self, new=False):
        Child, started = self.child()
        self.run_secretary(Child, new=new)
        argv = started[0]
        return argv[argv.index("--resume") + 1] if "--resume" in argv else None

    def test_a_session_with_a_conversation_is_resumed(self):
        self.transcript("good", mtime=1000)
        self.transcript("newer", mtime=2000)
        (self.home / "secretary.session").write_text("good\n")
        self.assertEqual(self.resumed(), "good")

    def test_an_empty_session_falls_back_to_the_last_secretary_conversation(self):
        self.transcript("old", mtime=1000)
        self.transcript("real", mtime=2000)
        self.transcript("worker", name="other", mtime=3000)
        self.transcript("empty", messages=False, mtime=4000)
        (self.home / "secretary.session").write_text("empty\n")
        self.assertEqual(self.resumed(), "real")
        self.assertEqual((self.home / "secretary.session").read_text().strip(), "real")

    def test_no_conversation_anywhere_starts_fresh(self):
        self.transcript("empty", messages=False)
        (self.home / "secretary.session").write_text("empty\n")
        self.assertIsNone(self.resumed())
        self.assertFalse((self.home / "secretary.session").exists())

    def test_no_session_recorded_resumes_only_the_latest_secretary(self):
        self.transcript("old", mtime=1000)
        self.transcript("real", mtime=2000)
        self.transcript("worker", name="other", mtime=3000)
        self.transcript("empty", messages=False, mtime=4000)
        self.assertEqual(self.resumed(), "real")
        self.assertEqual((self.home / "secretary.session").read_text().strip(), "real")

    def test_blank_session_record_resumes_the_secretary(self):
        self.transcript("real")
        (self.home / "secretary.session").write_text(" \n")
        self.assertEqual(self.resumed(), "real")
        self.assertEqual((self.home / "secretary.session").read_text().strip(), "real")

    def test_a_first_start_without_a_secretary_conversation_starts_fresh(self):
        self.transcript("worker", name="other")
        self.transcript("empty", messages=False)
        self.assertIsNone(self.resumed())
        self.assertFalse((self.home / "secretary.session").exists())

    def test_new_explicitly_skips_a_recorded_or_recoverable_conversation(self):
        self.transcript("real")
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                if recorded:
                    (self.home / "secretary.session").write_text("real\n")
                else:
                    (self.home / "secretary.session").unlink(missing_ok=True)
                self.assertIsNone(self.resumed(new=True))

    def test_linked_home_recovers_from_the_resolved_project(self):
        self.transcript("real")
        self.transcript("empty", messages=False)
        alias = self.home.parent / "link"
        alias.symlink_to(self.home, target_is_directory=True)
        self.cs.HOME = alias
        for recorded in (None, "empty"):
            with self.subTest(recorded=recorded):
                if recorded:
                    (self.home / "secretary.session").write_text(recorded + "\n")
                else:
                    (self.home / "secretary.session").unlink(missing_ok=True)
                self.assertEqual(self.resumed(), "real")
                self.assertEqual((self.home / "secretary.session").read_text().strip(), "real")

    def test_linked_home_still_recovers_legacy_unresolved_transcripts(self):
        alias = self.home.parent / "link"
        alias.symlink_to(self.home, target_is_directory=True)
        self.cs.HOME = alias
        self.project = self.cs.claude_project(alias)
        self.project.mkdir(parents=True)
        self.transcript("legacy")
        self.transcript("empty", messages=False)
        (self.home / "secretary.session").write_text("empty\n")
        self.assertEqual(self.resumed(), "legacy")


    def test_missing_or_unreadable_recorded_transcript_keeps_the_marker_and_refuses_start(self):
        (self.home / "secretary.session").write_text("missing\n")
        Child, started = self.child()
        with self.assertRaisesRegex(SystemExit, "session marker was kept"):
            self.run_secretary(Child)
        self.assertEqual((self.home / "secretary.session").read_text(), "missing\n")
        self.assertEqual((started, self.detached), ([], []))

    def test_unreadable_transcript_is_unknown_not_empty(self):
        self.transcript("real")
        path = self.project / "real.jsonl"
        with mock.patch("builtins.open", side_effect=PermissionError("unreadable")):
            self.assertIsNone(self.cs.has_conversation("real", path=path))
        self.transcript("empty", messages=False)
        self.assertFalse(self.cs.has_conversation("empty", path=self.project / "empty.jsonl"))

    def test_config_directory_drift_does_not_fall_back_or_erase_a_valid_marker(self):
        self.transcript("real")
        (self.home / "secretary.session").write_text("real\n")
        self.cs.claude_dir = lambda: self.home / "wrong-config"
        Child, started = self.child()
        with self.assertRaisesRegex(SystemExit, "CLAUDE_CONFIG_DIR"):
            self.run_secretary(Child)
        self.assertEqual((self.home / "secretary.session").read_text(), "real\n")
        self.assertEqual((started, self.detached), ([], []))

    def test_a_recovered_conversation_already_open_under_another_name_is_not_started_twice(self):
        self.transcript("real")
        self.cs.claude_sessions = lambda: [{"pid": 1234, "sessionId": "real", "name": "renamed",
                                            "tmux": "elsewhere:@1.%8"}]
        Child, started = self.child()
        with self.assertRaisesRegex(SystemExit, "already open in pid 1234"):
            self.run_secretary(Child)
        self.assertEqual((started, self.detached), ([], []))

    def test_missing_marker_recovery_is_logged(self):
        self.transcript("real")
        self.assertEqual(self.resumed(), "real")
        log = (self.home / "lifecycle.log").read_text()
        self.assertIn("no secretary session is recorded", log)
        self.assertIn("resuming real", log)

    def test_candidates_are_read_by_path_without_another_transcript_search(self):
        self.transcript("real")
        with mock.patch.object(self.cs, "transcript", side_effect=AssertionError("extra glob")):
            self.assertEqual(self.cs.secretary_resume_id("secretary"), ("real", None))


class SessionMarker(Base):
    def test_unchanged_marker_is_not_rewritten(self):
        marker = self.home / "secretary.session"
        marker.write_text("original\n")
        before = marker.stat().st_mtime_ns
        with mock.patch.object(Path, "replace", side_effect=AssertionError("rewritten")):
            self.cs.record_secretary_session("original")
        self.assertEqual(marker.stat().st_mtime_ns, before)

    def test_cleanup_failure_does_not_hide_the_publish_error(self):
        with mock.patch.object(Path, "replace", side_effect=OSError("publish failed")), \
                mock.patch.object(Path, "unlink", side_effect=OSError("cleanup failed")), \
                self.assertRaisesRegex(OSError, "publish failed"):
            self.cs.record_secretary_session("replacement")

    def test_publish_keeps_the_old_marker_until_the_replacement_is_whole(self):
        marker = self.home / "secretary.session"
        marker.write_text("original\n")
        replace = Path.replace

        def publish(tmp, target):
            self.assertEqual(marker.read_text(), "original\n")
            self.assertEqual(tmp.read_text(), "replacement\n")
            return replace(tmp, target)

        with mock.patch.object(Path, "replace", publish):
            self.cs.record_secretary_session("replacement")
        self.assertEqual(marker.read_text(), "replacement\n")
        self.assertEqual(list(self.home.glob("secretary.*.tmp")), [])

    def test_a_failed_publish_preserves_the_marker_and_removes_the_temporary_file(self):
        marker = self.home / "secretary.session"
        marker.write_text("original\n")
        with mock.patch.object(Path, "replace", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            self.cs.record_secretary_session("replacement")
        self.assertEqual(marker.read_text(), "original\n")
        self.assertEqual(list(self.home.glob("secretary.*.tmp")), [])


class SecretarySessionStart(Base):
    """A copied secretary --settings must not steal the secretary's session marker."""

    def setUp(self):
        super().setUp()
        (self.home / "secretary.session").write_text("original\n")
        self.cs.ensure_reminder_checker = mock.Mock(return_value=None)
        self.cs.cmd_status = mock.Mock()

    def start_hook(self, source, sid, pane=True):
        with mock.patch.object(self.cs, "in_secretary_pane", return_value=pane), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"source": source, "session_id": sid}))), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.cs.hook_secretary_session_start()
        return out.getvalue()

    def test_the_secretarys_start_resume_clear_and_compact_can_record_its_session(self):
        for source in ("startup", "resume", "clear", "compact"):
            with self.subTest(source=source):
                sid = f"secretary-{source}"
                self.start_hook(source, sid)
                self.assertEqual((self.home / "secretary.session").read_text().strip(), sid)

    def test_a_hook_in_another_pane_leaves_the_secretary_and_checker_alone(self):
        for source in ("startup", "resume", "clear", "compact"):
            with self.subTest(source=source):
                self.start_hook(source, "foreign", pane=False)
                self.assertEqual((self.home / "secretary.session").read_text().strip(), "original")
        self.cs.ensure_reminder_checker.assert_not_called()
        self.cs.cmd_status.assert_not_called()

    def test_no_session_id_does_not_clear_the_record(self):
        self.start_hook("compact", None)
        self.assertEqual((self.home / "secretary.session").read_text().strip(), "original")


class SecretaryIdentity(Base):
    def setUp(self):
        super().setUp()
        self.live = []
        self.cs.claude_sessions = lambda: self.live
        self.cs.secretary_pane = lambda sess: "%1"
        (self.home / "secretary.session").write_text("recorded\n")

    def assert_identity(self, session):
        self.assertEqual(self.cs.secretary_session(), session)
        self.assertEqual(self.cs.secretary_alive(), session is not None)
        idle = self.cs.secretary_idle_minutes()
        self.assertEqual(idle is not None, session is not None)

    def entry(self, sid, name="secretary", pane="%1"):
        return {"pid": 1234, "sessionId": sid, "name": name, "tmux": f"claudesec:@1.{pane}",
                "status": "idle", "statusUpdatedAt": self.cs.time.time() * 1000}

    def test_name_and_recorded_uuid_share_one_identity(self):
        for session in (self.entry("fresh"), self.entry("recorded", name="renamed")):
            with self.subTest(session=session):
                self.live[:] = [session]
                self.assert_identity(session)
        self.live[:] = [self.entry("other", name="worker")]
        self.assert_identity(None)

    def test_a_single_foreign_named_session_is_not_the_secretary(self):
        self.live[:] = [self.entry("foreign", pane="%8")]
        self.assert_identity(None)
        self.live[0]["tmux"] = "invalid-pane"
        self.assert_identity(None)
        self.live[0].pop("tmux")
        self.assert_identity(self.live[0])  # legacy no-pane metadata only

    def test_duplicates_prefer_the_real_pane_not_an_arbitrary_uuid(self):
        real, other = self.entry("fresh"), self.entry("recorded", pane="%8")
        self.live[:] = [other, real]
        self.assert_identity(real)
        self.live[:] = [self.entry("recorded", pane="%8"), self.entry("fresh", pane="%9")]
        self.assert_identity(None)


class SecretaryPane(unittest.TestCase):
    """in_secretary_pane against a tmux server of its own."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(self.tmp.name)
        self.sock = str(home / "tmux.sock")
        self.cs = cs = load(home)
        (home / "config.json").write_text(json.dumps({"tmux_session": SESS, "language": "en"}))
        cs.tmux = lambda *a, check=True: subprocess.run(["tmux", "-f", "/dev/null", "-S", self.sock, *a],
                                                        capture_output=True, text=True, check=check).stdout
        cs.has_session = lambda name: subprocess.run(
            ["tmux", "-S", self.sock, "has-session", "-t", f"={name}"], capture_output=True).returncode == 0

    def tearDown(self):
        subprocess.run(["tmux", "-S", self.sock, "kill-server"], capture_output=True)
        self.tmp.cleanup()

    def pane(self, *a):
        return self.cs.tmux(*a, "-P", "-F", "#{pane_id}", "sleep 600").strip()

    def test_only_the_secretary_pane(self):
        sec = self.pane("new-session", "-d", "-s", SESS, "-n", "secretary", "-x", "200", "-y", "50")
        other = self.pane("new-window", "-d", "-t", f"={SESS}:", "-n", "claude.exe")
        scratch = self.pane("new-session", "-d", "-s", "cs-debug", "-n", "secretary")
        for pane, want in ((sec, True), (other, False), (scratch, False), ("", False)):
            with mock.patch.dict(os.environ, {"TMUX_PANE": pane}):
                self.assertEqual(self.cs.in_secretary_pane(SESS), want, pane)
        self.cs.tmux("set-option", "-p", "-t", sec, "@claudesec-role", "secretary")
        with mock.patch.dict(os.environ, {"TMUX_PANE": sec}):
            self.assertTrue(self.cs.in_secretary_pane(SESS))

    def test_no_session(self):
        with mock.patch.dict(os.environ, {"TMUX_PANE": "%1"}):
            self.assertFalse(self.cs.in_secretary_pane(SESS))

    def test_session_start_in_scratch_or_worker_panes_cannot_replace_the_secretary(self):
        sec = self.pane("new-session", "-d", "-s", SESS, "-n", "secretary")
        worker = self.pane("new-window", "-d", "-t", f"={SESS}:", "-n", "worker")
        scratch = self.pane("new-session", "-d", "-s", "cs-debug", "-n", "secretary")
        marker = self.cs.HOME / "secretary.session"
        marker.write_text("original\n")
        self.cs.ensure_reminder_checker = mock.Mock(return_value=None)
        self.cs.cmd_status = mock.Mock()
        for pane in (worker, scratch, "", sec):
            marker.write_text("original\n")
            with self.subTest(pane=pane), \
                    mock.patch.dict(os.environ, {"TMUX_PANE": pane}), \
                    mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": "replacement"}))), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.cs.hook_secretary_session_start()
                self.assertEqual(marker.read_text().strip(), "replacement" if pane == sec else "original")
        self.cs.ensure_reminder_checker.assert_called_once()


if __name__ == "__main__":
    unittest.main()
