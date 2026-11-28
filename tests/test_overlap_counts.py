"""CORE-91: claims refused for overlapping touches are counted in the runtime doc `overlaps` (no activity event), so we can see
whether file-level touches really block work."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from unblockd import cli
from unblockd import store as st
from unblockd.store import Store, TicketError


class OverlapCountTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: SQLite keeps the db file open
		self.addCleanup(self.tmp.cleanup)
		self.s = self.open()
		self.s.create({"title": "a", "touches": ["src/store.py"]}, tid="CORE-1")
		self.s.create({"title": "b", "touches": ["src/store.py", "src/web.py"]}, tid="CORE-2")
		self.s.create({"title": "c", "touches": ["src/*.py"]}, tid="CORE-3")
		self.s.claim("w-1", tid="CORE-1")

	def open(self):
		return Store(Path(self.tmp.name) / "tickets")

	def events(self):
		return len(self.s.activity(limit=100_000))

	def test_ten_retries_count_ten_and_log_nothing(self):
		before = self.events()
		for _ in range(10):
			self.assertEqual(self.s.claim_next("w-2")["reason"], "conflict")
		self.assertEqual(self.events(), before)  # no activity event, so no webhook line either
		o = self.s.overlaps()
		self.assertEqual((o["pairs_total"], o["refusals"]), (2, 20))
		row = next(p for p in o["pairs"] if p["ticket"] == "CORE-2")
		self.assertEqual((row["holder"], row["agent"], row["files"], row["count"]), ("CORE-1", "w-1", ["src/store.py"], 10))
		self.assertLessEqual(row["first"], row["last"])

	def test_claim_by_id_refusal_is_counted_and_still_refused(self):
		for _ in range(3):
			with self.assertRaises(TicketError) as e:
				self.s.claim("w-2", tid="CORE-3")
			self.assertIn("its touches overlap CORE-1", str(e.exception))
		self.assertEqual(self.s.overlaps()["pairs"], [{**self.s.overlaps()["pairs"][0], "ticket": "CORE-3", "holder": "CORE-1", "count": 3}])
		with self.assertRaises(TicketError):  # another reason (a missing ticket) is not an overlap: nothing counted
			self.s.claim("w-2", tid="CORE-9")
		self.assertEqual(self.s.overlaps()["refusals"], 3)

	def test_other_branch_and_blocked_tickets_are_not_counted(self):
		self.s.create({"title": "d", "touches": ["src/store.py"], "blocked_by": ["CORE-2"]}, tid="CORE-4")  # blocked: overlap is not why
		self.s.release("CORE-1", "w-1")
		self.s.claim("w-1", tid="CORE-1", branch="one")
		self.assertEqual(self.s.claim_next("w-2", branch="two")["id"], "CORE-2")  # apart: a warning, not a refusal
		self.assertEqual(self.s.overlaps()["refusals"], 0)

	def test_cap_drops_the_least_recently_refused(self):
		with mock.patch.object(st, "OVERLAPS_MAX", 2):
			self.s.claim_next("w-2")  # CORE-2 and CORE-3 vs CORE-1
			self.s.create({"title": "e", "touches": ["src/store.py"]}, tid="CORE-5")
			self.s.claim_next("w-2")  # all three refused again: CORE-5 is the newest row, the oldest goes
			self.assertEqual(self.s.overlaps()["pairs_total"], 2)
			self.assertIn("CORE-5", [p["ticket"] for p in self.s.overlaps()["pairs"]])

	def test_reset(self):
		self.s.claim_next("w-2")
		held = self.s.overlaps(reset=True)
		self.assertEqual((held["refusals"], held["reset"]), (2, True))
		self.assertEqual(self.s.overlaps(), {"pairs": [], "pairs_total": 0, "refusals": 0, "since": None})


class OverlapCountSqliteTest(OverlapCountTest):
	def open(self):
		from unblockd import sql
		self.addCleanup(sql.disconnect)
		return Store(f"sqlite:///{Path(self.tmp.name) / 'b.db'}#game")


class OverlapCountCliTest(unittest.TestCase):
	def test_cli(self):
		with tempfile.TemporaryDirectory() as d:
			s = Store(Path(d) / "tickets")
			s.create({"title": "a", "touches": ["x.py"]}, tid="A-1")
			s.create({"title": "b", "touches": ["x.py"]}, tid="A-2")
			s.claim("w-1", tid="A-1")
			s.claim_next("w-2")

			def run(*a):
				out = io.StringIO()
				with contextlib.redirect_stdout(out):
					self.assertEqual(cli.main(["--dir", str(s.dir), *a]), 0)
				return json.loads(out.getvalue())
			self.assertEqual(run("overlaps")["pairs"][0]["count"], 1)
			self.assertTrue(run("overlaps", "--reset")["reset"])
			self.assertEqual(run("overlaps")["refusals"], 0)


	def test_rest_and_remote(self):
		import threading
		from http.server import ThreadingHTTPServer
		from unblockd import web
		from unblockd.boards import Boards
		with tempfile.TemporaryDirectory() as d:
			(Path(d) / "game" / "tickets").mkdir(parents=True)
			(Path(d) / "game" / "tickets" / "unblockd.json").write_text("{}", encoding="utf-8")  # a board (opt-in)
			s = Store(Path(d) / "game" / "tickets")
			s.create({"title": "a", "touches": ["x.py"]}, tid="A-1")
			s.create({"title": "b", "touches": ["x.py"]}, tid="A-2")
			s.claim("w-1", tid="A-1")
			self.addCleanup(setattr, web, "BOARDS", web.BOARDS)
			web.BOARDS = Boards([d])
			srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
			threading.Thread(target=srv.serve_forever, daemon=True).start()
			try:
				r = cli.Remote(f"http://127.0.0.1:{srv.server_port}")
				self.assertEqual(r.claim_next("w-2")["reason"], "conflict")
				self.assertEqual(r.overlaps()["refusals"], 1)
				self.assertEqual(r.overlaps(reset=True)["pairs"][0]["ticket"], "A-2")
				self.assertEqual(r.overlaps()["pairs"], [])
			finally:
				srv.shutdown()
				srv.server_close()


if __name__ == "__main__":
	unittest.main()
