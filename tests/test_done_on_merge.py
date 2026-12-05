"""CORE-81: done_on_merge. complete() with a PR / MR URL waits in review until the syncer sees the merge."""
import json
import tempfile
import unittest
from pathlib import Path

from unblockd import github
from unblockd.boards import Boards
from unblockd.errors import TicketError
from unblockd.store import Store


class Forge:
	"""A forge whose merge state the test sets: number -> {"state", "merged", "failed"}."""
	by = "github"

	def __init__(self):
		self.prs = {}

	def match(self, ref):
		return github.PR_URL.match(ref)

	@staticmethod
	def label(n):
		return f"PR #{n}"

	def check(self, m, prev):
		p = self.prs[int(m.group(3))]
		return {"url": m.group(0), "number": int(m.group(3)), "title": "t", "state": p["state"], "merged": p["merged"],
		        "checks": {"passed": 1, "failed": p.get("failed", 0), "pending": 0}, "at": "x", "noted": prev.get("noted", False),
		        "forge": "github"}


def url(n):
	return f"https://github.com/o/r/pull/{n}"


class DoneOnMergeTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.tdir = Path(self.tmp.name) / "app" / "tickets"
		self.tdir.mkdir(parents=True)
		self.cfg({"title": "app", "done_on_merge": True})
		self.boards = Boards([self.tmp.name])
		self.s = self.boards.get("app")
		self.forge = Forge()
		self.sync = github.Syncer(self.boards, forges=[self.forge])

	def tearDown(self):
		self.tmp.cleanup()

	def cfg(self, c):
		(self.tdir / "unblockd.json").write_text(json.dumps(c), encoding="utf-8")

	def finish(self, tid, refs=None, **kw):
		self.s.create({"title": tid}, tid=tid)
		self.s.claim("w-1", tid=tid)
		return self.s.complete(tid, "w-1", "did it", refs=refs, **kw)

	def needs_ids(self):
		return [i["id"] for i in self.s.needs()]

	def test_pr_ref_waits_in_review_then_merge_moves_it_to_done(self):
		t = self.finish("A-1", [url(1)])
		self.assertEqual((t["status"], t["result"].get("merge_wait")), ("review", True))
		self.s.create({"title": "after", "blocked_by": ["A-1"]}, tid="A-2")
		self.assertEqual(self.s.get("A-2")["effective_status"], "pending")  # review does not unblock: done means merged
		self.forge.prs[1] = {"state": "closed", "merged": True}
		self.sync.poll()
		t = self.s.get("A-1")
		self.assertEqual(t["status"], "done")
		self.assertEqual(t["notes"][-1]["text"], "PR #1 merged — moved to done")
		self.assertEqual(self.s.get("A-2")["effective_status"], "todo")

	def test_no_pr_ref_is_done_at_once(self):
		for tid, refs in (("A-1", None), ("A-2", ["perf/branch", "abc1234"]), ("A-3", ["https://github.com/o/r/issues/4"])):
			t = self.finish(tid, refs)
			self.assertEqual(t["status"], "done", tid)
			self.assertNotIn("merge_wait", t["result"])

	def test_off_by_default_and_review_boards_unchanged(self):
		self.cfg({"title": "app"})
		self.s = Boards([self.tmp.name]).get("app")
		self.assertEqual(self.finish("A-1", [url(1)])["status"], "done")
		self.cfg({"title": "app", "review": True, "done_on_merge": True})
		self.s = Boards([self.tmp.name]).get("app")
		t = self.finish("A-2", [url(2)])
		self.assertEqual(t["status"], "review")
		self.assertNotIn("merge_wait", t["result"])  # the review gate already asks a person: no merge wait on top
		self.assertIn("A-2", self.needs_ids())

	def test_config_must_be_bool_and_rules_carry_it(self):
		self.cfg({"title": "app", "done_on_merge": "yes"})
		with self.assertRaises(TicketError):
			Store(self.tdir).config
		self.cfg({"title": "app", "done_on_merge": True})
		self.assertTrue(self.s.rules()["done_on_merge"])

	def test_needs_you_only_when_a_person_is_needed(self):
		self.finish("A-1", [url(1)])
		self.assertIn("A-1", self.needs_ids())  # the syncer has not seen it (no token, server down): a person decides
		self.forge.prs[1] = {"state": "open", "merged": False}
		self.sync.poll()
		self.assertNotIn("A-1", self.needs_ids())  # open PR, checks fine: waits for the merge, asks nobody
		self.forge.prs[1]["failed"] = 1
		self.sync.poll()
		self.assertIn("A-1", self.needs_ids())  # a failed check: a person looks
		self.forge.prs[1] = {"state": "closed", "merged": False}
		self.sync.poll()
		self.assertIn("A-1", self.needs_ids())  # closed without merging
		self.assertEqual(self.s.get("A-1")["status"], "review")

	def test_a_person_can_still_finish_it(self):
		self.finish("A-1", [url(1)])
		self.assertEqual(self.s.approve("A-1", "Omri")["status"], "done")

	def test_tickets_closed_under_it_move_with_it(self):
		self.s.create({"title": "landed here too"}, tid="A-9")
		t = self.finish("A-1", [url(1)], closes=["A-9"])
		self.assertEqual((t["status"], self.s.get("A-9")["status"]), ("review", "review"))
		self.forge.prs[1] = {"state": "closed", "merged": True}
		self.sync.poll()
		self.assertEqual((self.s.get("A-1")["status"], self.s.get("A-9")["status"]), ("done", "done"))
		self.assertIn("A-1", self.s.get("A-9")["result"]["under"])  # it carries A-1's PR ref, so the syncer reads it like A-1


if __name__ == "__main__":
	unittest.main()
