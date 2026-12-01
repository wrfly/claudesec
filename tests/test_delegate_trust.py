"""A delegation's Claude Code session doesn't stop on "Is this a project you trust?" (12-01:
prmerge2's and cfrouter's delegations sat there): delegate trusts the delegator's own directory
in Claude Code's config first. And spawn --dir refuses a directory that isn't there, rather than
let tmux open the window in home (11-30 useregress, stuck on the trust dialog for home).

    python3 -m unittest discover -s tests
"""
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load


class DelegateTrust(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "state"
        self.home.mkdir()
        self.cs = load(self.home)
        self.boss_dir = self.root / "proj"
        (self.boss_dir / "sub").mkdir(parents=True)
        (self.root / "elsewhere").mkdir()
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {
            "boss": {"status": "PROGRESS", "dir": str(self.boss_dir), "task": "t"}}}))
        self.cfg = self.home / "claude-code.json"
        self.cfg.write_text(json.dumps({"numStartups": 3, "projects": {"/x": {"allowedTools": ["a"]}}}))
        os.chmod(self.cfg, 0o600)
        self.spawned = []

        def spawn(args):
            self.spawned.append((args.dir, self.trusted(args.dir)))
            print("spawned")
        self.cs.cmd_spawn = spawn

    def tearDown(self):
        self.tmp.cleanup()

    def trusted(self, d):
        return json.loads(self.cfg.read_text()).get("projects", {}).get(str(d), {}).get("hasTrustDialogAccepted")

    def delegate(self, *extra, name="m1", task="数一下文件"):
        out, saved_argv, saved_stdin = io.StringIO(), sys.argv, sys.stdin
        sys.argv = ["claudesec", "delegate", "boss", "--name", name, "--agent", "claude", *extra]
        sys.stdin = io.StringIO(task)
        try:
            with contextlib.redirect_stdout(out):
                self.cs.main()
        finally:
            sys.argv, sys.stdin = saved_argv, saved_stdin
        return out.getvalue()

    def test_trusts_the_delegators_dir_before_the_session_starts(self):
        self.delegate()
        self.assertEqual(self.spawned, [(str(self.boss_dir), True)])
        data = json.loads(self.cfg.read_text())
        self.assertEqual(data["numStartups"], 3)  # the rest of the file as it was
        self.assertEqual(data["projects"]["/x"], {"allowedTools": ["a"]})
        self.assertEqual(stat.S_IMODE(self.cfg.stat().st_mode), 0o600)
        self.assertFalse(self.cfg.with_name(self.cfg.name + ".lock").exists())

    def test_a_subdir_of_its_own_is_trusted(self):
        self.delegate("--dir", str(self.boss_dir / "sub"))
        self.assertEqual(self.spawned, [(str(self.boss_dir / "sub"), True)])

    def test_somewhere_else_keeps_the_dialog_for_the_user(self):
        self.delegate("--dir", str(self.root / "elsewhere"))
        self.assertEqual(self.spawned, [(str(self.root / "elsewhere"), None)])

    def test_owned_dirs(self):
        own = lambda p: self.cs.delegator_owns("boss", {"dir": str(self.boss_dir)}, p)
        self.assertTrue(own(str(self.boss_dir)))
        self.assertTrue(own("/tmp/claude-boss/master-ro"))
        self.assertTrue(own(str((self.home / "work" / "boss" / "x").resolve())))
        self.assertFalse(own("/tmp/claude-bossy"))
        self.assertFalse(own("/tmp"))
        self.assertFalse(own(str(Path.home())))
        self.assertFalse(self.cs.delegator_owns("boss", {"dir": str(Path.home())}, str(Path.home())))

    def test_lock_held_means_no_write(self):
        lock = self.cfg.with_name(self.cfg.name + ".lock")
        lock.mkdir()
        self.cs.time.sleep = lambda s: None
        self.assertFalse(self.cs.trust_dir(str(self.boss_dir)))
        self.assertIsNone(self.trusted(self.boss_dir))
        self.assertTrue(lock.exists())  # someone else's: left alone

    def test_no_config_file_is_no_trouble(self):
        self.cfg.unlink()
        self.assertFalse(self.cs.trust_dir(str(self.boss_dir)))
        self.assertFalse(self.cfg.exists())

    def test_claude_json_location(self):
        # load() stubs claude_json: the real one, from a plain load
        import importlib.machinery, importlib.util
        from test_external_sessions import BIN
        loader = importlib.machinery.SourceFileLoader("cs_plain", str(BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        saved = os.environ.get("CLAUDE_CONFIG_DIR")
        try:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            (self.home / "config.json").write_text("{}")
            self.assertEqual(mod.claude_json(), Path.home() / ".claude.json")
            os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "cc")
            self.assertEqual(mod.claude_json(), self.root / "cc" / ".claude.json")
        finally:
            if saved is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = saved


class SpawnDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "state"
        self.home.mkdir()
        self.cs = load(self.home)
        (self.home / "registry.json").write_text(json.dumps({"focus": None, "workers": {}}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_dir_is_refused_and_nothing_made(self):
        missing = Path(self.tmp.name) / "nope"
        saved_argv, saved_stdin = sys.argv, sys.stdin
        sys.argv, sys.stdin = ["claudesec", "spawn", "w1", "--dir", str(missing)], io.StringIO("do it")
        try:
            with self.assertRaises(SystemExit) as e:
                self.cs.main()
        finally:
            sys.argv, sys.stdin = saved_argv, saved_stdin
        self.assertIn("no such directory", str(e.exception.code))
        self.assertFalse(missing.exists())
        self.assertNotIn("w1", self.cs.read_registry()[1])


if __name__ == "__main__":
    unittest.main()
