"""CORE-81: done_on_merge. complete() with a PR / MR URL waits in review until the syncer sees the merge."""
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from unblockd import github
from unblockd.boards import Boards
from unblockd.errors import TicketError
from datetime import date

from unblockd.store import Store, _now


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
		        "merged_at": p.get("merged_at", "2999-01-01T00:00:00Z" if p["merged"] else ""),
		        "checks": {"passed": 1, "failed": p.get("failed", 0), "pending": 0}, "at": _now(), "noted": prev.get("noted", False),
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

	def reload(self, c):
		self.cfg(c)
		self.boards = Boards([self.tmp.name])
		self.s = self.boards.get("app")
		self.sync = github.Syncer(self.boards, forges=[self.forge])

	def test_needs_you_again_when_the_setting_is_turned_off(self):  # fix 1
		self.finish("A-1", [url(1)])
		self.forge.prs[1] = {"state": "open", "merged": False}
		self.sync.poll()
		self.assertNotIn("A-1", self.needs_ids())
		self.reload({"title": "app"})
		self.assertIn("A-1", self.needs_ids())  # still in review, nothing waits for a merge any more: a person decides

	def test_closed_tickets_wait_for_the_merge_too(self):  # fix 2a
		self.s.create({"title": "landed here too"}, tid="A-9")
		self.finish("A-1", [url(1)], closes=["A-9"])
		self.assertTrue(self.s.get("A-9")["result"].get("merge_wait"))
		self.forge.prs[1] = {"state": "open", "merged": False}
		self.sync.poll()
		self.assertEqual([i for i in ("A-1", "A-9") if i in self.needs_ids()], [])  # both hidden while the PR is open, not just A-1

	def test_closed_reopened_closed_gets_a_note_each_time(self):  # fix 2b
		self.finish("A-1", [url(1)])
		closed = lambda: sum("closed without merging" in n["text"] for n in self.s.get("A-1")["notes"])
		for state, want in (("closed", 1), ("closed", 1), ("open", 1), ("closed", 2)):
			self.forge.prs[1] = {"state": state, "merged": False}
			self.sync.poll()
			self.assertEqual(closed(), want, state)

	def test_the_syncer_does_not_warn_itself(self):  # fix 3
		self.finish("A-1", [url(1)])
		self.forge.prs[1] = {"state": "open", "merged": False}
		self.sync.poll()  # prs.json: A-1 open, as when the syncer moves it right after the merge
		self.assertNotIn("warnings", self.s.update("A-1", {"status": "done"}, by="github"))

	def test_an_unchanged_poll_writes_nothing(self):  # fix 4
		self.finish("A-1", [url(1)])
		self.forge.prs[1] = {"state": "open", "merged": False}
		writes, put = [], type(self.s.backend).put_doc
		with mock.patch.object(type(self.s.backend), "put_doc", lambda be, name, doc: (writes.append(name), put(be, name, doc))):
			self.sync.poll()
			self.sync.poll()  # only `at` differs
			self.assertEqual(writes, ["prs"])
			self.forge.prs[1]["failed"] = 1
			self.sync.poll()
			self.assertEqual(writes, ["prs", "prs"])

	def test_same_head_skips_the_check_calls(self):  # fix 5
		gh, calls = github.GitHub("t"), []
		head = {"sha": "aaa"}
		def get(path):
			calls.append(path)
			if "/pulls/" in path:
				return {"head": dict(head), "state": "open", "merged": False, "title": "t"}
			if path.endswith("check-runs"):
				return {"check_runs": [{"status": "completed", "conclusion": "success"}]}
			return {"statuses": []}
		gh._get = get
		m = github.PR_URL.match(url(3))
		e = gh.check(m, {})
		self.assertEqual(len(calls), 3)
		e = gh.check(m, e)
		self.assertEqual((len(calls), e["checks"]["passed"]), (4, 1))  # same head, nothing pending: PR only
		head["sha"] = "bbb"
		gh.check(m, e)
		self.assertEqual(len(calls), 7)  # new head: checks read again
		self.assertEqual(github.settled({"sha": "bbb", "checks": {"passed": 1, "failed": 0, "pending": 1}}, "bbb"), None)  # still running: ask again

	def test_a_merge_older_than_the_claim_does_not_close_it(self):  # fix 6
		t = self.finish("A-1", [url(1)])
		self.assertTrue(t["result"].get("claimed_at"))
		self.forge.prs[1] = {"state": "merged", "merged": True, "merged_at": "2001-01-01T00:00:00Z"}
		self.sync.poll()
		self.sync.poll()
		t = self.s.get("A-1")
		self.assertEqual(t["status"], "review")
		self.assertEqual(sum("before A-1 was claimed" in n["text"] for n in t["notes"]), 1)
		self.assertIn("A-1", self.needs_ids())  # a person decides

	def test_hand_done_while_the_pr_is_open_warns_even_with_the_setting_off(self):  # fix 7
		self.reload({"title": "app", "review": True})
		for tid, n in (("A-1", 1), ("A-2", 2)):
			self.finish(tid, [url(n)])
			self.forge.prs[n] = {"state": "open", "merged": False, "failed": 1}
		self.sync.poll()
		t = self.s.approve("A-1", "Omri")
		self.assertEqual(t["status"], "done")  # never refused
		self.assertIn("A-1 is done but PR #1 is still open (checks: 1 passed, 1 failed, 0 pending)", t["warnings"][0])
		t = self.s.update("A-2", {"status": "done"}, by="Omri")
		self.assertEqual(t["status"], "done")
		self.assertIn("PR #2 is still open", t["warnings"][0])
		self.forge.prs[3] = {"state": "open", "merged": False}
		self.finish("A-3", [url(3)])
		self.assertNotIn("warnings", self.s.approve("A-3", "Omri"))  # nothing in the cache about it: no warning
		self.s.create({"title": "no summary"}, tid="A-4")  # done by hand with no result: both warnings, the PR one too
		self.s.backend.put_doc("prs", {**self.s.backend.get_doc("prs"), "A-4": {"state": "open", "number": 4, "forge": "github"}})
		w = self.s.update("A-4", {"status": "done"}, by="Omri")["warnings"]
		self.assertEqual((len(w), "PR #4 is still open" in w[1]), (2, True), w)

	def test_complete_warns_about_a_branch_with_no_pr(self):  # fix 8
		for tid in ("A-1", "A-2"):
			self.s.create({"title": tid}, tid=tid)
		(self.s.rt / "branches.json").write_text(json.dumps({"branches": [
			{"name": f"fix/{tid.lower()}", "sha": tid, "at": date.today().isoformat(), "commits": 2, "tickets": {tid: ["name"]}}
			for tid in ("A-1", "A-2")]}), encoding="utf-8")
		self.s.claim("w-1", tid="A-1")
		w = self.s.complete("A-1", "w-1", "did it", refs=["abc1234"]).get("warnings", [])
		self.assertTrue(any("branch fix/a-1 but complete named no pull / merge request" in x for x in w), w)
		self.s.claim("w-1", tid="A-2")
		w = self.s.complete("A-2", "w-1", "did it", refs=[url(2)]).get("warnings", [])
		self.assertFalse(any("named no pull" in x for x in w), w)


if __name__ == "__main__":
	unittest.main()
