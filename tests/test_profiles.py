"""Agent profiles from the Agents panel (AI-51): match on pillars, tags and components; create / edit / delete in unblockd.json;
a preview of what a profile would get; tickets two profiles match say so (also_matches)."""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd.boards import Boards
from unblockd.cli import Remote
from unblockd.store import NotFound, Store, TicketError


class ProfilesTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		root = Path(self.tmp.name) / "p"
		self.d = root / "tickets"
		self.d.mkdir(parents=True)
		(root / "docs" / "arch").mkdir(parents=True)
		(root / "docs" / "arch" / "web.md").write_text("# Web\n\nThe HTTP server.\n", encoding="utf-8")
		(root / "docs" / "arch" / "store.md").write_text("# Store\n\nThe rules.\n", encoding="utf-8")
		(self.d / "unblockd.json").write_text(json.dumps({
			"title": "T", "owners": [{"name": "Ana", "kind": "human"}, {"name": "Claude", "kind": "agent"}],
			"pillars": [{"key": "UI"}, {"key": "AI"}],
			"agents": [{"name": "backend", "pillars": ["AI"], "tools": ["attach_file"], "lease_minutes": 30}]}), encoding="utf-8")
		self.s = Store(self.d)
		self.a = self.s.create({"title": "server bug", "pillar": "AI", "owner": "Claude"}, prefix="AI")
		self.b = self.s.create({"title": "button", "pillar": "UI", "owner": "Claude", "components": ["web"]}, prefix="UI")
		self.c = self.s.create({"title": "read papers", "owner": "Claude", "tags": ["research"]}, prefix="AI")
		self.h = self.s.create({"title": "mine", "pillar": "UI", "owner": "Ana"}, prefix="UI")

	def tearDown(self):
		self.tmp.cleanup()

	def raw(self):
		return json.loads((self.d / "unblockd.json").read_text(encoding="utf-8"))

	def test_components_route_and_the_first_match_names_the_others(self):
		self.s.set_profile({"name": "frontend", "components": ["web"]})
		self.s.set_profile({"name": "researcher", "tags": ["research"], "pillars": ["AI"]})
		got = {t["id"]: t for t in self.s.list()}
		self.assertEqual(got[self.b["id"]]["agent"], "frontend")  # by component
		self.assertEqual(got[self.c["id"]]["agent"], "researcher")  # by tag
		self.assertEqual((got[self.a["id"]]["agent"], got[self.a["id"]]["also_matches"]), ("backend", ["researcher"]))  # first wins, says so
		self.assertNotIn("also_matches", got[self.b["id"]])
		self.s.update(self.a["id"], {"tags": ["agent:researcher"]})  # pinned: no "also"
		t = self.s.get(self.a["id"])
		self.assertEqual(t["agent"], "researcher")
		self.assertNotIn("also_matches", t)

	def test_preview_counts_what_it_would_get_without_writing(self):
		before = (self.d / "unblockd.json").read_text(encoding="utf-8")
		v = self.s.profile_preview({"name": "researcher", "tags": ["research"], "pillars": ["AI"]})
		self.assertEqual(v["gets"]["count"], 1)  # c; a still goes to backend (listed first)
		self.assertEqual([x["id"] for x in v["gets"]["tickets"]], [self.c["id"]])
		self.assertEqual([(x["id"], x["profiles"], x["to"]) for x in v["double"]], [(self.a["id"], ["backend", "researcher"], "backend")])
		self.assertEqual(v["unrouted"]["count"], 1)  # b (UI, no profile); the person's ticket is not counted
		self.assertEqual((self.d / "unblockd.json").read_text(encoding="utf-8"), before)
		# editing backend in the preview (not saved): it takes UI too
		v = self.s.profile_preview({"name": "backend", "pillars": ["AI", "UI"]}, "backend")
		self.assertEqual(v["gets"]["count"], 2)
		self.assertEqual(v["unrouted"]["count"], 1)  # c
		self.assertEqual(self.s.profile_preview()["unrouted"]["count"], 2)  # the board as it is: b and c

	def test_create_edit_delete_keep_the_rest_of_the_file(self):
		v = self.s.set_profile({"name": "researcher", "tags": ["Research"], "instructions": "Cite sources.", "model": "opus"})
		self.assertEqual(v["gets"]["count"], 1)
		self.assertIn("researcher", [a["name"] for a in v["config"]["agents"]])
		self.assertEqual(self.raw()["agents"][1], {"name": "researcher", "tags": ["research"], "model": "opus", "instructions": "Cite sources."})
		self.s.set_profile({"name": "backend", "pillars": ["AI"], "instructions": "Run the tests."}, "backend")
		ag = self.raw()["agents"][0]
		self.assertEqual((ag["instructions"], ag["tools"], ag["lease_minutes"]), ("Run the tests.", ["attach_file"], 30))  # tools and lease kept
		self.assertEqual(self.raw()["title"], "T")
		gone = self.s.delete_profile("researcher")
		self.assertEqual(gone["profile"]["instructions"], "Cite sources.")
		self.assertEqual([a["name"] for a in self.raw()["agents"]], ["backend"])
		self.s.restore_profile(gone["profile"])  # Undo
		self.assertEqual(self.raw()["agents"][1]["instructions"], "Cite sources.")
		ev = [e for e in self.s.activity(limit=10) if e["event"] == "config"]
		self.assertTrue(any("new profile researcher" in (e.get("note") or "") for e in ev))

	def test_refusals(self):
		cases = (
			(({"name": "Bad Name"},), "name"),
			(({"name": "x", "pillars": ["NOPE"]},), "not a Pillar"),
			(({"name": "x", "tags": ["agent:backend"]},), "pins one ticket"),
			(({"name": "x", "components": ["nope"]},), "unknown component"),
			(({"name": "x", "skills": ["ghost"]},), "skills registry"),
			(({"name": "x", "colour": "red"},), "unknown key"),
			(({"name": "x", "model": "a\nb"},), "one line"),
			(({"name": "backend"},), "already a profile"),
			(({"name": "backend-ops"},), "share worker names"),
			(({"name": "other"}, "backend"), "keeps its name"),
		)
		for args, word in cases:
			with self.subTest(word=word), self.assertRaisesRegex(TicketError, word):
				self.s.set_profile(*args)
		with self.assertRaisesRegex(TicketError, "worker"):
			self.s.set_profile({"name": "x"}, by="backend-1")
		with self.assertRaises(NotFound):
			self.s.set_profile({"name": "ghost"}, "ghost")
		with self.assertRaises(NotFound):
			self.s.delete_profile("ghost")
		self.s.update(self.b["id"], {"tags": ["agent:backend"]})
		with self.assertRaisesRegex(TicketError, f"remove that tag first.*|{self.b['id']}"):
			self.s.delete_profile("backend")
		self.assertEqual([a["name"] for a in self.raw()["agents"]], ["backend"])

	def test_first_profile_warns_about_worker_names(self):
		(self.d / "unblockd.json").write_text(json.dumps({"title": "T"}), encoding="utf-8")
		s = Store(self.d)
		v = s.set_profile({"name": "researcher", "tags": ["research"]})
		self.assertIn("researcher-1", v["warnings"][0])
		self.assertNotIn("warnings", s.set_profile({"name": "frontend"}))

	def test_long_instructions_warn_never_refuse(self):
		"""DOCS-33: over INSTRUCTIONS_SOFT (300 chars) the profile is saved and the reply says how to fix it (the profile's Docs)."""
		from unblockd.store import INSTRUCTIONS_SOFT, PROFILE_TEXT_MAX
		self.assertEqual(INSTRUCTIONS_SOFT, 300)
		ok = self.s.set_profile({"name": "backend", "pillars": ["AI"], "instructions": "x" * 300}, "backend")
		self.assertNotIn("warnings", ok)
		got = self.s.set_profile({"name": "backend", "pillars": ["AI"], "instructions": "x" * 301}, "backend")
		self.assertEqual(got["warnings"], ["profile backend: instructions are 301 chars; keep one or two lines here and put the rest "
		                                   "in a Markdown doc in this profile's Docs (sent to that profile's workers)"])
		self.assertEqual(len(self.raw()["agents"][0]["instructions"]), 301)  # saved anyway
		with self.assertRaisesRegex(TicketError, "instructions: up to 4000"):  # the hard cap is unchanged
			self.s.set_profile({"name": "backend", "instructions": "x" * (PROFILE_TEXT_MAX + 1)}, "backend")
		first = Store.profile_warnings([{"name": "a", "instructions": "y" * 400}, {"name": "b", "instructions": "z"}, {"name": "c"}, "junk"])
		self.assertEqual(len(first), 1)
		self.assertIn("profile a: instructions are 400 chars", first[0])
		self.assertEqual(Store.profile_warnings(None), [])
		gone = self.s.delete_profile("backend")  # Undo of a delete warns like a save (DOCS-33)
		back = self.s.restore_profile(gone["profile"])
		self.assertEqual((back["restored"], back["warnings"]), ("backend", got["warnings"]))
		self.s.set_profile({"name": "backend", "instructions": "short"}, "backend")
		self.assertNotIn("warnings", self.s.restore_profile(self.s.delete_profile("backend")["profile"]))  # none: no key

	def test_first_board_profile_and_long_instructions_both_warn(self):
		(self.d / "unblockd.json").write_text(json.dumps({"title": "T"}), encoding="utf-8")
		v = Store(self.d).set_profile({"name": "researcher", "instructions": "r" * 350})
		self.assertEqual(len(v["warnings"]), 2)
		self.assertIn("researcher-1", v["warnings"][0])
		self.assertIn("this profile's Docs", v["warnings"][1])

	def test_example_board_has_no_long_instructions(self):
		"""DOCS-33: the demo board follows the rule (one or two lines per profile; the rest in agents[].docs)."""
		import shutil
		ex = Path(self.tmp.name) / "ex"
		shutil.copytree(Path(__file__).resolve().parent.parent / "example", ex)  # a copy: loading writes runtime files
		agents = Store(ex / "tickets").config["agents"]
		self.assertTrue(agents)
		self.assertTrue(all(len(a.get("instructions", "")) <= 300 for a in agents))
		self.assertEqual(Store.profile_warnings(agents), [])

	def test_meta_warns_only_when_a_profile_is_over(self):
		from unblockd import web
		web.BOARDS = Boards([self.tmp.name])
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		meta = lambda: json.loads(urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/api/meta").read())
		try:
			self.assertNotIn("warnings", meta())
			self.s.set_profile({"name": "backend", "pillars": ["AI"], "instructions": "x" * 301}, "backend")
			self.assertIn("this profile's Docs", meta()["warnings"][0])
		finally:
			srv.shutdown()
			srv.server_close()

	def test_rest_and_remote(self):
		from unblockd import web
		web.BOARDS = Boards([self.tmp.name])
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		try:
			r = Remote(f"http://127.0.0.1:{srv.server_port}")
			self.assertEqual(r.profile_preview({"name": "researcher", "tags": ["research"]})["gets"]["count"], 1)
			self.assertEqual(r.profile_preview()["unrouted"]["count"], 2)
			self.assertEqual(r.set_profile({"name": "researcher", "tags": ["research"]})["gets"]["count"], 1)
			self.assertEqual(r.set_profile({"name": "researcher", "tags": ["research", "papers"]}, "researcher")["profile"], "researcher")
			gone = r.delete_profile("researcher")
			self.assertEqual(gone["profile"]["tags"], ["research", "papers"])
			r.restore_profile(gone["profile"])
			self.assertEqual([a["name"] for a in self.raw()["agents"]], ["backend", "researcher"])
			with self.assertRaisesRegex(TicketError, "already a profile"):
				r.set_profile({"name": "backend"})
			req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/profiles", method="POST",
			                             data=json.dumps({"profile": {"name": "docs-writer"}}).encode(), headers={"Content-Type": "application/json"})
			with urllib.request.urlopen(req) as resp:
				self.assertEqual(resp.status, 201)
		finally:
			srv.shutdown()
			srv.server_close()


if __name__ == "__main__":
	unittest.main()
