"""Roles with sign-in on (access.py + web.py): the route table covers every documented route, the matrix per role, agents under a
person's key, claims bound to their person, no approving your own (or your agents') work, not-a-member = 404, the 2xx guard,
per-person caches, and sign-in off changing nothing (no users read on a request)."""
import http.client
import json
import os
import re
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd import access, sql, web
from unblockd import store as st
from unblockd import system as sy
from unblockd import users as us
from unblockd.boards import Boards
from unblockd.store import Store

ALPHA = {"id": "alpha", "title": "Alpha", "owners": [{"name": "Omri", "kind": "human"}, {"name": "Claude", "kind": "agent"}],
         "agents": [{"name": "backend", "tags": ["be"]}], "review": True, "agent_tickets": "propose", "docs": ["docs/rules.md"]}
BETA = {"id": "beta", "title": "Beta"}


class Env:
	"""Two boards (alpha, beta) under one root, a system database with users, and the web server with sign-in on (users=True)."""

	def __init__(self, tc: unittest.TestCase, users: bool = True, system: bool = False):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		tc.addCleanup(tmp.cleanup)
		self.root = root = Path(tmp.name)
		for cfg in (ALPHA, BETA):
			d = root / cfg["id"] / "tickets"
			d.mkdir(parents=True)
			(d / "unblockd.json").write_text(json.dumps(cfg), encoding="utf-8")
		(root / "alpha" / "docs").mkdir()
		(root / "alpha" / "docs" / "rules.md").write_text("# Rules\n", encoding="utf-8")
		(root / "alpha" / "docs" / "notes.md").write_text("# Notes\n", encoding="utf-8")
		self.alpha, self.beta = Store(root / "alpha" / "tickets"), Store(root / "beta" / "tickets")
		self.sys = sy.System(str(root / "sys" / "system.db"))
		tc.addCleanup(self.sys.close)
		self.boards = Boards([str(root)], system=self.sys if system else None)
		self.users = us.Users(self.sys, lambda: us.profile_names(self.boards), boards=lambda: set(self.boards.all()))
		for name, val in (("BOARDS", self.boards), ("USERS", self.users if users else None), ("_NEEDS", {}), ("_BOARDS", {}), ("_BODY", {})):
			p = mock.patch.object(web, name, val)
			p.start()
			tc.addCleanup(p.stop)
		p = mock.patch.object(st, "USER_NAMES", self.users.names if users else None)
		p.start()
		tc.addCleanup(p.stop)
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		tc.addCleanup(self.srv.server_close)
		tc.addCleanup(self.srv.shutdown)
		self.origin = f"http://127.0.0.1:{self.srv.server_port}"

	def person(self, name: str, roles: dict | None = None, admin: bool = False) -> str:
		"""A signed-up person (password changed, so not must_change) with roles {board: role}; returns their personal key."""
		pw = self.users.add(name, server_admin=admin)["password"]
		self.users.change_password(name, pw, f"{name}-password-1")
		for b, r in (roles or {}).items():
			self.users.set_member(b, name, r)
		return self.users.add_key(name, "test")["secret"]

	def req(self, method: str, path: str, body=None, key: str | None = None, cookie: str | None = None, headers: dict | None = None):
		c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=30)
		h = {"Content-Type": "application/json"} if body is not None else {}
		if key:
			h["Authorization"] = f"Bearer {key}"
		if cookie:
			h["Cookie"] = cookie
		h.update(headers or {})
		try:
			c.request(method, path, None if body is None else json.dumps(body), h)
			r = c.getresponse()
			raw = r.read()
			hd = r.getheaders()
		finally:
			c.close()
		try:
			data = json.loads(raw) if raw else None
		except ValueError:
			data = raw
		return r.status, data, hd


class DocEditActionTest(unittest.TestCase):
	"""A worker's doc edit waiting for a person (AI-84) under sign-in: listing is read, accept / reject is doc.write, and accepting an
	edit to a doc agents follow (AGENTS.md) is an admin's, the same as writing that doc directly."""
	def test_routes_and_tools(self):
		self.assertEqual(web.route_of(["doc-edits", "E-1", "accept"]), "doc-edits/<id>/accept|reject")
		self.assertEqual(web.route_of(["doc-edits", "E-1", "reject"]), "doc-edits/<id>/accept|reject")
		self.assertEqual(web.ROUTES[("GET", "doc-edits")], "read")
		self.assertEqual(web.ROUTES[("POST", "doc-edits/<id>/accept|reject")], "doc.write")

	def test_accepting_an_edit_to_a_trusted_doc_needs_an_admin(self):
		from unblockd import knowledge as kn
		with tempfile.TemporaryDirectory() as tmp:
			t = Path(tmp) / "p" / "tickets"
			t.mkdir(parents=True)
			(t / "unblockd.json").write_text(json.dumps({"id": "p"}), encoding="utf-8")
			s = Store(t)
			s.backend.put_doc(kn.EDITS, {"items": [{"id": "E-1", "path": "AGENTS.md"}, {"id": "E-2", "path": "docs/notes.md"}]})
			key = "doc-edits/<id>/accept|reject"
			with mock.patch.object(web, "BOARDS", mock.Mock(all=lambda: [])):
				exact = lambda eid, verb: web.Handler._exact(s, "p", "POST", key, ["doc-edits", eid, verb], "doc.write")
				self.assertEqual(exact("E-1", "accept"), "doc.write_trusted")
				self.assertEqual(exact("E-2", "accept"), "doc.write")
				self.assertEqual(exact("E-1", "reject"), "doc.write")  # rejecting writes nothing


class RouteTableTest(unittest.TestCase):
	def test_every_documented_route_has_an_action(self):
		doc = web.__doc__
		board, glob = set(), set()
		for line in doc.splitlines():
			m = re.match(r"^(GET|POST|PATCH|PUT|DELETE)\s+(\S+)", line)
			if not m:
				continue
			path = re.split(r"[?\[]", m.group(2))[0]
			(glob if path.startswith("/") else board).add((m.group(1), path))
		self.assertGreater(len(board), 60)
		missing = [r for r in board if r not in web.ROUTES]
		self.assertEqual(missing, [], "documented routes with no access action: add them to web.ROUTES")
		for (method, path), action in web.ROUTES.items():
			self.assertIn(action, access.ACTIONS, f"{method} {path}")
			self.assertIn((method, path), board, f"web.ROUTES has {method} {path}, which the route list does not document")
		known = {("GET", "/api/boards"), ("POST", "/api/boards"), ("GET", "/api/needs"), ("GET", "/api/chat"), ("POST", "/api/chat"),
		         ("GET", "/healthz"), ("POST", "/api/session"), ("DELETE", "/api/session"), ("GET", "/api/me"), ("PUT", "/api/me/password"),
		         ("GET", "/api/me/keys"), ("POST", "/api/me/keys"), ("DELETE", "/api/me/keys/<id>"), ("GET", "/api/users"),
		         ("POST", "/api/users"), ("PATCH", "/api/users/<name>"), ("PATCH", "/api/boards/<id>")}
		self.assertEqual(glob, known, "a new global route needs its own check in web.Handler._dispatch and a line here")

	def test_route_of(self):
		for rest, want in ((["tickets", "BUG-1"], "tickets/<id>"), (["tickets", "hints"], "tickets/hints"), (["tickets", "B-1", "files", "a.txt"], "tickets/<id>/files/<name>"),
		                   (["docs", "a", "b.md"], "docs/<path>"), (["profiles", "preview"], "profiles/preview"), (["profiles", "be"], "profiles/<name>"),
		                   (["architecture", "components", "x"], "architecture/components/<key>"), (["members", "ann"], "members/<user>")):
			self.assertEqual(web.route_of(rest), want)

	def test_every_mcp_tool_has_an_action(self):
		try:
			from unblockd import mcp_server as m
		except ImportError:
			self.skipTest("mcp not installed")
		import asyncio
		names = {t.name for t in asyncio.run(m.mcp.list_tools())}
		self.assertEqual(names - set(m.TOOL_ACTIONS), set())
		for t, a in m.TOOL_ACTIONS.items():
			self.assertTrue(a in access.ACTIONS or a in access.SERVER_ACTIONS, t)

	def test_unknown_action_needs_admin(self):
		a = access.Actor("ann", roles={"alpha": "member"})
		with self.assertRaises(access.Denied):
			access.check(a, "alpha", "something.new")
		with self.assertRaisesRegex(access.Denied, "you are a member on alpha; ask an admin of alpha to make you an admin"):
			access.check(a, "alpha", "board.config")
		with self.assertRaisesRegex(Exception, "^no such board$"):
			access.check(a, "beta", "read")


class MatrixTest(unittest.TestCase):
	def setUp(self):
		self.e = e = Env(self)
		self.view = e.person("vic", {"alpha": "viewer"})
		self.mem = e.person("ann", {"alpha": "member"})
		self.mem2 = e.person("bob", {"alpha": "member", "beta": "member"})
		self.adm = e.person("ada", {"alpha": "admin"})
		self.root = e.person("sam", admin=True)
		self.out = e.person("olga", {"beta": "admin"})
		e.alpha.create({"title": "first"}, tid="A-1")

	def st(self, method, path, key, body=None):
		return self.e.req(method, path, body, key=key)[0]

	def test_viewer(self):
		k = self.view
		for p in ("/api/b/alpha/tickets", "/api/b/alpha/tickets/A-1", "/api/b/alpha/meta", "/api/b/alpha/knowledge", "/api/b/alpha/doc?path=docs/rules.md",
		          "/api/b/alpha/architecture", "/api/b/alpha/tools", "/api/b/alpha/digest", "/api/tickets"):
			self.assertEqual(self.st("GET", p, k), 200, p)
		self.assertEqual(self.st("POST", "/api/b/alpha/tickets/hints", k, {"title": "x"}), 200)
		code, body, _ = self.e.req("POST", "/api/b/alpha/tickets", {"prefix": "A", "title": "no"}, key=k)
		self.assertEqual((code, body["error"]), (403, "you are a viewer on alpha; ask an admin of alpha to make you a member"))
		for m, p, b in (("POST", "/api/b/alpha/tickets/A-1/notes", {"text": "x"}), ("PATCH", "/api/b/alpha/tickets/A-1", {"priority": "P1"}),
		                ("POST", "/api/b/alpha/claim", {"agent": "backend-1"}), ("POST", "/api/chat", {"board": "alpha", "messages": []})):
			self.assertEqual(self.st(m, p, k, b), 403, p)

	def test_member(self):
		k = self.mem
		self.assertEqual(self.st("POST", "/api/b/alpha/tickets", k, {"prefix": "A", "title": "mine"}), 201)
		self.assertEqual(self.st("POST", "/api/b/alpha/tickets/A-1/notes", k, {"text": "hi"}), 200)
		self.assertEqual(self.st("PUT", "/api/b/alpha/docs/docs/notes.md", k, {"text": "x"}), 400)  # exists: needs If-Match (allowed through the role check)
		self.assertEqual(self.st("PUT", "/api/b/alpha/docs/docs/new.md", k, {"text": "new"}), 201)
		for m, p, b in (("PUT", "/api/b/alpha/docs/docs/rules.md", {"text": "x"}), ("PUT", "/api/b/alpha/docs/AGENTS.md", {"text": "x"}),
		                ("PUT", "/api/b/alpha/docs/.claude/skills/x/SKILL.md", {"text": "x"}), ("PATCH", "/api/b/alpha/config", {"changes": {"wip_limit": 3}}),
		                ("PUT", "/api/b/alpha/tools", {"base": []}), ("DELETE", "/api/b/alpha/tickets/A-1", None), ("DELETE", "/api/b/alpha/overlaps", None),
		                ("POST", "/api/b/alpha/profiles", {"profile": {"name": "ui"}}), ("GET", "/api/b/alpha/members", None),
		                ("DELETE", "/api/b/alpha/architecture/components/x", None)):
			code, body, _ = self.e.req(m, p, b, key=k)
			self.assertEqual(code, 403, f"{m} {p}: {body}")
			self.assertIn("ask an admin of alpha to make you an admin", body["error"])
		self.assertEqual(self.st("POST", "/api/boards", k, {"id": "gamma"}), 403)

	def test_admin_and_server_admin(self):
		for k in (self.adm, self.root):
			self.assertEqual(self.st("PATCH", "/api/b/alpha/config", k, {"changes": {"wip_limit": 3}}), 200)
			self.assertEqual(self.st("GET", "/api/b/alpha/members", k), 200)
		self.assertEqual(self.st("DELETE", "/api/b/alpha/tickets/A-1", self.adm), 200)
		self.assertEqual(self.st("GET", "/api/b/beta/tickets", self.root), 200)  # a server admin is admin everywhere
		self.assertEqual(self.st("GET", "/api/b/beta/tickets", self.adm), 404)
		code, body, _ = self.e.req("PUT", "/api/b/alpha/members/vic", {"role": "member"}, key=self.adm)
		self.assertEqual((code, body), (200, {"board": "alpha", "user": "vic", "role": "member"}))
		self.assertEqual(self.st("POST", "/api/b/alpha/tickets", self.view, {"prefix": "A", "title": "now I can"}), 201)
		self.assertEqual([m["user"] for m in self.e.req("GET", "/api/b/alpha/members", key=self.adm)[1]], ["ada", "ann", "bob", "vic"])
		self.assertEqual(self.st("DELETE", "/api/b/alpha/members/vic", self.adm), 200)
		self.assertEqual(self.st("GET", "/api/b/alpha/tickets", self.view), 404)

	def test_not_a_member_is_no_such_board_whether_it_exists_or_not(self):
		for p in ("/api/b/alpha/tickets", "/api/b/nope/tickets", "/api/b/alpha/tickets/A-1", "/api/needs?board=alpha", "/api/needs?board=nope"):
			code, body, _ = self.e.req("GET", p, key=self.out)
			self.assertEqual((code, body), (404, {"error": "no such board"}), p)
		code, body, _ = self.e.req("POST", "/api/chat", {"board": "alpha", "messages": [{"role": "user", "content": "hi"}]}, key=self.out)
		self.assertEqual((code, body), (404, {"error": "no such board"}))
		code, body, _ = self.e.req("GET", "/api/tickets", key=self.out)  # the default board = their first board (beta)
		self.assertEqual(code, 200)
		self.assertEqual(self.e.req("GET", "/api/meta", key=self.out)[1]["board"], "beta")

	def test_a_proposal_is_a_members_to_reject_any_other_delete_an_admins(self):
		e = self.e
		e.alpha.create({"title": "idea"}, tid="P-1", agent="backend-1")
		self.assertTrue(e.alpha.get("P-1")["proposed_by"])
		self.assertEqual(self.st("DELETE", "/api/b/alpha/tickets/P-1", self.mem), 403)  # no reason: a plain delete
		self.assertEqual(self.st("DELETE", "/api/b/alpha/tickets/P-1?reason=not%20now", self.mem), 200)
		self.assertEqual(self.st("DELETE", "/api/b/alpha/tickets/A-1?reason=dup", self.mem), 403)

	def test_me(self):
		code, me, _ = self.e.req("GET", "/api/me", key=self.mem)
		self.assertEqual(code, 200)
		self.assertEqual((me["users_on"], me["user"], me["server_admin"], me["must_change"], me["can_create_boards"]), (True, "ann", False, False, False))
		self.assertEqual(set(me["boards"]), {"alpha"})
		self.assertIn("ticket.claim", me["boards"]["alpha"]["can"])
		self.assertNotIn("board.config", me["boards"]["alpha"]["can"])
		self.assertEqual(set(self.e.req("GET", "/api/me", key=self.root)[1]["boards"]), {"alpha", "beta"})


class AgentsUnderAKeyTest(unittest.TestCase):
	"""A person's agents act as that person, and keep the worker limits when their name is worker-shaped."""

	def setUp(self):
		self.e = e = Env(self)
		self.ann = e.person("ann", {"alpha": "member"})
		self.bob = e.person("bob", {"alpha": "member"})
		self.ada = e.person("ada", {"alpha": "admin"})
		e.alpha.create({"title": "work", "tags": ["be"]}, tid="A-1")

	def post(self, path, body, key):
		return self.e.req("POST", "/api/b/alpha" + path, body, key=key)

	def finish(self, key, agent="backend-1"):
		self.assertEqual(self.post("/tickets/A-1/claim", {"agent": agent, "principal": "Omri"}, key)[0], 200)
		code, body, _ = self.post("/tickets/A-1/complete", {"agent": agent, "summary": "done it"}, key)
		self.assertEqual(code, 200, body)
		return body

	def test_claim_records_the_person_whatever_the_body_says(self):
		self.finish(self.ann)
		t = self.e.alpha.get("A-1")
		self.assertEqual((t["status"], t["result"]["principal"], t["result"]["by"]), ("review", "ann", "backend-1"))
		ev = self.e.alpha.activity("A-1", 10)
		self.assertTrue(all(x.get("principal") == "ann" for x in ev if x["event"] in ("claim", "complete")))

	def test_a_claim_is_its_persons(self):
		self.assertEqual(self.post("/tickets/A-1/claim", {"agent": "backend-1"}, self.ann)[0], 200)
		for path, body in (("/tickets/A-1/heartbeat", {"agent": "backend-1"}), ("/tickets/A-1/complete", {"agent": "backend-1", "summary": "x"}),
		                   ("/tickets/A-1/release", {"agent": "backend-1"})):
			code, got, _ = self.post(path, body, self.bob)
			self.assertEqual(code, 400, path)
			self.assertIn("only they or an admin of this board", got["error"])
		code, got, _ = self.e.req("PATCH", "/api/b/alpha/tickets/A-1", {"priority": "P0", "agent": "backend-1"}, key=self.bob)
		self.assertEqual(code, 400, got)
		self.assertEqual(self.post("/tickets/A-1/heartbeat", {"agent": "backend-1"}, self.ann)[0], 200)
		self.assertEqual(self.post("/tickets/A-1/release", {"agent": "backend-1", "reason": "admin frees it"}, self.ada)[0], 200)  # an admin may

	def test_worker_limits_survive_a_persons_key(self):
		self.finish(self.ann)
		code, got, _ = self.post("/tickets/A-1/approve", {"by": "backend-2"}, self.bob)  # a worker-shaped by keeps the worker limits
		self.assertEqual(code, 400)
		self.assertIn("is a worker", got["error"])
		code, got, _ = self.e.req("PATCH", "/api/b/alpha/tickets/A-1", {"status": "done", "agent": "backend-2"}, key=self.bob)
		self.assertEqual(code, 400)
		self.assertIn("a worker can't set status done", got["error"])
		code, got, _ = self.e.req("PATCH", "/api/b/alpha/tickets/A-1", {"status": "done", "by": "backend-2"}, key=self.bob)
		self.assertEqual(code, 400)
		self.assertIn("is a worker", got["error"])

	def test_no_approving_your_own_agents_work_by_any_path(self):
		self.finish(self.ann)  # ann's agent did it: ann's own approval names someone else, still refused
		for code_body in (self.post("/tickets/A-1/approve", {"by": "someone"}, self.ann), self.post("/tickets/A-1/reject", {"reason": "meh"}, self.ann),
		                  self.e.req("PATCH", "/api/b/alpha/tickets/A-1", {"status": "done"}, key=self.ann),
		                  self.e.req("PATCH", "/api/b/alpha/tickets", {"tickets": [{"id": "A-1", "changes": {"status": "done"}}]}, key=self.ann)):
			self.assertEqual(code_body[0], 400, code_body[1])
			self.assertIn("your work (or your agent's)", code_body[1]["error"])
		self.assertEqual(self.e.alpha.get("A-1")["status"], "review")
		code, got, _ = self.post("/tickets/A-1/approve", {}, self.bob)
		self.assertEqual(code, 200, got)
		self.assertEqual(got["result"]["approved_by"], "bob")  # by = the signed-in person

	def test_review_to_done_by_patch_needs_a_member_who_did_not_do_it(self):
		self.finish(self.ann)
		code, got, _ = self.e.req("PATCH", "/api/b/alpha/tickets", {"tickets": [{"id": "A-1", "changes": {"status": "done"}}]}, key=self.bob)
		self.assertEqual(code, 200, got)
		self.assertEqual(self.e.alpha.get("A-1")["status"], "done")

	def test_answer_and_accept_not_by_the_person_whose_agent_asked(self):
		e = self.e
		self.assertEqual(self.post("/tickets/A-1/claim", {"agent": "backend-1"}, self.ann)[0], 200)
		self.assertEqual(self.post("/tickets/A-1/ask", {"agent": "backend-1", "question": "which db?"}, self.ann)[0], 200)
		code, got, _ = self.post("/tickets/A-1/answer", {"text": "sqlite"}, self.ann)
		self.assertEqual(code, 400)
		self.assertIn("your agent asked", got["error"])
		self.assertEqual(self.post("/tickets/A-1/answer", {"text": "sqlite"}, self.bob)[0], 200)
		code, got, _ = self.post("/tickets", {"prefix": "P", "title": "an idea", "agent": "backend-1"}, self.ann)
		self.assertEqual(code, 201, got)
		pid = got["id"]
		self.assertTrue(e.alpha.get(pid)["proposed_by"])
		code, got, _ = self.post(f"/tickets/{pid}/accept", {}, self.ann)
		self.assertEqual(code, 400)
		self.assertIn("your agent proposed", got["error"])
		self.assertEqual(self.post(f"/tickets/{pid}/accept", {}, self.bob)[0], 200)


class GuardAndCacheTest(unittest.TestCase):
	def setUp(self):
		self.e = e = Env(self)
		self.ann = e.person("ann", {"alpha": "member"})
		self.bob = e.person("bob", {"beta": "member"})
		e.alpha.create({"title": "alpha secret"}, tid="A-1")
		e.alpha.claim("backend-1", tid="A-1")
		e.alpha.ask("A-1", "backend-1", "alpha question?")
		e.beta.create({"title": "beta secret"}, tid="B-1")
		e.beta.claim("claude", tid="B-1")
		e.beta.ask("B-1", "claude", "beta question?")

	def test_a_2xx_without_a_role_check_is_a_500(self):
		with mock.patch.object(web.Handler, "_check", lambda self, board, action: None):
			code, body, _ = self.e.req("GET", "/api/b/alpha/tickets", key=self.ann)
		self.assertEqual(code, 500)
		self.assertIn("without a role check", body["error"])
		self.assertEqual(self.e.req("GET", "/api/b/alpha/tickets", key=self.ann)[0], 200)

	def test_two_people_polling_never_see_each_others_boards(self):
		e = self.e
		tags = {}
		for _ in range(3):
			for who, key, mine, other in (("ann", self.ann, "alpha", "beta"), ("bob", self.bob, "beta", "alpha")):
				for path in ("/api/needs", "/api/boards"):
					h = {"If-None-Match": tags[(who, path)]} if (who, path) in tags else {}
					code, body, hd = e.req("GET", path, key=key, headers=h)
					self.assertIn(code, (200, 304))
					if code == 200:
						ids = [r["id"] for r in body]
						self.assertEqual(ids, [mine], f"{who} {path}: {body}")
						self.assertNotIn(other, json.dumps(body))
						tags[(who, path)] = dict(hd)["ETag"]
		code, body, _ = e.req("GET", "/api/needs", key=self.bob, headers={"If-None-Match": tags[("ann", "/api/needs")]})
		self.assertEqual((code, [r["id"] for r in body]), (200, ["beta"]))  # ann's ETag never answers bob
		row = e.req("GET", "/api/boards", key=self.ann)[1][0]
		self.assertEqual((row["role"], row["needs"]), ("member", 1))
		self.assertNotIn("path", row)  # no folder paths for someone who is not a server admin

	def test_signed_out_and_shared_token(self):
		e = self.e
		code, body, _ = e.req("GET", "/api/b/alpha/tickets")
		self.assertEqual((code, body), (401, {"error": "sign in", "code": "signin"}))
		with mock.patch.dict("os.environ", {"UNBLOCKD_TOKEN": "s3cret"}):
			for kw in ({"headers": {"Authorization": "Bearer s3cret"}}, {}):
				code, body, _ = e.req("GET", "/api/b/alpha/tickets?token=s3cret" if not kw else "/api/b/alpha/tickets", **kw)
				self.assertEqual(code, 401)
				self.assertEqual(body["error"], "sign in, or use a personal key (unblockd keys add)")
			code, _, hd = e.req("GET", "/?token=s3cret")
			self.assertEqual(code, 200)  # the page loads (it shows sign-in) and no token cookie is set
			self.assertNotIn("set-cookie", {k.lower() for k, _ in hd})
		self.assertEqual(e.req("GET", "/api/b/alpha/tickets", key="ubk_aaaaaaaa_" + "x" * 32)[0], 401)

	def test_users_unreadable_is_503_never_open(self):
		with mock.patch.object(us.Users, "_q", side_effect=us.Unavailable("users can't be read")):
			self.e.users.forget()
			code, body, _ = self.e.req("GET", "/api/b/alpha/tickets", key=self.ann)
		self.assertEqual((code, body["code"]), (503, "users_unavailable"))


class SignInOffTest(unittest.TestCase):
	"""The default: nothing about users exists, and no request reads them."""

	def test_solo_unchanged(self):
		e = Env(self, users=False, system=True)
		e.users.add("ghost")  # even with a user in the database, a server started with sign-in off stays off
		e.alpha.create({"title": "x"}, tid="A-1")
		seen, real = [], sql._Conn.q

		def spy(self, q, args=()):
			seen.append(q)
			return real(self, q, args)

		with mock.patch.object(sql._Conn, "q", spy):
			for m, p, b in (("GET", "/api/b/alpha/tickets", None), ("GET", "/api/boards", None), ("GET", "/api/needs", None),
			                ("POST", "/api/b/alpha/tickets/A-1/notes", {"text": "hi"}), ("PATCH", "/api/b/alpha/tickets/A-1", {"priority": "P1"}),
			                ("GET", "/api/b/alpha/meta", None)):
				self.assertIn(e.req(m, p, b)[0], (200, 201), p)
			self.assertEqual(e.req("GET", "/api/me")[1]["users_on"], False)  # plus can_create_boards (no folder = create_boards_off)
			for m, p in (("POST", "/api/session"), ("DELETE", "/api/session"), ("GET", "/api/me/keys"), ("GET", "/api/users"),
			             ("PUT", "/api/me/password"), ("GET", "/api/b/alpha/members"), ("PUT", "/api/b/alpha/members/x")):
				self.assertEqual(e.req(m, p, {} if m in ("POST", "PUT") else None)[:2], (404, {"error": "not found"}), p)
		users = [q for q in seen if re.search(r"us_(users|members|keys|sessions|audit)|users_version", q)]
		self.assertEqual(users, [], "sign-in off must not read users on a request")
		note = e.alpha.get("A-1")["notes"][-1]
		self.assertEqual(note["by"], "human")  # as before: no person behind it
		self.assertNotIn("principal", e.alpha.activity("A-1", 5)[0])
		row = e.req("GET", "/api/boards")[1][0]
		self.assertEqual(set(row) - {"registered"}, {"id", "title", "path", "tickets", "open", "ready", "needs", "state"})


if __name__ == "__main__":
	unittest.main()


class ReviewFixesTest(unittest.TestCase):
	"""Defects an independent security review found (CORE-169), one test per bypass."""

	def setUp(self):
		self.e = e = Env(self)
		self.ann = e.person("ann", {"alpha": "member"})
		self.bob = e.person("bob", {"alpha": "member"})
		self.ada = e.person("ada", {"alpha": "admin"})
		e.alpha.create({"title": "work", "tags": ["be"]}, tid="A-1")

	def put_doc(self, path, key):
		return self.e.req("PUT", "/api/b/alpha/docs/" + path, {"text": "x"}, key=key)

	# 1: a trusted doc is decided on the path the write reaches
	def test_trusted_doc_spellings_all_need_admin(self):
		e = self.e
		(e.root / "alpha" / "guides").mkdir()
		(e.root / "alpha" / "playbooks").mkdir()
		(e.root / "alpha" / "sub").mkdir()
		cfg = json.loads((e.root / "alpha" / "tickets" / "unblockd.json").read_text(encoding="utf-8"))
		cfg.update(docs=["docs/rules.md", "./guides/"], docs_by_tag={"be": ["playbooks/*.md"]})
		(e.root / "alpha" / "tickets" / "unblockd.json").write_text(json.dumps(cfg), encoding="utf-8")
		for path in ("./docs/rules.md", "docs//rules.md", "docs%2Frules.md", "docs/./rules.md", "DOCS/Rules.md", "guides/new.md",
		             "playbooks/deploy.md", "sub/agents.MD", "sub/.claude/x.md", "sub%2F.claude%2Fx.md"):
			code, body, _ = self.put_doc(path, self.ann)
			self.assertEqual(code, 403, f"{path}: {body}")
		self.assertEqual(self.put_doc("sub/plain.md", self.ann)[0], 201)
		self.assertEqual(self.put_doc("guides/new.md", self.ada)[0], 201)

	def test_trusted_doc_through_a_windows_short_name(self):
		if os.name != "nt":
			self.skipTest("Windows short names")
		import ctypes
		d = self.e.root / "alpha" / ".claude" / "skills"
		d.mkdir(parents=True)
		buf = ctypes.create_unicode_buffer(600)
		ctypes.windll.kernel32.GetShortPathNameW(str(self.e.root / "alpha" / ".claude"), buf, 600)
		short = Path(buf.value).name
		if not buf.value or short.lower() == ".claude":
			self.skipTest("short names are off on this drive")
		self.assertEqual(self.put_doc(f"{short}/skills/x.md", self.ann)[0], 403)

	def test_trusted_doc_of_another_board_on_the_same_project(self):
		e = self.e
		other = Store(e.root / "alpha" / "tickets2")
		cfg = {"id": "alpha2", "docs": ["docs/notes.md"]}
		(e.root / "alpha" / "tickets2" / "unblockd.json").write_text(json.dumps(cfg), encoding="utf-8")
		other = Store(e.root / "alpha" / "tickets2")
		self.assertFalse(access.trusted_doc(e.alpha, "docs/notes.md"))
		self.assertTrue(access.trusted_doc(e.alpha, "docs/notes.md", [other]))

	# 3: approving your own work in two steps
	def complete(self, key, tid="A-1"):
		self.assertEqual(self.e.req("POST", f"/api/b/alpha/tickets/{tid}/claim", {"agent": "backend-1"}, key=key)[0], 200)
		self.assertEqual(self.e.req("POST", f"/api/b/alpha/tickets/{tid}/complete", {"agent": "backend-1", "summary": "did it"}, key=key)[0], 200)

	def test_out_of_review_needs_admin_and_done_after_that_is_still_an_approval(self):
		e = self.e
		self.complete(self.ann)
		code, body, _ = e.req("PATCH", "/api/b/alpha/tickets/A-1", {"status": "todo"}, key=self.ann)
		self.assertEqual(code, 403, body)
		code, body, _ = e.req("PATCH", "/api/b/alpha/tickets", {"tickets": [{"id": "A-1", "changes": {"status": "todo"}}]}, key=self.ann)
		self.assertEqual(code, 400, body)  # a batch lists every refusal in one 400
		self.assertIn("needs an admin of this board", body["error"])
		self.assertEqual(e.req("PATCH", "/api/b/alpha/tickets/A-1", {"status": "todo"}, key=self.ada)[0], 200)  # an admin may
		for path, body in (("/api/b/alpha/tickets/A-1", {"status": "done"}), ("/api/b/alpha/tickets", {"tickets": [{"id": "A-1", "changes": {"status": "done"}}]})):
			code, got, _ = e.req("PATCH", path, body, key=self.ann)
			self.assertEqual(code, 400, got)
			self.assertIn("your work (or your agent's)", got["error"])
		e.alpha.create({"title": "other", "tags": ["be"]}, tid="A-2")
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets/A-2/claim", {"agent": "backend-2"}, key=self.ann)[0], 200)
		code, got, _ = e.req("POST", "/api/b/alpha/tickets/A-2/complete", {"agent": "backend-2", "summary": "both", "closes": ["A-1"]}, key=self.ann)
		self.assertEqual(code, 400, got)
		self.assertIn("A-1 has a result nobody approved yet", got["error"])
		self.assertEqual(e.alpha.get("A-1")["status"], "todo")
		self.assertEqual(e.req("PATCH", "/api/b/alpha/tickets/A-1", {"status": "done"}, key=self.bob)[0], 200)  # another person: an approval

	# 8: no such sub-route; a busy database is a 503
	def test_global_sub_routes_and_busy_database(self):
		e = self.e
		for p in ("/api/needs/x", "/api/boards/x", "/api/chat/x"):
			self.assertEqual(e.req("GET", p, key=self.ann)[:2], (404, {"error": "not found"}), p)
		real = sql._Conn.q

		def busy(self, q, args=()):
			if "us_" in q:
				raise st.TicketError("another claim is in progress; try again")
			return real(self, q, args)
		e.users.forget()
		with mock.patch.object(sql._Conn, "q", busy), mock.patch.object(us, "VERSION_S", 0):
			code, body, _ = e.req("GET", "/api/b/alpha/tickets", key=self.ann)
		self.assertEqual((code, body["code"]), (503, "users_unavailable"))

	# 9: a member deletes only a proposal, decided under the lock
	def test_member_delete_is_proposal_only_under_the_lock(self):
		e = self.e
		e.alpha.create({"title": "idea"}, tid="P-1", agent="backend-1")
		e.alpha.accept("P-1", "ada")  # no longer a proposal by the time the member's delete runs
		code, body, _ = e.req("DELETE", "/api/b/alpha/tickets/P-1?reason=no", key=self.ann)
		self.assertEqual(code, 403, body)
		self.assertTrue(e.alpha.get("P-1"))
		with self.assertRaises(access.Denied):
			e.alpha.delete("A-1", reason="dup", proposal_only=True)

	# 10: smaller ones
	def test_members_only_for_boards_that_exist(self):
		root = self.e.person("sam", admin=True)
		code, body, _ = self.e.req("PUT", "/api/b/nope/members/ann", {"role": "member"}, key=root)
		self.assertEqual(code, 404, body)
		self.assertNotIn("nope", self.e.users.roles("ann"))

	def test_unregistering_a_board_drops_its_members(self):
		e = self.e
		e.sys.add_board("gamma", str(e.root / "beta" / "tickets"))
		e.users.set_member("gamma", "ann", "admin", new=True)
		e.sys.remove_board("gamma")
		e.users.forget()
		self.assertNotIn("gamma", e.users.roles("ann"))

	def test_per_person_replies_are_private(self):
		_, _, hd = self.e.req("GET", "/api/b/alpha/tickets", key=self.ann)
		h = {k.lower(): v for k, v in hd}
		self.assertEqual((h["cache-control"], h["vary"]), ("private, no-cache", "Cookie, Authorization"))

	def test_mcp_delete_ticket_member_needs_a_proposal_and_a_reason(self):
		try:
			from unblockd import mcp_server as m
		except ImportError:
			self.skipTest("mcp not installed")
		from types import SimpleNamespace as NS
		e = self.e
		ctx = lambda key: NS(request_context=NS(request=NS(headers={"authorization": f"Bearer {key}"})))
		e.alpha.create({"title": "idea"}, tid="P-1", agent="backend-1")
		with mock.patch.object(m, "USERS", e.users), mock.patch.object(m, "BOARDS", e.boards):
			with self.assertRaisesRegex(Exception, "needs an admin|make you an admin"):
				m.delete_ticket(id="A-1", board="alpha", by="ann", mcp_ctx=ctx(self.ann))
			with self.assertRaisesRegex(Exception, "not a proposal"):
				m.delete_ticket(id="A-1", board="alpha", by="ann", reason="dup", mcp_ctx=ctx(self.ann))
			self.assertEqual(m.delete_ticket(id="P-1", board="alpha", by="ann", reason="not now", mcp_ctx=ctx(self.ann))["id"], "P-1")
			with self.assertRaisesRegex(Exception, "valid personal key"):
				m.list_tickets(board="alpha", mcp_ctx=None)

	def test_mcp_actor_is_per_call_never_shared(self):
		try:
			from unblockd import mcp_server as m
		except ImportError:
			self.skipTest("mcp not installed")
		from types import SimpleNamespace as NS
		e = self.e
		olga = e.person("olga", {"beta": "member"})
		ctx = lambda key: NS(request_context=NS(request=NS(headers={"authorization": f"Bearer {key}"})))
		errs, gate = [], threading.Barrier(8)

		def run(key, board, ok):
			gate.wait()
			for _ in range(10):
				try:
					m.list_tickets(board=board, mcp_ctx=ctx(key))
					if not ok:
						errs.append(f"{board} answered a non-member")
				except Exception as x:  # noqa: BLE001
					if ok:
						errs.append(f"{board}: {x}")
		with mock.patch.object(m, "USERS", e.users), mock.patch.object(m, "BOARDS", e.boards):
			ts = [threading.Thread(target=run, args=a) for a in [(self.ann, "alpha", True), (olga, "beta", True), (self.ann, "beta", False), (olga, "alpha", False)] * 2]
			for t in ts:
				t.start()
			for t in ts:
				t.join()
			self.assertEqual(errs, [])
			self.assertIsNone(access.current())
			kid = self.ann.split("_")[1]
			e.users.revoke_key(kid)
			with self.assertRaisesRegex(Exception, "valid personal key"):
				m.list_tickets(board="alpha", mcp_ctx=ctx(self.ann))

	# 11: a profile named like a person
	def test_profile_named_like_a_user_is_refused(self):
		code, body, _ = self.e.req("POST", "/api/b/alpha/profiles", {"profile": {"name": "ann"}}, key=self.ada)
		self.assertEqual(code, 400, body)
		self.assertIn("would make user ann's own actions count as a worker's", body["error"])
		self.assertEqual(self.e.req("POST", "/api/b/alpha/profiles", {"profile": {"name": "researcher"}}, key=self.ada)[0], 201)
