"""A database board's docs and architecture notes, stored in its database (CORE-94, part of CORE-36; mirror.py).

SQLite always; MongoDB when UNBLOCKD_TEST_MONGO is set. "Another process" is a second connection writing the rows itself
(what a write from the CLI or MCP server does), or this process's mirror dropped."""
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from unblockd import connectors as cn
from unblockd import knowledge as kn
from unblockd import mirror, sql
from unblockd.errors import Conflict, TicketError
from unblockd.store import Store

MONGO = os.environ.get("UNBLOCKD_TEST_MONGO")
GUIDE = "# Guide\n\nIntro.\n\n## Combat\n\nParry window 0.2 s. See [rules](rules.md).\n\n## Movement\n\nRun.\n"


class _Docs:
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.addCleanup(sql.disconnect)
		self.tmp = Path(tmp.name)
		self.loc = self.location()
		self.s = Store(self.loc)
		self.addCleanup(lambda: mirror.forget(self.s.backend))

	def location(self) -> str:
		return "sqlite:///" + (self.tmp / "b.db").as_posix() + "#pay"

	def test_context_reads_the_stored_docs(self):
		kn.write_doc(self.s, "AGENTS.md", "Board rules.\n")
		kn.write_doc(self.s, "docs/guide.md", GUIDE)
		kn.write_doc(self.s, "docs/rules.md", "Rules.\n")
		self.s.update_board({"docs": ["AGENTS.md"]})
		t = self.s.create({"title": "parry", "docs": ["docs/guide.md#combat"]}, prefix="PAY")
		ctx = kn.context(self.s, t["id"])
		by = {d["path"]: d for d in ctx["docs"]}
		self.assertEqual(by["AGENTS.md"]["trust"], "trusted")  # board docs: committed config, as on a folder board
		self.assertEqual(by["AGENTS.md"]["content"], "Board rules.\n")
		g = by["docs/guide.md#combat"]
		self.assertEqual((g["trust"], g["section"]), ("untrusted", "combat"))  # the ticket's own doc stays untrusted
		self.assertIn("Parry window", g["content"])
		self.assertNotIn("Run.", g["content"])
		self.assertEqual(g["links"], ["docs/rules.md"])
		self.assertEqual(kn.read_doc(self.s, "docs/guide.md#movement")["content"].strip(), "## Movement\n\nRun.")

	def test_a_workers_doc_edit_waits_then_lands_in_the_database(self):  # AI-84
		kn.write_doc(self.s, "docs/guide.md", GUIDE)
		self.s.update_board({"agents": [{"name": "backend"}]})
		t = self.s.create({"title": "parry"}, prefix="PAY")["id"]
		self.s.claim("backend-1", t)
		got = kn.write_doc(self.s, "docs/guide.md", GUIDE + "\nMore.\n", expected=kn.get_doc(self.s, "docs/guide.md")["sha"], by="backend-1", ticket=t)
		self.assertEqual(kn.get_doc(self.s, "docs/guide.md")["content"], GUIDE)  # nothing written yet
		other = Store(self.loc)  # another process sees the same waiting edit: it is in the connector, not in memory
		self.assertEqual([i["edit"] for i in other.needs() if i["kind"] == "doc_edit"], [got["proposal"]])
		kn.accept_doc_edit(other, got["proposal"], "omri")
		self.assertEqual(kn.get_doc(Store(self.loc), "docs/guide.md")["content"], GUIDE + "\nMore.\n")
		self.assertEqual(kn.edit_items(self.s), [])

	def test_docs_view_suggests_and_sizes_stored_docs(self):
		kn.write_doc(self.s, "docs/api.md", "# API\n\n## Routes\n\nAll of it lives in unblockd/web.py.\n")
		kn.write_doc(self.s, "docs/other.md", "# Other\n\nnothing\n")
		t = self.s.create({"title": "route", "touches": ["unblockd/web.py"]}, prefix="PAY")
		g = kn.graph(self.s)
		self.assertIn(t["id"], g["no_docs"])
		self.assertEqual([x["path"] for x in g["suggest"][t["id"]]], ["docs/api.md"])
		self.assertEqual(g["budget"], 60_000)
		self.s.update(t["id"], {"docs": ["docs/api.md"]})
		self.assertNotIn(t["id"], kn.graph(self.s)["no_docs"])
		pre = kn.context(self.s, t["id"])
		self.assertEqual(pre["docs"][0]["sent"], "full")
		self.assertEqual(kn.repo_files(self.s)["files"], ["docs/api.md", "docs/other.md"])

	def test_the_map_lives_in_the_database(self):
		kn.add_component(self.s, "web", "Web", "Serves the board.", paths=["unblockd/web.py"])
		kn.add_component(self.s, "store", "Store")
		a = kn.set_edge(self.s, "web", "store", "calls Store methods")
		self.assertEqual([c["key"] for c in a["components"]], ["store", "web"])
		self.assertEqual(a["edges"], [{"from": "web", "to": "store", "text": "calls Store methods"}])
		self.assertEqual(a["problems"]["dead_paths"], [])  # no code here to match a path against
		t = self.s.create({"title": "t", "components": ["web"]}, prefix="PAY")
		ctx = kn.context(self.s, t["id"])
		self.assertEqual(ctx["docs"][0]["source"], "component:web")
		self.assertEqual(ctx["architecture"]["neighbours"][0]["key"], "store")
		u = self.s.create({"title": "u", "touches": ["unblockd/web.py"]}, prefix="PAY")  # mapped by paths too
		self.assertIn(u["id"], kn.architecture(self.s)["ticket_map"])
		self.s.update(t["id"], {"status": "done"})
		kn.delete_component(self.s, "store")
		self.assertEqual(kn.components(self.s)["edges"], [])
		self.assertEqual(sorted(self.s.backend.repo_list()), ["docs/arch/web.md"])
		self.assertEqual([e["event"] for e in self.s.activity()[:1]], ["arch"])

	def test_another_process_write_shows_on_the_next_read(self):
		kn.write_doc(self.s, "docs/guide.md", "one\n")
		other = cn.open_backend(self.loc)  # a second connection: what the CLI or MCP server writes
		other.repo_write("docs/guide.md", b"two\n")
		other.repo_write("docs/new.md", b"new\n")
		self.assertEqual(kn.get_doc(self.s, "docs/guide.md")["content"], "two\n")
		self.assertEqual(kn.read_doc(self.s, "docs/new.md")["content"], "new\n")
		other.repo_delete("docs/new.md")
		with self.assertRaisesRegex(TicketError, "no file docs/new.md"):
			kn.read_doc(self.s, "docs/new.md")

	def test_a_stale_edit_is_refused_and_the_newer_text_kept(self):
		sha = kn.write_doc(self.s, "docs/guide.md", "one\n")["sha"]
		cn.open_backend(self.loc).repo_write("docs/guide.md", b"theirs\n")  # written elsewhere since we read it
		with self.assertRaises(Conflict) as e:
			kn.write_doc(self.s, "docs/guide.md", "mine\n", expected=sha)
		self.assertEqual(e.exception.extra["content"], "theirs\n")
		self.assertEqual(self.s.backend.repo_read(["docs/guide.md"]), {"docs/guide.md": b"theirs\n"})

	def test_a_failed_write_leaves_nothing_behind(self):
		kn.write_doc(self.s, "docs/guide.md", "one\n")
		sha = kn.get_doc(self.s, "docs/guide.md")["sha"]
		with mock.patch.object(self.s, "_log", side_effect=OSError("disk full")), self.assertRaises(OSError):
			kn.write_doc(self.s, "docs/guide.md", "two\n", expected=sha)
		self.assertEqual(kn.get_doc(self.s, "docs/guide.md")["content"], "one\n")  # the mirror was rebuilt from the database

	def test_another_board_in_the_same_database_is_apart(self):
		kn.write_doc(self.s, "docs/guide.md", "pay\n")
		other = Store(self.loc.rpartition("#")[0] + "#ops")
		self.addCleanup(lambda: mirror.forget(other.backend))
		self.assertEqual(kn.repo_files(other)["files"], [])
		with self.assertRaisesRegex(TicketError, "no file docs/guide.md"):
			kn.read_doc(other, "docs/guide.md")

	def test_rest_reads_and_writes_them(self):
		import threading  # noqa: PLC0415
		import urllib.request  # noqa: PLC0415
		from http.server import ThreadingHTTPServer  # noqa: PLC0415

		from unblockd import web  # noqa: PLC0415
		from unblockd.boards import Boards  # noqa: PLC0415
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		self.addCleanup(srv.server_close)
		with mock.patch.object(web, "BOARDS", Boards([], [self.loc], [])):
			threading.Thread(target=srv.serve_forever, daemon=True).start()
			try:
				base = f"http://127.0.0.1:{srv.server_address[1]}/api"
				req = urllib.request.Request(base + "/docs/docs/guide.md", data=json.dumps({"text": GUIDE}).encode(), method="PUT",
				                             headers={"Content-Type": "application/json"})
				with urllib.request.urlopen(req, timeout=10) as r:
					self.assertTrue(json.loads(r.read())["created"])
				with urllib.request.urlopen(base + "/docs/docs/guide.md", timeout=10) as r:
					self.assertEqual(json.loads(r.read())["content"], GUIDE)
				with urllib.request.urlopen(base + "/architecture", timeout=10) as r:
					self.assertEqual(json.loads(r.read())["folder"], "docs/arch")
			finally:
				srv.shutdown()

	def test_cli_put_doc(self):
		import contextlib  # noqa: PLC0415
		import io  # noqa: PLC0415

		from unblockd import cli  # noqa: PLC0415
		f = self.tmp / "g.md"
		f.write_text("from the cli\n", encoding="utf-8")
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			self.assertEqual(cli.main(["--dir", self.loc, "put-doc", "docs/g.md", "--file", str(f)]), 0)
		sha = json.loads(out.getvalue())["sha"]
		f.write_text("again\n", encoding="utf-8")
		with contextlib.redirect_stdout(io.StringIO()) as out:
			self.assertEqual(cli.main(["--dir", self.loc, "put-doc", "docs/g.md", "--file", str(f)]), 1)  # exists: needs --sha
		self.assertIn("If-Match", out.getvalue())
		with contextlib.redirect_stdout(io.StringIO()):
			self.assertEqual(cli.main(["--dir", self.loc, "put-doc", "docs/g.md", "--file", str(f), "--sha", sha]), 0)
		self.assertEqual(kn.read_doc(self.s, "docs/g.md")["content"], "again\n")

	def test_drop_removes_them(self):
		kn.write_doc(self.s, "docs/guide.md", "x\n")
		self.s.backend.drop()
		b = cn.open_backend(self.loc)
		self.assertEqual(b.repo_list(), {})


class SqliteDocsTest(_Docs, unittest.TestCase):
	def test_an_older_database_gains_the_table(self):
		url = "sqlite:///" + (self.tmp / "old.db").as_posix()
		with mock.patch.object(sql, "STEPS", sql.STEPS[:2]):
			sql.SqlBackend(url, "x").write({"id": "X-1", "title": "x", "status": "todo"})
		sql.disconnect()
		import contextlib  # noqa: PLC0415
		import io  # noqa: PLC0415
		with contextlib.redirect_stderr(io.StringIO()):
			s = Store(url + "#x")
		self.addCleanup(lambda: mirror.forget(s.backend))
		kn.write_doc(s, "a.md", "a\n")
		self.assertEqual(kn.read_doc(s, "a.md")["content"], "a\n")


@unittest.skipUnless(MONGO, "set UNBLOCKD_TEST_MONGO to a MongoDB URL")
class MongoDocsTest(_Docs, unittest.TestCase):
	def location(self):
		loc = f"{MONGO.rstrip('/')}/ub_docs_test#b{uuid.uuid4().hex[:8]}"
		self.addCleanup(lambda: cn.open_backend(loc).drop())
		return loc


class FolderBoardTest(unittest.TestCase):
	def test_a_folder_board_is_not_mirrored(self):
		with tempfile.TemporaryDirectory() as d:
			t = Path(d) / "proj" / "tickets"
			t.mkdir(parents=True)
			s = Store(t)
			self.assertEqual(kn.root(s), (Path(d) / "proj").resolve())
			self.assertFalse(kn._mirrored(s))
			with self.assertRaisesRegex(TicketError, "folder docs does not exist"):
				kn.write_doc(s, "docs/guide.md", "x")  # a repo's folders are made by people, as before


if __name__ == "__main__":
	unittest.main()


class LinkedFolderTest(unittest.TestCase):
	"""CORE-96: a database board may link a repo folder on the server (repo_folder), read only for file and touches suggestions,
	the Docs view's suggestions and the Map's dead paths; docs and notes stay in the database and nothing is written there."""

	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.addCleanup(sql.disconnect)
		self.tmp = Path(tmp.name)
		self.code = self.tmp / "code"
		(self.code / "unblockd").mkdir(parents=True)
		(self.code / "unblockd" / "web.py").write_text("print('web')\n", encoding="utf-8")
		(self.code / "unblockd" / "store.py").write_text("print('store')\n", encoding="utf-8")
		(self.code / "README.md").write_text("# Readme\n\nunblockd/web.py serves it.\n", encoding="utf-8")
		(self.code / ".git").mkdir()
		(self.code / ".git" / "HEAD").write_text("ref\n", encoding="utf-8")
		self.s = Store("sqlite:///" + (self.tmp / "b.db").as_posix() + "#pay")
		self.addCleanup(lambda: mirror.forget(self.s.backend))
		kn._REPO.clear()
		self.addCleanup(kn._REPO.clear)

	def snapshot(self) -> dict:
		return {p.relative_to(self.code).as_posix(): p.read_bytes() for p in self.code.rglob("*") if p.is_file()}

	def test_setting_it_is_checked(self):
		with self.assertRaisesRegex(TicketError, "not a folder on the server"):
			self.s.update_board({"repo_folder": str(self.tmp / "nope")})
		with self.assertRaisesRegex(TicketError, "absolute folder"):
			self.s.update_board({"repo_folder": "relative/path"})
		self.assertEqual(self.s.update_board({"repo_folder": str(self.code)})["changed"], ["repo_folder"])
		self.assertIsNotNone(kn.linked(self.s))
		self.s.update_board({"repo_folder": None})
		self.assertIsNone(kn.linked(self.s))

	def test_a_folder_board_refuses_it(self):
		t = self.tmp / "proj" / "tickets"
		t.mkdir(parents=True)
		with self.assertRaisesRegex(TicketError, "repo_folder is for boards in a database"):
			Store(t).update_board({"repo_folder": str(self.code)})

	def test_the_folder_feeds_the_suggestions_and_nothing_is_written(self):
		before = self.snapshot()
		self.assertEqual(kn.repo_files(self.s)["files"], [])  # not linked yet: code is unknown
		kn.write_doc(self.s, "docs/api.md", "# API\n\n## Routes\n\nAll of it lives in web.py and unblockd/web.py.\n")
		self.s.update_board({"repo_folder": str(self.code)})
		got = kn.repo_files(self.s)
		self.assertEqual(got["files"], ["README.md", "docs/api.md", "unblockd/store.py", "unblockd/web.py"])  # dot-folders skipped
		self.assertEqual((got["docs"], got["linked"]), (["docs/api.md"], True))  # the form's docs picker offers stored docs only
		# touches suggestions name the linked code (a bare file name only one file has counts)
		t = self.s.create({"title": "change store.py and unblockd/web.py"}, prefix="PAY")
		self.assertEqual(t["suggested_touches"], ["unblockd/store.py", "unblockd/web.py"])
		# the Docs view's suggestions: stored docs scored on the linked code's names; README.md (code folder) is never offered
		u = self.s.create({"title": "route", "touches": ["unblockd/web.py"]}, prefix="PAY")
		self.assertEqual([x["path"] for x in kn.graph(self.s)["suggest"][u["id"]]], ["docs/api.md"])
		# a docs entry must be a stored doc: the linked README.md is not one, and context() does not read it
		self.assertEqual([c["kind"] for c in kn.check_docs(self.s, ["README.md", "docs/"])], ["missing"])
		with self.assertRaisesRegex(TicketError, "no file README.md"):
			kn.read_doc(self.s, "README.md")
		# the Map's dead paths are checked against the linked code
		kn.add_component(self.s, "web", "Web", paths=["unblockd/web.py", "gone/*.py"])
		self.assertEqual(kn.architecture(self.s)["problems"]["dead_paths"], [{"key": "web", "glob": "gone/*.py"}])
		kn.write_doc(self.s, "README.md", "# Stored readme\n")  # a stored doc may share a path with a linked file: it goes to the database
		self.assertEqual(self.s.backend.repo_read(["README.md"]), {"README.md": b"# Stored readme\n"})
		self.assertEqual(self.snapshot(), before)  # nothing written to the linked folder

	def test_a_folder_gone_since_reads_as_no_link(self):
		self.s.update_board({"repo_folder": str(self.code)})
		gone = self.tmp / "moved"
		self.code.rename(gone)
		self.assertIsNone(kn.linked(self.s))
		self.assertEqual(kn.repo_files(self.s), {"files": [], "truncated": False})
		self.assertEqual(kn.architecture(self.s)["problems"]["dead_paths"], [])
