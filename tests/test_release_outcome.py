"""AI-40: release(outcome=stuck|failed_check|handoff) and complete(worked_minutes=) land on the activity events the Agents panel
reads; a handoff is not a failed attempt."""
import contextlib
import io
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd import cli
from unblockd.boards import Boards
from unblockd.store import Store, TicketError


def board(root: Path) -> Path:
	d = root / "p" / "tickets"
	d.mkdir(parents=True)
	(d / "unblockd.json").write_text(json.dumps({"id": "p"}), encoding="utf-8")
	return d


class ReleaseOutcomeTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = board(Path(self.tmp.name))
		self.s = Store(self.dir)
		self.s.create({"title": "a"}, tid="A-1")

	def tearDown(self):
		self.tmp.cleanup()

	def last(self, event):
		return next(e for e in self.s.activity("A-1", limit=50) if e["event"] == event)

	def test_outcome_is_logged_and_handoff_is_no_failed_attempt(self):
		for o in ("failed_check", "handoff", "stuck", "handoff"):
			self.s.claim("w-1", tid="A-1")
			self.s.release("A-1", "w-1", "why", outcome=o)
			self.assertEqual(self.last("release")["outcome"], o)
		got = self.s.attempts("A-1")
		self.assertEqual([a.get("release_outcome") for a in got], ["stuck", "failed_check"])
		self.assertEqual(self.s.failing(n=2)["A-1"][0]["outcome"], "released")
		self.assertNotIn("A-1", self.s.failing(n=3))  # 4 releases, 2 of them handoffs
		self.s.claim("w-1", tid="A-1")
		self.s.release("A-1", "w-1", "no outcome")
		self.assertNotIn("outcome", self.last("release"))

	def test_bad_outcome_changes_nothing(self):
		self.s.claim("w-1", tid="A-1")
		with self.assertRaisesRegex(TicketError, "outcome must be one of stuck, failed_check, handoff"):
			self.s.release("A-1", "w-1", "x", outcome="gave_up")
		self.assertEqual(self.s.get("A-1")["claim"]["agent"], "w-1")

	def test_worked_minutes(self):
		self.s.claim("w-1", tid="A-1")
		for bad in (-1, 1.5, "20", 10_081):
			with self.assertRaisesRegex(TicketError, "worked_minutes must be"):
				self.s.complete("A-1", "w-1", "done", worked_minutes=bad)
		self.s.complete("A-1", "w-1", "done", worked_minutes=20)
		self.assertEqual(self.last("complete")["worked_minutes"], 20)
		self.s.create({"title": "b"}, tid="A-2")
		self.s.claim("w-1", tid="A-2")
		self.s.complete("A-2", "w-1", "done")
		self.assertNotIn("worked_minutes", self.s.activity("A-2", limit=1)[0])

	def test_cli(self):
		self.s.claim("w-1", tid="A-1")
		with contextlib.redirect_stdout(io.StringIO()):
			self.assertEqual(cli.main(["--dir", str(self.dir), "release", "A-1", "--agent", "w-1", "--reason", "gate", "--outcome", "failed_check"]), 0)
		self.assertEqual(self.last("release")["outcome"], "failed_check")
		self.s.claim("w-1", tid="A-1")
		with contextlib.redirect_stdout(io.StringIO()):
			self.assertEqual(cli.main(["--dir", str(self.dir), "complete", "A-1", "--agent", "w-1", "--summary", "x", "--worked-minutes", "12"]), 0)
		self.assertEqual(self.last("complete")["worked_minutes"], 12)

	def test_rest_and_remote(self):
		from unblockd import web
		web.BOARDS = Boards([str(Path(self.tmp.name))])
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		try:
			r = cli.Remote(f"http://127.0.0.1:{srv.server_port}")
			r.claim("w-1", tid="A-1")
			r.release("A-1", "w-1", "to the designer", outcome="handoff")
			self.assertEqual(self.last("release")["outcome"], "handoff")
			with self.assertRaisesRegex(TicketError, "outcome must be"):
				r.release("A-1", "w-1", "x", outcome="nope")
			r.claim("w-1", tid="A-1")
			r.complete("A-1", "w-1", "x", worked_minutes=7)
			self.assertEqual(self.last("complete")["worked_minutes"], 7)
		finally:
			srv.shutdown()
			srv.server_close()


if __name__ == "__main__":
	unittest.main()
