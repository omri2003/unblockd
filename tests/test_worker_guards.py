"""Missing tools are reported and routed around; a worker session stops at the board's limit; docs come back after the resend window."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from unblockd.store import Store, TicketError

try:
	import mcp
except ImportError:  # CI runs the store tests without the mcp package
	mcp = None

CFG = {"owners": [{"name": "Omri", "kind": "human"}, {"name": "Claude", "kind": "agent"}],
       "agents": [{"name": "gui", "tags": ["ui"]}, {"name": "backend", "tags": ["ui"]}]}


class MissingToolTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		d = Path(self.tmp.name) / "tickets"
		d.mkdir()
		(d / "unblockd.json").write_text(json.dumps(CFG), encoding="utf-8")
		self.s = Store(d)
		self.s.create({"title": "fix login button", "tags": ["ui"]}, tid="UI-1")

	def tearDown(self):
		self.tmp.cleanup()

	def test_reported_skipped_by_that_profile_and_cleared_by_a_human(self):
		s = self.s
		s.claim("gui-1", tid="UI-1")
		with self.assertRaisesRegex(TicketError, "needs `why`"):
			s.release("UI-1", "gui-1", missing="browser")
		t = s.release("UI-1", "gui-1", missing="browser", why="must click the login button to test the fix")
		self.assertEqual([(n["tool"], n["profile"]) for n in t["needs"]], [("browser", "gui")])
		self.assertEqual((t["notes"][-1]["kind"], t["notes"][-1].get("pinned")), ("warning", True))
		self.assertIn("must click the login button", t["notes"][-1]["text"])
		r = s.claim_next("gui-2")  # same profile: skipped, and it waits on a human, so no "conflict" retry loop
		self.assertEqual((r["ticket"], r["reason"], r["ids"]["waiting_on_human"]), (None, "waiting", ["UI-1"]))
		with self.assertRaisesRegex(TicketError, "has no browser"):
			s.claim("gui-2", tid="UI-1")
		self.assertEqual(s.claim("backend-1", tid="UI-1")["id"], "UI-1")  # another profile may have it
		s.release("UI-1", "backend-1")
		s.update("UI-1", {"needs": []})  # the human gave gui a browser
		self.assertEqual(s.claim("gui-2", tid="UI-1")["id"], "UI-1")

	def test_needs_you_lists_it(self):
		from unblockd import web
		from unblockd.boards import Boards
		self.s.claim("gui-1", tid="UI-1")
		self.s.release("UI-1", "gui-1", missing="browser", why="click it")
		web.BOARDS = Boards(dirs=[str(self.s.dir)])
		items = [i for g in web._needs() for i in g["items"]]
		self.assertEqual([(i["id"], i["kind"], i["needs"][0]["tool"]) for i in items], [("UI-1", "stuck", "browser")])


@unittest.skipIf(mcp is None, "mcp not installed")
class SessionTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		d = Path(self.tmp.name)
		(d / "POLICY.md").write_text("how we work", encoding="utf-8")
		t = d / "tickets"
		t.mkdir()
		(t / "unblockd.json").write_text(json.dumps({"docs": ["POLICY.md"], "session_tickets": 2, "docs_resend": {"claims": 9, "minutes": 30}}), encoding="utf-8")
		import os
		self.env = mock.patch.dict(os.environ, {"TICKETS_DIR": str(t)})
		self.env.start()
		from unblockd import mcp_server as m
		self.m = m
		self.addCleanup(setattr, m, "BOARDS", m.BOARDS)
		m.BOARDS = m.bd.from_env()
		for i in range(1, 5):
			m.BOARDS.get(None).create({"title": str(i)}, tid=f"A-{i}")
		m.SENT.clear()
		m.CLAIMS.clear()
		m.DEDUPE = True

	def tearDown(self):
		self.m.DEDUPE = False
		self.env.stop()
		self.tmp.cleanup()

	def test_session_limit_and_resend_window(self):
		m = self.m
		pol = lambda r: [d for d in r["context"]["docs"] if d["path"] == "POLICY.md"][0]
		r1 = m.claim_next("w")
		self.assertEqual(pol(r1)["content"], "how we work")
		m.complete(r1["id"], "w", "done")
		r2 = m.claim_next("w")
		self.assertIsNone(pol(r2)["content"])  # within the window: not re-sent
		m.complete(r2["id"], "w", "done")
		self.assertEqual(m.claim_next("w")["reason"], "session_done")  # session_tickets = 2
		m.CLAIMS.clear()  # a new session
		for k, (h, n, at) in list(m.SENT[("", "w")].items()):
			m.SENT[("", "w")][k] = (h, n, at - 31 * 60)  # sent 31 minutes ago
		r3 = m.claim_next("w")
		self.assertEqual(pol(r3)["content"], "how we work")  # past the window: sent again
		m.complete(r3["id"], "w", "done")
		self.assertEqual(pol(m.claim_next("w", fresh=True))["content"], "how we work")  # fresh: sent again


class LeanClaimTest(unittest.TestCase):
	"""Lean claim replies: tag docs and the rules block deduped too, rule / protocol always sent, done_when once, limits as a pointer;
	the --http server dedupes only inside a next=true chain (a plain claim may be a fresh worker reusing a name)."""

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		d = Path(self.tmp.name)
		(d / "POLICY.md").write_text("how we work", encoding="utf-8")
		(d / "STYLE.md").write_text("write short", encoding="utf-8")
		t = d / "tickets"
		t.mkdir()
		(t / "unblockd.json").write_text(json.dumps({"docs": ["POLICY.md"], "docs_by_tag": {"ui": ["STYLE.md"]}, "session_tickets": 9}), encoding="utf-8")
		import os
		self.env = mock.patch.dict(os.environ, {"TICKETS_DIR": str(t)})
		self.env.start()
		from unblockd import mcp_server as m
		self.m = m
		self.addCleanup(setattr, m, "BOARDS", m.BOARDS)
		self.addCleanup(setattr, m, "DEDUPE", False)
		m.BOARDS = m.bd.from_env()
		for i in range(1, 6):
			m.BOARDS.get(None).create({"title": str(i), "tags": ["ui"], "done_when": ["it works"]}, tid=f"A-{i}")
		m.SENT.clear()
		m.CLAIMS.clear()

	def tearDown(self):
		self.env.stop()
		self.tmp.cleanup()

	def sent(self, r):
		c = r["context"]
		return {d["path"]: d.get("content") is not None for d in c["docs"]} | {b: "unchanged" not in c.get(b, {}) for b in ("rules",)}

	def test_stdio_dedupes_shared_docs_and_blocks_but_never_rule_or_protocol(self):
		m = self.m
		m.DEDUPE = True
		r1 = m.claim_next("w")
		self.assertEqual(self.sent(r1), {"POLICY.md": True, "STYLE.md": True, "rules": True})
		self.assertNotIn("done_when", r1["context"])  # top level only: it was sent twice
		self.assertEqual(r1["done_when"], ["it works"])
		self.assertIn("board_info", r1["context"]["rules"]["limits"])
		m.complete(r1["id"], "w", "done")
		r2 = m.claim_next("w")
		self.assertEqual(self.sent(r2), {"POLICY.md": False, "STYLE.md": False, "rules": False})  # the tag doc and rules too, now
		self.assertTrue(r2["context"]["rule"] and r2["context"]["protocol"])  # trust and protocol: every claim
		self.assertIn("fresh=true", r2["context"]["rules"]["unchanged"])
		m.complete(r2["id"], "w", "done")
		self.assertEqual(self.sent(m.claim_next("w", fresh=True)), {"POLICY.md": True, "STYLE.md": True, "rules": True})

	def test_cli_claim_is_lean_too(self):  # the CLI printed done_when twice and every limit (43 KB claim on the real board)
		import contextlib, io, os
		from unblockd import cli
		out = io.StringIO()
		with mock.patch.dict(os.environ, {"UNBLOCKD_URL": ""}), contextlib.redirect_stdout(out):
			self.assertEqual(cli.main(["--dir", os.environ["TICKETS_DIR"], "claim", "--agent", "w", "--id", "A-1"]), 0)
		got = json.loads(out.getvalue())
		self.assertEqual(got["done_when"], ["it works"])
		self.assertNotIn("done_when", got["context"])
		self.assertIn("board_info", got["context"]["rules"]["limits"])

	def test_http_dedupes_only_inside_a_next_chain(self):
		m = self.m  # DEDUPE False = the shared --http server
		r1 = m.claim_next("w")
		m.complete(r1["id"], "w", "done")
		r2 = m.claim_next("w")  # a plain claim: maybe a fresh worker reusing the name on a shared connection
		self.assertEqual(self.sent(r2), {"POLICY.md": True, "STYLE.md": True, "rules": True})
		r3 = m.complete(r2["id"], "w", "done", next=True)["next"]  # same worker for sure: what it just got is left out
		self.assertEqual(self.sent(r3), {"POLICY.md": False, "STYLE.md": False, "rules": False})
		m.complete(r3["id"], "w", "done")
		self.assertEqual(self.sent(m.claim_next("w")), {"POLICY.md": True, "STYLE.md": True, "rules": True})  # plain again: everything


if __name__ == "__main__":
	unittest.main()
