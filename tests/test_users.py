"""Local users (users.py): passwords, names, the first admin (one of several servers makes it), throttle, must_change, sessions
and keys ending, the session cookie's CSRF rule, the users / members / keys routes and CLI, creating boards, and the HTTP MCP
server taking a personal key."""
import asyncio
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from unblockd import access, cli, web
from unblockd import system as sy
from unblockd import users as us
from tests.test_access import Env


def cookie_of(headers) -> str:
	for k, v in headers:
		if k.lower() == "set-cookie" and v.startswith(us.COOKIE + "="):
			return v.split(";")[0]
	raise AssertionError(f"no session cookie in {headers}")


class PasswordAndNameTest(unittest.TestCase):
	def test_scrypt_format_and_check(self):
		h = us.hash_password("correct horse")
		kind, n, r, p, salt, _ = h.split("$")
		self.assertEqual((kind, n, r, p), ("scrypt", "16384", "8", "1"))
		self.assertTrue(us.check_password(h, "correct horse"))
		self.assertFalse(us.check_password(h, "correct hors"))
		self.assertFalse(us.check_password("garbage", "x"))
		self.assertNotEqual(us.hash_password("same"), us.hash_password("same"))  # a fresh salt each time

	def test_names(self):
		e = Env(self)
		for bad in ("Ann", "-x", "", "a" * 41, "a b", "backend", "backend-2"):
			with self.assertRaises(us.TicketError, msg=bad):
				e.users.check_name(bad)
		with self.assertRaisesRegex(us.TicketError, "agent profile's worker name"):
			e.users.add("backend-7")
		self.assertEqual(e.users.check_name("ann.lee_2"), "ann.lee_2")


class BootstrapTest(unittest.TestCase):
	def test_only_one_of_two_servers_makes_the_first_admin(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			url = str(Path(d) / "s.db")
			sy.System(url).info()  # schema in place: the race is about the users, not the upgrade
			got, gate = [], threading.Barrier(2)

			def run():
				s = sy.System(url)
				try:
					u = us.Users(s)
					gate.wait()
					got.append(u.bootstrap())
				finally:
					s.close()
			ts = [threading.Thread(target=run) for _ in range(2)]
			for t in ts:
				t.start()
			for t in ts:
				t.join()
			made = [x for x in got if x]
			self.assertEqual(len(made), 1, got)
			s = sy.System(url)
			self.addCleanup(s.close)
			u = us.Users(s)
			self.assertEqual(u.count(), 1)
			admin = u.get("admin")
			self.assertTrue(admin["server_admin"] and admin["must_change"])
			f = Path(d) / us.BOOT_FILE
			self.assertEqual(f.read_text(encoding="utf-8").strip(), made[0])
			if os.name == "posix":
				self.assertEqual(f.stat().st_mode & 0o777, 0o600)
			self.assertIsNone(u.bootstrap())  # a user exists: never again
			self.assertEqual(u.verify("admin", made[0])["name"], "admin")
			u.change_password("admin", made[0], "a-new-password-1")
			self.assertFalse(f.exists())  # the file goes when the password changes

	def test_the_first_password_expires_unless_changed(self):
		e = Env(self)
		pw = e.users.bootstrap()
		past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
		e.sys.c.q("UPDATE us_users SET pw_expires = ? WHERE name = 'admin'", (past,))
		e.users.forget()
		with self.assertRaisesRegex(us.TicketError, r"expired; ask a server admin for a new one \(on the server run: python -m unblockd.cli users reset admin\)"):
			e.users.verify("admin", pw)
		with self.assertRaisesRegex(us.TicketError, "^wrong name or password$"):
			e.users.verify("admin", "not-the-password")  # only someone who knows it learns it expired

	def test_decide(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			s = sy.System(str(Path(d) / "s.db"))
			self.addCleanup(s.close)
			with mock.patch.dict(os.environ, {"UNBLOCKD_USERS": ""}):
				self.assertIsNone(us.decide(s))  # no user: off
			with mock.patch.dict(os.environ, {"UNBLOCKD_USERS": "1"}):
				self.assertIsNotNone(us.decide(s))
				broken = sy.System("postgres://nobody@127.0.0.1:1/x")
				with mock.patch.object(us.Users, "count", side_effect=RuntimeError("down")), mock.patch.object(us, "START_WAIT_S", 0), \
						self.assertRaisesRegex(SystemExit, "can't be read"):
					us.decide(broken)
			us.Users(s).add("ann")
			with mock.patch.dict(os.environ, {"UNBLOCKD_USERS": ""}):
				self.assertIsNotNone(us.decide(s))  # a user exists: on
			with mock.patch.dict(os.environ, {"UNBLOCKD_USERS": "0"}):
				self.assertIsNone(us.decide(s))


class SignInTest(unittest.TestCase):
	def setUp(self):
		self.e = Env(self)
		self.same = {"Origin": self.e.origin}

	def sign_in(self, name, pw, headers=None):
		return self.e.req("POST", "/api/session", {"name": name, "password": pw}, headers=self.same if headers is None else headers)

	def test_sign_in_must_change_then_work(self):
		e = self.e
		pw = e.users.add("ann")["password"]
		e.users.set_member("alpha", "ann", "member")
		code, body, hd = self.sign_in("ann", pw)
		self.assertEqual((code, body), (200, {"user": "ann", "must_change": True}))
		raw = [v for k, v in hd if k.lower() == "set-cookie"]
		self.assertTrue(any(v.startswith("unblockd_session=") and "HttpOnly" in v and "SameSite=Strict" in v and "Max-Age=1209600" in v for v in raw), raw)
		self.assertTrue(any(v.startswith("unblockd_token=;") and "Max-Age=0" in v for v in raw), raw)  # the shared-token cookie expires
		ck = cookie_of(hd)
		self.assertTrue(e.req("GET", "/api/me", cookie=ck)[1]["must_change"])
		code, body, _ = e.req("GET", "/api/b/alpha/tickets", cookie=ck)
		self.assertEqual((code, body["code"]), (403, "must_change"))
		code, body, _ = e.req("PUT", "/api/me/password", {"old": pw, "new": "short"}, cookie=ck, headers=self.same)
		self.assertEqual((code, body["error"]), (400, "the new password must have at least 10 characters"))
		self.assertEqual(e.req("PUT", "/api/me/password", {"old": pw, "new": "a-good-password"}, cookie=ck, headers=self.same)[0], 200)
		self.assertEqual(e.req("GET", "/api/b/alpha/tickets", cookie=ck)[0], 200)  # this session kept
		self.assertEqual(self.sign_in("ann", pw)[0], 401)
		self.assertEqual(self.sign_in("ann", "a-good-password")[0], 200)

	def test_wrong_unknown_disabled_look_the_same_and_throttle(self):
		e = self.e
		e.person("bob")
		e.users.update("bob", disabled=True)
		for name, pw in (("bob", "bob-password-1"), ("nobody", "whatever-1"), ("bob", "wrong-password")):
			self.assertEqual(self.sign_in(name, pw)[:2], (401, {"error": "wrong name or password", "code": "signin"}), name)
		for _ in range(4):
			self.sign_in("carl", "nope-nope-1")
		code, body, _ = self.sign_in("carl", "nope-nope-1")  # the 5th failure sets the wait
		self.assertEqual(code, 401)
		code, body, _ = self.sign_in("carl", "nope-nope-1")
		self.assertEqual(code, 429)
		self.assertGreaterEqual(body["retry_after_s"], 1)
		self.assertIn("try again in", body["error"])

	def test_throttle_is_bounded_and_forgets(self):
		t = us.Throttle(cap=3)
		for k in "abcd":
			t.fail([k])
		self.assertEqual(len(t.d), 3)
		for _ in range(6):
			t.fail(["x"])
		self.assertGreater(t.wait(["x"]), 0)
		self.assertLessEqual(t.wait(["x"]), us.THROTTLE_CAP)
		t.ok(["x"])
		self.assertEqual(t.wait(["x"]), 0)

	def test_csrf_for_cookie_writes_only(self):
		e = self.e
		key = e.person("ann", {"alpha": "member"})
		ck = cookie_of(self.sign_in("ann", "ann-password-1")[2])
		body = {"prefix": "A", "title": "x"}
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets", body, cookie=ck)[0], 403)  # no Origin, no Sec-Fetch-Site
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets", body, cookie=ck, headers={"Origin": "http://evil.example"})[0], 403)
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets", body, cookie=ck, headers={"Sec-Fetch-Site": "same-origin"})[0], 201)
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets", body, cookie=ck, headers=self.same)[0], 201)
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets", body, key=key)[0], 201)  # a key is not ambient: no Origin needed
		self.assertEqual(self.sign_in("ann", "ann-password-1", headers={})[0], 403)  # sign-in from another page: refused too

	def test_sign_out_password_change_disable_and_key_revoke_end_access(self):
		e = self.e
		key = e.person("ann", {"alpha": "member"})
		a = cookie_of(self.sign_in("ann", "ann-password-1")[2])
		b = cookie_of(self.sign_in("ann", "ann-password-1")[2])
		self.assertNotEqual(a, b)  # a new session id at every sign-in
		self.assertEqual(e.req("DELETE", "/api/session", cookie=a)[0], 200)
		self.assertEqual(e.req("GET", "/api/me", cookie=a)[0], 401)
		self.assertEqual(e.req("GET", "/api/me", cookie=b)[0], 200)
		c = cookie_of(self.sign_in("ann", "ann-password-1")[2])
		self.assertEqual(e.req("PUT", "/api/me/password", {"old": "ann-password-1", "new": "ann-password-2"}, cookie=c, headers=self.same)[0], 200)
		self.assertEqual(e.req("GET", "/api/me", cookie=b)[0], 401)  # the other session ended
		self.assertEqual(e.req("GET", "/api/me", cookie=c)[0], 200)
		k2 = e.req("POST", "/api/me/keys", {"label": "laptop"}, cookie=c, headers=self.same)[1]
		self.assertTrue(k2["secret"].startswith("ubk_"))
		self.assertEqual(sorted(x["label"] for x in e.req("GET", "/api/me/keys", key=key)[1]), ["laptop", "test"])
		self.assertNotIn("secret", json.dumps(e.req("GET", "/api/me/keys", key=key)[1]))
		self.assertEqual(e.req("DELETE", f"/api/me/keys/{k2['id']}", key=key)[0], 200)
		self.assertEqual(e.req("GET", "/api/me", key=k2["secret"])[0], 401)
		e.users.update("ann", disabled=True)
		self.assertEqual(e.req("GET", "/api/me", cookie=c)[0], 401)
		code, body, _ = e.req("GET", "/api/me", key=key)
		self.assertEqual(code, 401)
		self.assertIn("revoked, or its user is disabled", body["error"])

	def test_other_process_changes_count_within_seconds(self):
		e = self.e
		key = e.person("ann", {"alpha": "member"})
		self.assertEqual(e.req("GET", "/api/b/alpha/tickets", key=key)[0], 200)
		other = us.Users(sy.System(e.sys.url))  # the CLI in another process: a separate cache
		other.remove_member("alpha", "ann")
		with mock.patch.object(us, "VERSION_S", 0):
			self.assertEqual(e.req("GET", "/api/b/alpha/tickets", key=key)[0], 404)

	def test_users_routes(self):
		e = self.e
		root = e.person("sam", admin=True)
		ann = e.person("ann", {"alpha": "member"})
		self.assertEqual(e.req("GET", "/api/users", key=ann)[0], 403)
		code, made, _ = e.req("POST", "/api/users", {"name": "cy", "display": "Cy"}, key=root)
		self.assertEqual(code, 201)
		self.assertTrue(made["must_change"] and len(made["password"]) >= 10)
		rows = {r["name"]: r for r in e.req("GET", "/api/users", key=root)[1]}
		self.assertEqual(rows["ann"]["boards"], {"alpha": "member"})
		self.assertNotIn("pw", json.dumps(rows))
		code, got, _ = e.req("PATCH", "/api/users/cy", {"reset_password": True, "display": "Cyrus"}, key=root)
		self.assertEqual((code, got["display"]), (200, "Cyrus"))
		self.assertNotEqual(got["password"], made["password"])
		code, got, _ = e.req("PATCH", "/api/users/sam", {"server_admin": False}, key=root)
		self.assertEqual(code, 400)
		self.assertIn("last server admin", got["error"])
		self.assertEqual(e.users.audit()[0]["action"], "user.update")

	def test_creating_a_board_makes_you_its_admin(self):
		e = self.e
		root = e.person("sam", admin=True)
		ann = e.person("ann", {"alpha": "member"})
		self.assertEqual(e.req("POST", "/api/boards", {"id": "gamma"}, key=ann)[0], 403)
		code, got, _ = e.req("POST", "/api/boards", {"id": "gamma", "title": "Gamma"}, key=root)
		self.assertEqual((code, got["role"]), (201, "admin"), got)
		self.assertEqual(e.users.roles("sam"), {"gamma": "admin"})
		with mock.patch.dict(os.environ, {"UNBLOCKD_BOARD_CREATORS": "everyone"}):
			self.assertTrue(e.req("GET", "/api/me", key=ann)[1]["can_create_boards"])
			code, got, _ = e.req("POST", "/api/boards", {"id": "beta"}, key=ann)  # exists (ann can't see it): nothing said about it
			self.assertEqual((code, got["error"]), (400, "can't create board beta: pick another id (lowercase a-z, 0-9, - _, max 40)"))
			with mock.patch.object(e.boards, "create", side_effect=us.TicketError("disk full at /secret/path")):
				code, got, _ = e.req("POST", "/api/boards", {"id": "delta"}, key=ann)
			self.assertEqual(code, 400)
			self.assertNotIn("/secret", got["error"])
			self.assertNotIn("delta", e.users.roles("ann"))  # the membership row is taken back
			code, got, _ = e.req("POST", "/api/boards", {"id": "delta"}, key=ann)
			self.assertEqual((code, got["role"]), (201, "admin"))
		self.assertEqual(e.req("GET", "/api/b/delta/tickets", key=ann)[0], 200)


class CliTest(unittest.TestCase):
	def run_cli(self, *args):
		out = io.StringIO()
		with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
			code = cli.main(["--json", *args])
		return code, json.loads(out.getvalue())

	def test_users_members_keys(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			root = Path(d) / "root"
			(root / "alpha" / "tickets").mkdir(parents=True)
			(root / "alpha" / "tickets" / "unblockd.json").write_text('{"id": "alpha"}', encoding="utf-8")
			env = {"UNBLOCKD_SYSTEM_DB": str(Path(d) / "sys.db"), "UNBLOCKD_ROOT": str(root), "UNBLOCKD_USERS": ""}
			with mock.patch.dict(os.environ, env):
				code, got = self.run_cli("users", "add", "ann", "--admin")
				self.assertEqual(code, 0)
				self.assertIn("restart the server to turn sign-in on", got["note"])
				self.assertTrue(got["server_admin"] and got["password"])
				self.assertEqual(self.run_cli("users", "status")[1]["sign_in_at_next_start"], True)
				self.assertEqual(self.run_cli("members", "add", "alpha", "ann", "member")[1]["role"], "member")
				self.assertEqual(self.run_cli("members", "add", "nope", "ann", "member")[0], 1)
				key = self.run_cli("keys", "add", "ann", "--label", "ci")[1]
				self.assertTrue(key["secret"].startswith("ubk_"))
				self.assertEqual([k["id"] for k in self.run_cli("keys", "list", "ann")[1]], [key["id"]])
				self.assertEqual(self.run_cli("keys", "revoke", key["id"])[0], 0)
				self.assertEqual(self.run_cli("keys", "list")[1], [])
				self.assertTrue(self.run_cli("users", "reset", "ann")[1]["password"])
				self.assertEqual(self.run_cli("users", "disable", "ann")[0], 1)  # the last server admin: refused
				self.assertEqual(self.run_cli("users", "remove", "ann")[0], 1)  # the last user needs --all
				code, got = self.run_cli("users", "remove", "ann", "--all")
				self.assertEqual((code, got["users_left"]), (0, 0))
				self.assertIn("restart the server", got["note"])
				self.assertTrue(any(a["action"] == "user.remove" for a in self.run_cli("users", "audit")[1]))


class McpHttpKeyTest(unittest.TestCase):
	"""The --http MCP server with sign-in on takes a personal key, and checks each tool against the same table."""

	def test_personal_key_over_http(self):
		try:
			import httpx2  # noqa: F401
			from mcp import ClientSession
			from mcp.client.streamable_http import streamable_http_client
		except ImportError:
			self.skipTest("mcp client not installed")
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		root = Path(tmp.name) / "root"
		for b in ("alpha", "beta"):
			(root / b / "tickets").mkdir(parents=True)
			(root / b / "tickets" / "unblockd.json").write_text(json.dumps({"id": b}), encoding="utf-8")
		db = str(Path(tmp.name) / "sys.db")
		s = sy.System(db)
		u = us.Users(s)
		u.add("ann")
		u.update("ann", display="Ann")
		e = s.c
		e.q("UPDATE us_users SET must_change = 0 WHERE name = 'ann'")
		u.set_member("alpha", "ann", "viewer")
		key = u.add_key("ann")["secret"]
		u.add("bob")
		e.q("UPDATE us_users SET must_change = 0 WHERE name = 'bob'")
		u.set_member("beta", "bob", "member")
		key_b = u.add_key("bob")["secret"]
		s.close()
		with socket.socket() as sk:
			sk.bind(("127.0.0.1", 0))
			port = sk.getsockname()[1]
		env = {**os.environ, "UNBLOCKD_ROOT": str(root), "MCP_PORT": str(port), "UNBLOCKD_SYSTEM_DB": db, "UNBLOCKD_USERS": "1",
		       "UNBLOCKD_TOKEN": "", "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
		env.pop("TICKETS_DIR", None)
		proc = subprocess.Popen([sys.executable, "-m", "unblockd.mcp_server", "--http"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
		self.addCleanup(lambda: (proc.kill(), proc.wait()))
		for _ in range(150):
			try:
				with socket.create_connection(("127.0.0.1", port), 0.2):
					break
			except OSError:
				time.sleep(0.1)
		url = f"http://127.0.0.1:{port}/mcp"

		async def go(token, calls):
			http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"})
			out = []
			async with streamable_http_client(url, http_client=http) as (r, w), ClientSession(r, w) as c:
				await c.initialize()
				for name, args in calls:
					res = await c.call_tool(name, args)
					out.append((res.is_error, res.content[0].text if res.content else ""))
			return out

		import httpx2
		got = asyncio.run(go(key, [("list_boards", {}), ("list_tickets", {"board": "alpha"}), ("list_tickets", {"board": "beta"}),
		                           ("create_ticket", {"title": "x", "prefix": "A", "board": "alpha", "by": "ann"})]))
		self.assertFalse(got[0][0])
		self.assertEqual([b["id"] for b in [json.loads(got[0][1])]], ["alpha"])  # one board -> one content block
		self.assertFalse(got[1][0])
		self.assertTrue(got[2][0])
		self.assertTrue(got[2][1].endswith("no such board"), got[2])  # never "no board beta. Boards: ..."
		self.assertTrue(got[3][0])
		self.assertIn("you are a viewer on alpha", got[3][1])
		import urllib.request
		import urllib.error
		req = urllib.request.Request(url, b"{}", {"Content-Type": "application/json", "Authorization": "Bearer shared"})
		with self.assertRaises(urllib.error.HTTPError) as cm:
			urllib.request.urlopen(req)
		self.assertEqual(cm.exception.code, 401)
		self.assertIn("personal key", json.loads(cm.exception.read())["error"])

		# two keys at once: each call is its own person's, whatever runs next to it
		async def both():
			return await asyncio.gather(*(go(k, [("list_tickets", {"board": b})] * 3) for k, b in
			                              ((key, "alpha"), (key_b, "beta"), (key, "beta"), (key_b, "alpha"))))
		ok_a, ok_b, no_a, no_b = asyncio.run(both())
		self.assertEqual([x[0] for x in ok_a + ok_b], [False] * 6)
		self.assertTrue(all(x[0] and x[1].endswith("no such board") for x in no_a + no_b), (no_a, no_b))

		# a session stays with the key that opened it
		def post(token, body, sid=None):
			h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}
			if sid:
				h["mcp-session-id"] = sid
			try:
				with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), h)) as r:
					return r.status, r.headers.get("mcp-session-id")
			except urllib.error.HTTPError as x:
				return x.code, None
		code, sid = post(key, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
			"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
		self.assertEqual(code, 200)
		self.assertTrue(sid)
		self.assertEqual(post(key_b, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)[0], 403)
		self.assertEqual(post(key, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)[0], 202)

		# a key revoked in the middle of a session stops working there
		async def revoked():
			http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"})
			async with streamable_http_client(url, http_client=http) as (r, w), ClientSession(r, w) as c:
				await c.initialize()
				first = await c.call_tool("list_tickets", {"board": "alpha"})
				s2 = sy.System(db)
				us.Users(s2).revoke_key(key.split("_")[1])
				s2.close()
				await asyncio.sleep(us.VERSION_S + 1)
				try:
					later = (await c.call_tool("list_tickets", {"board": "alpha"})).is_error
				except Exception:  # noqa: BLE001 - the HTTP 401 ends the call
					later = True
				return first.is_error, later
		self.assertEqual(asyncio.run(revoked()), (False, True))


class ReviewFixesUsersTest(unittest.TestCase):
	"""Defects an independent security review found (CORE-169) in users.py and its callers."""

	# 2: fail closed at start
	def test_start_refuses_when_users_cannot_be_read(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			f = Path(d) / "s.db"
			with mock.patch.dict(os.environ, {"UNBLOCKD_USERS": ""}), mock.patch.object(us, "START_WAIT_S", 0):
				missing = sy.System(str(f))
				self.addCleanup(missing.close)
				with mock.patch.object(us.Users, "count", side_effect=AssertionError("must not read")):
					self.assertIsNone(us.decide(missing))  # a new install: off without reading (or creating) anything
				self.assertFalse(f.exists())
				s = sy.System(str(f))
				self.addCleanup(s.close)
				s.info()  # the file exists now
				with mock.patch.object(us.Users, "count", side_effect=RuntimeError("database is locked")), \
						self.assertRaisesRegex(SystemExit, "can't be read"):
					us.decide(s)

	def test_sign_in_stays_on_once_it_was_on(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			root = Path(d) / "root"
			(root / "alpha" / "tickets").mkdir(parents=True)
			(root / "alpha" / "tickets" / "unblockd.json").write_text('{"id": "alpha"}', encoding="utf-8")
			s = sy.System(str(Path(d) / "s.db"))
			self.addCleanup(s.close)
			from unblockd.boards import Boards
			b = Boards([str(root)], system=s)
			with mock.patch.dict(os.environ, {"UNBLOCKD_USERS": "1"}), contextlib.redirect_stdout(io.StringIO()):
				self.assertIsNotNone(us.start(b))  # first admin made, users_on recorded
			s.c.q("DELETE FROM us_users")  # the users vanish by some other way than `users remove --all`
			with mock.patch.dict(os.environ, {"UNBLOCKD_USERS": ""}):
				self.assertIsNotNone(us.decide(s))  # still on: never silently open
				u = us.Users(s)
				u.add("ann")
				u.remove("ann", every=True)  # on purpose: off at the next start
				self.assertIsNone(us.decide(s))

	# 5: throttle race + unlock
	def test_parallel_tries_all_count(self):
		t, got, gate = us.Throttle(), [], threading.Barrier(12)

		def go():
			gate.wait()
			got.append(t.reserve([("n", "carl")]))
		ts = [threading.Thread(target=go) for _ in range(12)]
		for x in ts:
			x.start()
		for x in ts:
			x.join()
		self.assertEqual(sum(1 for x in got if x == 0), us.THROTTLE_AFTER)  # the rest waited

	def test_unlock_reaches_a_running_server(self):
		e = Env(self)
		e.person("carl")
		for _ in range(us.THROTTLE_AFTER):
			with self.assertRaises(us.TicketError):
				e.users.verify("carl", "wrong-password")
		with self.assertRaises(us.Throttled):
			e.users.verify("carl", "carl-password-1")
		other = sy.System(e.sys.url)
		self.addCleanup(other.close)
		us.Users(other).unlock("carl")  # the CLI, another process
		with mock.patch.object(us, "VERSION_S", 0):
			self.assertEqual(e.users.verify("carl", "carl-password-1")["name"], "carl")

	# 6: memory and CPU bounds
	def test_unknown_sessions_and_keys_are_not_cached_and_the_cache_is_bounded(self):
		e = Env(self)
		for i in range(50):
			self.assertIsNone(e.users.session_actor(f"made-up-{i}"))
			self.assertIsNone(e.users.key_actor(f"ubk_aaaaaaa{i % 10}_" + "x" * 32))
		self.assertEqual((len(e.users._sessions), len(e.users._keys)), (0, 0))
		keys = [e.person(f"p{i}") for i in range(4)]
		with mock.patch.object(us, "CACHE_MAX", 2), mock.patch.object(us, "VERSION_S", 3600):
			for k in keys:
				self.assertIsNotNone(e.users.key_actor(k))
			self.assertEqual(len(e.users._keys), 2)

	def test_every_scrypt_waits_for_a_slot(self):
		e = Env(self)
		e.person("ann")
		with mock.patch.object(us, "_SLOTS", threading.BoundedSemaphore(1)) as sem, mock.patch.object(us, "SLOT_WAIT_S", 0.01):
			sem.acquire()
			for call in (lambda: e.users.add("bo"), lambda: e.users.update("ann", reset_password=True),
			             lambda: e.users.change_password("ann", "ann-password-1", "ann-password-2"), lambda: e.users.verify("ann", "x" * 12)):
				with self.assertRaises(us.Throttled):
					call()

	def test_password_change_is_throttled(self):
		e = Env(self)
		e.person("ann", {"alpha": "member"})
		ck = cookie_of(e.req("POST", "/api/session", {"name": "ann", "password": "ann-password-1"}, headers={"Origin": e.origin})[2])
		codes = [e.req("PUT", "/api/me/password", {"old": "guess-guess-1", "new": "ann-password-9"}, cookie=ck, headers={"Origin": e.origin})[0]
		         for _ in range(us.THROTTLE_AFTER + 1)]
		self.assertEqual(codes, [400] * us.THROTTLE_AFTER + [429])

	# 7: read-only CLI commands never create or upgrade the system database
	def test_read_only_cli_leaves_the_database_alone(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			db = Path(d) / "sys.db"
			env = {"UNBLOCKD_SYSTEM_DB": str(db), "UNBLOCKD_ROOT": str(Path(d)), "UNBLOCKD_USERS": ""}
			with mock.patch.dict(os.environ, env):
				for args in (("users", "status"), ("users", "list"), ("users", "audit"), ("members", "list", "x"), ("keys", "list")):
					self.assertEqual(CliTest.run_cli(self, *args)[0], 0, args)
				self.assertFalse(db.exists())
				s = sy.System(str(db))
				s.info()
				for t in ("us_audit", "us_sessions", "us_keys", "us_members", "us_users"):
					s.c.q(f"DROP TABLE {t}")
				s.c.q("UPDATE us_meta SET v = '1' WHERE k = 'schema'")
				s.close()
				code, got = CliTest.run_cli(self, "users", "list")
				self.assertEqual(code, 1)
				self.assertIn("db upgrade", got["error"])
				self.assertEqual(sy.System(str(db)).schema("status")["schema"], 1)

	# 10: sign-out everywhere, cookies from other apps, the boot file
	def test_sign_out_reaches_other_servers(self):
		e = Env(self)
		e.person("ann")
		tok = e.users.new_session("ann")
		other = sy.System(e.sys.url)
		self.addCleanup(other.close)
		o = us.Users(other)
		self.assertIsNotNone(o.session_actor(tok))  # cached there now
		e.users.drop_session(tok)
		with mock.patch.object(us, "VERSION_S", 0):
			self.assertIsNone(o.session_actor(tok))

	def test_a_malformed_cookie_of_another_app_keeps_you_signed_in(self):
		e = Env(self)
		e.person("ann", {"alpha": "member"})
		ck = cookie_of(e.req("POST", "/api/session", {"name": "ann", "password": "ann-password-1"}, headers={"Origin": e.origin})[2])
		self.assertEqual(e.req("GET", "/api/me", cookie=f'theme={{"a":1}}; x"y=2; {ck}; z=3')[0], 200)

	def test_boot_file_replaces_whatever_was_there(self):
		e = Env(self)
		e.sys.info()  # the database's folder exists
		f = e.users.boot_file()
		f.write_text("planted", encoding="utf-8")
		pw = e.users.bootstrap()
		self.assertEqual(f.read_text(encoding="utf-8").strip(), pw)

	# 11: every one-time password expires
	def test_new_user_and_reset_passwords_expire(self):
		e = Env(self)
		pw = e.users.add("ann")["password"]
		self.assertTrue(e.users.get("ann")["pw_expires"])
		past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
		e.sys.c.q("UPDATE us_users SET pw_expires = ? WHERE name = 'ann'", (past,))
		e.users.forget()
		with self.assertRaisesRegex(us.TicketError, "expired"):
			e.users.verify("ann", pw)
		pw2 = e.users.update("ann", reset_password=True)["password"]
		self.assertTrue(e.users.get("ann")["pw_expires"] > past)
		self.assertEqual(e.users.verify("ann", pw2)["name"], "ann")


if __name__ == "__main__":
	unittest.main()


class CreateBoardsStateTest(unittest.TestCase):
	"""GET /api/me says whether New board can work: allowed but no UNBLOCKD_ROOT = create_boards_off no_folder (the UI shows how to
	turn it on, not a form that can only fail with 'needs UNBLOCKD_ROOT')."""

	def test_no_folder_is_said_and_never_offered(self):
		from unblockd import web
		was = web.BOARDS.roots
		try:
			web.BOARDS.roots = []
			self.assertEqual(web._create_state(True), {"can_create_boards": False, "create_boards_off": "no_folder"})
			self.assertEqual(web._create_state(False), {"can_create_boards": False})  # not allowed: no hint about the server
			web.BOARDS.roots = [Path(tempfile.gettempdir())]
			self.assertEqual(web._create_state(True), {"can_create_boards": True})
		finally:
			web.BOARDS.roots = was
