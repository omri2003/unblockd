"""CORE-90: claim_gate "tag:<tag>" = claim_next and work_plan hand out only ready tickets a human tagged (default off).
claim_ticket(id) by a worker (a name matching a profile) refuses an untagged one; a person may take it (with a warning); the worker's
own lapsed claim is still taken back; gated tickets count as waiting on a human; Needs you counts them."""
import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd import cli
from unblockd.boards import Boards
from unblockd.store import Store, TicketError

CFG = {"owners": [{"name": "Omri", "kind": "human"}, {"name": "Claude", "kind": "agent"}],
       "agents": [{"name": "backend", "tags": ["api"]}]}


class ClaimGateTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: SQLite keeps the db file open
		self.addCleanup(self.tmp.cleanup)
		self.s = self.open({**CFG, "claim_gate": "tag:go"})
		self.s.create({"title": "big", "tags": ["api"], "priority": "P0"}, tid="API-1")  # best score, but nobody said go
		self.s.create({"title": "small", "tags": ["api", "go"], "priority": "P3"}, tid="API-2")
		self.s.create({"title": "mine", "tags": ["api"], "owner": "Omri"}, tid="API-3")  # a person's: never gated, never handed out

	def open(self, cfg):
		d = Path(self.tmp.name) / "tickets"
		d.mkdir(exist_ok=True)
		(d / "unblockd.json").write_text(json.dumps(cfg), encoding="utf-8")
		return Store(d)

	def test_claim_next_takes_only_tickets_marked_go(self):
		t = self.s.claim_next("backend-1")
		self.assertEqual(t["id"], "API-2")
		self.assertNotIn("warnings", t)
		empty = self.s.claim_next("backend-2")
		self.assertEqual(empty["reason"], "waiting")  # stop, not "conflict" (retry)
		self.assertEqual(empty["counts"]["waiting_on_human"], 2)
		self.assertEqual(sorted(empty["ids"]["waiting_on_human"]), ["API-1", "API-3"])
		self.assertEqual((empty["gated"], empty["claim_gate"]), (["API-1"], "tag:go"))
		self.assertEqual(self.s.rules()["claim_gate"], "tag:go")

	def test_tagging_it_lets_claim_next_take_it(self):
		self.s.update("API-1", {"tags": ["api", "go"]})
		self.assertEqual(self.s.claim_next("backend-1")["id"], "API-1")  # P0 again first
		self.assertIsNone(self.s.gated())

	def test_a_worker_claiming_by_id_is_refused(self):
		with self.assertRaises(TicketError) as e:
			self.s.claim("backend-1", tid="API-1")
		self.assertEqual(str(e.exception), "API-1 isn't marked go: ask a person to tag it go")
		self.assertEqual(self.s.get("API-1")["status"], "todo")  # nothing written
		self.assertNotIn("warnings", self.s.claim("backend-2", tid="API-2"))  # tagged: taken as before
		self.assertEqual(self.s._unclaimable(self.s.get("API-1"), {}, {}, "backend", agent="backend-1"),
		                 "it isn't marked go: ask a person to tag it go")

	def test_a_person_claiming_by_id_is_never_refused(self):
		t = self.s.claim("omri", tid="API-1", profile="backend")  # a name matching no profile = a person
		self.assertEqual(t["status"], "doing")
		self.assertTrue(any("not marked go" in w and "tag:go" in w for w in t["warnings"]))

	def test_split_claim_by_a_worker_needs_the_tag(self):
		with self.assertRaises(TicketError) as e:
			self.s.split("API-1", ["a", "b"], by="backend-1", claim=1)
		self.assertIn("isn't marked go: ask a person to tag it go", str(e.exception))
		self.assertEqual(self.s.get("API-1").get("children", []), [])  # refused before anything was written
		out = self.s.split("API-2", ["a", "b"], by="backend-1", claim=1)  # parts copy the parent's go tag
		self.assertEqual(out["claimed"]["status"], "doing")

	def test_own_lapsed_claim_is_taken_back_without_the_tag(self):
		self.s.claim("backend-1", tid="API-2")
		self.s.update("API-2", {"tags": ["api"]})  # a person takes go away while it is claimed
		def quiet():
			c = self.s._claims()
			c["API-2"]["heartbeat_at"] = datetime.fromtimestamp(time.time() - 60 * 60, timezone.utc).isoformat(timespec="seconds")
			self.s._save_claims(c)
		self.s._locked(quiet)
		self.assertEqual(self.s.get("API-2")["status"], "todo")  # swept
		t = self.s.heartbeat("API-2", "backend-1", "still on it")
		self.assertEqual((t["status"], t["claim"]["agent"]), ("doing", "backend-1"))  # it already held it

	def test_work_plan_and_needs_count(self):
		plan = self.s.work_plan()
		self.assertEqual([t["id"] for t in plan["agents"][0]["tickets"]], ["API-2"])
		self.assertEqual((plan["gated"], plan["claim_gate"]), (1, "tag:go"))
		self.assertEqual(self.s.gated(), {"claim_gate": "tag:go", "tag": "go", "count": 1, "ids": ["API-1"]})
		self.s.claim("omri", tid="API-1", profile="backend")  # a person took it: doing, no longer ready, so no longer counted
		self.assertIsNone(self.s.gated())

	def test_default_off_changes_nothing(self):
		s = self.open(CFG)
		self.assertIsNone(s.config["claim_gate"])
		self.assertIsNone(s.gated())
		self.assertNotIn("gated", s.work_plan())
		self.assertEqual(s.claim_next("backend-1")["id"], "API-1")
		self.assertNotIn("gated", s.claim_next("backend-2"))  # API-2 still ready: no gate key at all
		self.assertIsNone(s.rules()["claim_gate"])

	def test_bad_values_are_refused_with_the_allowed_forms(self):
		for bad in ("go", "tag:", "tag:Go", "milestone:v1", 1, True, ["tag:go"]):
			with self.subTest(bad=bad), self.assertRaises(TicketError) as e:
				self.open({**CFG, "claim_gate": bad})
			self.assertIn('claim_gate must be null', str(e.exception))
			self.assertIn('"tag:<tag>"', str(e.exception))


class ClaimGateSqliteTest(ClaimGateTest):
	def open(self, cfg):
		from unblockd import sql
		self.addCleanup(sql.disconnect)
		loc = f"sqlite:///{Path(self.tmp.name) / 'b.db'}#game"
		Store(loc).backend.write_config(cfg)
		return Store(loc)


class ClaimGateFrontDoorsTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.dir = Path(self.tmp.name) / "game" / "tickets"
		self.dir.mkdir(parents=True)
		(self.dir / "unblockd.json").write_text(json.dumps({**CFG, "claim_gate": "tag:go"}), encoding="utf-8")
		s = Store(self.dir)
		s.create({"title": "big", "tags": ["api"]}, tid="API-1")

	def cli(self, *a):
		out = io.StringIO()
		with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
			code = cli.main(["--dir", str(self.dir), *a])
		return code, json.loads(out.getvalue())

	def test_cli(self):
		code, r = self.cli("claim", "--agent", "backend-1")
		self.assertEqual((code, r["reason"], r["gated"]), (0, "waiting", ["API-1"]))
		code, r = self.cli("claim", "--agent", "backend-1", "--id", "API-1")
		self.assertEqual((code, r["error"]), (1, "API-1 isn't marked go: ask a person to tag it go"))

	def test_rest(self):
		from unblockd import web
		web.BOARDS = Boards([str(Path(self.tmp.name))])
		web._NEEDS.clear()
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		self.addCleanup(srv.server_close)
		self.addCleanup(srv.shutdown)
		base = f"http://127.0.0.1:{srv.server_port}"

		def call(method, path, body=None):
			req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body else None,
			                             headers={"Content-Type": "application/json"})
			try:
				with urllib.request.urlopen(req) as r:
					return r.status, json.loads(r.read())
			except urllib.error.HTTPError as e:
				return e.code, json.loads(e.read())

		code, needs = call("GET", "/api/needs?board=game")
		self.assertEqual(code, 200)
		self.assertEqual(needs, [{"id": "game", "title": "Tickets", "items": [],
		                          "gated": {"claim_gate": "tag:go", "tag": "go", "count": 1, "ids": ["API-1"]}}])
		code, r = call("POST", "/api/b/game/claim", {"agent": "backend-1"})
		self.assertEqual((r["reason"], r["gated"]), ("waiting", ["API-1"]))
		code, r = call("POST", "/api/b/game/tickets/API-1/claim", {"agent": "backend-1"})
		self.assertEqual((code, r["error"]), (400, "API-1 isn't marked go: ask a person to tag it go"))
		Store(self.dir).update("API-1", {"tags": ["api", "go"]})  # a person marks it go
		self.assertEqual(call("GET", "/api/needs?board=game")[1], [])  # nothing gated, nothing needs you
		code, r = call("POST", "/api/b/game/tickets/API-1/claim", {"agent": "backend-1"})
		self.assertEqual((code, r["status"]), (200, "doing"))

	def test_mcp_next_ready_for_a_worker(self):
		try:
			from unblockd import mcp_server as m
		except ImportError:
			self.skipTest("needs the mcp package")
		self.addCleanup(setattr, m, "BOARDS", m.BOARDS)
		m.BOARDS = Boards([str(Path(self.tmp.name))])
		Store(self.dir).create({"title": "go", "tags": ["api", "go"]}, tid="API-2")
		self.assertEqual([t["id"] for t in m.next_ready(agent="backend-1")], ["API-2"])  # the worker's view: what claim_next would take
		self.assertEqual([t["id"] for t in m.next_ready()], ["API-1", "API-2"])  # a person's view: everything ready
		self.assertEqual(m.needs_you()[0]["gated"]["ids"], ["API-1"])


if __name__ == "__main__":
	unittest.main()
