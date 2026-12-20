"""scripts/docs_eval.py: the replay score of what a claim sends against what workers opened."""
import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from unblockd.store import Store

REPO = Path(__file__).resolve().parent.parent
AGENTS = "rules " * 20 + "\nMore in docs/b.md; one note per component: docs/arch/<component>.md\n"
BIG = "# Big\n\n## One\none\n\n## Two\ntwo\n\n### Two deep\ndeep\n\n## Three\nthree\n\n## Four\nfour\n"


def _load():
	spec = importlib.util.spec_from_file_location("docs_eval", REPO / "scripts" / "docs_eval.py")
	m = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(m)
	return m


class DocsEvalTest(unittest.TestCase):
	def setUp(self):
		self.ev = _load()
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		repo = self.repo = Path(self.tmp.name) / "p"
		(repo / "docs" / "arch").mkdir(parents=True)
		files = {"CLAUDE.md": "# p\n\n@AGENTS.md\n", "AGENTS.md": AGENTS, "docs/a.md": "# A\nalpha\n", "docs/b.md": "# B\nbeta\n",
		         "docs/arch/x.md": "# X\n", "docs/big.md": BIG}
		for k, v in files.items():
			(repo / k).write_bytes(v.encode())  # LF on every OS: resent counts characters
		(repo / "scratch.md").write_text("not tracked\n", encoding="utf-8")
		subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
		subprocess.run(["git", "add", *files], cwd=repo, check=True)
		(repo / "tickets").mkdir()
		(repo / "tickets" / "unblockd.json").write_text(json.dumps({"docs": ["AGENTS.md"], "docs_by_tag": {"a": ["docs/a.md"]}}), encoding="utf-8")
		self.s = Store(repo / "tickets")
		self.s.create({"title": "one", "tags": ["a"]}, prefix="T")
		self.s.create({"title": "two", "docs": ["docs/big.md#two"]}, prefix="T")

	def test_older_truth_shape_scores_consult_recall_and_resent_budget(self):
		claims = [{"ticket": "T-1", "read": ["docs/a.md", "docs/b.md", "scratch.md"], "bash": ["AGENTS.md"], "grep": ["docs/b.md"]},
		          {"ticket": "GONE-1", "read": ["docs/a.md"]}]
		r = self.ev.score(self.s, claims, self.repo)
		self.assertEqual((r["claims"], r["tickets_gone"]), (1, 1))
		self.assertEqual(r["preloaded"], ["AGENTS.md", "CLAUDE.md"])
		# a.md sent with text, AGENTS.md preloaded, b.md only named by AGENTS.md (indexed); scratch.md is not tracked; b.md is read, not grep-only
		c = r["recall"]["all"]["consult"]
		self.assertEqual((c["needed"], c["full"], c["listed"], c["indexed"]), (3, 2, 2, 3))
		self.assertEqual(r["recall"]["all"]["edit"]["needed"], 0)
		self.assertEqual(r["recall"]["all"]["grep_only"]["needed"], 0)
		self.assertEqual(r["top_misses"], {"docs/b.md": {"edit": 0, "consult": 1}})
		self.assertEqual(r["cost"]["resent_mean"], len(AGENTS))  # AGENTS.md inlined although the harness already loads it

	def test_edit_consult_indexed_windows_and_cost(self):
		claims = [
			{"ticket": "T-1", "ended_by": "complete/release", "needs": [
				{"path": "docs/a.md", "how": "read", "kind": "edit"},
				{"path": "docs/arch/x.md", "how": "bash", "kind": "consult"},  # named by the <component> template only
				{"path": "docs/b.md", "how": "grep", "kind": "consult"}]},
			{"ticket": "T-2", "ended_by": "next claim", "needs": [{"path": "docs/big.md", "how": "read", "kind": "consult"}]},
			{"ticket": "T-1", "ended_by": "transcript end", "needs": []}]
		r = self.ev.score(self.s, claims, self.repo)
		self.assertEqual(r["windows"], {"complete/release": 1, "next claim": 1, "transcript end": 1})
		self.assertEqual(r["indexed_docs"], 2)  # docs/b.md by name, docs/arch/x.md by the template
		a = r["recall"]["all"]
		self.assertEqual((a["edit"]["needed"], a["edit"]["full"]), (1, 1))
		self.assertEqual((a["consult"]["needed"], a["consult"]["full"], a["consult"]["listed"], a["consult"]["indexed"]), (2, 1, 1, 2))
		self.assertEqual((a["grep_only"]["needed"], a["grep_only"]["full"], a["grep_only"]["indexed"]), (1, 0, 1))
		self.assertEqual(r["recall"]["without_next_claim"]["consult"]["needed"], 1)  # the orchestrator-shaped window is left out
		cost = r["cost"]
		self.assertEqual(cost["zero_need_claims"], 1)
		chars = sum(x["chars"] for x in r["rows"])
		self.assertEqual(cost["chars_mean"], round(chars / 3))
		self.assertEqual(cost["chars_per_covered_need"], round(chars / 2))  # a.md and big.md#two; AGENTS.md is preloaded, not added

	def test_sections_score_hits_against_a_seeded_random_control(self):
		claims = [{"ticket": "T-2", "needs": [{"path": "docs/big.md", "how": "read", "kind": "consult", "sections": ["two-deep"]}]},
		          {"ticket": "T-2", "needs": [{"path": "docs/big.md", "how": "bash", "kind": "edit", "sections": ["three", "gone-heading"]}]},
		          {"ticket": "T-1", "needs": [{"path": "docs/big.md", "how": "bash", "kind": "edit", "sections": ["one"]}]}]
		r = self.ev.score(self.s, claims, self.repo, seed=3)
		s = r["sections"]
		# T-2 sends big.md#two (its ### Two deep included); three is not in it; T-1 sends no section of big.md
		self.assertEqual({k: v for k, v in s["consult"].items() if k != "random_hit"},
		                 {"needs_with_truth": 1, "doc_sent_whole": 0, "outline_holds_it": 0, "with_section_entries": 1, "hit_full": 1, "hit_listed": 1})
		self.assertEqual((s["edit"]["needs_with_truth"], s["edit"]["with_section_entries"], s["edit"]["hit_full"], s["edit"]["hit_listed"]), (2, 1, 0, 0))
		# one random heading of five (One, Two, Two deep, Three, Four): Two holds two-deep too, so 2 in 5 hit; Three alone 1 in 5
		self.assertAlmostEqual(s["consult"]["random_hit"], 0.4, delta=0.1)
		self.assertAlmostEqual(s["edit"]["random_hit"], 0.2, delta=0.1)
		again = self.ev.score(self.s, claims, self.repo, seed=3)["sections"]
		self.assertEqual(again, s)  # seeded: the control is the same every run

	def test_preloaded_follows_imports_up_to_the_hop_limit(self):
		d = Path(self.tmp.name) / "hops"
		(d / "docs").mkdir(parents=True)
		(d / "CLAUDE.md").write_text("@AGENTS.md\nnot an import: `@docs/x.md`, mail a@b.c\n", encoding="utf-8")
		(d / "AGENTS.md").write_text("see @docs/c.md\n", encoding="utf-8")
		(d / "docs" / "c.md").write_text("@d.md\n", encoding="utf-8")  # relative to the importing file
		(d / "docs" / "d.md").write_text("end\n", encoding="utf-8")
		(d / "docs" / "x.md").write_text("x\n", encoding="utf-8")
		self.assertEqual(sorted(self.ev.preloaded(d)), ["AGENTS.md", "CLAUDE.md", "docs/c.md", "docs/d.md"])
		self.assertEqual(sorted(self.ev.preloaded(d, hops=2)), ["AGENTS.md", "CLAUDE.md", "docs/c.md"])


if __name__ == "__main__":
	unittest.main()
