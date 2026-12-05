"""UI-101: when a parent's last part finishes, review boards move the parent to review with a generated "All N parts done" result;
other boards leave it todo and a hand close gets that result. Files and SQLite."""
import json
import tempfile
import unittest
from pathlib import Path

from unblockd.store import PARTS_BY, Store


class PartsDoneCases:
	def open(self, review: bool) -> Store:  # a board with or without the review gate
		raise NotImplementedError

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)

	def tearDown(self):
		self.tmp.cleanup()

	def epic(self, s: Store, n: int = 2):
		p = s.create({"title": "Epic"}, prefix="E")
		parts = [s.create({"title": f"Part {i}", "parent": p["id"]}, prefix="E") for i in range(1, n + 1)]
		return p["id"], [t["id"] for t in parts]

	def finish(self, s: Store, tid: str, ref: str = ""):
		s.claim("w-1", tid=tid)
		s.complete(tid, "w-1", "did it", refs=[ref] if ref else None)

	def test_review_board_last_part_moves_parent_to_review(self):
		s = self.open(review=True)
		pid, (a, b) = self.epic(s)
		self.finish(s, a, "https://x/pr/1")
		s.approve(a, "omri")
		self.assertEqual(s.get(pid)["status"], "todo")  # one part still open
		self.finish(s, b, "https://x/pr/2")
		self.assertEqual(s.get(pid)["status"], "todo")  # b is in review, not done yet
		s.approve(b, "omri")
		p = s.get(pid)
		self.assertEqual(p["status"], "review")
		self.assertEqual(p["result"]["by"], PARTS_BY)
		self.assertTrue(p["result"]["summary"].startswith("All 2 parts done:"), p["result"]["summary"])
		self.assertIn(a, p["result"]["summary"])
		self.assertEqual(p["result"]["refs"], ["https://x/pr/1", "https://x/pr/2"])
		self.assertEqual((p["notes"][-1]["kind"], p["notes"][-1]["by"]), ("complete", PARTS_BY))
		ev = s.activity(pid, limit=1)[0]
		self.assertEqual((ev["event"], ev["agent"], ev["note"]), ("complete", PARTS_BY, "All 2 parts done:"))
		self.assertIn(pid, [i["id"] for i in s.needs() if i["kind"] == "review"])
		s.approve(pid, "omri")  # a person closes it
		self.assertEqual(s.get(pid)["status"], "done")

	def test_reject_sends_the_parent_back_to_todo(self):
		s = self.open(review=True)
		pid, (a,) = self.epic(s, 1)
		s.update(a, {"status": "done"})  # a part closed by hand counts too
		self.assertEqual(s.get(pid)["status"], "review")
		s.reject(pid, "omri", "one more thing on the epic itself")
		p = s.get(pid)
		self.assertEqual(p["status"], "todo")
		self.assertIsNone(p.get("result"))

	def test_claimed_or_not_todo_parent_is_untouched(self):
		s = self.open(review=True)
		pid, (a,) = self.epic(s, 1)
		s.claim("lead-1", tid=pid)
		s.update(a, {"status": "done"})
		self.assertEqual(s.get(pid)["status"], "doing")  # someone holds it: their call
		q, (c,) = self.epic(s, 1)
		s.update(q, {"waiting_on": "which db?"})
		s.update(c, {"status": "done"})
		self.assertEqual(s.get(q)["status"], "todo")  # waits on a question

	def test_board_without_review_leaves_parent_todo_and_hand_close_gets_result(self):
		s = self.open(review=False)
		pid, (a, b) = self.epic(s)
		for t in (a, b):
			self.finish(s, t)
		p = s.get(pid)
		self.assertEqual(p["status"], "todo")
		self.assertIsNone(p.get("result"))
		got = s.update(pid, {"status": "done"}, by="omri")
		self.assertNotIn("warnings", got)  # no "finished without a summary"
		self.assertTrue(got["result"]["summary"].startswith("All 2 parts done:"))
		self.assertFalse(got.get("unreported"))
		back = s.update(pid, {"status": "todo"}, by="omri")  # Undo
		self.assertIsNone(back.get("result"))

	def test_parent_with_an_open_part_closed_by_hand_gets_no_result(self):
		s = self.open(review=False)
		pid, (a, b) = self.epic(s)
		self.finish(s, a)
		got = s.update(pid, {"status": "done"}, by="omri")
		self.assertIsNone(got.get("result"))
		self.assertTrue(got.get("warnings"))


class PartsDoneFiles(PartsDoneCases, unittest.TestCase):
	def open(self, review):
		d = Path(self.tmp.name) / f"p{review}" / "tickets"
		d.mkdir(parents=True)
		(d / "unblockd.json").write_text(json.dumps({"id": "p", "review": review}), encoding="utf-8")
		return Store(d)


class PartsDoneSqlite(PartsDoneCases, unittest.TestCase):
	def open(self, review):
		s = Store(f"sqlite:///{Path(self.tmp.name).as_posix()}/b{review}.db#p")
		s.update_board({"review": review}, by="omri")
		return s


if __name__ == "__main__":
	unittest.main()
