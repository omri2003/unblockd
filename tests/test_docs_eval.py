"""scripts/docs_eval.py: the replay score of what a claim sends against what workers opened."""
import contextlib
import importlib.util
import io
import json
import random
import subprocess
import tempfile
import unittest
from pathlib import Path

from unblockd.errors import TicketError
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
		self.assertEqual(r["needs_untracked"], {"strong": 1, "grep_only": 0})  # scratch.md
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
		# big.md: only its #two section is sent and nothing says which part was needed: partial, not full
		self.assertEqual((a["consult"]["needed"], a["consult"]["full"], a["consult"]["partial"], a["consult"]["listed"], a["consult"]["indexed"]), (2, 0, 1, 1, 2))
		self.assertEqual((a["grep_only"]["needed"], a["grep_only"]["full"], a["grep_only"]["indexed"]), (1, 0, 1))
		self.assertEqual(r["recall"]["without_next_claim"]["consult"]["needed"], 1)  # the orchestrator-shaped window is left out
		cost = r["cost"]
		self.assertEqual(cost["zero_need_claims"], 1)
		chars = sum(x["chars"] for x in r["rows"])
		self.assertEqual(cost["chars_mean"], round(chars / 3))
		self.assertEqual(cost["chars_per_covered_need"], round(chars))  # a.md only: big.md#two is partial, AGENTS.md preloaded
		self.assertEqual(cost["preloaded_chars"], len("# p\n\n@AGENTS.md\n") + len(AGENTS))
		self.assertEqual(cost["chars_mean_incl_preloaded"], cost["chars_mean"] + cost["preloaded_chars"])
		self.assertEqual([x["board"] for x in r["rows"]], ["now"] * 3)
		self.assertNotIn("at_claim", r["recall"])
		lo, hi = a["edit"]["ci95"]["full"]
		self.assertEqual((lo, hi), (1.0, 1.0))  # one need, always hit
		lo, hi = a["consult"]["ci95"]["listed"]
		self.assertTrue(0 <= lo <= a["consult"]["recall"]["listed"] <= hi <= 1)

	def test_sections_score_hits_against_a_seeded_random_control(self):
		claims = [{"ticket": "T-2", "needs": [{"path": "docs/big.md", "how": "read", "kind": "consult", "sections": ["two-deep"]}]},
		          {"ticket": "T-2", "needs": [{"path": "docs/big.md", "how": "bash", "kind": "edit", "sections": ["three", "gone-heading"]}]},
		          {"ticket": "T-1", "needs": [{"path": "docs/big.md", "how": "bash", "kind": "edit", "sections": ["one"]}]}]
		r = self.ev.score(self.s, claims, self.repo, seed=3)
		s = r["sections"]
		# T-2 sends big.md#two (its ### Two deep included); three is not in it; T-1 sends no section of big.md
		self.assertEqual({k: v for k, v in s["consult"].items() if not k.startswith("random")},
		                 {"needs_with_truth": 1, "doc_sent_whole": 0, "outline_holds_it": 0, "with_section_entries": 1, "hit_full": 1, "hit_listed": 1})
		self.assertEqual((s["edit"]["needs_with_truth"], s["edit"]["with_section_entries"], s["edit"]["hit_full"], s["edit"]["hit_listed"]), (2, 1, 0, 0))
		# one random heading of five (One, Two, Two deep, Three, Four): Two holds two-deep too, so 2 in 5 hit; Three alone 1 in 5
		self.assertAlmostEqual(s["consult"]["random_hit"], 0.4, delta=0.1)
		self.assertAlmostEqual(s["edit"]["random_hit"], 0.2, delta=0.1)
		# headings up to the 31 chars of ## Two (One 12, Two 31, Two deep 19, Three 16, Four 13; at least one): 7 in 15 hold
		# two-deep, 11 in 30 hold three (exact over every order)
		self.assertAlmostEqual(s["consult"]["random_chars_hit"], 7 / 15, delta=0.1)
		self.assertAlmostEqual(s["edit"]["random_chars_hit"], 11 / 30, delta=0.1)
		self.assertEqual(s["grep_only"]["needs_with_truth"], 0)
		# doc level: the sent section holds the truth -> full; it misses -> partial; T-1 names no part of big.md -> miss
		self.assertEqual([x["needs"][0]["got"] for x in r["rows"]], ["full", "partial", "miss"])
		again = self.ev.score(self.s, claims, self.repo, seed=3)["sections"]
		self.assertEqual(again, s)  # seeded: the control is the same every run

	def test_update_entries_count_as_listed_and_their_anchors_as_sections(self):
		from unittest import mock
		from unblockd import cochange
		up = [{"path": "docs/big.md", "why": "often changes with x.py (3 of 4 commits)", "sections": ["docs/big.md#three", "docs/big.md#four"]}]
		claims = [{"ticket": "T-1", "needs": [{"path": "docs/big.md", "how": "written", "kind": "edit", "sections": ["three"]},
		                                      {"path": "docs/b.md", "how": "read", "kind": "edit", "sections": []}]}]
		with mock.patch.object(cochange, "update", lambda root, t: [dict(u) for u in up]):
			r = self.ev.score(self.s, claims, self.repo, seed=1)
		e = r["recall"]["all"]["edit"]
		self.assertEqual((e["needed"], e["full"], e["listed"]), (2, 0, 1))  # big.md named by update (no text); b.md only indexed
		s = r["sections"]["edit"]
		self.assertEqual((s["with_section_entries"], s["hit_full"], s["hit_listed"]), (1, 0, 1))  # anchors: listed, never full
		self.assertAlmostEqual(s["random_hit"], 0.4, delta=0.15)  # 2 random headings of 5
		self.assertEqual(r["cost"]["update_chars_mean"], len(json.dumps(up)))
		self.assertEqual(r["cost"]["chars_mean"], r["rows"][0]["chars"])  # pointers are not inlined text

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

	def test_preloaded_is_breadth_first_skips_fenced_code_and_reads_the_local_file(self):
		d = Path(self.tmp.name) / "bfs"
		d.mkdir()
		# x.md is one hop away and also at the end of a four-hop chain: reached deepest first, its import y.md was lost
		files = {"CLAUDE.md": "@x.md\n@l1.md\n```\n@fenced.md\n```\n", "l1.md": "@l2.md", "l2.md": "@l3.md", "l3.md": "@x.md",
		         "x.md": "@y.md", "y.md": "y", "fenced.md": "no", "CLAUDE.local.md": "<!-- note -->\nmine\n"}
		for k, v in files.items():
			(d / k).write_text(v, encoding="utf-8")
		pre = self.ev.preloaded(d)
		self.assertEqual(sorted(pre), ["CLAUDE.local.md", "CLAUDE.md", "l1.md", "l2.md", "l3.md", "x.md", "y.md"])
		self.assertEqual(pre["CLAUDE.local.md"], "mine\n")  # block-level HTML comments are stripped, as Claude Code does

	def test_grep_only_section_needs_are_their_own_class(self):
		claims = [{"ticket": "T-2", "needs": [{"path": "docs/big.md", "how": "grep", "kind": "consult", "sections": ["two-deep"]}]}]
		s = self.ev.score(self.s, claims, self.repo)["sections"]
		self.assertEqual((s["consult"]["needs_with_truth"], s["grep_only"]["needs_with_truth"], s["grep_only"]["hit_full"]), (0, 1, 1))

	def test_an_unresolvable_anchor_hits_nothing_and_duplicate_slugs_count_at_each_heading(self):
		(self.repo / "docs" / "dup.md").write_bytes(b"# D\n\n## A\n### Notes\na\n\n## B\n### Notes\nb\n")
		sec, rnd = self.ev.Sections(self.repo), random.Random(0)
		self.assertIsNone(sec.span("docs/big.md", "nope"))
		truth = sec.lines("docs/big.md", ["two-deep"])
		x = self.ev._section_score({"docs": [{"path": "docs/big.md#nope", "content": "x"}]}, "docs/big.md", truth, sec, rnd, 50)
		self.assertEqual((x["entries"], x["full"], x["listed"], "random_chars" in x), (1, False, False, False))
		notes = sec.lines("docs/dup.md", ["notes"])
		self.assertEqual(len(notes), 2)  # the truth can't tell the two Notes apart: both count
		for anchor in ("a", "b"):
			x = self.ev._section_score({"docs": [{"path": f"docs/dup.md#{anchor}", "content": "x"}]}, "docs/dup.md", notes, sec, rnd, 10)
			self.assertTrue(x["full"], anchor)
		self.assertEqual(sec.span("docs/dup.md", "notes"), (3, 6))  # context() cuts the FIRST Notes for #notes

	def test_bootstrap_resamples_tickets_not_needs_and_is_seeded(self):
		"""ci95 resamples tickets (a ticket's needs move together): 2 tickets of 10 needs, one all hit, one all missed, spans
		[0, 1]; the same 20 outcomes as 20 one-need tickets (what need-level resampling would see) give a narrow interval."""
		need = lambda got: {"how": "read", "kind": "consult", "got": got}
		clustered = [{"ticket": "A", "needs": [need("full")] * 10}, {"ticket": "B", "needs": [need(None)] * 10}]
		flat = [{"ticket": f"T{i}", "needs": [need("full" if i < 10 else None)]} for i in range(20)]
		c, f = self.ev._recall(clustered, seed=3)["consult"], self.ev._recall(flat, seed=3)["consult"]
		self.assertEqual((c["recall"]["full"], f["recall"]["full"]), (0.5, 0.5))
		self.assertEqual(c["ci95"]["full"], [0.0, 1.0])
		lo, hi = f["ci95"]["full"]
		self.assertTrue(0.2 <= lo < 0.5 < hi <= 0.8, (lo, hi))
		self.assertEqual(self.ev._recall(flat, seed=3)["consult"]["ci95"], f["ci95"])  # same seed, same interval
		self.assertEqual(self.ev._recall(clustered, seed=3)["consult"]["ci95"], c["ci95"])

	def test_tracked_keeps_paths_with_spaces_and_non_ascii_names(self):
		for rel in ("docs/my notes.md", "docs/caf\u00e9.md"):
			(self.repo / rel).write_text("# x\n", encoding="utf-8")
		subprocess.run(["git", "add", "docs"], cwd=self.repo, check=True)
		got = self.ev.tracked(self.repo)
		self.assertTrue({"docs/my notes.md", "docs/caf\u00e9.md", "AGENTS.md", "docs/a.md"} <= got, got)
		self.assertNotIn("scratch.md", got)
		self.assertNotIn("docs/my", got)

	def test_skill_paths_are_checked_against_the_real_board_folder_name(self):
		(self.repo / "tickets" / "s.md").write_text("# s\n", encoding="utf-8")  # a doc in a folder that is NOT the board here
		board = self.repo / "board"
		board.mkdir()
		for t in self.repo.joinpath("tickets").glob("T-*.json"):
			(board / t.name).write_bytes(t.read_bytes())
		(board / "s.md").write_text("# s\n", encoding="utf-8")
		cfg = lambda p: (board / "unblockd.json").write_text(json.dumps({"skills": {"s": {"path": p}}}), encoding="utf-8")
		cfg("tickets/s.md")
		s = self.ev.open_copy(board, Path(self.tmp.name) / "c1", self.repo)
		self.assertEqual(Path(s.backend.dir).name, "board")
		cfg("board/s.md")  # inside the board folder, which tickets can write to
		with self.assertRaisesRegex(TicketError, "inside the tickets folder"):
			self.ev.open_copy(board, Path(self.tmp.name) / "c2", self.repo)

	def test_boards_at_tags_rows_and_restores_check_caps_when_the_store_fails(self):
		from unblockd import store as store_mod
		from unblockd.errors import TicketError
		br = Path(self.tmp.name) / "board"
		br.mkdir()
		for t in self.repo.joinpath("tickets").glob("*.json"):
			(br / t.name).write_bytes(t.read_bytes())
		git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=br, check=True, capture_output=True)
		git("init", "-q")
		git("add", ".")
		git("commit", "-q", "-m", "board")
		sf = self.ev.boards_at(br, self.s, Path(self.tmp.name) / "at", root=self.repo)
		r = self.ev.score(self.s, [{"ticket": "T-1", "ts": "2090-01-01T00:00:00Z", "needs": [{"path": "docs/a.md", "how": "read"}]},
		                           {"ticket": "T-1", "needs": [{"path": "docs/a.md", "how": "read"}]}], self.repo, store_for=sf)
		self.assertEqual([x["board"] for x in r["rows"]], ["at_claim", "now"])
		self.assertEqual(r["recall"]["at_claim"]["consult"]["needed"], 1)
		self.assertEqual(sf.stats, {"at_claim": 1, "fallback_now": 1, "config_refused": 0})
		(br / "unblockd.json").write_text(json.dumps({"session_tickets": -1}), encoding="utf-8")
		git("add", ".")
		git("commit", "-q", "-m", "bad config")
		check = store_mod._check_caps
		sf = self.ev.boards_at(br, self.s, Path(self.tmp.name) / "at2", root=self.repo)
		# a historic config today's rules refuse: replayed on the board as it is now, counted, never the end of the replay
		self.assertEqual(sf({"ticket": "T-1", "ts": "2090-01-01T00:00:00Z"}), (self.s, "now"))
		self.assertEqual(sf({"ticket": "T-2", "ts": "2090-01-02T00:00:00Z"}), (self.s, "now"))  # same commit: not re-opened
		self.assertEqual(sf.stats, {"at_claim": 0, "fallback_now": 0, "config_refused": 2})
		self.assertIs(store_mod._check_caps, check)

	def test_main_replays_a_copy_never_a_linked_worktree_board_in_place(self):
		git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.repo, check=True, capture_output=True)
		git("commit", "-q", "-m", "docs")
		wt = Path(self.tmp.name) / "wt"
		git("worktree", "add", "-q", str(wt))
		(wt / "tickets").mkdir()
		for t in self.repo.joinpath("tickets").glob("*.json"):
			(wt / "tickets" / t.name).write_bytes(t.read_bytes())
		main_rt = self.repo / "tickets" / ".unblockd"
		stamp = lambda: sorted((f.name, f.stat().st_size, f.stat().st_mtime_ns) for f in main_rt.iterdir()) if main_rt.is_dir() else None
		before = stamp()
		with self.assertRaises(SystemExit) as e:  # opened in place, its runtime would be the main checkout's
			self.ev.open_board(wt / "tickets", self.repo)
		self.assertIn("linked git worktree", str(e.exception))
		out = Path(self.tmp.name) / "copy"
		s = self.ev.open_copy(wt / "tickets", out, self.repo)
		self.assertTrue(Path(s.rt).resolve().is_relative_to(out.resolve()))
		self.assertEqual(s.backend.project_root(), self.repo)
		truth = Path(self.tmp.name) / "truth.json"
		truth.write_text(json.dumps({"claims": [{"ticket": "T-1", "needs": [{"path": "README.md", "how": "read"}]}]}), encoding="utf-8")
		buf = io.StringIO()
		with contextlib.redirect_stdout(buf):
			self.assertEqual(self.ev.main(["--dir", str(wt / "tickets"), "--truth", str(truth), "--repo", str(self.repo)]), 0)
		self.assertEqual(json.loads(buf.getvalue())["claims"], 1)
		self.assertEqual(stamp(), before)
		self.assertFalse((wt / "tickets" / ".unblockd").exists())
		with self.assertRaises(SystemExit) as e:  # a board of another repo scored against this repo's docs: refused
			self.ev.main(["--dir", str(wt / "tickets"), "--truth", str(truth)])
		self.assertIn("--repo", str(e.exception))

	def test_a_nested_board_keeps_its_path_in_the_repo(self):
		board = self.repo / "sub" / "tickets"  # like example/tickets: not directly under the repo
		board.mkdir(parents=True)
		for t in self.repo.joinpath("tickets").glob("T-*.json"):
			(board / t.name).write_bytes(t.read_bytes())
		(self.repo / "sub" / "s.md").write_text("# s\n", encoding="utf-8")  # the board's project is sub/, as Store sees it in place
		(board / "unblockd.json").write_text(json.dumps({"skills": {"s": {"path": "s.md"}}}), encoding="utf-8")
		truth = Path(self.tmp.name) / "truth.json"
		truth.write_text(json.dumps({"claims": [{"ticket": "T-1", "needs": [{"path": "docs/a.md", "how": "read"}]}]}), encoding="utf-8")
		buf = io.StringIO()  # named sub/tickets, s.md is found in sub/ (a bare "tickets" looked for <repo>/s.md and refused the config)
		with contextlib.redirect_stdout(buf):
			self.assertEqual(self.ev.main(["--dir", str(board), "--truth", str(truth), "--repo", str(self.repo)]), 0)
		self.assertEqual(json.loads(buf.getvalue())["claims"], 1)
		with self.assertRaisesRegex(TicketError, "not a text file"):
			self.ev.open_copy(board, Path(self.tmp.name) / "c0", self.repo)  # the old bare name
		s = self.ev.open_copy(board, Path(self.tmp.name) / "c", self.repo, "sub/tickets")
		self.assertEqual(Path(s.backend.dir).resolve(), (Path(self.tmp.name) / "c" / "sub" / "tickets").resolve())
		# a nested board of THIS repo (example/tickets) is inside it: replayed, not refused
		buf = io.StringIO()
		with contextlib.redirect_stdout(buf):
			self.assertEqual(self.ev.main(["--dir", str(REPO / "example" / "tickets"), "--truth", str(truth)]), 0)
		self.assertIn("claims", json.loads(buf.getvalue()))
		with self.assertRaises(SystemExit) as e:
			self.ev.main(["--dir", str(self.repo / "tickets"), "--truth", str(truth)])
		self.assertIn("is not inside", str(e.exception))


if __name__ == "__main__":
	unittest.main()
