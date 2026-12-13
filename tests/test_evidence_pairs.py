"""Before / after evidence as data (AI-72): complete(evidence=[{before?, after, caption}]) names images on the ticket (CORE-101),
stored in result.evidence; a missing, ambiguous or malformed pair refuses the complete before anything changes; every front door."""
import base64
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests.test_media import GIF, NO_PIL, board, png
from unblockd import cli, media
from unblockd.boards import Boards
from unblockd.store import Store, TicketError


class EvidencePairsTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.root = Path(tmp.name)
		self.d = board(self.root)
		self.s = Store(self.d)
		self.s.create({"title": "drawer"}, prefix="UI")
		NO_PIL.start()
		self.addCleanup(NO_PIL.stop)
		self.s.claim("frontend-1", tid="UI-1")
		self.before = media.add(self.s, "UI-1", png(), by="frontend-1", filename="drawer-light-1400.png")["name"]
		self.after = media.add(self.s, "UI-1", png(2, 2), by="frontend-1", filename="drawer-light-1400.png")["name"]
		self.phone = media.add(self.s, "UI-1", GIF, by="frontend-1", filename="drawer-light-390.gif")["name"]

	def test_pairs_are_stored_with_full_names(self):
		out = self.s.complete("UI-1", "frontend-1", "Cause: x. Fix: y.", evidence=[
			{"before": self.before, "after": self.after, "caption": "The drawer's empty sections are one chip row"},
			{"after": "drawer-light-390", "caption": "390 wide: new, nothing before"}])  # a unique label works
		ev = self.s.get("UI-1")["result"]["evidence"]
		self.assertEqual(ev, [{"before": self.before, "after": self.after, "caption": "The drawer's empty sections are one chip row"},
		                      {"after": self.phone, "caption": "390 wide: new, nothing before"}])
		self.assertEqual(out["status"], "done")
		with self.assertRaisesRegex(TicketError, "is evidence in UI-1's result"):
			media.remove(self.s, "UI-1", self.after)

	def test_bad_pairs_refuse_before_anything_changes(self):
		for ev, msg in (
				([{"before": self.before, "after": "shots/after.png", "caption": "x"}], r"evidence\[1\]\.after: bad image name 'shots/after.png'"),
				([{"after": "board-dark-1400", "caption": "x"}], r"evidence\[1\]\.after: UI-1 has no image board-dark-1400; its images: drawer-light-1400, drawer-light-390"),
				([{"after": "drawer-light-1400", "caption": "x"}], r"evidence\[1\]\.after: UI-1 has 2 images labelled drawer-light-1400: .*Name one by its full name"),
				([{"before": self.after, "after": self.after, "caption": "x"}], r"before and after are the same image"),
				([{"after": self.after}], r"evidence\[1\]: caption is required"),
				([{"after": self.after, "caption": "x", "page": "a.html"}], r"evidence\[1\]: keys are before, after, caption, not page"),
				([{"before": self.before, "caption": "x"}], r"evidence\[1\]: after is required"),
				([], r"1 to 20 pairs"),
				("drawer.html", r"evidence must be a list of pairs")):
			with self.subTest(ev=ev), self.assertRaisesRegex(TicketError, msg):
				self.s.complete("UI-1", "frontend-1", "done", evidence=ev)
		t = self.s.get("UI-1")
		self.assertEqual((t["status"], t["result"], t["claim"]["agent"]), ("doing", None, "frontend-1"))

	def test_pairs_count_as_images_for_require_evidence_and_plain_images_stay_valid(self):
		self.s.update_board({"require_evidence": True})
		self.s.complete("UI-1", "frontend-1", "done", not_verified=[], evidence=[{"after": self.phone, "caption": "phone"}])
		self.assertEqual(self.s.get("UI-1")["status"], "done")
		self.s.create({"title": "two"}, prefix="UI")
		self.s.claim("frontend-1", tid="UI-2")
		self.s.complete("UI-2", "frontend-1", "done", not_verified=[], images=["shots/board.png"])  # CORE-23's list as before
		self.assertEqual(self.s.get("UI-2")["result"]["images"], ["shots/board.png"])


class EvidenceFrontDoorTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.root = Path(tmp.name)
		self.d = board(self.root)
		s = Store(self.d)
		for title in ("one", "two", "three"):
			s.create({"title": title}, prefix="UI")
		from unblockd import web
		old = web.BOARDS
		web.BOARDS = Boards([str(self.root)])
		self.addCleanup(lambda: setattr(web, "BOARDS", old))
		self.boards = web.BOARDS
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.addCleanup(self.srv.server_close)
		self.addCleanup(self.srv.shutdown)
		self.url = f"http://127.0.0.1:{self.srv.server_port}"
		NO_PIL.start()
		self.addCleanup(NO_PIL.stop)
		(self.root / "before").mkdir()
		(self.root / "after").mkdir()
		(self.root / "before" / "board-dark-1400.png").write_bytes(png())
		(self.root / "after" / "board-dark-1400.png").write_bytes(png(2, 2))

	def run_cli(self, *argv):
		buf = io.StringIO()
		with contextlib.redirect_stdout(buf):
			code = cli.main(["--dir", str(self.d), *argv])
		return code, json.loads(buf.getvalue())

	def pair_args(self):
		return ["--pair", str(self.root / "before" / "board-dark-1400.png"), str(self.root / "after" / "board-dark-1400.png"), "Dark board: lanes line up"]

	def test_cli_uploads_local_files_and_pairs_them(self):
		self.run_cli("claim", "--agent", "frontend-1", "--id", "UI-1")
		code, out = self.run_cli("complete", "UI-1", "--agent", "frontend-1", "--summary", "done", *self.pair_args())
		self.assertEqual(code, 0, out)
		ev = Store(self.d).get("UI-1")["result"]["evidence"]
		self.assertEqual([media.label(ev[0]["before"]), media.label(ev[0]["after"]), ev[0]["caption"]], ["board-dark-1400", "board-dark-1400", "Dark board: lanes line up"])
		self.assertNotEqual(ev[0]["before"], ev[0]["after"])

	def test_remote_cli_and_rest(self):
		with mock.patch.dict(os.environ, {"UNBLOCKD_URL": self.url, "UNBLOCKD_BOARD": "proj", "UNBLOCKD_TOKEN": ""}):
			self.run_cli("claim", "--agent", "frontend-1", "--id", "UI-2")
			code, out = self.run_cli("complete", "UI-2", "--agent", "frontend-1", "--summary", "done", *self.pair_args())
			self.assertEqual(code, 0, out)
			self.run_cli("claim", "--agent", "frontend-1", "--id", "UI-3")
			code, err = self.run_cli("complete", "UI-3", "--agent", "frontend-1", "--summary", "done", "--pair", "-", "nothing-here", "x")
			self.assertEqual((code, err["code"]), (1, "refused"))
			self.assertIn("evidence[1].after: UI-3 has no image nothing-here", err["error"])
		self.assertEqual(len(Store(self.d).get("UI-2")["result"]["evidence"]), 1)
		self.assertEqual(Store(self.d).get("UI-3")["status"], "doing")

	def test_mcp_inline_upload(self):
		try:
			from unblockd import mcp_server as m
		except ImportError:
			self.skipTest("the mcp package is not installed")
		self.addCleanup(setattr, m, "BOARDS", m.BOARDS)
		m.BOARDS = self.boards
		m.claim_ticket("UI-1", agent="frontend-1", board="proj")
		m.complete("UI-1", agent="frontend-1", summary="done", board="proj", evidence=[
			{"before": "map-light-1400.png", "before_data": base64.b64encode(png()).decode(),
			 "after": "map-light-1400.png", "after_data": base64.b64encode(png(3, 3)).decode(), "caption": "Map: edges no longer cross"}])
		ev = Store(self.d).get("UI-1")["result"]["evidence"][0]
		self.assertEqual((media.label(ev["before"]), media.label(ev["after"]), ev["caption"]), ("map-light-1400", "map-light-1400", "Map: edges no longer cross"))


if __name__ == "__main__":
	unittest.main()
