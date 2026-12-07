"""Workers and the secretary read and write their own auto memory without a prompt: where the
memory dir's path runs through a symlink, its resolved path is named as the memory dir.

    python3 -m unittest discover -s tests
"""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load


def mangle(path):
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


class MemorySettings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.cs = load(self.root / "state")
        self.config = self.root / "config"
        self.config.mkdir()
        self.saved_env = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.config)

    def tearDown(self):
        if self.saved_env is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = self.saved_env
        self.tmp.cleanup()

    def link_projects(self):
        """This machine's layout: <config>/projects is a link to another config dir's projects."""
        real = self.root / "dot-claude" / "projects"
        real.mkdir(parents=True)
        (self.config / "projects").symlink_to(real)
        return real

    def dir(self, *parts):
        d = self.root.joinpath(*parts)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_no_link_no_setting(self):
        (self.config / "projects").mkdir()
        self.assertEqual(self.cs.memory_settings(self.dir("proj")), {})

    def test_through_a_link_the_resolved_dir(self):
        real = self.link_projects()
        cwd = self.dir("proj")
        self.assertEqual(self.cs.memory_settings(cwd),
                         {"autoMemoryDirectory": str(real / mangle(cwd) / "memory")})

    def test_a_linked_config_dir(self):
        (self.config / "projects").mkdir()
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "link")
        (self.root / "link").symlink_to(self.config)
        cwd = self.dir("proj")
        self.assertEqual(self.cs.memory_settings(cwd),
                         {"autoMemoryDirectory": str(self.config / "projects" / mangle(cwd) / "memory")})

    def test_worktrees_and_subdirectories_use_the_main_checkout(self):
        real = self.link_projects()
        repo = self.dir("repo")
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
        git("init", "-q")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        git("worktree", "add", "-q", str(repo / ".claude" / "worktrees" / "wt"))
        want = {"autoMemoryDirectory": str(real / mangle(repo) / "memory")}
        for cwd in (repo, self.dir("repo", "sub"), repo / ".claude" / "worktrees" / "wt"):
            self.assertEqual(self.cs.memory_settings(cwd), want, cwd)

    def test_left_alone_where_it_cant_be_worked_out(self):
        self.link_projects()
        bare = self.dir("bare.git")
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        self.assertEqual(self.cs.memory_settings(bare), {})
        self.assertEqual(self.cs.memory_settings(self.dir("x" * 210)), {})  # Claude Code hashes long names

    def test_worker_settings(self):
        real = self.link_projects()
        cwd = self.dir("proj")
        cfg = {"secretary_name": "secretary"}
        settings = lambda d: json.loads((d / "settings.json").read_text())
        s = settings(self.cs.prepare_worker("w", cfg, "hi", cwd))
        self.assertEqual(s["autoMemoryDirectory"], str(real / mangle(cwd) / "memory"))
        self.assertIn("SessionStart", s["hooks"])
        # the review worker works on the secretary's memory instead of its own
        s = settings(self.cs.prepare_worker("r", cfg, "hi", cwd, memory="/elsewhere/memory"))
        self.assertEqual(s["autoMemoryDirectory"], "/elsewhere/memory")

    def test_secretary_memory_by_the_resolved_home(self):
        real = self.dir("data", "state")
        (self.root / "home").symlink_to(self.root / "data")
        cs = load(self.root / "home" / "state")
        self.assertEqual(cs.secretary_memory_dir(), self.config / "projects" / mangle(real) / "memory")

    def test_the_prompt_names_the_resolved_memory_dir(self):
        """The model reads and writes memory with file tools: they expand neither $VARS nor ~, and
        Claude Code's no-prompt exemption for its auto memory goes by the path asked for, so the
        prompt has to carry the plain resolved path, per engine."""
        self.dir("state")
        (self.config / "projects").mkdir()
        for agent in ("claude", "agy"):
            text = self.cs.secretary_prompt(agent=agent).read_text()
            self.assertNotIn("{{MEMORY}}", text, agent)
            self.assertNotIn("$CLAUDESEC_HOME", text, agent)
            self.assertNotIn("~/.claudesec/memory", text, agent)
            self.assertIn(str(self.cs.secretary_memory_dir(agent).resolve()), text, agent)

    def test_the_prompt_resolves_a_linked_memory_dir(self):
        real = self.link_projects()
        home = self.dir("state")
        (home / "memory").mkdir()
        linked = real / mangle(home.resolve()) / "memory"
        linked.parent.mkdir(parents=True)
        linked.symlink_to(home / "memory")
        text = self.cs.secretary_prompt(agent="claude").read_text()
        self.assertIn(str((home / "memory").resolve()), text)
        self.assertNotIn(str(linked), text)

    def test_the_prompt_matches_the_setting_the_secretary_runs_with(self):
        """The path the model is told and the autoMemoryDirectory Claude Code asks nothing about
        are the same string, or the exemption lapses and every memory write asks the user."""
        self.link_projects()
        self.dir("state")
        text = self.cs.secretary_prompt(agent="claude").read_text()
        self.assertIn(self.cs.memory_settings(self.cs.HOME)["autoMemoryDirectory"], text)
        self.assertEqual(self.cs.secretary_memory_dir("claude").resolve(),
                         Path(self.cs.memory_settings(self.cs.HOME)["autoMemoryDirectory"]))

    def test_a_custom_home_is_what_the_prompt_carries(self):
        home = self.dir("custom")
        (self.config / "projects").mkdir()
        saved = os.environ.get("CLAUDESEC_HOME")
        cs = load(home)
        try:
            text = cs.secretary_prompt(agent="claude").read_text()
            self.assertIn(str(cs.secretary_memory_dir("claude").resolve()), text)
            self.assertNotIn("$CLAUDESEC_HOME", text)
        finally:
            if saved is not None:
                os.environ["CLAUDESEC_HOME"] = saved

    def test_secretary_env_names_the_home(self):
        """Claudesec started without CLAUDESEC_HOME still hands one to the secretary."""
        saved = os.environ.pop("CLAUDESEC_HOME", None)
        try:
            env = self.cs.secretary_env()
        finally:
            if saved is not None:
                os.environ["CLAUDESEC_HOME"] = saved
        self.assertEqual(env["CLAUDESEC_HOME"], str(self.cs.HOME))
        self.assertEqual(env["CLAUDE_CODE_DISABLE_AGENT_VIEW"], "1")


if __name__ == "__main__":
    unittest.main()
