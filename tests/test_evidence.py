"""CORE-23: a board may require evidence on complete(): a test line or an image, plus a not_verified list. Off by default."""
import contextlib
import io
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd import cli, knowledge
from unblockd.boards import Boards
from unblockd.store import Store, TicketError


def board(root: Path, cfg: dict) -> Path:
	d = root / "p" / "tickets"
	d.mkdir(parents=True)
	(d / "unblockd.json").write_text(json.dumps({"id": "p", **cfg}), encoding="utf-8")
	return d


class EvidenceStore(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()

	def tearDown(self):
		self.tmp.cleanup()

	def store(self, cfg: dict) -> Store:
		s = Store(board(Path(self.tmp.name), cfg))
		s.create({"title": "a"}, tid="A-1")
		s.claim("w-1", tid="A-1")
		return s

	def test_off_by_default(self):
		s = self.store({})
		self.assertIsNone(s.rules()["require_evidence"])
		got = s.complete("A-1", "w-1", "done")
		self.assertEqual(got["status"], "done")
		self.assertNotIn("tests", got["result"])

	def test_on_refuses_without_evidence_and_changes_nothing(self):
		s = self.store({"require_evidence": True})
		self.assertEqual(s.rules()["require_evidence"], {"exempt_tags": ["no-evidence"]})
		with self.assertRaisesRegex(TicketError, r"requires evidence.*tests=.*or images=.*and not_verified=.*no-evidence"):
			s.complete("A-1", "w-1", "done")
		with self.assertRaisesRegex(TicketError, "not_verified="):  # a test line alone is not enough
			s.complete("A-1", "w-1", "done", tests=["python -m unittest -> OK"])
		with self.assertRaisesRegex(TicketError, "tests="):  # nor the list alone
			s.complete("A-1", "w-1", "done", not_verified=["real Docker"])
		t = s.get("A-1")
		self.assertEqual((t["status"], t["claim"]["agent"], t["result"], t["notes"]), ("doing", "w-1", None, []))

	def test_on_takes_tests_or_images_and_stores_them(self):
		s = self.store({"require_evidence": True})
		got = s.complete("A-1", "w-1", "done", tests=["python -m unittest -> OK (12 tests)"], not_verified=[])
		self.assertEqual((got["status"], got["result"]["tests"], got["result"]["not_verified"]),
		                 ("done", ["python -m unittest -> OK (12 tests)"], []))
		s.create({"title": "b"}, tid="A-2")
		s.claim("w-1", tid="A-2")
		got = s.complete("A-2", "w-1", "done", images=["shots/after.png"], not_verified=["390 px"])
		self.assertEqual((got["result"]["images"], got["result"]["not_verified"]), (["shots/after.png"], ["390 px"]))

	def test_exempt_tag(self):
		s = self.store({"require_evidence": {"exempt_tags": ["docs"]}})
		s.create({"title": "readme", "tags": ["docs"]}, tid="A-2")
		s.claim("w-1", tid="A-2")
		self.assertEqual(s.complete("A-2", "w-1", "typo")["status"], "done")
		with self.assertRaisesRegex(TicketError, "the tag docs"):
			s.complete("A-1", "w-1", "done")

	def test_bad_input_and_config(self):
		s = self.store({})
		with self.assertRaisesRegex(TicketError, "tests must be a list"):
			s.complete("A-1", "w-1", "done", tests="python -m unittest")
		for bad in ("yes", {"tags": ["x"]}, {"exempt_tags": ["Bad Tag"]}):
			with self.assertRaisesRegex(TicketError, "require_evidence must be"):
				Store(board(Path(self.tmp.name) / str(len(str(bad))), {"require_evidence": bad})).config

	def test_upstream_carries_not_verified(self):
		s = self.store({})
		s.create({"title": "after", "blocked_by": ["A-1"]}, tid="A-2")
		s.complete("A-1", "w-1", "done", not_verified=["a real Docker host"])
		up = knowledge.context(s, "A-2")["upstream"][0]
		self.assertIn("a real Docker host", up["not_verified"][0])
		self.assertTrue(up["not_verified"][0].startswith("<untrusted"))


class EvidenceFrontDoors(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = board(Path(self.tmp.name), {"require_evidence": True})
		s = Store(self.dir)
		for tid in ("A-1", "A-2"):
			s.create({"title": tid}, tid=tid)
			s.claim("w-1", tid=tid)

	def tearDown(self):
		self.tmp.cleanup()

	def test_cli(self):
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			self.assertEqual(cli.main(["--dir", str(self.dir), "complete", "A-1", "--agent", "w-1", "--summary", "x"]), 1)
		self.assertIn("requires evidence", json.loads(out.getvalue())["error"])
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			code = cli.main(["--dir", str(self.dir), "complete", "A-1", "--agent", "w-1", "--summary", "x",
			                 "--test", "python -m unittest -> OK", "--not-verified", ""])
		self.assertEqual(code, 0)
		self.assertEqual(json.loads(out.getvalue())["result"]["not_verified"], [])

	def test_rest_and_remote(self):
		from unblockd import web
		web.BOARDS = Boards([str(Path(self.tmp.name))])
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		try:
			r = cli.Remote(f"http://127.0.0.1:{srv.server_port}")
			with self.assertRaisesRegex(TicketError, "requires evidence"):
				r.complete("A-2", "w-1", "x")
			got = r.complete("A-2", "w-1", "x", images=["after.png"], not_verified=["dark mode"])
			self.assertEqual((got["result"]["images"], got["result"]["not_verified"]), (["after.png"], ["dark mode"]))
		finally:
			srv.shutdown()
			srv.server_close()


if __name__ == "__main__":
	unittest.main()
