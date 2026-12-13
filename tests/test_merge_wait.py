"""CORE-102: approved is not done. Approving work whose PR or branch is not merged keeps it in review, approved, until the merge."""
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd import github
from unblockd.boards import Boards
from unblockd.errors import TicketError
from unblockd.store import Store
from tests.test_github import PRS, Fake, pr

PR = "https://github.com/o/r/pull/7"


class MergeWaitTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.tdir = Path(self.tmp.name) / "game" / "tickets"
		self.tdir.mkdir(parents=True)
		(self.tdir / "unblockd.json").write_text(json.dumps({"title": "game", "review": True}), encoding="utf-8")
		self.s = Store(self.tdir)

	def tearDown(self):
		self.tmp.cleanup()

	def finished(self, tid, refs=None):
		self.s.create({"title": tid}, tid=tid)
		self.s.claim("w-1", tid=tid)
		return self.s.complete(tid, "w-1", "built it", refs=refs)

	def test_no_pr_or_branch_approve_is_done_as_before(self):
		self.finished("T-1", refs=["patch .claude/x/01-T-1.patch"])
		t = self.s.approve("T-1", "omri")
		self.assertEqual(t["status"], "done")
		self.assertNotIn("merge", t["result"])
		self.assertEqual(t["notes"][-1]["text"], "Approved by omri")

	def test_pr_keeps_it_in_review_approved_and_blocking(self):
		self.finished("T-1", refs=[PR])
		self.s.create({"title": "next", "blocked_by": ["T-1"]}, tid="T-2")
		t = self.s.approve("T-1", "omri")
		self.assertEqual((t["status"], t["result"]["approved_by"], t["result"]["merge"]), ("review", "omri", {"pr": PR}))
		self.assertTrue(t["result"]["approved_at"])
		self.assertFalse(t["done_at"])
		self.assertEqual((t["notes"][-1]["kind"], t["notes"][-1]["text"]), ("approved", "Approved by omri; waits for PR #7 to merge"))
		self.assertEqual(self.s.activity("T-1", 1)[0]["event"], "approved")
		self.assertTrue(Store.waiting_merge(t))
		self.assertEqual(self.s.get("T-2")["effective_status"], "pending")  # dependents wait for the merge
		self.assertEqual(self.s.needs(), [])  # approved: nothing left to decide
		with self.assertRaisesRegex(TicketError, "already approved by omri and waits for PR #7 to merge"):
			self.s.approve("T-1", "dana")

	def test_a_gitlab_merge_request_waits_the_same_way(self):
		mr = "https://gitlab.example.com/team/sub/app/-/merge_requests/12"
		self.finished("T-1", refs=[mr])
		t = self.s.approve("T-1", "omri")
		self.assertEqual((t["status"], t["result"]["merge"]), ("review", {"pr": mr}))
		self.assertEqual(t["notes"][-1]["text"], "Approved by omri; waits for MR !12 to merge")
		t = self.s.merged("T-1", "gitlab", "MR !12 merged — moved to done")
		self.assertEqual((t["status"], t["result"]["merge"]["merged_by"]), ("done", "gitlab"))

	def test_the_merge_of_a_last_part_sends_its_parent_to_review(self):
		self.s.create({"title": "epic"}, tid="E-1")
		self.s.create({"title": "part", "parent": "E-1"}, tid="T-1")
		self.s.claim("w-1", tid="T-1")
		self.s.complete("T-1", "w-1", "built it", refs=[PR])
		self.s.approve("T-1", "omri")
		self.assertEqual(self.s.get("E-1")["status"], "todo")  # approved, not merged: the part is not done yet
		self.s.merged("T-1", "github", "PR #7 merged — moved to done")
		self.assertEqual(self.s.get("E-1")["status"], "review")  # UI-101, as approve() does when nothing waits

	def test_undo_withdraws_a_waiting_approval(self):
		self.finished("T-1", refs=[PR])
		with self.assertRaisesRegex(TicketError, "nothing to undo"):
			self.s.approve("T-1", "omri", undo=True)
		self.s.approve("T-1", "omri")
		t = self.s.approve("T-1", "omri", undo=True)
		self.assertEqual(t["status"], "review")
		for k in ("approved_by", "approved_at", "merge"):
			self.assertNotIn(k, t["result"])
		self.assertEqual(self.s.activity("T-1", 1)[0]["event"], "unapproved")
		self.assertEqual([i["id"] for i in self.s.needs()], ["T-1"])  # back in Needs you

	def test_merged_moves_waiting_work_to_done(self):
		self.finished("T-1", refs=[PR])
		self.s.approve("T-1", "omri")
		t = self.s.merged("T-1", "github", "PR #7 merged — moved to done")
		self.assertEqual(t["status"], "done")
		self.assertTrue(t["done_at"])
		self.assertEqual((t["result"]["approved_by"], t["result"]["merge"]["pr"], t["result"]["merge"]["merged_by"]), ("omri", PR, "github"))
		self.assertEqual((t["notes"][-1]["by"], t["notes"][-1]["text"]), ("github", "PR #7 merged — moved to done"))
		self.assertEqual(self.s.activity("T-1", 1)[0]["event"], "done")
		self.assertIsNone(self.s.merged("T-1", "github", "again"))  # done already: nothing written
		self.assertEqual(len(self.s.get("T-1")["notes"]), len(t["notes"]))

	def test_undo_of_an_approval_that_went_straight_to_done_still_works(self):
		self.finished("T-1")
		self.s.approve("T-1", "omri")
		t = self.s.update("T-1", {"status": "review"})
		self.assertNotIn("approved_by", t["result"])


class GithubMergeTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		tdir = Path(self.tmp.name) / "game" / "tickets"
		tdir.mkdir(parents=True)
		(tdir / "unblockd.json").write_text(json.dumps({"title": "game", "review": True}), encoding="utf-8")
		self.boards = Boards([self.tmp.name])
		self.s = self.boards.get("game")
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.sync = github.Syncer(self.boards, "tok", f"http://127.0.0.1:{self.srv.server_port}")
		PRS.clear()

	def tearDown(self):
		self.srv.shutdown()
		self.srv.server_close()
		self.tmp.cleanup()

	def test_approved_pr_waits_then_the_merge_moves_it_to_done(self):
		self.s.create({"title": "a"}, tid="T-1")
		self.s.claim("w-1", tid="T-1")
		self.s.complete("T-1", "w-1", "built it", refs=[PR])
		self.s.approve("T-1", "omri")
		PRS[7] = pr(7)
		self.sync.poll()
		self.assertEqual(self.s.get("T-1")["status"], "review")
		PRS[7] = pr(7, "closed", True)
		self.sync.poll()
		t = self.s.get("T-1")
		self.assertEqual(t["status"], "done")
		self.assertEqual((t["result"]["approved_by"], t["result"]["merge"]["merged_by"]), ("omri", "github"))
		self.assertEqual(t["notes"][-1]["text"], "PR #7 merged — moved to done")


if __name__ == "__main__":
	unittest.main()
