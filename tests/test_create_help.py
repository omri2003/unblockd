"""Help on create / update, never stored: similar open tickets (CORE-77), suggested touches from repo paths the text names (CORE-78)
and docs agents can't read (AI-39), through the store, REST (incl. POST tickets/hints for the form), Remote and MCP's ack."""
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd import cli
from unblockd import knowledge as kn
from unblockd.boards import Boards
from unblockd.store import Store, TicketError


def write(p: Path, text: str = "x\n"):
	p.parent.mkdir(parents=True, exist_ok=True)
	p.write_text(text, encoding="utf-8")


class Base(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.root = Path(self.tmp.name) / "p"
		self.dir = self.root / "tickets"
		write(self.dir / "unblockd.json", json.dumps({"id": "p"}))
		for f in ("src/store.py", "src/web.py", "src/ui/index.html", "src/ui/app.js", "docs/guide.md", "docs/pic.png", "data/blob.bin",
		          "a/util.py", "b/util.py", "docs/arch/store.md"):
			write(self.root / f, "# Guide\n\n## Setup\n\ntext\n" if f.endswith(".md") else "x\n")
		kn._REPO.clear()
		self.s = Store(self.dir)

	def tearDown(self):
		kn._REPO.clear()
		self.tmp.cleanup()


class SimilarTest(Base):
	def test_create_names_similar_open_tickets(self):
		a = self.s.create({"title": "Dependency graph view"}, prefix="UI")
		self.s.create({"title": "Write the README"}, prefix="DOC")
		got = self.s.create({"title": "Graph view of ticket dependencies"}, prefix="UI")
		self.assertEqual(got["similar"], [a["id"]])
		self.assertNotIn("similar", self.s.get(got["id"]))  # never stored
		self.assertNotIn("similar", self.s.create({"title": "Something else entirely"}, prefix="X"))

	def test_done_tickets_one_shared_word_and_itself_are_left_out(self):
		d = self.s.create({"title": "Dependency graph view"}, prefix="UI")
		self.s.update(d["id"], {"status": "done"})
		self.s.create({"title": "Graph colours"}, prefix="UI")  # one word only
		self.assertNotIn("similar", self.s.create({"title": "Graph view of dependencies"}, prefix="UI"))

	def test_one_word_plus_overlapping_touches_counts(self):
		a = self.s.create({"title": "Graph colours", "touches": ["src/ui/**"]}, prefix="UI")
		got = self.s.hints({"title": "Graph layout", "touches": ["src/ui/app.js"]})
		self.assertEqual([x["id"] for x in got["similar"]], [a["id"]])
		self.assertEqual(got["similar"][0]["words"], ["graph"])
		self.assertEqual(got["similar"][0]["touches"], ["src/ui/**"])

	def test_common_board_words_count_less(self):
		for i in range(8):
			self.s.create({"title": f"Ticket board chore {i} alpha{i}"}, prefix="T")
		self.assertNotIn("similar", self.s.hints({"title": "Ticket board cleanup"}))  # "ticket" and "board" are on every title
		self.assertEqual(len(self.s.hints({"title": "Ticket board chore alpha3"})["similar"]), 1)

	def test_at_most_three_best_first(self):
		for w in ("alpha", "beta", "gamma", "delta"):
			self.s.create({"title": f"Dependency graph view {w}"}, prefix="UI")
		self.s.create({"title": "Dependency graph view"}, prefix="UI")
		got = self.s.hints({"title": "Dependency graph view"})["similar"]  # the exact title first, then the closest others
		self.assertEqual(len(got), 3)
		self.assertEqual(got[0]["title"], "Dependency graph view")

	def test_hints_leaves_the_edited_ticket_out(self):
		a = self.s.create({"title": "Dependency graph view"}, prefix="UI")
		self.assertNotIn("similar", self.s.hints({"title": "Dependency graph view"}, tid=a["id"]))


class TouchesTest(Base):
	def test_paths_named_in_the_text_are_suggested_not_set(self):
		got = self.s.create({"title": "Fix src/store.py", "body": "See `src/web.py`, web.py and docs/arch/. Also util.py and nope/x.py.",
		                     "done_when": ["src/ui/index.html shows it."], "docs": ["docs/guide.md#setup"]}, prefix="A")
		self.assertEqual(got["suggested_touches"], ["src/store.py", "src/web.py", "docs/arch/", "src/ui/index.html", "docs/guide.md"])
		self.assertEqual(self.s.get(got["id"])["touches"], [])  # never set silently
		# util.py: two files have that name; nope/x.py: not in the repo

	def test_what_touches_already_cover_is_left_out(self):
		got = self.s.create({"title": "x", "body": "src/ui/app.js and src/store.py", "touches": ["src/ui/**"]}, prefix="A")
		self.assertEqual(got["suggested_touches"], ["src/store.py"])

	def test_globs_and_the_tickets_folder_name_nothing(self):
		got = self.s.hints({"title": "x", "body": "docs/*.md src/** tickets/A-1.json"})
		self.assertNotIn("suggested_touches", got)

	def test_update_suggests_only_when_text_changes(self):
		t = self.s.create({"title": "x"}, prefix="A")
		self.assertEqual(self.s.update(t["id"], {"body": "edit src/web.py"})["suggested_touches"], ["src/web.py"])
		self.assertNotIn("suggested_touches", self.s.update(t["id"], {"priority": "P1"}))
		self.assertNotIn("suggested_touches", self.s.update(t["id"], {"touches": ["src/web.py"]}))

	def test_repo_index_is_reused_within_its_ttl(self):
		self.s.hints({"title": "x"})
		write(self.root / "src" / "new.py")
		self.assertNotIn("suggested_touches", self.s.hints({"title": "src/new.py"}))  # a file added since lags REPO_TTL
		kn._REPO.clear()
		self.assertEqual(self.s.hints({"title": "src/new.py"})["suggested_touches"], ["src/new.py"])

	def test_database_board_gives_none(self):
		from unblockd import sql
		s = Store("sqlite:///" + (Path(self.tmp.name) / "b.db").as_posix() + "#b")
		try:
			t = s.create({"title": "Fix src/store.py", "docs": ["docs/guide.md"]}, prefix="A")
		finally:
			sql.disconnect()  # before tearDown removes the file (Windows)
		self.assertNotIn("suggested_touches", t)  # no code here to name
		self.assertEqual([d["kind"] for d in t["docs_checked"]], ["missing"])  # CORE-94: its docs live in the database, and this one isn't there


class DocsTest(Base):
	def test_unreadable_docs_warn_images_are_listed(self):
		got = self.s.create({"title": "x", "docs": ["docs/guide.md", "docs/missing.md", "docs/pic.png", "data/blob.bin", "docs/guide.md#nope",
		                                             "docs/guide.md#setup", "docs/*.txt", "docs/", "src/ui/", "data/"]}, prefix="A")
		kinds = {d["path"]: d["kind"] for d in got["docs_checked"]}
		self.assertEqual(kinds, {"docs/missing.md": "missing", "docs/pic.png": "image", "data/blob.bin": "not_text", "docs/guide.md#nope": "heading",
		                         "docs/*.txt": "no_match", "data/": "not_text"})
		self.assertNotIn("error", next(d for d in got["docs_checked"] if d["kind"] == "image"))
		warn = [w for w in got["warnings"] if w.startswith("docs ")]
		self.assertEqual(len(warn), 5)
		self.assertTrue(any("docs/guide.md#nope" in w and "setup" in w for w in warn), warn)  # the heading error lists the anchors
		self.assertFalse(any("pic.png" in w for w in warn))

	def test_outside_the_project(self):
		got = kn.check_docs(self.s, ["C:/Windows/win.ini" if os.name == "nt" else "/etc/passwd"])
		self.assertIn(got[0]["kind"], ("outside", "missing"))
		link = self.root / "out"
		try:
			os.symlink(Path(self.tmp.name), link, target_is_directory=True)
		except OSError:
			self.skipTest("no symlinks here")
		self.assertEqual(kn.check_docs(self.s, ["out/x.md"])[0]["kind"], "outside")

	def test_update_checks_docs_only_when_they_change(self):
		t = self.s.create({"title": "x", "docs": ["docs/missing.md"]}, prefix="A")
		self.assertIn("docs_checked", t)
		self.assertNotIn("docs_checked", self.s.update(t["id"], {"title": "y"}))
		self.assertNotIn("docs_checked", self.s.update(t["id"], {"docs": ["docs/guide.md"]}))
		self.assertTrue(any("docs/x.md" in w for w in self.s.update(t["id"], {"docs": ["docs/x.md"]})["warnings"]))

	def test_hints_refuses_a_non_object(self):
		with self.assertRaises(TicketError):
			self.s.hints(["x"])


class FrontDoorsTest(Base):
	def setUp(self):
		super().setUp()
		from unblockd import web
		self.web, self.old = web, web.BOARDS
		web.BOARDS = Boards([str(self.root.parent)])
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.url = f"http://127.0.0.1:{self.srv.server_port}"

	def tearDown(self):
		self.srv.shutdown()
		self.srv.server_close()
		self.web.BOARDS = self.old
		super().tearDown()

	def test_rest_and_remote(self):
		r = cli.Remote(self.url)
		a = r.create({"title": "Dependency graph view"}, prefix="UI")
		got = r.create({"title": "Graph view of dependencies", "body": "src/web.py", "docs": ["docs/missing.md"]}, prefix="UI")
		self.assertEqual(got["similar"], [a["id"]])
		self.assertEqual(got["suggested_touches"], ["src/web.py"])
		self.assertEqual(got["docs_checked"][0]["kind"], "missing")
		h = r.hints({"title": "Graph view of dependencies", "body": "src/store.py"}, tid=got["id"])
		self.assertEqual([x["id"] for x in h["similar"]], [a["id"]])
		self.assertEqual(h["similar"][0]["title"], "Dependency graph view")
		self.assertEqual(h["suggested_touches"], ["src/store.py"])
		self.assertEqual(r.update(got["id"], {"body": "src/store.py"})["suggested_touches"], ["src/store.py"])
		self.assertEqual(r.hints({}), {})

	def test_mcp_ack_passes_them(self):
		try:
			from unblockd import mcp_server
		except ImportError:
			self.skipTest("mcp not installed")
		ack = mcp_server._ack({"id": "A-1", "status": "todo", "suggested_touches": ["src/web.py"], "docs_checked": [{"path": "x", "kind": "missing"}]})
		self.assertEqual(ack["suggested_touches"], ["src/web.py"])
		self.assertEqual(ack["docs_checked"][0]["kind"], "missing")


if __name__ == "__main__":
	unittest.main()
