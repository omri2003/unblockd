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
PAD = "a small doc, over MIN_MD\n" * 50  # ~1.2k bytes: a doc, not a big one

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
	r.commit({"docs/ref.md": edit(), "b.py": "0", "small.md": "# s\n" + PAD, "tiny.md": "# t\n"})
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
		self.assertEqual(m["docs"].keys(), {"docs/ref.md", "small.md"})  # tiny.md is under MIN_MD
		self.assertEqual(m["pairs"], {"a.py": [("docs/ref.md", 4, 6)]})  # b.py: 3 of 11 < RATE; c.py: 2 < MIN_CO; small.md: 1
		self.assertEqual((m["n"]["b.py"], m["n"]["c.py"]), (11, 2))  # the huge commit counted nowhere
		self.assertNotIn("gen/f0.py", m["n"])
		self.assertIn("gen/f0.py", m["tracked"])

	def test_update_names_the_doc_with_its_rate_and_ranked_sections(self):
		t = {"title": "New REST route for the health check", "body": "Add a route to the http handler.", "touches": ["a.py"]}
		got = cochange.update(self.root, t)
		self.assertEqual(got, [{"path": "docs/ref.md", "why": "often changes with a.py (4 of 6 commits)",
		                        "sections": ["docs/ref.md#routes", "docs/ref.md#healthz"], "trust": "trusted"}])
		self.assertNotIn("must", json.dumps(got))

	def test_touches_globs_docs_in_touches_and_result_files(self):
		t = {"title": "x", "touches": ["small.md", "?.py"], "result": {"files": ["docs/ref.md", "gone.py"]}}
		self.assertEqual(cochange.UPDATE_MAX, 1)
		self.assertEqual([e["path"] for e in cochange.update(self.root, t)], ["small.md"])  # one slot: the doc named exactly
		with mock.patch.object(cochange, "UPDATE_MAX", 5):
			got = cochange.update(self.root, t)
		self.assertEqual([(e["path"], e["why"]) for e in got], [("small.md", "in touches"), ("docs/ref.md", "in the result's files")])
		m = cochange.model(self.root)
		mine, res = cochange.files_of(t, m)
		self.assertEqual((sorted(mine), res), (["a.py", "b.py", "c.py", "small.md"], ["docs/ref.md"]))  # gone.py: not tracked
		self.assertEqual(len(cochange.files_of({"touches": ["gen"]}, m)[0]), cochange.MAX_COMMIT_FILES)  # a folder
		self.assertEqual(cochange.files_of({"touches": ["./gen/", "GEN", "ge", "gen/f1.py"]}, m)[0][:2], ["gen/f0.py", "gen/f1.py"])  # case-sensitive, whole names
		self.assertEqual(cochange.files_of({"touches": ["A.py", "*.PY"]}, m)[0], [])
		self.assertEqual(cochange.update(self.root, {"title": "x", "touches": ["nothing/here.py"]}), [])

	def test_a_ticket_without_touches_uses_the_files_its_text_names(self):
		t = {"title": "Fix the route", "body": "Unlike small.md and gen/, the handler in a.py is wrong.", "done_when": ["x"]}
		got = cochange.update(self.root, t)
		self.assertEqual([(e["path"], e["why"]) for e in got], [("docs/ref.md", "often changes with a.py (named in the ticket) (4 of 6 commits)")])
		self.assertNotIn("in touches", json.dumps(got))
		m = cochange.model(self.root)
		self.assertEqual(cochange.text_files(t, m), ["small.md", "a.py"])  # files only: the folder gen/ is left out
		self.assertEqual(cochange.text_files({"title": "f1.py, b.py", "done_when": ["c.py"], "body": "a.py f2.py"}, m),
		                 ["gen/f1.py", "b.py", "c.py"])  # title, done_when, then body; a bare name one file has; TEXT_MAX
		self.assertEqual(cochange.text_files({"title": "A.py ./b.py. nothing.py *.py"}, m), ["b.py"])  # case-sensitive; no globs
		named = cochange.update(self.root, {"title": "x", "body": "see ref.md"})  # a big doc named in the text takes a named slot
		self.assertEqual([(e["path"], e["why"]) for e in named], [("docs/ref.md", "named in the ticket")])
		self.assertEqual(cochange.update(self.root, {"title": "x", "body": "a.py", "touches": ["c.py"]}), [])  # touches win: text unused

	def test_hub_docs_are_said_once_and_never_take_the_tickets_slot(self):
		r = Repo(Path(self.tmp.name) / "h")
		for i in range(cochange.HUB_MIN_COMMITS):  # hub.md changes in every counted commit, notes/a.md with a.py only
			r.commit({f"f{i}.py": "x", "hub.md": f"# hub {i}\n" + PAD, **({"a.py": f"a{i}", "notes/a.md": f"# a {i}\n" + PAD} if i % 7 == 0 else {})})
		r.commit({**{f"gen/g{i}.py": "x" for i in range(cochange.MAX_COMMIT_FILES)}, "z.md": "# z\n" + PAD})  # too big: not counted
		root = r.root.resolve()
		m = cochange.model(root)
		self.assertEqual(m["commits"], cochange.HUB_MIN_COMMITS)  # the share's denominator = the commits n counts
		self.assertEqual(cochange.hubs(m), [("hub.md", 1.0)])  # notes/a.md: 3 of 20 = 0.15, under HUB_SHARE
		self.assertEqual(cochange.hub_docs(root), [{"path": "hub.md", "share": 1.0}])
		got = cochange.update(root, {"title": "x", "touches": ["a.py"]})
		self.assertEqual([e["path"] for e in got], ["notes/a.md"])  # the hub changed with a.py too, but is said once, not here
		self.assertEqual(cochange.update(root, {"title": "x", "touches": ["hub.md"]}), [])  # named, but a hub: update_hubs has it
		(root / "tickets").mkdir()
		(root / "tickets" / "unblockd.json").write_text(json.dumps({"id": "h"}), encoding="utf-8")
		st = Store(root / "tickets")
		ctx = kn.context(st, st.create({"title": "x", "touches": ["a.py"]}, prefix="T")["id"])
		self.assertEqual((ctx["update_hubs"], [e["path"] for e in ctx["update"]]), ([{"path": "hub.md", "share": 1.0}], ["notes/a.md"]))
		self.assertIn("Most changes here also update hub.md (100% of commits)", ctx["note"])
		two = kn.dedupe_contexts([ctx, ctx])  # board-wide: a several-ticket reply says it once
		self.assertEqual(two[0]["update_hubs"], ctx["update_hubs"])
		self.assertNotIn("update_hubs", two[1])
		self.assertNotIn("Most changes here", two[1]["note"])
		self.assertIn("update_hubs: in the first context", two[1]["note"])
		self.assertTrue(cochange.VENDOR_RE.search("/Vendor/x/README.md"))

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
			self.assertEqual(c["update"], [{"path": "docs/ref.md", "why": "often changes with a.py (4 of 6 commits)", "sections": ["docs/ref.md#claims"], "trust": "trusted"}])
			self.assertIn("often updates, hints from git history", c["note"])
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

	def test_history_is_read_without_rename_detection(self):  # AI-114: rename detection reads blobs; a blobless clone fetched them and timed out
		calls = []
		with mock.patch.object(cochange, "_git", lambda root, *a: calls.append(a) or ""):
			cochange.build(Path("."), "HEAD", "")
		log = next(a for a in calls if a[0] == "log")
		self.assertIn("--no-renames", log)
		self.assertIn("--name-only", log)

	def test_a_failed_build_is_remembered_until_head_moves(self):
		from unblockd.branches import GitError
		calls = []

		def boom(*a):
			calls.append(a)
			raise GitError("git log: timed out")
		with mock.patch.object(cochange, "build", boom):
			self.assertIsNone(cochange.model(self.root))
			self.assertEqual(cochange.update(self.root, {"title": "x", "touches": ["a.py"]}), [])
			self.assertEqual(len(calls), 1)  # same HEAD: no second build (it would hold _BUILD up to GIT_TIMEOUT again)
			self.r.commit({"a.py": "moved on"})
			cochange._HEAD.clear()
			self.assertIsNone(cochange.model(self.root))
			self.assertEqual(len(calls), 2)  # HEAD moved: tried again
			sha, m, when = cochange._MODEL[str(self.root)]
			cochange._MODEL[str(self.root)] = (sha, m, when - cochange.RETRY_S - 1)
			self.assertIsNone(cochange.model(self.root))
			self.assertEqual(len(calls), 3)  # same HEAD, but RETRY_S later: tried again (a cold-disk timeout must not stick for days)
		cochange._HEAD.clear()
		self.r.commit({"a.py": "again"})
		self.assertIsNotNone(cochange.model(self.root))
		with self.assertRaisesRegex(GitError, r"^git log: "):  # the command is named, not "git -c" (no -c before it any more)
			cochange._git(self.root, "log", "--no-such-flag")

	def test_paths_are_verbatim_and_a_commit_counts_every_file_outside_the_folder_too(self):
		r = Repo(Path(self.tmp.name) / "q")
		big = REF + "\n"
		for i in range(3):
			r.commit({"sub/é x.py": f"{i}", "sub/docs/ü.md": big + f"{i}\n"})
		r.commit({"sub/é x.py": "w", "sub/docs/ü.md": big + "w\n", **{f"out/f{i}": "x" for i in range(cochange.MAX_COMMIT_FILES)}})
		m = cochange.build((r.root / "sub").resolve())
		self.assertEqual(m["pairs"], {"é x.py": [("docs/ü.md", 3, 3)]})  # quoted paths would match nothing; the 4th commit has 32 files
		self.assertIn("é x.py", m["tracked"])
		self.assertEqual(cochange.update((r.root / "sub").resolve(), {"title": "x", "touches": ["é x.py"]})[0]["why"],
		                 "often changes with é x.py (3 of 3 commits)")

	def test_named_docs_are_capped_big_or_exact_and_inside_the_folder(self):
		r = Repo(Path(self.tmp.name) / "n")
		r.commit({"notes/a.md": "# a\n" + PAD, "notes/b.md": "# b\n" + PAD, "notes/big.md": REF, "x.md": "# x\n" + PAD, "y.md": "# y\n" + PAD,
		          "z.md": "# z\n" + PAD, "vendor/lib/README.md": "# v\n" + PAD})
		root = r.root.resolve()
		self.enterContext(mock.patch.object(cochange, "UPDATE_MAX", 5))  # the order below; the default is one slot
		self.assertNotIn("vendor/lib/README.md", cochange.model(root)["docs"])  # someone else's docs
		got = cochange.update(root, {"title": "x", "touches": ["notes"]})
		self.assertEqual([e["path"] for e in got], ["notes/big.md"])  # a folder touch lists its big docs only
		got = cochange.update(root, {"title": "x", "touches": ["x.md", "y.md"], "result": {"files": ["z.md"]}})
		self.assertEqual([(e["path"], e["why"]) for e in got], [("x.md", "in touches"), ("y.md", "in touches"), ("z.md", "in the result's files")])
		r.commit({"notes/big2.md": REF + "\n"})
		cochange._HEAD.clear()
		got = cochange.update(root, {"title": "x", "touches": ["notes", "y.md"]})
		self.assertEqual([e["path"] for e in got], ["y.md", "notes/big.md", "notes/big2.md"])  # a doc named exactly comes before a folder's big docs
		real = kn._inside

		def fence(base, rel):  # what _inside says of a symlink out of the folder (the real one runs below where symlinks work)
			if rel == "x.md":
				raise kn.TicketError("'x.md' is outside the project folder")
			return real(base, rel)
		with mock.patch.object(kn, "_inside", fence):
			got = cochange.update(root, {"title": "x", "touches": ["x.md", "y.md"]})
		self.assertEqual([e["path"] for e in got], ["y.md"])
		outside = Path(self.tmp.name) / "outside.md"
		outside.write_text("# o\n", encoding="utf-8")
		(root / "x.md").unlink()
		try:
			(root / "x.md").symlink_to(outside)
		except OSError:
			self.skipTest("no symlinks here (Windows without developer mode)")
		got = cochange.update(root, {"title": "x", "touches": ["x.md", "y.md"]})
		self.assertEqual([e["path"] for e in got], ["y.md"])  # x.md resolves outside the project folder

	def test_touch_matching_is_bounded_on_a_big_tree(self):
		"""Review of AI-101: every touch used to be fnmatch'ed both ways against every tracked file (~1.5 s per touch at 50k
		paths). Now: an exact path is a set hit, a folder a bisect range, a glob compiled once; no tracked name is a pattern."""
		import fnmatch
		tracked = [f"pkg{i % 50}/mod{i}/file{i}.py" for i in range(20_000)]
		m = {"tracked": tracked, "sorted": sorted(tracked), "have": set(tracked), "hits": {}}
		real, compiled = fnmatch.translate, []

		def count(p):
			compiled.append(p)
			return real(p)
		touches = ["pkg7", "pkg7/mod7/file7.py", "pkg3/*/file3*.py", "nowhere/x.py", "pkg1?/mod1?/*"]
		with mock.patch.object(fnmatch, "translate", count), \
		     mock.patch.object(fnmatch, "fnmatch", side_effect=AssertionError("fnmatch per file")), \
		     mock.patch.object(fnmatch, "fnmatchcase", side_effect=AssertionError("fnmatch per file")):
			mine, _ = cochange.files_of({"touches": touches}, m)
			self.assertEqual(compiled, ["pkg3/*/file3*.py", "pkg1?/mod1?/*"])  # one compile per glob touch
			cochange.files_of({"touches": touches}, m)
			self.assertEqual(len(compiled), 2)  # remembered per model (per HEAD)
		self.assertEqual(len([f for f in mine if f.startswith("pkg7/")]), 400)
		self.assertIn("pkg3/mod3/file3.py", mine)
		self.assertIn("pkg13/mod13/file13.py", mine)
		self.assertNotIn("nowhere/x.py", mine)

	def test_a_database_board_gets_no_update(self):
		(self.root / "tickets").mkdir()
		s = Store(self.root / "tickets")
		tid = s.create({"title": "x", "touches": ["a.py"]}, prefix="T")["id"]
		with mock.patch.object(kn, "_mirrored", lambda store: True):
			self.assertEqual(kn.context(s, tid)["update"], [])


if __name__ == "__main__":
	unittest.main()
