"""Both worker constitutions tell a worker to keep long command output out of the conversation:
redirect it to a file and read only the key lines, since every line is billed as input again on
every later turn.

    python3 -m unittest discover -s tests
"""
import tempfile
import unittest
from pathlib import Path

from test_external_sessions import load


class WorkerOutputRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cs = load(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_both_worker_rules_warn_against_long_output(self):
        for f in ("worker.md", "worker-external.md"):
            text = (self.cs.PROMPTS / f).read_text()
            self.assertIn("长输出别进对话", text, f)
            self.assertIn("重定向到文件", text, f)
            self.assertIn("汇报只写结论和数字", text, f)

    def test_the_external_rules_mention_the_report_summary(self):
        text = (self.cs.PROMPTS / "worker-external.md").read_text()
        self.assertIn("4000", text)
        self.assertIn("摘要", text)


if __name__ == "__main__":
    unittest.main()
