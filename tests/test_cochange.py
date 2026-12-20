"""cochange.py (AI-101): docs a change usually updates, from git history, with the sections to look at first."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from unblockd import cochange, knowledge as kn
from unblockd.store import Store

FILLER = "filler words keep this doc big enough\n" * 600  # ~23k bytes: over MIN_DOC

REF = ("# Reference\n\n"
       "## Server\n\n### Routes\nThe REST routes and the http handler.\n\n### Healthz\nThe health check.\n\n"
       "## Board\n\n### Claims\nClaim a ticket; heartbeat keeps the claim.\n\n### Notes\nNotes on tickets.\n\n"
       "## Claims\nDuplicate slug of the leaf above: never offered (path#claims opens the first one).\n\n"
       "## Appendix\n" + FILLER)


class Repo:
	def __init__(self, root: Path):
		self.root = root
		root.mkdir(parents=True, exist_ok=True)
		self.git("init", "-q")

	def git(self, *a):
		return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *a],
		                      cwd=self.root, check=True, capture_output=True, text=True).stdout

	def commit(self, files: dict, msg="c"):
		for k, v in files.items():
			p = self.root / k
			p.parent.mkdir(parents=True, exist_ok=True)
			p.write_bytes(v.encode())
		self.git("add", *files)
		self.git("commit", "-q", "-m", msg)


def history(r: Repo):
	"""a.py changed with docs/ref.md in 4 of 6 commits; b.py in 3 of 11 (under RATE); c.py in 2 of 2 (under MIN_CO); one commit
	over MAX_COMMIT_FILES ties them all and is left out."""
	n = iter(range(10_000))
	edit = lambda: REF + f"\nedit {next(n)}\n"
	r.commit({"docs/ref.md": edit(), "b.py": "0", "small.md": "# s\n"})
	for i in range(4):
		r.commit({"a.py": f"a{i}", "docs/ref.md": edit()})
	r.commit({"a.py": "a5"})
	r.commit({"a.py": "a6"})
	for i in range(2):
		r.commit({"b.py": f"b+{i}", "docs/ref.md": edit()})
	for i in range(8):
		r.commit({"b.py": f"b{i}"})
	for i in range(2):
		r.commit({"c.py": f"c{i}", "docs/ref.md": edit()})
	r.commit({**{f"gen/f{i}.py": "x" for i in range(cochange.MAX_COMMIT_FILES)}, "a.py": "big", "b.py": "big", "c.py": "big", "docs/ref.md": edit()})


class CoChangeTest(unittest.TestCase):
	def setUp(self):
		cochange._HEAD.clear()
		cochange._MODEL.clear()
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.r = Repo(Path(self.tmp.name) / "p")
		history(self.r)
		self.root = self.r.root.resolve()

	def test_model_keeps_pairs_over_the_rate_and_count_and_skips_huge_commits(self):
		m = cochange.build(self.root)
		self.assertEqual(m["big"].keys(), {"docs/ref.md"})  # small.md is under MIN_DOC
		self.assertEqual(m["pairs"], {"a.py": [("docs/ref.md", 4, 6)]})  # b.py: 3 of 11 < RATE; c.py: 2 < MIN_CO; small.md: 1
		self.assertEqual((m["n"]["b.py"], m["n"]["c.py"]), (11, 2))  # the huge commit counted nowhere
		self.assertNotIn("gen/f0.py", m["n"])
		self.assertIn("gen/f0.py", m["tracked"])

	def test_update_names_the_doc_with_its_rate_and_ranked_sections(self):
		t = {"title": "New REST route for the health check", "body": "Add a route to the http handler.", "touches": ["a.py"]}
		got = cochange.update(self.root, t)
		self.assertEqual(got, [{"path": "docs/ref.md", "why": "usually changes with a.py (4 of 6 commits)",
		                        "sections": ["docs/ref.md#routes", "docs/ref.md#healthz"]}])
		self.assertNotIn("must", json.dumps(got))

	def test_touches_globs_docs_in_touches_and_result_files(self):
		t = {"title": "x", "touches": ["small.md", "?.py"], "result": {"files": ["docs/ref.md", "gone.py"]}}
		got = cochange.update(self.root, t)
		self.assertEqual([(e["path"], e["why"]) for e in got], [("small.md", "in touches"), ("docs/ref.md", "in the result's files")])
		mine, res = cochange.files_of(t, cochange.model(self.root)["tracked"])
		self.assertEqual((sorted(mine), res), (["a.py", "b.py", "c.py", "small.md"], ["docs/ref.md"]))  # gone.py: not tracked
		self.assertEqual(len(cochange.files_of({"touches": ["gen"]}, cochange.model(self.root)["tracked"])[0]), cochange.MAX_COMMIT_FILES)  # a folder
		self.assertEqual(cochange.update(self.root, {"title": "x", "touches": ["nothing/here.py"]}), [])

	def test_sections_rank_leaf_headings_heading_words_twice_and_skip_duplicate_slugs(self):
		p = self.root / "docs" / "ref.md"
		self.assertEqual(cochange.sections(p, {"claims", "heartbeat"}), ["claims"])  # the first Claims (a leaf); the second shares its slug
		self.assertEqual(cochange.sections(p, {"rest", "http", "handler", "health", "check"}), ["routes", "healthz"])
		self.assertEqual(cochange.sections(p, {"nothing"}), [])
		self.assertEqual(cochange.sections(p, {"server", "routes"}), ["routes"])  # ## Server has sub-headings: not a leaf
		self.assertEqual(cochange.sections(self.root / "nope.md", {"x"}), [])
		ix = cochange._index("# D\n## Notes\nabout tickets\n## Other\nnotes and tickets here\n")
		self.assertEqual([x for x, _, _ in ix["secs"]], ["notes", "other"])  # # D has sub-headings: not a leaf
		d = Path(self.tmp.name) / "d.md"
		d.write_text("# D\n## Other\nnotes notes\n## Notes\nx\n", encoding="utf-8")
		self.assertEqual(cochange.sections(d, {"notes"}), ["notes", "other"])  # heading words count twice: in the heading beats twice in the body

	def test_no_git_or_no_commits_is_no_entries_not_an_error(self):
		bare = Path(self.tmp.name) / "bare"
		bare.mkdir()
		self.assertEqual(cochange.update(bare, {"title": "x", "touches": ["a.py"]}), [])
		Repo(Path(self.tmp.name) / "empty")
		self.assertEqual(cochange.update(Path(self.tmp.name) / "empty", {"title": "x", "touches": ["a.py"]}), [])
		self.assertEqual(cochange.update(None, {"title": "x"}), [])

	def test_context_has_update_pointers_without_text_and_reads_git_once_per_head(self):
		(self.root / "tickets").mkdir()
		(self.root / "tickets" / "unblockd.json").write_text(json.dumps({"id": "p"}), encoding="utf-8")
		s = Store(self.root / "tickets")
		tid = s.create({"title": "Claims heartbeat", "touches": ["a.py"]}, prefix="T")["id"]
		from unblockd import branches
		real, runs = branches.subprocess.run, []  # unblockd's own git runs (the test's commits are left out)
		with mock.patch.object(branches.subprocess, "run", lambda *a, **k: ("safe.directory=*" in a[0] and runs.append(a[0])) or real(*a, **k)):
			c = kn.context(s, tid)
			self.assertEqual(c["update"], [{"path": "docs/ref.md", "why": "usually changes with a.py (4 of 6 commits)", "sections": ["docs/ref.md#claims"]}])
			self.assertIn("usually updates", c["note"])
			self.assertNotIn("must", c["note"].rpartition("update:")[2])
			self.assertNotIn("content", c["update"][0])
			self.assertEqual(kn.read_doc(s, c["update"][0]["sections"][0])["content"].splitlines()[0], "### Claims")
			first = len(runs)
			self.assertEqual(first, 3)  # rev-parse, ls-tree, log
			kn.context(s, tid)
			self.assertEqual(len(runs), first)  # same HEAD within HEAD_TTL: no git at all
			self.r.commit({"a.py": "moved on"})
			cochange._HEAD.clear()  # HEAD_TTL passed
			kn.context(s, tid)
			self.assertEqual(len(runs), first + 3)  # HEAD moved: rebuilt once
			kn.context(s, tid)
			self.assertEqual(len(runs), first + 3)

	def test_a_database_board_gets_no_update(self):
		(self.root / "tickets").mkdir()
		s = Store(self.root / "tickets")
		tid = s.create({"title": "x", "touches": ["a.py"]}, prefix="T")["id"]
		with mock.patch.object(kn, "_mirrored", lambda store: True):
			self.assertEqual(kn.context(s, tid)["update"], [])


if __name__ == "__main__":
	unittest.main()
