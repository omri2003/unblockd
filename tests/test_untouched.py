"""AI-104: a ticket with no touches has no overlap protection. Its context suggests the files its text names (and which of them a
live claim already touches); touches set on a claimed ticket warn about live claims they overlap and about folders or globs."""
import json
import tempfile
import unittest
from pathlib import Path

from tests.test_cochange import Repo
from unblockd import cochange, knowledge as kn
from unblockd.store import Store

CFG = {"owners": [{"name": "Omri", "kind": "human"}, {"name": "Claude", "kind": "agent"}], "pillars": [{"key": "G"}], "agents": [{"name": "backend", "pillars": ["G"]}]}


class UntouchedTest(unittest.TestCase):
	def setUp(self):
		cochange._HEAD.clear()
		cochange._MODEL.clear()
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.r = Repo(Path(self.tmp.name) / "p")
		self.r.commit({"src/a.py": "a", "src/b.py": "b", "notes.md": "# n\n"})
		self.dir = self.r.root / "tickets"
		self.dir.mkdir()
		(self.dir / "unblockd.json").write_text(json.dumps(CFG), encoding="utf-8")
		self.s = Store(self.dir)
		self.s.create({"title": "held", "pillar": "G", "touches": ["src/a.py"]}, tid="G-1")
		self.s.create({"title": "Fix the parser", "pillar": "G", "body": "The bug is in a.py, called from src/b.py; see src/."}, tid="G-2")

	def test_context_suggests_the_files_the_text_names_and_their_clashes(self):
		self.s.claim("backend-1", tid="G-1")
		self.s.claim("backend-2", tid="G-2")
		ctx = kn.context(self.s, "G-2")
		self.assertEqual(ctx["named_files"], ["src/a.py", "src/b.py"])  # files only: the folder src/ is left out
		self.assertEqual(ctx["touch_clashes"], [{"path": "src/a.py", "id": "G-1", "agent": "backend-1"}])
		self.assertIn("has no touches", ctx["note"])
		self.assertIn("touch_clashes", ctx["note"])
		self.assertNotIn("named_files", kn.context(self.s, "G-1"))  # it has touches
		self.s.create({"title": "plain", "pillar": "G"}, tid="G-3")
		ctx = kn.context(self.s, "G-3")  # names nothing, but the board has workers: still asked to set touches
		self.assertNotIn("named_files", ctx)
		self.assertIn("has no touches", ctx["note"])
		self.assertIn('update_ticket(id, changes={"touches": [...]}, agent)', ctx["note"])  # the real tool's shape
		self.s.update("G-3", {"status": "done"})
		self.assertNotIn("has no touches", kn.context(self.s, "G-3")["note"])  # done: nothing left to protect

	def test_a_board_without_profiles_is_quiet_when_nothing_is_named(self):
		(self.dir / "unblockd.json").write_text(json.dumps({"owners": CFG["owners"]}), encoding="utf-8")
		s = Store(self.dir)
		s.create({"title": "plain"}, tid="T-1")
		self.assertNotIn("has no touches", kn.context(s, "T-1")["note"])

	def test_touches_set_on_a_claimed_ticket_warn_about_live_claims_and_folders(self):
		self.s.claim("backend-1", tid="G-1")
		self.s.claim("backend-2", tid="G-2")
		w = self.s.update("G-2", {"touches": ["src/a.py", "src"]}, agent="backend-2").get("warnings", [])
		self.assertTrue(any("G-1 (held by backend-1) also touches src/a.py, src" in x for x in w), w)
		self.assertTrue(any(x.startswith("src is a folder or glob") for x in w), w)
		w = self.s.update("G-2", {"touches": ["src/b.py"]}, agent="backend-2").get("warnings", [])
		self.assertFalse(any("also touches" in x or "folder" in x for x in w), w)  # no overlap, a file: quiet
		self.assertEqual(self.s.get("G-2")["touches"], ["src/b.py"])  # warnings never refuse

	def test_an_unclaimed_ticket_and_other_branches(self):
		self.s.claim("backend-1", tid="G-1", branch="g-1")
		w = self.s.update("G-2", {"touches": ["src/a.py"]}).get("warnings", [])
		self.assertFalse(any("also touches" in x for x in w), w)  # nobody holds G-2: claim_next checks it when it is claimed
		self.s.update("G-2", {"touches": []})
		self.s.claim("backend-2", tid="G-2", branch="g-2")
		w = self.s.update("G-2", {"touches": ["src/a.py"]}, agent="backend-2").get("warnings", [])
		self.assertTrue(any("G-1 (backend-1 on branch g-1) also touches src/a.py: expect a merge conflict there" in x for x in w), w)


if __name__ == "__main__":
	unittest.main()
