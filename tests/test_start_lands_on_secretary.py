"""`claudesec` with the secretary already running brings the user to the secretary's window,
also when run from another window of the claudesec session (2026-11-13: switch-client to the
session the client was already in moved nothing).

    python3 -m unittest discover -s tests
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_external_sessions import load


class StartLandsOnSecretary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        (self.home / "config.json").write_text(json.dumps({"tmux_session": "claudesec"}))
        self.calls = []
        self.cs.tmux = self.fake_tmux
        self.cs.has_session = lambda name: True
        self.cs.secretary_pane = lambda sess: "%286"
        self.cs.secretary_runs_claudesec = lambda sess, pane: True
        self.cs.arrange_dashboard = lambda sess: None
        self.cs.extended_keys = lambda: None
        self.live = []
        self.cs.claude_sessions = lambda: self.live
        self.cs.current_run = lambda: None
        self.cs.process_stat = lambda pid: None

    def tearDown(self):
        self.tmp.cleanup()

    def fake_tmux(self, *args, check=True):
        self.calls.append(args)
        return ""

    def start(self, **kw):
        args = SimpleNamespace(**{"new": False, "restart": False, "detach": False, **kw})
        self.cs.cmd_start(args)

    def test_inside_tmux_selects_the_secretary_window_then_switches(self):
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1/default,1,0"}):
            self.start()
        names = [c[0] for c in self.calls]
        self.assertIn(("select-window", "-t", "%286"), self.calls)
        self.assertIn(("select-pane", "-t", "%286"), self.calls)
        self.assertLess(names.index("select-window"), names.index("switch-client"))
        self.assertNotIn("respawn-pane", names)  # a running secretary is left alone

    def test_outside_tmux_selects_before_attaching(self):
        env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(self.cs.os, "execvp") as execvp:
            self.start()
        self.assertIn(("select-window", "-t", "%286"), self.calls)
        execvp.assert_called_once_with("tmux", ["tmux", "attach-session", "-t", "=claudesec"])

    def test_restart_respawns_the_wrapper_without_requesting_a_new_conversation(self):
        self.start(restart=True, detach=True)
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        # --replace: the new run stops any older one left behind, which would otherwise keep watch.lock.
        self.assertEqual(respawn[-1], f"CLAUDESEC_HOME={self.home} {self.cs.SELF} run --replace")
        self.assertTrue((self.home / "restarting").exists())

    def test_a_restored_bare_pane_is_wrapped_without_requesting_a_new_conversation(self):
        self.cs.secretary_runs_claudesec = lambda sess, pane: False
        self.start(detach=True)
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertEqual(respawn[-1], f"CLAUDESEC_HOME={self.home} {self.cs.SELF} run --replace")
        self.assertFalse((self.home / "restarting").exists())

    def test_an_explicit_new_start_requests_a_new_conversation(self):
        self.start(new=True, detach=True)
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertEqual(respawn[-1], f"CLAUDESEC_HOME={self.home} {self.cs.SELF} run --new --replace")

    def test_restart_passes_old_secretary_pids_to_the_replacement_wait(self):
        self.live = [{"pid": 1234, "name": "secretary", "sessionId": "s", "tmux": "claudesec:@1.%286"}]
        self.start(restart=True, detach=True)
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertTrue(respawn[-1].endswith(" run --replace --wait-pid 1234"), respawn)

    def test_restart_captures_start_ticks_and_an_old_wrapper_without_session_metadata(self):
        self.live = [{"pid": 1234, "procStart": "111", "name": "secretary", "sessionId": "s",
                      "tmux": "claudesec:@1.%286"}]
        self.cs.current_run = lambda: 5678
        self.cs.process_stat = lambda pid: ("S", "222")
        self.start(restart=True, detach=True)
        respawn = next(c for c in self.calls if c[0] == "respawn-pane")
        self.assertIn("--wait-pid 1234:111", respawn[-1])
        self.assertIn("--wait-pid 5678:222", respawn[-1])

    def test_a_same_name_secretary_elsewhere_refuses_start_before_tmux_changes(self):
        self.live = [{"pid": 1234, "name": "secretary", "sessionId": "s", "tmux": "claudesec:@1.%8"}]
        with self.assertRaisesRegex(SystemExit, "another live secretary"):
            self.start(restart=True, detach=True)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.home / "restarting").exists())

    def test_a_renamed_holder_of_the_recorded_session_also_prevents_a_duplicate(self):
        (self.home / "secretary.session").write_text("s\n")
        self.live = [{"pid": 1234, "name": "old-window", "sessionId": "s", "tmux": "claudesec:@1.%8"}]
        with self.assertRaisesRegex(SystemExit, "another live secretary"):
            self.start(detach=True)
        self.assertEqual(self.calls, [])

    def test_restart_enables_clipboard_forwarding_before_the_respawn_kills_us(self):
        # `claudesec --restart -d` run from the secretary's own Bash: respawn-pane kills this
        # process, so only what runs before it happens. Server option: no reattach needed.
        clipboard = []
        self.cs.clipboard_forwarding = lambda: clipboard.append(len(self.calls))

        def tmux(*args, check=True, timeout=None):
            self.calls.append(args)
            if args[0] == "respawn-pane":
                raise SystemExit("killed with the pane")
            return ""

        self.cs.tmux = tmux
        with self.assertRaises(SystemExit):
            self.start(restart=True, detach=True)
        self.assertEqual(len(clipboard), 1, "clipboard_forwarding must run before respawn-pane")
        self.assertLess(clipboard[0], len(self.calls))

    def test_a_running_secretary_also_enables_clipboard_forwarding(self):
        clipboard = []
        self.cs.clipboard_forwarding = lambda: clipboard.append(True)
        self.start(detach=True)
        self.assertNotIn("respawn-pane", [c[0] for c in self.calls])
        self.assertEqual(clipboard, [True])

    def test_detached_start_leaves_the_users_view(self):
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1/default,1,0"}):
            self.start(detach=True)
        names = [c[0] for c in self.calls]
        self.assertNotIn("select-window", names)
        self.assertNotIn("switch-client", names)


if __name__ == "__main__":
    unittest.main()
