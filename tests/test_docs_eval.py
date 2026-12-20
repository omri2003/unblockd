"""scripts/docs_eval.py: the replay score of what a claim sends against what workers opened."""
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from unblockd.store import Store

REPO = Path(__file__).resolve().parent.parent


def _load():
	spec = importlib.util.spec_from_file_location("docs_eval", REPO / "scripts" / "docs_eval.py")
	m = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(m)
	return m


class DocsEvalTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		repo = self.repo = Path(self.tmp.name) / "p"
		(repo / "docs").mkdir(parents=True)
		(repo / "CLAUDE.md").write_text("# p\n\n@AGENTS.md\n", encoding="utf-8")
		(repo / "AGENTS.md").write_text("rules " * 20, encoding="utf-8")
		(repo / "docs" / "a.md").write_text("# A\nalpha\n", encoding="utf-8")
		(repo / "docs" / "b.md").write_text("# B\nbeta\n", encoding="utf-8")
		(repo / "scratch.md").write_text("not tracked\n", encoding="utf-8")
		subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
		subprocess.run(["git", "add", "CLAUDE.md", "AGENTS.md", "docs"], cwd=repo, check=True)
		(repo / "tickets").mkdir()
		(repo / "tickets" / "unblockd.json").write_text(json.dumps({"docs": ["AGENTS.md"], "docs_by_tag": {"a": ["docs/a.md"]}}), encoding="utf-8")
		self.s = Store(repo / "tickets")
		self.s.create({"title": "one", "tags": ["a"]}, prefix="T")

	def test_scores_recall_and_resent_budget(self):
		ev = _load()
		claims = [{"ticket": "T-1", "read": ["docs/a.md", "docs/b.md", "scratch.md"], "bash": ["AGENTS.md"], "grep": ["docs/b.md"]},
		          {"ticket": "GONE-1", "read": ["docs/a.md"]}]
		r = ev.score(self.s, claims, self.repo)
		self.assertEqual((r["claims"], r["tickets_gone"]), (1, 1))
		self.assertEqual(r["preloaded"], ["AGENTS.md", "CLAUDE.md"])
		# a.md sent with text, AGENTS.md preloaded, b.md missed; scratch.md is not tracked, so not a doc; b.md is strong, not weak
		self.assertEqual(r["strong_full"], {"needed": 3, "covered": 2, "recall": 0.667})
		self.assertEqual(r["weak_full"]["needed"], 0)
		self.assertEqual(r["top_misses"], [("docs/b.md", 1)])
		self.assertEqual(r["resent_mean"], len("rules " * 20))  # AGENTS.md inlined although the harness already loads it


if __name__ == "__main__":
	unittest.main()
