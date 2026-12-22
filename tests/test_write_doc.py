"""API-20: writing a repo doc (GET / PUT docs/<path> with a content-hash If-Match): inside the project only, .md / .txt only,
never the tickets folder or .git, a stale sha = 409 with the current text, one of two parallel writes wins, line endings kept,
a `doc` event logged, database boards refused, CSRF like every write."""
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd import cli
from unblockd import knowledge as kn
from unblockd.boards import Boards
from unblockd.store import Conflict, NotFound, Store, TicketError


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

	def test_a_worker_never_writes_a_repo_doc_directly(self):  # AI-84: it proposes; a person still writes
		(self.proj / "tickets" / "unblockd.json").write_text(json.dumps({"id": "p", "agents": [{"name": "backend"}]}), encoding="utf-8")
		s = Store(self.proj / "tickets")
		t = s.create({"title": "guide"}, prefix="T")
		s.claim("backend-1", t["id"])
		d = kn.get_doc(s, "docs/guide.md")
		got = kn.write_doc(s, "docs/guide.md", "# Hijacked\n", expected=d["sha"], by="backend-1", ticket=t["id"])
		self.assertIn("proposal", got)
		self.assertEqual((self.proj / "docs" / "guide.md").read_bytes(), b"# Guide\n\nOne.\n")
		kn.write_doc(s, "docs/guide.md", "# Guide\n\nTwo.\n", expected=d["sha"], by="omri", ticket=t["id"])  # a person still may
		self.assertEqual(s.activity(limit=1)[0]["ticket"], t["id"])  # the doc event names the ticket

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


class DocEdits(unittest.TestCase):
	"""AI-84: a worker's doc edit is a proposal kept where only unblockd writes it; a person accepts (the stored text is written,
	only over the doc the worker read) or rejects it; Needs you shows it with a diff against the doc now."""
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.root = Path(self.tmp.name)
		d = project(self.root)
		(d / "unblockd.json").write_text(json.dumps({"id": "p", "agents": [{"name": "backend"}]}), encoding="utf-8")
		self.s = Store(d)
		self.guide = self.root / "p" / "docs" / "guide.md"
		self.t = self.s.create({"title": "guide"}, prefix="T")["id"]
		self.s.claim("backend-1", self.t)

	def tearDown(self):
		self.tmp.cleanup()

	def sha(self):
		return kn.doc_sha(self.guide.read_bytes())

	def propose(self, text="# Guide\n\nTwo.\n", path="docs/guide.md", by="backend-1", **kw):
		if path == "docs/guide.md":  # the one doc that exists: a worker sends the sha it read
			kw.setdefault("expected", self.sha())
		return kn.write_doc(self.s, path, text, by=by, ticket=self.t, reason="say two", **kw)

	def test_needs_you_shows_it_and_accept_writes_it(self):
		got = self.propose(expected=kn.get_doc(self.s, "docs/guide.md")["sha"])
		self.assertEqual(got["base_sha"], kn.doc_sha(b"# Guide\n\nOne.\n"))
		item = [i for i in self.s.needs() if i["kind"] == "doc_edit"][0]
		self.assertEqual((item["id"], item["edit"], item["path"], item["by"], item["reason"]), (self.t, got["proposal"], "docs/guide.md", "backend-1", "say two"))
		self.assertIn("-One.\n+Two.", item["diff"])
		self.assertEqual(self.s.activity(limit=1)[0]["event"], "doc_proposed")
		with self.assertRaisesRegex(TicketError, "human action"):
			kn.accept_doc_edit(self.s, got["proposal"], "backend-2")
		out = kn.accept_doc_edit(self.s, got["proposal"], "omri")
		self.assertEqual((out["ticket"], self.guide.read_bytes()), (self.t, b"# Guide\n\nTwo.\n"))
		self.assertEqual([(e["event"], e["ticket"]) for e in self.s.activity(limit=2)], [("doc_accepted", self.t), ("doc", self.t)])  # docs: "doc with the ticket"
		self.assertEqual([i for i in self.s.needs() if i["kind"] == "doc_edit"], [])

	def test_a_doc_changed_since_is_never_overwritten(self):
		eid = self.propose()["proposal"]
		self.guide.write_bytes(b"# Guide\n\nSomeone else.\n")
		self.assertTrue([i for i in self.s.needs() if i["kind"] == "doc_edit"][0]["stale"])
		with self.assertRaisesRegex(Conflict, "changed since backend-1 proposed"):
			kn.accept_doc_edit(self.s, eid, "omri")
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nSomeone else.\n")
		self.assertEqual(kn.reject_doc_edit(self.s, eid, "omri", "redo it"), {"edit": eid, "path": "docs/guide.md", "ticket": self.t, "rejected": True})
		self.assertEqual(kn.edit_items(self.s), [])
		self.assertIn("redo it", self.s.activity(limit=1)[0]["note"])

	def test_accept_again_after_the_doc_was_written(self):  # a failure between the doc and the record: the retry finds it written
		eid = self.propose()["proposal"]
		self.guide.write_bytes(b"# Guide\n\nTwo.\n")
		self.assertTrue(kn.edit_items(self.s)[0]["already"])
		self.assertTrue(kn.accept_doc_edit(self.s, eid, "omri")["unchanged"])

	def test_needs_survives_an_unreadable_doc_and_big_docs_skip_the_diff(self):  # review: one bad read must not take Needs you down
		eid = self.propose()["proposal"]
		from unittest import mock
		with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("locked")):
			self.assertEqual([i["edit"] for i in kn.edit_items(self.s)], [eid])
		self.propose("x" * (kn.DIFF_DOC_MAX + 10) + "\n")  # replaces the first: same worker, same doc
		big = kn.edit_items(self.s)[0]
		self.assertEqual((big["diff"], big["diff_cut"]), ("", True))
		stamp = kn.edit_stamp(self.s)
		self.guide.write_bytes(b"# Guide\n\nSomeone else, longer.\n")
		self.assertNotEqual(kn.edit_stamp(self.s), stamp)  # the Needs you cache sees the doc change
		with self.assertRaisesRegex(TicketError, "replaced by a newer edit"):
			kn.accept_doc_edit(self.s, eid, "omri")

	def test_stale_read_holder_ticket_caps_and_replace(self):
		with self.assertRaises(Conflict):
			self.propose(expected="0" * 64)
		with self.assertRaisesRegex(TicketError, "pass the ticket .*CLI --ticket"):
			kn.write_doc(self.s, "docs/guide.md", "x", by="backend-1")
		with self.assertRaisesRegex(TicketError, "doesn't hold"):
			self.propose(by="backend-2")
		self.propose("# A\n")
		self.propose("# B\n")  # same worker, same doc: replaces its own
		self.assertEqual([i["diff"].count("+# B") for i in kn.edit_items(self.s)], [1])
		for n in range(4):  # 1 waiting + 4 = the documented 5 per worker (docs/reference.md); a literal, so a changed cap fails here
			self.propose("x\n", path=f"docs/n{n}.md")
		with self.assertRaisesRegex(TicketError, r"^too many doc edits waiting for a person \(5 per worker, 50 per board\): put the change in a note \(add_note\) or ask_human$"):
			self.propose("x\n", path="docs/one-more.md")
		self.assertEqual(len(kn.edit_items(self.s)), 5)
		self.assertFalse((self.root / "p" / "docs" / "one-more.md").exists())
		new = [i for i in kn.edit_items(self.s) if i["path"] == "docs/n0.md"][0]
		self.assertTrue(new["created"])
		kn.accept_doc_edit(self.s, new["edit"], "omri")
		self.assertEqual((self.root / "p" / "docs" / "n0.md").read_text(), "x\n")


	def test_the_board_holds_at_most_50(self):  # documented: 50 per board; ten workers at their 5 each fill it
		for w in range(1, 12):
			t = self.t if w == 1 else self.s.create({"title": f"w{w}"}, prefix="T")["id"]
			if w > 1:
				self.s.claim(f"backend-{w}", t)
			if w == 11:  # its first edit: only the board cap can refuse it
				with self.assertRaisesRegex(TicketError, r"^too many doc edits waiting for a person \(5 per worker, 50 per board\)"):
					kn.write_doc(self.s, "docs/w11.md", "x\n", by="backend-11", ticket=t)
				break
			for n in range(5):
				kn.write_doc(self.s, f"docs/w{w}-{n}.md", "x\n", by=f"backend-{w}", ticket=t)
		self.assertEqual(len(kn.edit_items(self.s)), 50)

	def test_reason_is_kept_to_300_chars(self):
		eid = kn.write_doc(self.s, "docs/guide.md", "# Guide\n\nTwo.\n", by="backend-1", ticket=self.t, expected=self.sha(), reason="a" * 300 + "b" * 100)["proposal"]
		self.assertEqual(kn.edit_items(self.s)[0]["reason"], "a" * 300)
		self.assertEqual(self.s.activity(limit=1)[0]["note"], "edit docs/guide.md: " + "a" * 300)
		kn.reject_doc_edit(self.s, eid, "omri", "c" * 300 + "d" * 50)
		self.assertEqual(self.s.activity(limit=1)[0]["note"], "docs/guide.md proposed by backend-1: " + "c" * 300)

	def test_reason_is_one_line(self):  # docs: "the one-line `reason`": every whitespace run (newlines too) = one space, then the 300 cap
		eid = kn.write_doc(self.s, "docs/guide.md", "# Guide\n\nTwo.\n", by="backend-1", ticket=self.t, expected=self.sha(), reason="  say\ntwo\r\n\n\tnow  ")["proposal"]
		self.assertEqual(kn.edit_items(self.s)[0]["reason"], "say two now")
		self.assertEqual(self.s.activity(limit=1)[0]["note"], "edit docs/guide.md: say two now")
		long = kn.write_doc(self.s, "docs/guide.md", "# Guide\n\nThree.\n", by="backend-1", ticket=self.t, expected=self.sha(), reason="a\n" * 200)["proposal"]  # 400 chars as one line
		self.assertNotEqual(long, eid)
		self.assertEqual(kn.edit_items(self.s)[0]["reason"], ("a " * 150)[:300])
		kn.reject_doc_edit(self.s, long, "omri", "not\n\nnow\n")
		self.assertEqual(self.s.activity(limit=1)[0]["note"], "docs/guide.md proposed by backend-1: not now")

	def test_a_damaged_edit_is_never_written(self):  # the stored text no longer matches its sha: accept refuses, the doc stays
		eid = self.propose()["proposal"]
		doc = self.s.backend.get_doc(kn.EDITS)
		doc["items"][0]["text"] = "# Guide\n\nTampered.\n"
		self.s.backend.put_doc(kn.EDITS, doc)
		with self.assertRaisesRegex(TicketError, rf"^doc edit {eid} is damaged \(its text no longer matches its sha\): reject it$"):
			kn.accept_doc_edit(self.s, eid, "omri")
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nOne.\n")
		self.assertEqual([i["edit"] for i in kn.edit_items(self.s)], [eid])

	def test_a_proposer_whose_profile_was_removed_still_cannot_accept_its_own(self):  # no longer worker-shaped, still not its own judge
		eid = self.propose()["proposal"]
		(self.s.dir / "unblockd.json").write_text(json.dumps({"id": "p"}), encoding="utf-8")
		s = Store(self.s.dir)
		self.assertIsNone(s.profile_of("backend-1"))
		with self.assertRaisesRegex(TicketError, r"^backend-1 proposed this edit and can't accept it: someone else decides$"):
			kn.accept_doc_edit(s, eid, "backend-1")
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nOne.\n")
		self.assertEqual([i["edit"] for i in kn.edit_items(s)], [eid])

	def test_needs_you_diff_is_cut_at_6000_chars(self):
		self.propose("".join(f"line {n}\n" for n in range(2000)))  # its diff is ~16,000 chars
		item = kn.edit_items(self.s)[0]
		self.assertEqual((len(item["diff"]), item["diff_cut"]), (6000, True))
		self.assertTrue(item["diff"].startswith("--- a/docs/guide.md\n+++ b/docs/guide.md\n"))
		self.propose("# Guide\n\nTwo.\n")  # a small one is whole and not cut
		item = kn.edit_items(self.s)[0]
		self.assertEqual(item["diff_cut"], False)
		self.assertTrue(item["diff"].endswith("-One.\n+Two.\n"))

	def test_no_diff_above_100000_bytes_a_side(self):  # the edge: 100,000 bytes still gets a diff, 100,001 doesn't
		self.propose("x" * 99_999 + "\n")
		self.assertNotEqual(kn.edit_items(self.s)[0]["diff"], "")
		self.propose("x" * 100_000 + "\n")
		item = kn.edit_items(self.s)[0]
		self.assertEqual((item["diff"], item["diff_cut"]), ("", True))

	def test_proposing_the_text_the_doc_has_stores_nothing(self):
		for text in ("# Guide\n\nOne.\n", "# Guide\n\nOne."):  # a browser drops the final newline: still the same doc
			with self.subTest(text=text):
				for kw in ({}, {"expected": None}):  # nothing to lose, so no sha needed either
					self.assertEqual(self.propose(text, **kw), {"path": "docs/guide.md", "sha": kn.doc_sha(b"# Guide\n\nOne.\n"), "unchanged": True})
		self.assertEqual(kn.edit_items(self.s), [])
		self.assertNotIn("doc_proposed", [e["event"] for e in self.s.activity(limit=20)])

	def test_an_existing_doc_needs_the_sha_the_worker_read(self):  # AI-117: no sha was taken as "read the doc as it is now"
		self.guide.write_bytes(b"# Guide\n\nOne.\n\nSomeone's new line.\n")
		for sha in (None, "", '""', "  "):
			with self.subTest(sha=sha):
				with self.assertRaisesRegex(TicketError, r"^docs/guide\.md exists: read it again, redo your edit on that text and pass its sha \(MCP read_doc -> sha=, CLI doc -> --sha, REST GET docs/docs/guide\.md -> If-Match\)"):
					self.propose("# Guide\n\nOne, edited from an old copy.\n", expected=sha)
		self.assertEqual(kn.edit_items(self.s), [])  # nothing waits, so nobody can accept the loss
		self.assertTrue(self.propose(expected=kn.read_doc(self.s, "docs/guide.md")["sha"])["proposal"])  # the sha read_doc gives is the one

	def test_read_doc_never_pairs_old_text_with_a_newer_sha(self):  # AI-117: that sha would let the edit undo the write between the two reads
		from unittest import mock
		real = kn._decode
		def decode_then_written(p):
			out = real(p)
			self.guide.write_bytes(b"# Guide\n\nWritten in between.\n")
			return out
		with mock.patch.object(kn, "_decode", decode_then_written):
			d = kn.read_doc(self.s, "docs/guide.md")
		self.assertEqual((d["content"], d["sha"]), ("# Guide\n\nOne.\n", kn.doc_sha(b"# Guide\n\nOne.\n")))
		with self.assertRaises(Conflict):
			self.propose("# Guide\n\nMine.\n", expected=d["sha"])

	def test_a_section_carries_no_sha(self):  # it would let a worker save one section as the whole doc
		self.assertNotIn("sha", kn.read_doc(self.s, "docs/guide.md#guide"))

	def test_a_doc_that_is_not_utf8_is_not_proposed_over(self):  # AI-117: read_doc shows U+FFFD for its bad bytes; Accept would write them
		raw = b"# Guide\n\nOne \x97 two.\n"
		self.guide.write_bytes(raw)
		d = kn.read_doc(self.s, "docs/guide.md")
		with self.assertRaisesRegex(TicketError, r"^docs/guide\.md is not valid UTF-8 \(first bad byte 0x97 at offset 13,.*re-save the file as UTF-8 before editing it here$"):
			self.propose(d["content"] + "More.\n", expected=d["sha"])
		self.assertEqual((kn.edit_items(self.s), self.guide.read_bytes()), ([], raw))

	def test_a_new_doc_needs_an_existing_folder(self):
		with self.assertRaisesRegex(TicketError, r"^folder nope does not exist: docs are created in an existing folder$"):
			self.propose("# New\n", path="nope/new.md")
		self.assertEqual(kn.edit_items(self.s), [])
		self.assertFalse((self.root / "p" / "nope").exists())
		self.assertTrue(self.propose("# New\n", path="docs/new.md")["proposal"])  # the same file in a folder that exists is proposed

	def test_accept_and_reject_need_a_name(self):
		eid = self.propose()["proposal"]
		for by in ("", "   ", None):
			with self.subTest(by=by):
				with self.assertRaisesRegex(TicketError, r"^accept needs `by`: who is accepting$"):
					kn.accept_doc_edit(self.s, eid, by)
				with self.assertRaisesRegex(TicketError, r"^reject needs `by`: who is rejecting$"):
					kn.reject_doc_edit(self.s, eid, by)
		self.assertEqual([i["edit"] for i in kn.edit_items(self.s)], [eid])  # still waiting
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nOne.\n")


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

	def test_a_worker_proposes_and_a_person_accepts_over_rest(self):  # AI-84
		cfg = self.root / "p" / "tickets" / "unblockd.json"
		cfg.write_text(json.dumps({"id": "p", "agents": [{"name": "backend"}]}), encoding="utf-8")
		s = Store(self.root / "p" / "tickets")
		t = s.create({"title": "guide"}, prefix="T")["id"]
		s.claim("backend-1", t)
		d = self.r.get_doc("docs/guide.md")
		req = urllib.request.Request(f"{self.base}/api/docs/docs/guide.md", method="PUT", headers={"Content-Type": "application/json", "If-Match": d["sha"]},
		                             data=json.dumps({"text": "# Guide\n\nW.\n", "by": "backend-1", "ticket": t}).encode())
		with urllib.request.urlopen(req) as r:
			self.assertEqual(r.status, 202)
			eid = json.loads(r.read())["proposal"]
		self.assertEqual([e["edit"] for e in self.r.doc_edits()["edits"]], [eid])
		self.assertEqual(self.r.accept_doc_edit(eid, "dana")["ticket"], t)
		self.assertEqual((self.root / "p" / "docs" / "guide.md").read_bytes(), b"# Guide\n\nW.\n")
		with self.assertRaisesRegex(NotFound, rf"^no doc edit '{eid}' waiting: it was accepted, rejected or replaced by a newer edit; refresh Needs you$"):
			self.r.reject_doc_edit(eid, "dana")  # gone: 404, not any error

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


class _DocEditsCli:
	"""AI-84 through the real CLI entry (cli.main), parsed from stdout: put-doc --by --ticket --reason, doc-edits (list, --accept,
	--reject --reason). DocEditsCliLocal runs it on the folder; DocEditsCliRemote sends every command to a web server (UNBLOCKD_URL)
	through Remote.write_doc / doc_edits / accept_doc_edit / reject_doc_edit."""
	url = ""

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.root = Path(self.tmp.name)
		self.dir = project(self.root)
		(self.dir / "unblockd.json").write_text(json.dumps({"id": "p", "agents": [{"name": "backend"}]}), encoding="utf-8")
		self.s = Store(self.dir)
		self.t = self.s.create({"title": "guide"}, prefix="T")["id"]
		self.s.claim("backend-1", self.t)
		self.guide = self.root / "p" / "docs" / "guide.md"
		self.new = self.root / "new.txt"
		self.new.write_text("# Guide\n\nTwo.\n", encoding="utf-8")

	def tearDown(self):
		self.tmp.cleanup()

	def cli(self, *args, stdin=None):
		out = io.StringIO()
		env = {"UNBLOCKD_URL": self.url, "UNBLOCKD_TOKEN": "", "UNBLOCKD_BOARD": ""}
		with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), mock.patch("sys.stdin", io.StringIO(stdin or "")):
			code = cli.main(["--dir", str(self.dir), *args])
		return code, json.loads(out.getvalue())

	def propose(self, reason="say two"):
		sha = kn.doc_sha(self.guide.read_bytes())
		code, got = self.cli("doc", "docs/guide.md")  # a worker reads first: the read carries the sha it sends back (remote too: `doc PATH` crashed over UNBLOCKD_URL)
		self.assertEqual((code, got["sha"]), (0, sha))
		return self.cli("put-doc", "docs/guide.md", "--file", str(self.new), "--sha", sha, "--by", "backend-1", "--ticket", self.t, "--reason", reason)

	def test_propose_list_accept(self):
		one = kn.doc_sha(b"# Guide\n\nOne.\n")
		code, got = self.propose()
		self.assertEqual(code, 0)
		self.assertRegex(got.get("proposal") or "", r"^[0-9a-f]{10}$")
		eid = got["proposal"]
		self.assertEqual(got, {"proposal": eid, "path": "docs/guide.md", "base_sha": one,
		                       "note": "workers don't write repo docs: your edit of docs/guide.md waits in Needs you for a person to accept; carry on with the ticket"})
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nOne.\n")  # nothing written yet
		code, got = self.cli("doc-edits")
		self.assertEqual((code, list(got)), (0, ["edits"]))
		self.assertEqual(len(got["edits"]), 1)
		item = got["edits"][0]
		self.assertEqual({k: item[k] for k in ("id", "kind", "edit", "path", "by", "reason", "created", "diff_cut")},
		                 {"id": self.t, "kind": "doc_edit", "edit": eid, "path": "docs/guide.md", "by": "backend-1", "reason": "say two", "created": False, "diff_cut": False})
		self.assertEqual(item["diff"], "--- a/docs/guide.md\n+++ b/docs/guide.md\n@@ -1,3 +1,3 @@\n # Guide\n \n-One.\n+Two.\n")
		code, got = self.cli("doc-edits", "--accept", eid, "--by", "omri")
		self.assertEqual((code, got), (0, {"path": "docs/guide.md", "sha": kn.doc_sha(b"# Guide\n\nTwo.\n"), "size": 14, "created": False, "stored": "repo",
		                                   "edit": eid, "ticket": self.t}))
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nTwo.\n")
		self.assertEqual([(e["event"], e["agent"]) for e in self.s.activity(limit=2)], [("doc_accepted", "omri"), ("doc", "omri")])
		self.assertEqual(self.cli("doc-edits"), (0, {"edits": []}))

	def test_reject_and_the_errors(self):
		eid = self.propose()[1]["proposal"]
		code, got = self.cli("doc-edits", "--reject", eid, "--by", "omri", "--reason", "not now")
		self.assertEqual((code, got), (0, {"edit": eid, "path": "docs/guide.md", "ticket": self.t, "rejected": True}))
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nOne.\n")
		ev = self.s.activity(limit=1)[0]
		self.assertEqual((ev["event"], ev["agent"], ev["note"]), ("doc_rejected", "omri", "docs/guide.md proposed by backend-1: not now"))
		self.assertEqual(self.cli("doc-edits"), (0, {"edits": []}))
		self.assertEqual(self.cli("doc-edits", "--accept", eid, "--by", "omri"),
		                 (1, {"error": f"no doc edit '{eid}' waiting: it was accepted, rejected or replaced by a newer edit; refresh Needs you", "code": "not_found"}))
		eid = self.propose()[1]["proposal"]
		code, got = self.cli("doc-edits", "--accept", eid, "--by", "backend-2")  # a worker never accepts
		self.assertEqual((code, got["code"]), (1, "refused"))
		self.assertRegex(got["error"], r"^accept is a human action, and 'backend-2' is a worker")
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nOne.\n")
		code, got = self.cli("doc-edits", "--reject", eid, "--by", "backend-2", "--reason", "mine now")  # a worker never rejects either
		self.assertEqual((code, got.get("code")), (1, "refused"))
		self.assertRegex(got["error"], r"^reject is a human action, and 'backend-2' is a worker")
		self.assertEqual([i["edit"] for i in kn.edit_items(self.s)], [eid])  # still waiting for a person
		self.assertEqual(self.s.activity(limit=1)[0]["event"], "doc_proposed")  # no doc_rejected logged after it
		code, got = self.cli("put-doc", "docs/guide.md", "--file", str(self.new), "--by", "backend-1")  # no --ticket
		self.assertEqual((code, got["code"]), (1, "refused"))
		self.assertIn("CLI --ticket ID", got["error"])
		code, got = self.cli("put-doc", "docs/guide.md", "--file", str(self.new), "--sha", "0" * 64, "--by", "backend-1", "--ticket", self.t)
		self.assertEqual((code, got["code"]), (1, "conflict"))

	def test_doc_reads_awkward_paths(self):  # CORE-171: the remote read sends the path encoded; each answer equals the local read
		docs = self.root / "p" / "docs"
		for name in ("with space.md", "\u05e9\u05dc\u05d5\u05dd.md", "plus+amp&eq=.md", "100%.md", "50%20off.md"):
			(docs / name).write_text(f"# {name}\n\nBody of {name}.\n", encoding="utf-8")
		(docs / "two.md").write_text("# Two\n\n## First\n\nfirst part\n\n## Second\n\nsecond part\n", encoding="utf-8")
		for path in ("docs/with space.md", "docs/\u05e9\u05dc\u05d5\u05dd.md", "docs/plus+amp&eq=.md", "docs/100%.md", "docs/50%20off.md", "docs/two.md#Second"):  # 100%: unquote keeps a bad escape; %20 is a real one
			with self.subTest(path=path):
				want = json.loads(json.dumps(kn.read_doc(self.s, path)))
				self.assertEqual(self.cli("doc", path), (0, want))
		section = kn.read_doc(self.s, "docs/two.md#Second")["content"]
		self.assertIn("second part", section)
		self.assertNotIn("first part", section)  # a section, not the whole doc: a dropped #fragment reads all of it

	def test_a_person_writes_at_once_from_stdin(self):  # --by a non-worker: put-doc writes, no proposal
		sha = kn.doc_sha(self.guide.read_bytes())
		code, got = self.cli("put-doc", "docs/guide.md", "--file", "-", "--sha", sha, "--by", "omri", "--ticket", self.t, stdin="# Guide\n\nThree.\n")
		self.assertEqual((code, got), (0, {"path": "docs/guide.md", "sha": kn.doc_sha(b"# Guide\n\nThree.\n"), "size": 16, "created": False, "stored": "repo"}))
		self.assertEqual(self.guide.read_bytes(), b"# Guide\n\nThree.\n")
		ev = self.s.activity(limit=1)[0]
		self.assertEqual((ev["event"], ev["agent"], ev["ticket"]), ("doc", "omri", self.t))


class DocEditsCliLocal(_DocEditsCli, unittest.TestCase):
	pass


class DocEditsCliRemote(_DocEditsCli, unittest.TestCase):
	def setUp(self):
		super().setUp()
		from unblockd import web
		web.BOARDS = Boards([self.tmp.name])
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.url = f"http://127.0.0.1:{self.srv.server_port}"

	def tearDown(self):
		self.srv.shutdown()
		self.srv.server_close()
		super().tearDown()


if __name__ == "__main__":
	unittest.main()
