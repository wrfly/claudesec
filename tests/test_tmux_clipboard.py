"""Copying in agy / Claude Code panes reaches the outer terminal: tmux 3.5 defaults
set-clipboard=external, which drops the bare OSC 52 an application sends on copy — agy shows
"Copied N characters" and the clipboard stays empty. The secretary start turns it on.

    python3 -m unittest discover -s tests
"""
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load


class ClipboardForwarding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cs = load(self.home)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def fake_tmux(self, set_clipboard):
        def run(*args, check=True, timeout=None):
            self.calls.append(args)
            if args[:2] == ("show-options", "-sv") and args[-1] == "set-clipboard":
                return set_clipboard
            return ""
        return run

    def set_clipboard_calls(self):
        return [c for c in self.calls if c[:3] == ("set-option", "-s", "set-clipboard")]

    def test_turns_it_on_for_the_35_default(self):
        # `show-options -sv` prints external on a stock tmux 3.5a.
        self.cs.tmux = self.fake_tmux("external")
        self.cs.clipboard_forwarding()
        self.assertEqual(self.set_clipboard_calls(), [("set-option", "-s", "set-clipboard", "on")])

    def test_turns_it_on_when_off_or_unset(self):
        for current in ("off", "", "  \n"):
            self.calls = []
            self.cs.tmux = self.fake_tmux(current)
            self.cs.clipboard_forwarding()
            self.assertEqual(self.set_clipboard_calls(), [("set-option", "-s", "set-clipboard", "on")])

    def test_is_server_wide_and_needs_no_passthrough(self):
        self.cs.tmux = self.fake_tmux("external")
        self.cs.clipboard_forwarding()
        self.assertEqual([c[1] for c in self.set_clipboard_calls()], ["-s"])
        self.assertFalse([c for c in self.calls if "allow-passthrough" in c])

    def test_leaves_it_alone_when_already_on(self):
        self.cs.tmux = self.fake_tmux("on\n")
        self.cs.clipboard_forwarding()
        self.assertEqual(self.set_clipboard_calls(), [])


if __name__ == "__main__":
    unittest.main()
