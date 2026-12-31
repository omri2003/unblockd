"""Snapshots (web.py): a GET with X-Unblockd-Snapshot: 1 is answered with the last strict answer and no file call; the rules that
keep it honest (sign-in off only, read your own writes, midnight and claim expiry, bounded memory), plus the board rows kept one by one, the page kept in memory, gzip, and the warm-up at the start."""
import gzip
import http.client
import io
import json
import subprocess
import threading
import time
import unittest
from contextlib import ExitStack
from unittest import mock

from unblockd import access, web
from tests.test_access import Env
from tests.test_perf import Counter

ASK = {web.SNAP: "1"}
BOARD_ROUTES = tuple(web.SNAP_ROUTES)
KNOW = "/api/b/alpha/knowledge?suggest=0"
SNAPKEY = ("knowledge?suggest=0", "alpha")
PATHS = ("/api/boards", "/api/needs", "/api/needs?board=alpha", *(f"/api/b/alpha/{r}" for r in BOARD_ROUTES))


class Base(unittest.TestCase):
	def env(self, **k) -> Env:
		for name, val in (("_SNAP", web._Bytes(64 * 2**20)), ("_GZ", web._Bytes(16 * 2**20)), ("_ROWS", {}), ("_GEN", {})):
			p = mock.patch.object(web, name, val)
			p.start()
			self.addCleanup(p.stop)
		e = Env(self, **k)
		e.alpha.create({"title": "one"}, prefix="A")
		return e

	def ask(self, e, path, **k):
		"""(is a snapshot, status, body) of a snapshot request."""
		code, body, h = e.req("GET", path, headers={**ASK, **k.pop("headers", {})}, **k)
		return dict(h).get(web.SNAP) == "1", code, body


class ContractTest(Base):
	def test_a_snapshot_is_the_last_strict_answer_with_no_file_call(self):
		e = self.env(users=False, system=True)
		want = {}
		for p in PATHS:
			self.assertFalse(self.ask(e, p)[0], p)  # none yet: a strict answer, not marked
			code, body, h = e.req("GET", p)
			self.assertEqual((code, web.SNAP in dict(h)), (200, False), p)  # not asked for: never marked
			want[p] = body, dict(h)["ETag"]
		c, opened = Counter(), []
		real = io.open
		with ExitStack() as stack:
			for p in c.patches():
				stack.enter_context(p)
			stack.enter_context(mock.patch.object(io, "open", lambda *a, **k: opened.append(a[0]) or real(*a, **k)))
			stack.enter_context(mock.patch.object(web.BOARDS, "listing", side_effect=AssertionError("a snapshot must not list the boards")))
			for p, (body, etag) in want.items():
				code, got, h = e.req("GET", p, headers=ASK)
				h = dict(h)
				self.assertEqual((code, got, h.get("ETag"), h.get(web.SNAP)), (200, body, etag, "1"), p)
				self.assertEqual(e.req("GET", p, headers={**ASK, "If-None-Match": etag})[0], 304, p)
		self.assertEqual((c.n, opened), (0, []))

	def test_a_change_from_outside_shows_in_the_strict_answer_that_follows(self):
		e = self.env(users=False)
		e.req("GET", KNOW)
		e.alpha.create({"title": "two"}, prefix="A")  # another process
		snap, _, body = self.ask(e, KNOW)
		self.assertEqual((snap, len(body["tickets"])), (True, 1))
		self.assertEqual(len(e.req("GET", KNOW)[1]["tickets"]), 2)
		self.assertEqual(len(self.ask(e, KNOW)[2]["tickets"]), 2)

	def test_what_a_person_edits_is_never_a_snapshot(self):
		"""An unchecked ticket on the page is a lost edit."""
		e = self.env(users=False)
		for p in ("/api/b/alpha/tickets", "/api/tickets", "/api/b/alpha/meta", "/api/b/alpha/git", "/api/b/alpha/tickets?status=done", "/api/b/alpha/tickets/A-1"):
			for _ in range(2):
				self.assertEqual(self.ask(e, p)[:2], (False, 200), p)
		self.assertEqual(web._SNAP.d, {})

	def test_each_suggest_is_its_own_answer(self):
		e = self.env(users=False)
		want = {q: e.req("GET", f"/api/b/alpha/knowledge{q}")[1] for q in ("", "?suggest=0", "?suggest=only")}
		self.assertEqual((want[""]["suggest"], want["?suggest=0"]["suggest"], want["?suggest=only"]), ({}, None, {"suggest": {}}))
		for q, body in want.items():
			self.assertEqual(self.ask(e, f"/api/b/alpha/knowledge{q}"), (True, 200, body))
		self.assertEqual(self.ask(e, "/api/b/alpha/knowledge?suggest=x")[2], want[""])


class WhoTest(Base):
	"""Rule 1."""

	def test_sign_in_on_never_answers_from_a_snapshot(self):
		e = self.env()
		for key in (e.person("ann", {"alpha": "member"}), e.person("root", admin=True)):
			for p in (*PATHS, "/api/tickets"):
				strict = e.req("GET", p, key=key)[1]
				for _ in range(2):
					self.assertEqual(self.ask(e, p, key=key), (False, 200, strict), p)
		self.assertEqual(web._SNAP.d, {})
		# one kept while sign-in was off (tests swap USERS; a server decides once) is not served either
		web._SNAP.put(SNAPKEY, (b"[1]", '"x"', time.time() + 99, None, (None,)))
		self.assertFalse(self.ask(e, KNOW, key=key)[0])

	def test_a_reused_board_id_shows_nothing_of_the_old_board(self):
		e = self.env()
		ann, bob = e.person("ann", {"alpha": "member"}), e.person("bob")
		self.assertEqual(len(e.req("GET", KNOW, key=ann)[1]["tickets"]), 1)
		(e.root / "alpha").rename(e.root / ".old")
		d = e.root / "new" / "tickets"
		d.mkdir(parents=True)
		(d / "unblockd.json").write_text('{"id": "alpha"}', encoding="utf-8")
		e.users.remove_member("alpha", "ann")
		e.users.set_member("alpha", "bob", "viewer")
		snap, code, body = self.ask(e, KNOW, key=bob)
		self.assertEqual((snap, code, body["tickets"]), (False, 200, []))

	def test_the_shared_token(self):
		e = self.env(users=False)
		e.req("GET", KNOW)
		with mock.patch.dict(web.os.environ, {"UNBLOCKD_TOKEN": "s3cret"}):
			self.assertEqual(self.ask(e, KNOW)[:2], (False, 401))
			self.assertEqual(self.ask(e, KNOW, key="s3cret")[:2], (True, 200))

	def test_archive_and_delete_through_this_server_drop_everything(self):
		e = self.env(users=False, system=True)
		for state in ("archived", "active", "deleting"):
			for p in PATHS:
				e.req("GET", p)
				self.assertTrue(self.ask(e, p)[0], p)
			self.assertEqual(e.req("PATCH", "/api/boards/alpha", {"state": state})[0], 200)
			snap, _, body = self.ask(e, "/api/boards")
			self.assertEqual((snap, body[0]["state"]), (False, state))
			for k in (("needs", None), ("needs", "alpha"), *((r, "alpha") for r in BOARD_ROUTES)):
				self.assertIsNone(web._snap(k), k)
		self.assertEqual(self.ask(e, KNOW)[:2], (False, 404))


class WritesTest(Base):
	"""Rule 2."""

	def fill(self, e):
		for p in (*PATHS, "/api/needs?board=beta", *(f"/api/b/beta/{r}" for r in BOARD_ROUTES)):
			e.req("GET", p)
			self.assertTrue(self.ask(e, p)[0], p)

	def left(self, e, board):
		return {r for r in BOARD_ROUTES if self.ask_only(f"{board}", r)}

	@staticmethod
	def ask_only(board, route):  # looks without a request: a miss would fill it again
		return web._snap((route, board))

	def test_a_write_drops_its_boards_snapshots(self):
		e = self.env(users=False)
		self.fill(e)
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets", {"title": "two", "prefix": "A"})[0], 201)
		self.assertEqual((self.left(e, "alpha"), self.left(e, "beta")), (set(), set(BOARD_ROUTES)))
		self.assertIsNone(web._snap(("boards", None)))
		self.assertIsNone(web._snap(("needs", None)))
		self.assertEqual(len(self.ask(e, KNOW)[2]["tickets"]), 2)

	def test_a_write_to_the_default_board_and_a_refused_one(self):
		e = self.env(users=False)
		self.fill(e)
		e.req("POST", "/api/tickets", {"title": "two", "prefix": "A"})  # no /b/<board>: alpha
		self.assertEqual((self.left(e, "alpha"), self.left(e, "beta")), (set(), set(BOARD_ROUTES)))
		self.fill(e)
		self.assertEqual(e.req("PATCH", "/api/b/alpha/tickets/A-1", {"nope": 1})[0], 400)
		self.assertEqual(self.left(e, "alpha"), set())

	def test_needs_of_one_board_survive_a_write_to_another(self):
		e = self.env(users=False)
		self.fill(e)
		e.req("POST", "/api/b/beta/tickets", {"title": "b", "prefix": "B"})
		self.assertIsNotNone(web._snap(("needs", "alpha")))
		e.req("POST", "/api/b/alpha/tickets", {"title": "a", "prefix": "A"})
		self.assertIsNone(web._snap(("needs", "alpha")))

	def test_a_claim_reaches_the_boards_linked_worktree(self):
		"""A checkout and its git worktree are two boards that share claims.json."""
		e = self.env(users=False)
		a = e.root / "alpha"

		def git(*args):
			subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", "-c", "commit.gpgsign=false", *args], cwd=a, check=True, capture_output=True)
		git("init")
		git("add", "-A")
		git("commit", "-m", "x")
		git("worktree", "add", str(e.root / "alpha-wt"))
		for there, other in (("alpha", "alpha-2"), ("alpha-2", "alpha")):
			tid = e.alpha.create({"title": "be", "tags": ["be"]}, prefix="A")["id"]
			(e.root / "alpha-wt" / "tickets" / f"{tid}.json").write_text((a / "tickets" / f"{tid}.json").read_text(encoding="utf-8"), encoding="utf-8")
			e.req("GET", f"/api/needs?board={other}")
			self.assertTrue(self.ask(e, f"/api/needs?board={other}")[0])
			self.assertEqual(e.req("POST", f"/api/b/{there}/tickets/{tid}/claim", {"agent": "backend-1"})[0], 200)
			self.assertFalse(self.ask(e, f"/api/needs?board={other}")[0], other)
			self.assertEqual([t["claim"]["agent"] for t in e.req("GET", f"/api/b/{other}/tickets")[1] if t["id"] == tid], ["backend-1"], other)

	def test_doc_and_map_writes_reach_every_board(self):
		e = self.env(users=False)
		for method, path, body in (("PUT", "docs/docs/new.md", {"text": "# New\n"}),
		                           ("POST", "architecture/components", {"key": "core", "title": "Core"})):
			self.fill(e)
			self.assertEqual(e.req(method, f"/api/b/alpha/{path}", body)[0], 201)
			self.assertEqual((self.left(e, "alpha"), self.left(e, "beta")), (set(), set()), path)
			self.assertIsNotNone(web._snap(("needs", "beta")), path)  # shows no doc

	def test_a_new_board_drops_the_list(self):
		e = self.env(users=False)
		self.fill(e)
		self.assertEqual(e.req("POST", "/api/boards", {"id": "gamma", "title": "Gamma"})[0], 201)
		snap, _, body = self.ask(e, "/api/boards")
		self.assertEqual((snap, [b["id"] for b in body]), (False, ["alpha", "beta", "gamma"]))

	def test_posts_that_only_read_drop_nothing(self):
		e = self.env(users=False)
		self.fill(e)
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets/hints", {"title": "x"})[0], 200)
		self.assertEqual(e.req("POST", "/api/b/alpha/profiles/preview", {"profile": {"name": "x"}})[0], 200)
		self.assertEqual(self.left(e, "alpha"), set(BOARD_ROUTES))

	def test_a_read_that_a_write_overtook_is_not_served(self):
		"""Both bumps: a read begun before the write (the first), and one begun during it, before the write landed (the second)."""
		e = self.env(users=False)
		real, began, go = web._board_body, threading.Event(), threading.Event()

		def slow(L, route, bid):
			out = real(L, route, bid)
			began.set()
			go.wait(10)
			return out
		with mock.patch.object(web, "_board_body", slow):
			t = threading.Thread(target=e.req, args=("GET", KNOW))
			t.start()
			self.assertTrue(began.wait(10))
			e.req("POST", "/api/b/alpha/tickets", {"title": "two", "prefix": "A"})
			go.set()
			t.join(10)
		self.assertIsNotNone(web._SNAP.get(SNAPKEY))  # kept, but it counts for nothing
		self.assertIsNone(web._snap(SNAPKEY))

		create, seen = web.st.Store.create, []

		def during(store, *a, **k):
			e.req("GET", KNOW)  # reads the board before this write lands
			seen.append(web._snap(SNAPKEY))
			return create(store, *a, **k)
		with mock.patch.object(web.st.Store, "create", during):
			e.req("POST", "/api/b/alpha/tickets", {"title": "three", "prefix": "A"})
		self.assertIsNotNone(seen[0])
		self.assertIsNone(web._snap(SNAPKEY))
		self.assertEqual(len(self.ask(e, KNOW)[2]["tickets"]), 3)

	def test_dropped_before_the_reply_leaves(self):
		e = self.env(users=False)
		self.fill(e)
		sent, real = [], web.Handler.send_response

		def spy(h, code, *a):
			if h.command == "POST":
				sent.append(dict(web._GEN))
			return real(h, code, *a)
		with mock.patch.object(web.Handler, "send_response", spy):
			e.req("POST", "/api/b/alpha/tickets", {"title": "two", "prefix": "A"})
		self.assertEqual(sent, [web._GEN])
		self.assertEqual(web._GEN[e.alpha._key], 2)

	def test_a_crash_with_no_reply_counts_as_a_write(self):
		e = self.env(users=False)
		with mock.patch.object(web.st.Store, "create", side_effect=RuntimeError("boom")), mock.patch.object(e.srv, "handle_error"):
			with self.assertRaises((http.client.HTTPException, OSError)):
				e.req("POST", "/api/b/alpha/tickets", {"title": "two", "prefix": "A"})
			for _ in range(100):
				if web._GEN[e.alpha._key] == 2:
					break
				time.sleep(0.02)
		self.assertEqual(web._GEN[e.alpha._key], 2)


class ClockTest(Base):
	"""Rule 3."""

	def test_gone_at_the_first_claim_expiry(self):
		e = self.env(users=False)
		e.alpha.create({"title": "be", "tags": ["be"]}, prefix="A")
		e.alpha.claim("backend-1")
		exp = min(web.st._ts(t["claim"]["expires_at"]) for t in e.alpha.list() if t["claim"])
		for p in PATHS:
			e.req("GET", p)
		on_claims = {("boards", None), ("needs", None), ("needs", "alpha"), *((r, "alpha") for r in BOARD_ROUTES)}
		self.assertEqual({k for k, v in web._SNAP.d.items() if v[2] == exp}, on_claims)
		self.assertIsNotNone(web._snap(SNAPKEY))
		with mock.patch.object(web.time, "time", return_value=exp):
			self.assertIsNone(web._snap(SNAPKEY))

	def test_gone_at_midnight(self):
		e = self.env(users=False)
		for p in PATHS:
			e.req("GET", p)
		tomorrow = web.datetime.combine(web.date.today() + web.timedelta(days=1), web.dtime()).timestamp()
		self.assertEqual({v[2] for v in web._SNAP.d.values()}, {tomorrow})


class MemoryTest(Base):
	"""Rule 4."""

	def test_bytes_and_entries_are_capped(self):
		c = web._Bytes(100)
		for i in range(5):
			c.put(i, (b"x" * 40,))
		self.assertEqual((list(c.d), c.size), ([3, 4], 80))
		c.get(3)
		c.put(5, (b"x" * 40,))
		self.assertEqual(list(c.d), [3, 5])  # the least recently used went
		c.put(3, (b"x" * 101,))  # bigger than all of it: not kept, and the old one is gone
		self.assertEqual((list(c.d), c.size), ([5], 40))
		for i in range(5000):
			c.put(i, (b"",))
		self.assertEqual(len(c.d), 4 * web.CACHE_MAX)


class ConvoyTest(Base):
	def test_a_normal_request_never_waits_for_another(self):
		"""Polls that arrive while a slow read runs each read for themselves (they queued behind it, one after another)."""
		e = self.env(users=False)
		meet, real = threading.Barrier(5, timeout=10), web._boards_body

		def body(L, actor=None):
			meet.wait()  # all five are reading at once, or this breaks
			return real(L, actor)
		got = []
		with mock.patch.object(web, "_boards_body", body):
			ts = [threading.Thread(target=lambda: got.append(e.req("GET", "/api/boards")[0])) for _ in range(5)]
			for t in ts:
				t.start()
			for t in ts:
				t.join(20)
		self.assertEqual(got, [200] * 5)


class ColdTest(Base):
	"""A first request, nothing kept: each thing is read once per request."""

	def count(self, cls, name, e, path, **k):
		n, real = [], getattr(cls, name)

		def counted(s, *a, **kw):
			n.append(getattr(s, "key", None))
			return real(s, *a, **kw)
		with mock.patch.object(cls, name, counted):
			self.assertEqual(e.req("GET", path, **k)[0], 200, path)
		return n

	def test_a_board_is_read_once(self):
		for path, boards in (("/api/boards", 2), ("/api/needs", 2), ("/api/needs?board=alpha", 1)):
			e = self.env(users=False)
			e.alpha.update_board({"claim_gate": "tag:go"})  # gated() reads the board too
			for m in ("tickets", "claims"):
				got = self.count(web.files.FileBackend, m, e, path)
				self.assertEqual((len(got), len(set(got))), (boards, boards), f"{path}: {m}")
				web._ROWS.clear(), web._BOARDS.clear(), web._NEEDS.clear()

	def test_the_default_board_lists_the_boards_once(self):
		e = self.env(users=False)
		for r in ("meta", "tickets", "agents"):
			self.assertEqual(len(self.count(web.bd.Boards, "listing", e, f"/api/{r}")), 1, r)
		e = self.env()
		ann = e.person("ann", {"beta": "member"})
		for r in ("meta", "tickets", "agents"):
			self.assertEqual(len(self.count(web.bd.Boards, "listing", e, f"/api/{r}", key=ann)), 1, r)
		self.assertEqual(e.req("GET", "/api/meta", key=ann)[1]["board"], "beta")

	def test_a_write_finds_its_board_even_when_two_ids_were_swapped_since_the_last_scan(self):
		e = self.env(users=False)
		with mock.patch.object(web.bd, "DISCOVER_REUSE_S", 60.0):
			self.assertEqual(e.req("GET", "/api/b/alpha/tickets")[0], 200)
			cfg = {s: s.backend.dir / "unblockd.json" for s in (e.alpha, e.beta)}
			for s, bid in ((e.alpha, "beta"), (e.beta, "alpha")):  # by another process
				cfg[s].write_text(json.dumps({**json.loads(cfg[s].read_text(encoding="utf-8")), "id": bid}), encoding="utf-8")
			st, t = e.req("POST", "/api/b/alpha/tickets", {"id": "NEW-1", "title": "mine"})[:2]
			self.assertEqual(st, 201, t)
			self.assertTrue((e.beta.backend.dir / "NEW-1.json").exists())
			self.assertFalse((e.alpha.backend.dir / "NEW-1.json").exists())

	def test_order_and_a_broken_board_stay_as_they_were(self):
		e = self.env(users=False)
		for i in range(12):
			d = e.root / f"m{i:02}" / "tickets"
			d.mkdir(parents=True)
			(d / "unblockd.json").write_text(json.dumps({"id": f"m{i:02}", "title": f"M{i}", **({"agents": [{}]} if i == 5 else {})}), encoding="utf-8")
		e.alpha.claim("backend-1", tid="A-1")
		e.alpha.ask("A-1", "backend-1", "which one?")
		rows = e.req("GET", "/api/boards")[1]
		self.assertEqual([{k: v for k, v in r.items() if k != "needs"} for r in rows], web.BOARDS.summary())  # one after another, on main
		self.assertEqual([r["id"] for r in rows if "error" in r], ["m05"])
		self.assertEqual(e.req("GET", "/api/needs")[1], json.loads(json.dumps(web.BOARDS.needs())))
		self.assertEqual(rows[0]["needs"], 1)


class RowsTest(Base):
	def test_one_changed_board_remakes_one_row(self):
		e = self.env(users=False)
		first = e.req("GET", "/api/boards")[1]
		e.req("GET", "/api/needs")
		made, real = [], web.st.Store.needs

		def needs(s, *a):
			made.append(s.config["id"])
			return real(s, *a)
		with mock.patch.object(web.st.Store, "needs", needs):
			e.beta.create({"title": "b"}, prefix="B")
			e.beta.claim("w")
			e.beta.ask("B-1", "w", "which one?")
			rows = e.req("GET", "/api/boards")[1]
			self.assertEqual([x["id"] for x in e.req("GET", "/api/needs")[1]], ["beta"])
		self.assertEqual(made, ["beta"])
		self.assertEqual((rows[0], rows[1]["tickets"], rows[1]["needs"]), (first[0], 1, 1))

	def test_a_row_whose_signature_cannot_be_read_is_not_kept(self):
		e = self.env(users=False)
		real = web.st.Store.board_sig
		with mock.patch.object(web.st.Store, "board_sig", lambda s: (None, real(s)[1])):
			self.assertEqual(e.req("GET", "/api/boards")[1][0]["tickets"], 1)
			self.assertEqual(web._ROWS, {})
			e.alpha.create({"title": "two"}, prefix="A")
			self.assertEqual(e.req("GET", "/api/boards")[1][0]["tickets"], 2)

	def test_boards_are_read_overlapping_as_the_same_person(self):
		e = self.env()
		root = e.person("root", admin=True)
		meet, who, real = threading.Barrier(2, timeout=10), [], web._inputs

		def inputs(bid, s):
			meet.wait()  # one after another would never meet
			who.append(access.current().name)
			return real(bid, s)
		with mock.patch.object(web, "_inputs", inputs), mock.patch.object(web.bd, "SLOW_CONFIG_MS", -1):  # -1: any disk counts as slow storage
			self.assertEqual(e.req("GET", "/api/boards", key=root)[0], 200)
		self.assertEqual(who, ["root", "root"])


class ReplyTest(Base):
	def raw(self, e, path, **h):
		c = http.client.HTTPConnection("127.0.0.1", e.srv.server_port, timeout=30)
		try:
			c.request("GET", path, headers=h)
			r = c.getresponse()
			return r.status, r.read(), dict(r.getheaders())
		finally:
			c.close()

	def test_gzip_over_a_network_only_for_who_takes_it(self):
		e = self.env(users=False)
		far = {"Host": "board.example", "Accept-Encoding": "gzip, br"}
		for p in ("/", "/api/b/alpha/meta"):
			_, plain, h = self.raw(e, p)
			self.assertNotIn("Content-Encoding", h)
			self.assertEqual(h["Vary"], "Accept-Encoding")
			for extra in ({}, ASK):
				_, body, z = self.raw(e, p, **far, **extra)
				self.assertEqual((z["Content-Encoding"], z["ETag"], z["Vary"]), ("gzip", h["ETag"], "Accept-Encoding"))
				self.assertLess(len(body), len(plain))
				self.assertEqual(gzip.decompress(body), plain)
				code, body, z = self.raw(e, p, **far, **extra, **{"If-None-Match": h["ETag"]})
				self.assertEqual((code, body, "Content-Encoding" in z), (304, b"", False))
			for no in ({**far, "Accept-Encoding": "gzip;q=0, br"}, {"Host": "board.example"}, {**far, "Host": "localhost:8787"}):
				_, body, z = self.raw(e, p, **no)
				self.assertEqual((body, "Content-Encoding" in z), (plain, False), no)

	def test_a_reply_with_a_secret_is_never_compressed(self):
		e = self.env()
		root = e.person("root", admin=True)
		for i in range(30):
			e.users.add_key("root", f"key number {i} with a long label")
		for p in ("/api/me/keys", "/api/users", "/api/me"):
			_, body, h = self.raw(e, p, Host="board.example", Authorization=f"Bearer {root}", **{"Accept-Encoding": "gzip"})
			self.assertNotIn("Content-Encoding", h)
			json.loads(body)
		_, _, h = self.raw(e, "/api/b/alpha/meta", Host="board.example", Authorization=f"Bearer {root}", **{"Accept-Encoding": "gzip"})
		self.assertEqual((h["Content-Encoding"], h["Vary"]), ("gzip", "Cookie, Authorization, Accept-Encoding"))

	def test_the_page_is_read_once_until_it_changes(self):
		e = self.env(users=False)
		(e.root / "index.html").write_text("<p>one", encoding="utf-8")
		with mock.patch.object(web, "STATIC", e.root), mock.patch.object(web, "_INDEX", (None, b"", "")):
			self.assertEqual(self.raw(e, "/")[1], b"<p>one")
			with mock.patch.object(web.Path, "read_bytes", side_effect=AssertionError("read again")):
				self.assertEqual(self.raw(e, "/")[1], b"<p>one")
			(e.root / "index.html").write_text("<p>two!", encoding="utf-8")
			self.assertEqual(self.raw(e, "/")[1], b"<p>two!")


class WarmTest(Base):
	def test_every_board_is_warm_and_a_broken_one_stops_nothing(self):
		e = self.env(users=False, system=True)
		d = e.root / "aaa" / "tickets"
		d.mkdir(parents=True)
		(d / "unblockd.json").write_text("{not json", encoding="utf-8")
		web.BOARDS.set_state("beta", "archived")
		read, real = [], web._board_body
		with mock.patch("sys.stderr", new=io.StringIO()) as err, mock.patch.object(web, "_BODY", {}) as bodies, \
		     mock.patch.object(web, "_board_body", lambda L, r, b: read.append((r, b, len(bodies))) or real(L, r, b)):
			web._warm()
			self.assertEqual(list(bodies), [e.alpha._key])  # the tickets, though no snapshot of them is kept
		self.assertEqual(read, [(r, "alpha", 1) for r in BOARD_ROUTES if r != "knowledge"])  # once each, after the tickets
		self.assertIn("aaa", err.getvalue())
		for p in PATHS:
			self.assertEqual(self.ask(e, p)[0], p != "/api/b/alpha/knowledge", p)
		self.assertFalse([k for k in web._SNAP.d if k[1] == "beta"])  # archived: not worth the start

	def test_sign_in_on_does_not_warm(self):
		self.env()
		with mock.patch.object(web.BOARDS, "listing") as listing:
			web._warm()
		listing.assert_not_called()


if __name__ == "__main__":
	unittest.main()
