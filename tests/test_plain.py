"""AI-77: complete(plain=...) stores the owner's plain-words summary as result.plain; a review board warns when it is missing."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from unblockd import cli
from unblockd.store import Store, TicketError


class PlainTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.dir = Path(tmp.name) / "p" / "tickets"
		self.dir.mkdir(parents=True)
		self.cfg({"review": True})
		for i in (1, 2, 3):
			Store(self.dir).create({"title": f"t{i}"}, tid=f"T-{i}")

	def cfg(self, extra):
		(self.dir / "unblockd.json").write_text(json.dumps({"id": "p", **extra}), encoding="utf-8")
		return Store(self.dir)

	def test_stored_and_no_warning(self):
		s = Store(self.dir)
		s.claim("w-1", tid="T-1")
		t = s.complete("T-1", "w-1", "Cause: x. Fix: y. Tests: z.", plain="  The board now says when work waits for your review.  ")
		self.assertEqual(t["result"]["plain"], "The board now says when work waits for your review.")
		self.assertFalse(any("plain=" in w for w in t.get("warnings", [])))

	def test_missing_warns_on_a_review_board_only(self):
		s = Store(self.dir)
		s.claim("w-1", tid="T-1")
		t = s.complete("T-1", "w-1", "Cause: x.")
		self.assertTrue(any("waiting for review without plain=" in w for w in t["warnings"]))
		self.assertNotIn("plain", t["result"])
		s = self.cfg({})
		s.claim("w-1", tid="T-2")
		self.assertFalse(any("plain=" in w for w in s.complete("T-2", "w-1", "Cause: x.").get("warnings", [])))

	def test_bad_plain_refused_before_anything_changes(self):
		s = Store(self.dir)
		s.claim("w-1", tid="T-1")
		for bad in ("", "two\nlines", "x" * 401, 5):
			with self.assertRaisesRegex(TicketError, "plain must be 1-3 plain sentences on one line, up to 400"):
				s.complete("T-1", "w-1", "Cause: x.", plain=bad)
		self.assertEqual(s.get("T-1")["status"], "doing")

	def test_cli(self):
		Store(self.dir).claim("w-1", tid="T-3")
		with contextlib.redirect_stdout(io.StringIO()) as out:
			code = cli.main(["--dir", str(self.dir), "complete", "T-3", "--agent", "w-1", "--summary", "Cause: x.", "--plain", "It is faster."])
		self.assertEqual(code or 0, 0, out.getvalue())
		self.assertEqual(Store(self.dir).get("T-3")["result"]["plain"], "It is faster.")


if __name__ == "__main__":
	unittest.main()
