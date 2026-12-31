"""API-16: update_board changes a board's settings (unblockd.json) from every front door: checked like a hand edit, every problem
in one error with nothing written, other keys kept, one `config` event, refused for a worker."""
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

try:
	import mcp
except ImportError:
	mcp = None

CFG = {"id": "p", "title": "T", "agents": [{"name": "backend", "tags": ["api"]}], "wip_limit": 4}


def board(root: Path) -> Path:
	d = root / "p" / "tickets"
	d.mkdir(parents=True)
	(d / "unblockd.json").write_text(json.dumps(CFG, indent=2) + "\n", encoding="utf-8")
	(root / "p" / "skills").mkdir()
	(root / "p" / "skills" / "godot.md").write_text("# Godot\n", encoding="utf-8")
	return d


class UpdateBoardStore(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.dir = board(Path(self.tmp.name))
		self.s = Store(self.dir)

	def tearDown(self):
		self.tmp.cleanup()

	def raw(self) -> dict:
		return json.loads((self.dir / "unblockd.json").read_text(encoding="utf-8"))

	def test_changes_only_the_keys_sent_keeps_the_rest_and_logs_one_event(self):
		got = self.s.update_board({"wip_limit": 3, "review": True, "milestones": [{"key": "v1", "title": "First"}]}, by="omri")
		self.assertEqual(sorted(got["changed"]), ["milestones", "review", "wip_limit"])
		raw = self.raw()
		self.assertEqual((raw["title"], raw["agents"], raw["wip_limit"], raw["review"]), ("T", CFG["agents"], 3, True))
		self.assertEqual(list(raw)[:4], ["id", "title", "agents", "wip_limit"])  # key order kept, new keys at the end
		data = (self.dir / "unblockd.json").read_bytes()
		self.assertNotIn(b"\r", data)
		self.assertTrue(data.endswith(b"}\n"))
		self.assertTrue(self.s.config["review"])  # the store in hand sees it at once
		self.assertEqual(Store(self.dir).config["wip_limit"], 3)
		ev = self.s.activity(limit=1)[0]
		self.assertEqual((ev["event"], ev["agent"], ev["ticket"]), ("config", "omri", None))
		self.assertIn("wip_limit", ev["note"])

	def test_null_drops_a_key_and_an_unchanged_value_writes_nothing(self):
		got = self.s.update_board({"wip_limit": None})
		self.assertEqual(got["changed"], ["wip_limit"])
		self.assertNotIn("wip_limit", self.raw())
		self.assertIsNone(self.s.config["wip_limit"])  # back to the default
		before = (self.dir / "unblockd.json").stat().st_mtime_ns
		n = len(self.s.activity(limit=50))
		self.assertEqual(self.s.update_board({"title": "T"})["changed"], [])
		self.assertEqual((self.dir / "unblockd.json").stat().st_mtime_ns, before)
		self.assertEqual(len(self.s.activity(limit=50)), n)

	def test_every_problem_in_one_error_and_nothing_written(self):
		before = (self.dir / "unblockd.json").read_bytes()
		with self.assertRaises(TicketError) as e:
			self.s.update_board({"wip_limit": 0, "agent_tickets": "maybe", "colour": "red", "title": "New"})
		msg = str(e.exception)
		self.assertTrue(msg.startswith("3 problems, nothing changed"), msg)
		for word in ("colour", "wip_limit", "agent_tickets"):
			self.assertIn(word, msg)
		self.assertNotIn("unblockd.json:", msg)  # the file name prefix is dropped: the error names the key
		self.assertEqual((self.dir / "unblockd.json").read_bytes(), before)
		self.assertEqual(self.s.config["title"], "T")

	def test_a_key_that_needs_another_one_in_the_same_change_passes(self):
		# the agent names a skill the same change registers: checked together, not each against the old settings
		got = self.s.update_board({"agents": [{"name": "backend", "tags": ["api"], "skills": ["godot"]}],
		                           "skills": {"godot": {"path": "skills/godot.md"}}})
		self.assertEqual(sorted(got["changed"]), ["agents", "skills"])
		self.assertEqual(Store(self.dir).config["agents"][0]["skills"], ["godot"])
		with self.assertRaisesRegex(TicketError, r"^1 problem, nothing changed: \(1\) .*ghost"):  # the bad key alone is named
			self.s.update_board({"agents": [{"name": "backend", "skills": ["ghost"]}], "wip_limit": 2})
		self.assertEqual(self.s.config["wip_limit"], 4)

	def test_a_worker_is_refused_and_bad_input_says_how(self):
		with self.assertRaisesRegex(TicketError, "owner's to change.*ask_human"):
			self.s.update_board({"wip_limit": 2}, by="backend-1")
		for bad in ({}, None, [1], "x"):
			with self.assertRaisesRegex(TicketError, "changes must be an object"):
				self.s.update_board(bad)
		self.assertEqual(self.raw()["wip_limit"], 4)

	def test_expected_sha_refuses_a_stale_change_and_the_reply_gives_the_new_sha(self):
		from unblockd.errors import Conflict
		sha = Store.settings_sha(self.raw())
		got = self.s.update_board({"wip_limit": 3}, by="omri", expected=sha)
		self.assertEqual(got["sha"], Store.settings_sha(self.raw()))
		self.assertNotEqual(got["sha"], sha)
		with self.assertRaises(Conflict) as e:  # someone changed it since `sha` was read: nothing written
			self.s.update_board({"wip_limit": 2}, by="dana", expected=sha)
		self.assertIn("changed since you read them", str(e.exception))
		self.assertEqual((e.exception.extra["sha"], e.exception.extra["settings"]["wip_limit"]), (got["sha"], 3))
		self.assertEqual(self.raw()["wip_limit"], 3)
		self.s.update_board({"wip_limit": 2}, by="dana", expected=got["sha"])  # with the current sha it goes through
		self.assertEqual(self.raw()["wip_limit"], 2)
		self.assertEqual(Store.settings_sha({"a": 1, "b": 2}), Store.settings_sha({"b": 2, "a": 1}))  # key order / layout don't count

	def test_the_config_event_records_before_and_after_per_key(self):
		self.s.update_board({"wip_limit": 3, "review": True, "title": None}, by="omri")
		ev = self.s.activity(limit=1)[0]
		self.assertEqual(ev["changes"], {"review": {"before": None, "after": "true"}, "title": {"before": '"T"', "after": None},
		                                 "wip_limit": {"before": "4", "after": "3"}})
		self.s.update_board({"agents": [{"name": "backend", "tags": ["api"], "instructions": "x" * 5000}]}, by="omri")
		after = self.s.activity(limit=1)[0]["changes"]["agents"]["after"]
		self.assertTrue(after.endswith("...") and len(after) == 2003)  # one side capped at CONFIG_DIFF_MAX

	def test_set_tools_refuses_a_worker_and_records_its_change(self):
		with self.assertRaisesRegex(TicketError, "worker tool sets are the owner's.*backend-1"):
			self.s.set_tools(["claim_next", "complete", "read_doc"], {}, by="backend-1")
		self.assertNotIn("worker_tools", self.raw())
		self.s.set_tools(["claim_next", "complete", "read_doc"], {}, by="omri")
		ev = self.s.activity(limit=1)[0]
		self.assertEqual((ev["event"], ev["agent"]), ("config", "omri"))
		self.assertEqual(ev["changes"]["worker_tools"]["before"], None)

	def test_changing_the_id_warns(self):
		got = self.s.update_board({"id": "q"})
		self.assertIn("q", got["warnings"][0])

	def test_long_profile_instructions_change_and_warn_never_refuse(self):
		"""DOCS-33: agents changed with an instruction over 300 chars = saved, `changed` lists agents, one warning naming the profile's Docs."""
		got = self.s.update_board({"agents": [{"name": "backend", "tags": ["api"], "instructions": "x" * 301}]})
		self.assertEqual(got["changed"], ["agents"])
		self.assertEqual(len(got["warnings"]), 1)
		self.assertIn("profile backend: instructions are 301 chars", got["warnings"][0])
		self.assertIn("this profile's Docs", got["warnings"][0])
		self.assertNotIn("agents[]", got["warnings"][0])  # DOCS-33: words for people, not a JSON path
		self.assertEqual(len(self.raw()["agents"][0]["instructions"]), 301)
		self.assertNotIn("warnings", self.s.update_board({"wip_limit": 2}))  # agents not changed: no repeat
		self.assertNotIn("warnings", self.s.update_board({"agents": [{"name": "backend", "tags": ["api"], "instructions": "short"}]}))

	def test_sqlite_board(self):
		from unblockd import sql
		self.addCleanup(sql.disconnect)
		s = Store(f"sqlite:///{Path(self.tmp.name) / 'b.db'}#pay")
		got = s.update_board({"wip_limit": 2, "title": "Pay"})
		self.assertEqual(sorted(got["changed"]), ["title", "wip_limit"])
		self.assertEqual(Store(f"sqlite:///{Path(self.tmp.name) / 'b.db'}#pay").config["title"], "Pay")


class UpdateBoardFrontDoors(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = board(Path(self.tmp.name))
		from unblockd import web
		web.BOARDS = Boards([self.tmp.name])
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.r = cli.Remote(f"http://127.0.0.1:{self.srv.server_port}")

	def tearDown(self):
		self.srv.shutdown()
		self.srv.server_close()
		self.tmp.cleanup()

	def test_rest_and_remote(self):
		got = self.r.update_board({"wip_limit": 5}, by="dana")
		self.assertEqual((got["changed"], got["settings"]["wip_limit"]), (["wip_limit"], 5))
		self.assertEqual(Store(self.dir).activity(limit=1)[0]["agent"], "dana")
		with self.assertRaisesRegex(TicketError, "2 problems"):
			self.r.update_board({"wip_limit": -1, "review": "yes"})
		with self.assertRaisesRegex(TicketError, "worker"):
			self.r.update_board({"wip_limit": 1}, by="backend-2")
		from unblockd.errors import Conflict
		with self.assertRaises(Conflict) as e:  # a stale expected sha = 409, the current sha in the reply
			self.r.update_board({"wip_limit": 1}, by="dana", expected="0" * 64)
		self.assertEqual(e.exception.extra.get("sha"), Store.settings_sha(json.loads((self.dir / "unblockd.json").read_text(encoding="utf-8"))))
		import urllib.error
		import urllib.request
		req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}/api/config", method="PATCH",
		                             data=b'{"changes": {"wip_limit": 1}}', headers={"Content-Type": "text/plain"})
		with self.assertRaises(urllib.error.HTTPError) as e:  # CSRF: a write must be JSON
			urllib.request.urlopen(req)
		self.assertEqual(e.exception.code, 415)
		self.assertEqual(Store(self.dir).config["wip_limit"], 5)

	def test_cli(self):
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			code = cli.main(["--dir", str(self.dir), "update-board", '{"stale_days": 3}', "--by", "omri"])
		self.assertEqual(code, 0)
		self.assertEqual(json.loads(out.getvalue())["changed"], ["stale_days"])
		f = Path(self.tmp.name) / "c.json"
		f.write_text('{"wip_limit": 0}', encoding="utf-8")
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			code = cli.main(["--dir", str(self.dir), "update-board", "--file", str(f)])
		self.assertEqual(code, 1)
		self.assertIn("wip_limit", json.loads(out.getvalue())["error"])

	@unittest.skipIf(mcp is None, "mcp not installed")
	def test_mcp(self):
		from unblockd import mcp_server as m
		m.BOARDS = Boards([self.tmp.name])
		got = m.update_board({"done_window_days": 14}, agent="claude")
		self.assertEqual(got["changed"], ["done_window_days"])
		with self.assertRaisesRegex(Exception, "worker"):
			m.update_board({"done_window_days": 1}, agent="backend-1")
		with self.assertRaisesRegex(Exception, "say who is acting"):
			m.update_board({"done_window_days": 1})
		self.assertNotIn("warnings", m.board_info())  # DOCS-33: only when a profile is over 300 chars
		m.update_board({"agents": [{"name": "backend", "tags": ["api"], "instructions": "x" * 301}]}, agent="claude")
		self.assertIn("this profile's Docs", m.board_info()["warnings"][0])


if __name__ == "__main__":
	unittest.main()
