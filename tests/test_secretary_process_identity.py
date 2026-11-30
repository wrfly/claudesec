"""Secretary restart process identity: no zombies, reused PIDs, or foreign-pane watchdogs."""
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


class ProcessIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"language": "en"}))
        self.cs.claude_dir = lambda: self.home / "cc"
        (self.home / "cc" / "sessions").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, pid, start):
        (self.home / "cc" / "sessions" / f"{pid}.json").write_text(json.dumps({
            "pid": pid, "procStart": start, "name": "secretary", "sessionId": str(pid)}))

    def test_process_stat_parses_names_with_spaces_and_parentheses(self):
        fields = ["S"] + ["0"] * 18 + ["123456"]
        with mock.patch.object(Path, "read_text", return_value="123 (some name (nested)) " + " ".join(fields)):
            self.assertEqual(self.cs.process_stat(123), ("S", "123456"))

    def test_sessions_exclude_dead_states_reused_pids_and_self(self):
        for pid in (111, 222, 333, 444, 555, os.getpid()):
            self.session(pid, "100")
        stats = {111: ("S", "100"), 222: ("Z", "100"), 333: ("X", "100"),
                 444: ("x", "100"), 555: ("S", "200"), os.getpid(): ("S", "100")}
        with mock.patch.object(self.cs, "process_stat", lambda pid: stats.get(pid)):
            self.assertEqual([s["pid"] for s in self.cs.claude_sessions()], [111])

    def test_a_real_unreaped_zombie_is_not_live_and_does_not_block_restart(self):
        old = subprocess.Popen([sys.executable, "-c", "pass"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            # waitid WNOWAIT observes the exit without reaping: /proc still contains a Z state.
            os.waitid(os.P_PID, old.pid, os.WEXITED | os.WNOWAIT)
            state, start = self.cs.process_stat(old.pid)
            self.assertEqual(state, "Z")
            self.session(old.pid, start)
            self.assertEqual(self.cs.claude_sessions(), [])
            self.assertTrue(self.cs.wait_exit(old.pid, 30, start))
            self.assertTrue(self.cs.wait_secretary_exit([f"{old.pid}:{start}"], 30))
        finally:
            old.wait(timeout=5)

    def test_reused_wait_pid_is_done_without_waiting_or_signaling(self):
        with mock.patch.object(self.cs, "process_stat", return_value=("S", "new")), \
                mock.patch.object(self.cs.time, "sleep") as slept, \
                mock.patch.object(self.cs.os, "kill") as killed:
            self.assertTrue(self.cs.wait_exit(123, 30, "old"))
            self.assertTrue(self.cs.wait_secretary_exit(["123:old"], 30))
        slept.assert_not_called()
        killed.assert_not_called()

    def test_without_proc_a_live_pid_stays_live_even_with_recorded_start_ticks(self):
        with mock.patch.object(self.cs, "process_stat", return_value=None), \
                mock.patch.object(Path, "exists", return_value=False), \
                mock.patch.object(self.cs.os, "kill") as killed:
            self.assertTrue(self.cs.process_alive(123, "recorded-start"))
            killed.assert_called_once_with(123, 0)
            killed.side_effect = ProcessLookupError()
            self.assertFalse(self.cs.process_alive(123, "recorded-start"))

    def test_multiple_wait_pids_share_a_single_total_timeout(self):
        with mock.patch.object(self.cs, "process_stat", return_value=("S", "100")), \
                mock.patch.object(self.cs.time, "sleep") as slept, \
                mock.patch.object(self.cs.os, "kill") as killed:
            self.assertFalse(self.cs.wait_secretary_exit(["111:100", "222:100", "333:100"], 30))
        self.assertEqual(sum(c.args[0] for c in slept.call_args_list), 30)
        killed.assert_not_called()  # decision B: do not escalate to SIGTERM

    def test_a_foreign_named_session_cannot_receive_watchdog_keystrokes(self):
        self.cs.claude_sessions = lambda: [{"pid": 1234, "name": "secretary", "sessionId": "foreign",
                                            "tmux": "elsewhere:@1.%8", "status": "busy", "statusUpdatedAt": 1}]
        self.cs.secretary_pane = lambda sess: "%1"
        self.cs.tmux = mock.Mock()
        self.assertFalse(self.cs.secretary_alive())
        self.assertIsNone(self.cs.check_watch())
        self.cs.tmux.assert_not_called()

    def test_wait_does_not_wait_for_its_own_process(self):
        with mock.patch.object(self.cs.time, "sleep") as slept:
            self.assertTrue(self.cs.wait_exit(os.getpid(), 30))
            self.assertTrue(self.cs.wait_secretary_exit([str(os.getpid())], 30))
        slept.assert_not_called()

    def test_start_rejections_are_logged_and_held_at_an_interactive_prompt(self):
        stdin = mock.Mock()
        stdin.isatty.return_value = True
        with mock.patch.object(self.cs, "run_secretary", side_effect=SystemExit("refused startup")), \
                mock.patch.object(sys, "stdin", stdin), \
                mock.patch("builtins.input", return_value="") as prompt, \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaisesRegex(SystemExit, "refused startup"):
            self.cs.cmd_run(SimpleNamespace())
        self.assertIn("refused startup", err.getvalue())
        self.assertIn("refused startup", (self.home / "lifecycle.log").read_text())
        prompt.assert_called_once()

    def test_secretary_worker_name_is_reserved_for_spawn_and_adopt(self):
        with self.assertRaisesRegex(SystemExit, "reserved for the secretary"):
            self.cs.cmd_spawn(SimpleNamespace(name="secretary"))
        with self.assertRaisesRegex(SystemExit, "reserved for the secretary"):
            self.cs.worker_name_for({"name": "secretary"}, {"cwd": str(self.home)}, None)
        with self.assertRaisesRegex(SystemExit, "reserved for the secretary"):
            self.cs.worker_name_for({"name": "other"}, {"cwd": str(self.home)}, "secretary")


if __name__ == "__main__":
    unittest.main()
