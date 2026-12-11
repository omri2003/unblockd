"""API-20: writing a repo doc (GET / PUT docs/<path> with a content-hash If-Match): inside the project only, .md / .txt only,
never the tickets folder or .git, a stale sha = 409 with the current text, one of two parallel writes wins, line endings kept,
a `doc` event logged, database boards refused, CSRF like every write."""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd import cli
from unblockd import knowledge as kn
from unblockd.boards import Boards
from unblockd.store import Conflict, Store, TicketError


def project(root: Path) -> Path:
	d = root / "p" / "tickets"
	d.mkdir(parents=True)
	(d / "unblockd.json").write_text(json.dumps({"id": "p"}), encoding="utf-8")
	(root / "p" / "docs").mkdir()
	(root / "p" / "docs" / "guide.md").write_bytes(b"# Guide\n\nOne.\n")
	(root / "p" / "docs" / "win.md").write_bytes(b"# Win\r\n\r\nCRLF.\r\n")
	(root / "p" / "app.py").write_bytes(b"print(1)\n")
	return d


class WriteDocStore(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.root = Path(self.tmp.name)
		self.s = Store(project(self.root))
		self.proj = self.root / "p"

	def tearDown(self):
		self.tmp.cleanup()

	def test_a_worker_may_not_write_a_repo_doc(self):
		(self.proj / "tickets" / "unblockd.json").write_text(json.dumps({"id": "p", "agents": [{"name": "backend"}]}), encoding="utf-8")
		s = Store(self.proj / "tickets")
		d = kn.get_doc(s, "docs/guide.md")
		with self.assertRaisesRegex(TicketError, "owner's to change here.*backend-1' is a worker"):
			kn.write_doc(s, "docs/guide.md", "# Hijacked\n", expected=d["sha"], by="backend-1")
		self.assertEqual((self.proj / "docs" / "guide.md").read_bytes(), b"# Guide\n\nOne.\n")
		kn.write_doc(s, "docs/guide.md", "# Guide\n\nTwo.\n", expected=d["sha"], by="omri")  # a person still may

	def test_edit_with_the_sha_you_read_and_one_event(self):
		d = kn.get_doc(self.s, "docs/guide.md")
		self.assertEqual((d["path"], d["content"]), ("docs/guide.md", "# Guide\n\nOne.\n"))
		got = kn.write_doc(self.s, "docs/guide.md", "# Guide\n\nTwo.\n", expected=d["sha"], by="omri")
		self.assertEqual((got["created"], got["sha"]), (False, kn.doc_sha(b"# Guide\n\nTwo.\n")))
		self.assertEqual((d["stored"], got["stored"]), ("repo", "repo"))  # CORE-95: the editor says where a save goes
		self.assertEqual((self.proj / "docs" / "guide.md").read_bytes(), b"# Guide\n\nTwo.\n")
		ev = self.s.activity(limit=1)[0]
		self.assertEqual((ev["event"], ev["agent"], ev["note"]), ("doc", "omri", "edit docs/guide.md"))
		again = kn.write_doc(self.s, "docs/guide.md", "# Guide\n\nTwo.\n", expected=got["sha"])  # same text: nothing written
		self.assertTrue(again["unchanged"])
		self.assertEqual(self.s.activity(limit=1)[0]["note"], "edit docs/guide.md")
		self.assertEqual(len([e for e in self.s.activity(limit=50) if e["event"] == "doc"]), 1)

	def test_stale_sha_is_a_conflict_with_the_current_text(self):
		old = kn.get_doc(self.s, "docs/guide.md")["sha"]
		kn.write_doc(self.s, "docs/guide.md", "# Guide\n\nMine.\n", expected=old)
		with self.assertRaises(Conflict) as e:
			kn.write_doc(self.s, "docs/guide.md", "# Guide\n\nTheirs.\n", expected=old)
		self.assertEqual(e.exception.extra["content"], "# Guide\n\nMine.\n")
		self.assertEqual(e.exception.extra["sha"], kn.doc_sha(b"# Guide\n\nMine.\n"))
		with self.assertRaisesRegex(TicketError, "If-Match"):  # an existing doc without a sha is never overwritten
			kn.write_doc(self.s, "docs/guide.md", "x")

	def test_two_parallel_writes_from_one_sha_one_wins(self):
		sha = kn.get_doc(self.s, "docs/guide.md")["sha"]
		go, out = threading.Barrier(2), []
		def w(text):
			go.wait()
			try:
				kn.write_doc(Store(self.proj / "tickets"), "docs/guide.md", text, expected=sha)
				out.append("ok")
			except Conflict:
				out.append("conflict")
		ts = [threading.Thread(target=w, args=(f"# Guide\n\n{n}\n",)) for n in ("A", "B")]
		for t in ts:
			t.start()
		for t in ts:
			t.join()
		self.assertEqual(sorted(out), ["conflict", "ok"])

	def test_line_endings_and_final_newline_kept(self):
		d = kn.get_doc(self.s, "docs/win.md")
		kn.write_doc(self.s, "docs/win.md", "# Win\n\nStill CRLF.", expected=d["sha"])  # a textarea sends LF, no final newline
		self.assertEqual((self.proj / "docs" / "win.md").read_bytes(), b"# Win\r\n\r\nStill CRLF.\r\n")
		(self.proj / "docs" / "bare.md").write_bytes(b"no newline")
		d = kn.get_doc(self.s, "docs/bare.md")
		kn.write_doc(self.s, "docs/bare.md", "still none", expected=d["sha"])
		self.assertEqual((self.proj / "docs" / "bare.md").read_bytes(), b"still none")

	def test_create_needs_a_missing_file_and_an_existing_folder(self):
		got = kn.write_doc(self.s, "docs/new.md", "# New\n")
		self.assertTrue(got["created"])
		self.assertEqual(self.s.activity(limit=1)[0]["note"], "create docs/new.md")
		with self.assertRaisesRegex(TicketError, "does not exist"):
			kn.write_doc(self.s, "nope/new.md", "# New\n")
		with self.assertRaisesRegex(Conflict, "no longer exists"):
			kn.write_doc(self.s, "docs/gone.md", "x", expected="abc")

	def test_refused_paths_say_why(self):
		(self.proj / ".git").mkdir()
		outside = self.root / "outside.md"
		outside.write_text("x", encoding="utf-8")
		cases = [("../outside.md", "no .."), ("docs/../../outside.md", "no .."), ("tickets/notes.md", "tickets folder"),
		         ("tickets/files/A-1/x.md", "tickets folder"), (".git/info.md", ".git"), ("app.py", "only .md and .txt"),
		         ("docs/guide.md#one", "no #section"), ("", "bad path")]
		try:
			os.symlink(outside, self.proj / "docs" / "link.md")
			cases.append(("docs/link.md", "outside the project"))
		except (OSError, NotImplementedError):  # Windows without symlink rights
			pass
		for path, word in cases:
			with self.subTest(path=path), self.assertRaisesRegex(TicketError, word):
				kn.write_doc(self.s, path, "x")
		self.assertEqual(outside.read_text(encoding="utf-8"), "x")
		self.assertFalse((self.proj / "tickets" / "notes.md").exists())

	def test_size_cap_and_bad_utf8(self):
		d = kn.get_doc(self.s, "docs/guide.md")
		with self.assertRaisesRegex(TicketError, "bytes"):
			kn.write_doc(self.s, "docs/guide.md", "x" * (kn.MAX_FILE + 1), expected=d["sha"])
		(self.proj / "docs" / "cp.md").write_bytes(b"dash \x97 here")
		with self.assertRaisesRegex(TicketError, "UTF-8"):
			kn.get_doc(self.s, "docs/cp.md")

	def test_an_architecture_note_written_this_way_shows_at_once(self):
		(self.proj / "docs" / "arch").mkdir()
		(self.proj / "docs" / "arch" / "web.md").write_text("# Web\n\nServes.\n", encoding="utf-8")
		self.assertEqual(kn.components(self.s)["components"][0]["title"], "Web")
		d = kn.get_doc(self.s, "docs/arch/web.md")
		kn.write_doc(self.s, "docs/arch/web.md", "# Web server\n\nServes.\n", expected=d["sha"])
		self.assertEqual(kn.components(self.s)["components"][0]["title"], "Web server")

	def test_database_board_keeps_docs_in_its_database(self):
		from unblockd import sql
		self.addCleanup(sql.disconnect)
		s = Store(f"sqlite:///{self.root / 'b.db'}#pay")
		with self.assertRaisesRegex(TicketError, "no file docs/guide.md"):
			kn.get_doc(s, "docs/guide.md")
		got = kn.write_doc(s, "docs/guide.md", "x")
		self.assertEqual((got["created"], got["stored"]), (True, "database"))  # CORE-94: no repo, so the folder needs no creating
		self.assertEqual([kn.get_doc(s, "docs/guide.md")[k] for k in ("content", "stored")], ["x", "database"])


class WriteDocRest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.root = Path(self.tmp.name)
		project(self.root)
		from unblockd import web
		web.BOARDS = Boards([self.tmp.name])
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.base = f"http://127.0.0.1:{self.srv.server_port}"
		self.r = cli.Remote(self.base)

	def tearDown(self):
		self.srv.shutdown()
		self.srv.server_close()
		self.tmp.cleanup()

	def put(self, path, body: bytes, headers: dict):
		req = urllib.request.Request(f"{self.base}/api/docs/{path}", method="PUT", data=body, headers=headers)
		with self.assertRaises(urllib.error.HTTPError) as e:
			urllib.request.urlopen(req)
		return e.exception

	def test_remote_round_trip_and_409(self):
		d = self.r.get_doc("docs/guide.md")
		got = self.r.write_doc("docs/guide.md", "# Guide\n\nRemote.\n", expected=d["sha"], by="dana")
		self.assertEqual(got["sha"], kn.doc_sha(b"# Guide\n\nRemote.\n"))
		with self.assertRaises(Conflict) as e:
			self.r.write_doc("docs/guide.md", "# Guide\n\nLate.\n", expected=d["sha"])
		self.assertEqual(e.exception.extra["content"], "# Guide\n\nRemote.\n")
		created = self.r.write_doc("docs/new doc.md", "# New\n")  # a space in the name: quoted in the URL
		self.assertTrue(created["created"])
		self.assertTrue((self.root / "p" / "docs" / "new doc.md").exists())
		with self.assertRaisesRegex(TicketError, "tickets folder"):
			self.r.write_doc("tickets/x.md", "x")

	def test_csrf_and_status_codes(self):
		e = self.put("docs/guide.md", b'{"text": "x"}', {"Content-Type": "text/plain"})
		self.assertEqual(e.code, 415)
		e = self.put("docs/guide.md", b'{"text": "x"}', {"Content-Type": "application/json", "Origin": "http://evil.example"})
		self.assertEqual(e.code, 403)
		e = self.put("docs/guide.md", b'{"text": "x"}', {"Content-Type": "application/json", "If-Match": '"deadbeef"'})
		self.assertEqual(e.code, 409)
		self.assertEqual(json.loads(e.read())["content"], "# Guide\n\nOne.\n")
		self.assertEqual((self.root / "p" / "docs" / "guide.md").read_bytes(), b"# Guide\n\nOne.\n")
		req = urllib.request.Request(f"{self.base}/api/docs/docs/made.md", method="PUT", data=b'{"text": "# Made\\n"}', headers={"Content-Type": "application/json"})
		with urllib.request.urlopen(req) as r:
			self.assertEqual(r.status, 201)


if __name__ == "__main__":
	unittest.main()
