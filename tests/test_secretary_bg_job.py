"""The secretary's conversation running on as a Claude Code background job is retired before a
new secretary starts. 11-29 the secretary's pane session "continued in" background job 9a502c7d;
the daemon keeps such a job out of the pane's reach, so each daily `claudesec start --new -d`
(reminder r130, 08:00) respawned the pane while the old conversation ran on under the name, and
the new secretary came up as secretary-<random> beside it (11-28, 11-29, 11-30, 12-02). The user:
「每天早上启动 claudesec 的时候, 都会有一个额外的 secretary 的 session(重名)」.

    python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import subprocess
from types import SimpleNamespace
from unittest import mock

import test_secretary_exit as tse  # the module, not its classes: their tests would run again here


class SecretaryBackgroundJob(tse.Base):
    run_secretary, child, transcript = tse.Run.run_secretary, tse.Run.child, tse.Resume.transcript

    def setUp(self):
        super().setUp()
        self.cs.fresh_prompt = lambda: []  # as tse.Run.setUp
        self.cs.memory_settings = lambda d: {}
        self.cs.arrange_dashboard = lambda sess: None
        self.detached = []
        self.project = self.cs.claude_project(self.home)
        self.project.mkdir(parents=True)
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.calls = []
        self.live = []
        self.cs.claude_sessions = lambda: list(self.live)
        self.daemon_up, self.daemon_runs = True, []
        popen = mock.patch.object(self.cs.subprocess, "Popen", self.fake_popen)
        popen.start()
        self.addCleanup(popen.stop)

    def fake_popen(self, argv, **kw):
        self.daemon_runs.append(argv)
        self.daemon_up = True

    def daemon_status(self, argv):
        """Claude Code's `claude daemon status`; True: the call was one."""
        if argv[1:2] != ["daemon"]:
            return None
        return SimpleNamespace(returncode=0 if self.daemon_up else 1, stderr="",
                               stdout="running\n" if self.daemon_up else "not running\n")

    def job(self, jid, name="secretary", settings=None, state="blocked"):
        d = self.home / "claude" / "jobs" / jid
        d.mkdir(parents=True)
        settings = settings or str(self.home / "secretary-settings.json")
        (d / "state.json").write_text(json.dumps({
            "state": state, "name": name, "template": "bg", "sessionId": f"{jid}-sid",
            "respawnFlags": ["--settings", settings, "--name", name, "--model", "claude-opus-5-5"]}))
        return d

    def fake_run(self, argv, **kw):
        if (r := self.daemon_status(argv)) is not None:
            return r
        self.calls.append((argv, kw.get("env", {}).get("CLAUDE_CONFIG_DIR")))
        if argv[1] == "stop":
            self.live = [s for s in self.live if s.get("jobId") != argv[2]]
        if argv[1] == "rm":
            for f in (self.home / "claude" / "jobs" / argv[2]).iterdir():
                f.unlink()
            (self.home / "claude" / "jobs" / argv[2]).rmdir()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def test_only_jobs_carrying_the_secretary_settings_are_the_secretary(self):
        self.job("aaaa1111")
        self.job("bbbb2222", settings="/elsewhere/settings.json")  # someone else's job named secretary
        (self.home / "claude" / "jobs" / "broken").mkdir()
        (self.home / "claude" / "jobs" / "broken" / "state.json").write_text("{")
        self.assertEqual([j["jobId"] for j in self.cs.secretary_jobs()], ["aaaa1111"])

    def test_a_linked_home_still_knows_its_job(self):
        alias = self.home.parent / "link"
        alias.symlink_to(self.home, target_is_directory=True)
        self.job("aaaa1111")  # flags name the resolved path
        self.cs.HOME = alias
        self.assertEqual([j["jobId"] for j in self.cs.secretary_jobs()], ["aaaa1111"])

    def test_retire_stops_then_removes_through_claude_code(self):
        self.job("aaaa1111")
        with mock.patch.object(self.cs.subprocess, "run", self.fake_run):
            self.assertEqual(self.cs.retire_secretary_jobs(), ["aaaa1111"])
        self.assertEqual(self.calls, [(["claude", "stop", "aaaa1111"], str(self.home / "claude")),
                                      (["claude", "rm", "aaaa1111"], str(self.home / "claude"))])
        self.assertEqual(self.cs.secretary_jobs(), [])
        self.assertIn("background job aaaa1111", (self.home / "lifecycle.log").read_text())

    def test_a_failing_stop_still_tries_rm_and_does_not_crash(self):
        self.job("aaaa1111", state="exited")

        def run(argv, **kw):
            if (r := self.daemon_status(argv)) is not None:
                return r
            self.calls.append(argv[1])
            if argv[1] == "stop":
                raise subprocess.TimeoutExpired(argv, 60)
            return SimpleNamespace(returncode=1, stdout="", stderr="not safe")
        with mock.patch.object(self.cs.subprocess, "run", run):
            self.assertEqual(self.cs.retire_secretary_jobs(), [])
        self.assertEqual(self.calls, ["stop", "rm"])
        log = (self.home / "lifecycle.log").read_text()
        self.assertIn("rm exit 1 (not safe)", log)
        self.assertIn("could NOT retire it", log)
        self.assertNotIn("retired it so", log)

    def test_the_daemon_is_started_for_stop_and_rm(self):
        """12-03: with Claude Code's daemon down, `claude stop` / `claude rm` of job 9a502c7d
        (blocked, no host) both exited 1, "the background service may be restarting", on every
        start. They run only after the daemon answers."""
        self.job("aaaa1111")
        self.daemon_up = False

        def run(argv, **kw):
            if (r := self.daemon_status(argv)) is not None:
                return r
            if not self.daemon_up:
                return SimpleNamespace(returncode=1, stdout="", stderr="may be restarting")
            return self.fake_run(argv, **kw)
        with mock.patch.object(self.cs.subprocess, "run", run):
            self.assertEqual(self.cs.retire_secretary_jobs(), ["aaaa1111"])
        self.assertEqual(self.daemon_runs, [["claude", "daemon", "run"]])
        self.assertEqual([c[0][1] for c in self.calls], ["stop", "rm"])
        self.assertEqual(self.cs.secretary_jobs(), [])

    def test_stop_and_rm_run_with_the_agents_view_allowed(self):
        """claudesec run from the secretary's Bash inherits secretary_env's
        CLAUDE_CODE_DISABLE_AGENT_VIEW=1, under which Claude Code refuses `stop` and `rm`."""
        self.job("aaaa1111")
        envs = []

        def run(argv, **kw):
            envs.append(kw.get("env") or {})
            return self.fake_run(argv, **kw)
        with mock.patch.dict(self.cs.os.environ, {"CLAUDE_CODE_DISABLE_AGENT_VIEW": "1"}), \
                mock.patch.object(self.cs.subprocess, "run", run):
            self.assertEqual(self.cs.retire_secretary_jobs(), ["aaaa1111"])
        self.assertTrue(envs)
        self.assertFalse([e for e in envs if "CLAUDE_CODE_DISABLE_AGENT_VIEW" in e])

    def test_no_job_no_daemon(self):
        self.daemon_up = False
        with mock.patch.object(self.cs.subprocess, "run", self.fake_run):
            self.assertEqual(self.cs.retire_secretary_jobs(), [])
        self.assertEqual(self.daemon_runs, [])

    def test_a_new_secretary_starts_only_after_the_old_job_is_retired(self):
        self.transcript("real")
        (self.home / "secretary.session").write_text("real\n")
        self.job("aaaa1111", state="working")
        self.live = [{"pid": 4321, "kind": "bg", "jobId": "aaaa1111", "sessionId": "aaaa1111-sid"}]
        Child, started = self.child()
        with mock.patch.object(self.cs.subprocess, "run", self.fake_run), \
                mock.patch.object(self.cs, "wait_exit", lambda *a: True):
            self.run_secretary(Child, new=True)
        self.assertEqual([c[0][1] for c in self.calls], ["stop", "rm"])
        self.assertEqual(len(started), 1)
        self.assertNotIn("--resume", started[0])

    def test_a_job_whose_host_survives_blocks_the_start(self):
        self.job("aaaa1111", state="working")
        self.live = [{"pid": 4321, "kind": "bg", "jobId": "aaaa1111", "sessionId": "aaaa1111-sid"}]

        def run(argv, **kw):  # claude stop does nothing
            if (r := self.daemon_status(argv)) is not None:
                return r
            return SimpleNamespace(returncode=1, stdout="", stderr="daemon unreachable")
        Child, started = self.child()
        with mock.patch.object(self.cs.subprocess, "run", run), \
                mock.patch.object(self.cs, "wait_exit", lambda *a: False):
            with self.assertRaisesRegex(SystemExit, "another live secretary"):
                self.run_secretary(Child, new=True)
        self.assertEqual((started, self.detached), ([], []))

    def test_start_from_inside_the_job_is_not_refused(self):
        """`claudesec start --new -d` run by a secretary that lives in the job: start leaves the job
        to the new secretary's run, which stops it after the pane has been respawned."""
        self.job("aaaa1111", state="working")
        self.live = [{"pid": 4321, "kind": "bg", "jobId": "aaaa1111", "sessionId": "aaaa1111-sid"}]
        self.cs.refuse_secretary_conflicts("%0", spare_jobs=True)  # no SystemExit
        with self.assertRaises(SystemExit):
            self.cs.refuse_secretary_conflicts("%0")

    def test_the_secretary_cannot_be_sent_to_the_background(self):
        """The root cause: ← on an empty prompt (or Ctrl+B) opens Claude Code's agents view and
        moves the session into a background job. The secretary starts with that view off."""
        self.transcript("real")
        (self.home / "secretary.session").write_text("real\n")
        envs = []

        class Child:
            def __init__(self, argv, **kw):
                envs.append(kw.get("env"))

            def wait(self):
                return 0

            def terminate(self):
                pass
        self.run_secretary(Child)
        settings = json.loads((self.home / "secretary-settings.json").read_text())
        self.assertIs(settings["disableAgentView"], True)
        self.assertEqual(envs[0]["CLAUDE_CODE_DISABLE_AGENT_VIEW"], "1")
        self.assertEqual(envs[0]["CLAUDESEC_HOME"], str(self.home))  # the rest of the environment kept

    def test_holders_count_the_job_host_for_the_watchdog_too(self):
        self.job("aaaa1111")
        host = {"pid": 4321, "kind": "bg", "jobId": "aaaa1111", "sessionId": "x"}
        stranger = {"pid": 99, "kind": "bg", "jobId": "zzzz9999", "sessionId": "y"}
        self.live = [host, stranger]
        self.assertEqual(self.cs.secretary_holders(), [host])


if __name__ == "__main__":
    import unittest
    unittest.main()
