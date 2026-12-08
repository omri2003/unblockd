"""AI-75: attach_image and complete's evidence take a file path on the stdio MCP server, so a worker's screenshots never pass
through its context as base64 (and a worker whose shell refuses `base64` on files outside its folder can still attach them).
The shared --http server refuses a path: it would read its own disk for a caller."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from unblockd.boards import Boards
from tests.test_media import png

try:
	from unblockd import mcp_server as m
except ImportError:
	m = None


@unittest.skipIf(m is None, "the mcp package is not installed")
class AttachPathTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.root = Path(tmp.name)
		d = self.root / "proj" / "tickets"
		d.mkdir(parents=True)
		(d / "unblockd.json").write_text(json.dumps({"id": "proj", "title": "P"}), encoding="utf-8")
		boards = Boards([str(self.root)])
		boards.get("proj").create({"title": "ui"}, tid="UI-1")
		for k, v in (("BOARDS", boards), ("LOCAL", True)):
			p = mock.patch.object(m, k, v)
			p.start()
			self.addCleanup(p.stop)
		self.shots = self.root / "elsewhere" / "shots"  # outside any working folder of the worker
		(self.shots / "before").mkdir(parents=True)
		(self.shots / "after").mkdir(parents=True)
		(self.shots / "before" / "board-light-1400.png").write_bytes(png(rgb=(200, 30, 30)))
		(self.shots / "after" / "board-light-1400.png").write_bytes(png(rgb=(30, 160, 60)))

	def test_attach_by_path_names_it_after_the_file(self):
		out = m.attach_image("UI-1", path=str(self.shots / "after" / "board-light-1400.png"), agent="w-1", board="proj")
		self.assertEqual(out["label"], "board-light-1400")
		self.assertEqual(m.attach_image("UI-1", path=str(self.shots / "after" / "board-light-1400.png"), name="cart-dark-390.png", board="proj")["label"], "cart-dark-390")

	def test_exactly_one_source_and_a_real_file(self):
		with self.assertRaisesRegex(Exception, "path .* or data .* one of them"):
			m.attach_image("UI-1", board="proj")
		with self.assertRaisesRegex(Exception, "one of them"):
			m.attach_image("UI-1", data="AAAA", path="x.png", board="proj")
		with self.assertRaisesRegex(Exception, "no file"):
			m.attach_image("UI-1", path=str(self.shots / "nope.png"), board="proj")

	def test_the_shared_http_server_refuses_a_path(self):
		with mock.patch.object(m, "LOCAL", False):
			with self.assertRaisesRegex(Exception, "shared server can't read your files.*attach-image ID FILE"):
				m.attach_image("UI-1", path=str(self.shots / "after" / "board-light-1400.png"), board="proj")

	def test_complete_uploads_evidence_paths(self):
		m.claim_ticket("UI-1", agent="w-1", board="proj")
		m.complete("UI-1", agent="w-1", summary="greener board", board="proj", evidence=[{
			"before_path": str(self.shots / "before" / "board-light-1400.png"), "after_path": str(self.shots / "after" / "board-light-1400.png"),
			"caption": "The board, light"}])
		ev = m.BOARDS.get("proj").get("UI-1")["result"]["evidence"][0]
		self.assertTrue(ev["before"].startswith("board-light-1400.") and ev["after"].startswith("board-light-1400."))
		self.assertNotEqual(ev["before"], ev["after"])
		self.assertEqual(ev["caption"], "The board, light")

	def test_complete_confirms_the_pairs_and_warns_about_missing_views(self):  # AI-76
		s = m.BOARDS.get("proj")
		cfg = s.dir / "unblockd.json"
		cfg.write_text(json.dumps({"id": "proj", "title": "P", "pillars": [{"key": "UI", "name": "UI"}],
		                           "agents": [{"name": "frontend", "pillars": ["UI"], "evidence_views": ["light-1400", "dark-1400", "light-390"]}]}), encoding="utf-8")
		s.update("UI-1", {"pillar": "UI"})
		m.claim_ticket("UI-1", agent="frontend-1", board="proj")
		out = m.complete("UI-1", agent="frontend-1", summary="greener board", board="proj", evidence=[{
			"before_path": str(self.shots / "before" / "board-light-1400.png"), "after_path": str(self.shots / "after" / "board-light-1400.png"),
			"caption": "The board, light"}])
		ev = s.get("UI-1")["result"]["evidence"][0]
		self.assertEqual(out["evidence"], [{"before": ev["before"], "after": ev["after"], "caption": "The board, light"}])
		self.assertTrue(any("profile frontend asks for before / after pairs of light-1400, dark-1400, light-390; 1 of 3 given, missing dark-1400, light-390" in w
		                    for w in out["warnings"]), out.get("warnings"))
		for bad in (["Light 1400"], [], "light-1400"):
			cfg.write_text(json.dumps({"id": "proj", "title": "P", "evidence_views": bad}), encoding="utf-8")
			with self.assertRaisesRegex(Exception, "evidence_views must be a list"):
				type(s)(s.dir).config


if __name__ == "__main__":
	unittest.main()
