"""Perf guard (CORE-64): how many filesystem calls each GET route makes on a warm ~500-ticket board.

Wall-clock tests are flaky; counting is not. On a Docker Desktop bind mount every one of these calls costs ~0.6 ms
(docs/reference.md), so a route that starts touching the disk per ticket or per file again shows up here as a failed
budget instead of a slow board.

What counts as one call: os.stat / os.lstat / os.scandir / os.listdir / DirEntry.stat() and the os.path checks
(exists, isfile, isdir, islink, lexists, getsize, getmtime, realpath). Only the outermost one counts, so Path.exists()
is one call whether the Python version implements it with os.stat (3.12) or os.path.exists (3.13), and
Path.resolve() is one call although posix realpath lstats every path component. Opening a file (io.open, os.open) counts as one
too: a read costs more than a stat there, and a route could hide its cost in opens (needs() opened claims.json once per ticket).

Budgets are about 1.5x the count measured on origin/main (the number in the comment), so a doubling fails. When a fix
makes a route cheaper, lower its budget to ~1.5x the new count. Print the counts:
    UNBLOCKD_PERF_PRINT=1 python -m unittest tests.test_perf
"""
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd.boards import Boards
from unblockd.store import Store

N = 500  # tickets on the big board

# route -> (budget, measured: Windows py3.13.0 / Linux py3.14 (container, own disk)), opens included.
# What the numbers say today: ~22 calls to find and open the board (Boards scans UNBLOCKD_ROOT on every call); a route that reads
# the tickets adds 1 per ticket file (the cache's stamp check in FileBackend._pass), once per request; knowledge adds 1 per doc.
# Budgets = ceil(1.5 x the larger of the two), at least 2.
BUDGETS = {
	"/api/boards": (837, "558 / 556"),
	"/api/needs": (837, "558 / 556"),
	"/api/b/big/meta": (35, "22 / 23"),
	"/api/b/big/git": (35, "22 / 23"),
	"/api/b/big/next": (795, "530 / 530"),
	"/api/b/big/plan": (798, "532 / 532"),
	"/api/b/big/agents": (792, "528 / 528"),
	"/api/b/big/activity": (36, "23 / 24"),
	"/api/b/big/digest?since=7d": (798, "532 / 532"),  # API-7, measured on its branch (Windows): one board read like tickets
	"/api/b/big/knowledge": (870, "580 / 565"),
	"/api/b/big/knowledge?suggest=0": (860, "573 / 555"),
	"/api/b/big/knowledge?suggest=only": (873, "582 / 564"),
	"/api/b/big/files": (47, "30 / 31"),
	"/api/b/big/tools": (33, "21 / 22"),
	"/api/b/big/roadmap": (795, "530 / 530"),
	"/api/b/big/overlaps": (35, "22 / 23"),  # CORE-91: one runtime doc, no ticket read
	"/api/b/big/architecture": (806, "536 / 537"),
	"/api/b/big/doc?path=docs/guide.md": (38, "25 / 25"),
	"/api/b/big/docs/docs/guide.md": (39, "25 / 26"),  # API-20: a doc to edit (text + sha); measured on Windows only
	"/api/b/big/tickets": (795, "530 / 530"),
	"/api/b/big/tickets?status=todo": (795, "530 / 530"),
	"/api/b/big/tickets?fields=touches,done_when&limit=20": (795, "530 / 530"),  # AI-47, CORE-52, AI-45 rows (CORE-92): measured on main + worker-turns
	"/api/b/big/tickets?limit=20": (795, "530 / 530"),
	"/api/b/big/tickets?touches=src/store/m1.py": (795, "530 / 530"),
	"/api/b/big/tickets?component=store": (806, "536 / 537"),
	"/api/b/big/docs?path=docs/guide.md&path=docs/api.md&path=docs/ui.md": (53, "35 / 33"),
	"/api/b/big/tickets/API-7": (795, "530 / 530"),
	"/api/b/big/tickets/API-7/context": (813, "542 / 540"),
	"/api/b/big/tickets/API-7/context?content=0": (813, "542 / 540"),
	"/api/b/big/tickets/API-1/files/notes.txt": (36, "23 / 24"),
	"/api/tickets": (48, "32 / 32"),  # the default board: "other", 5 tickets
	"/": (2, "1 / 1"),
}


class Counter:
	"""Counts filesystem calls made while patched; nested calls (os.path.exists -> os.stat) count once."""

	def __init__(self):
		self.n = 0
		self.local = threading.local()
		self.lock = threading.Lock()

	def wrap(self, f):
		def counted(*a, **k):
			depth = getattr(self.local, "d", 0)
			if depth == 0:
				with self.lock:  # calls also come from files.each()'s pool
					self.n += 1
			self.local.d = depth + 1
			try:
				return f(*a, **k)
			finally:
				self.local.d = depth
		return counted

	def scandir(self, real):
		counter = self

		class Entry:  # DirEntry is a C type: wrap it to count .stat()
			__slots__ = ("_e",)

			def __init__(self, e):
				self._e = e

			def __getattr__(self, k):
				return getattr(self._e, k)

			def __fspath__(self):
				return self._e.__fspath__()

			stat = property(lambda self: counter.wrap(self._e.stat))

		class It:
			def __init__(self, it):
				self.it = it

			def __iter__(self):
				return self

			def __next__(self):
				return Entry(next(self.it))

			def __enter__(self):
				return self

			def __exit__(self, *a):
				self.it.close()

			def close(self):
				self.it.close()

		return self.wrap(lambda *a, **k: It(real(*a, **k)))

	def patches(self):
		ps = [mock.patch.object(os, name, self.wrap(getattr(os, name))) for name in ("stat", "lstat", "listdir", "open")]
		ps.append(mock.patch.object(io, "open", self.wrap(io.open)))
		ps.append(mock.patch.object(os, "scandir", self.scandir(os.scandir)))
		ps += [mock.patch.object(os.path, name, self.wrap(getattr(os.path, name)))
		       for name in ("exists", "lexists", "isfile", "isdir", "islink", "getsize", "getmtime", "realpath")]
		import glob
		if hasattr(glob, "_StringGlobber"):  # 3.13+: pathlib's glob holds its own references to os.scandir / os.lstat
			g = glob._StringGlobber
			if g.scandir is os.scandir:  # 3.13: the os function itself
				ps.append(mock.patch.object(g, "scandir", staticmethod(self.scandir(os.scandir))))
			else:  # 3.14: its own helper around os.scandir (it lists the folder and returns (entry, name, path) tuples): one call
				ps.append(mock.patch.object(g, "scandir", staticmethod(self.wrap(g.scandir))))
			for name in ("lstat", "lexists"):  # 3.13 checks a literal part with lstat, 3.14 with os.path.lexists
				if name in vars(g):
					ps.append(mock.patch.object(g, name, staticmethod(self.wrap(getattr(g, name)))))
		return ps


def write(p: Path, text: str):
	p.parent.mkdir(parents=True, exist_ok=True)
	p.write_text(text, encoding="utf-8")


def make_project(root: Path) -> Path:
	"""A ~500-ticket board with docs, 4 architecture notes, source files, attachments, live claims and activity."""
	proj = root / "proj"
	tdir = proj / "tickets"
	cfg = {
		"id": "big", "title": "Big",
		"owners": [{"name": "Me", "kind": "human"}, {"name": "Claude", "kind": "agent"}],
		"pillars": [{"key": "API"}, {"key": "UI"}],
		"agents": [{"name": "backend", "pillars": ["API"]}, {"name": "frontend", "pillars": ["UI"], "docs": ["docs/ui.md"]}],
		"docs": ["docs/guide.md"], "docs_by_tag": {"perf": ["docs/perf.md"]},
		"milestones": [{"key": "v1", "title": "One"}, {"key": "v2", "title": "Two"}],
		"review": True,
	}
	write(tdir / "unblockd.json", json.dumps(cfg))
	for name in ("guide", "perf", "ui", "api", *(f"topic{i}" for i in range(10))):
		write(proj / "docs" / f"{name}.md", f"# {name}\n\nSee [the guide](guide.md).\n\n## Part\n\nText.\n")
	arch = {"store": ("src/store/**", ["web"]), "web": ("src/web/**", ["store", "ui"]), "ui": ("src/ui/**", ["web"]), "cli": ("src/cli/**", ["store"])}
	for key, (paths, links) in arch.items():
		conn = "".join(f"- [{t}]({t}.md) — {key} calls {t}\n" for t in links)
		write(proj / "docs" / "arch" / f"{key}.md", f"---\npaths: {paths}\n---\n# {key}\nThe {key} part.\n\n## Connections\n{conn}")
	write(proj / "lib" / "tool.py", "x = 1\n")  # touched by every 20th ticket: no component, so those have no doc (suggest() works)
	write(proj / "docs" / "lib.md", "# Lib\n\nlib/tool.py holds the tool.\n")
	for part in arch:
		for i in range(10):
			write(proj / "src" / part / f"m{i}.py", "x = 1\n")
	statuses = ["todo"] * 5 + ["done"] * 3 + ["review", "doing"]
	for i in range(1, N + 1):
		pre = "API" if i % 2 else "UI"
		tid = f"{pre}-{i}"
		t = {
			"id": tid, "title": f"ticket {i}", "status": statuses[i % 10], "priority": f"P{i % 4}",
			"owner": "Me" if i % 7 == 0 else "Claude", "pillar": pre,
			"blocked_by": [f"{'UI' if i % 2 else 'API'}-{i - 1}"] if i % 3 == 0 and i > 1 else [],
			"parent": "API-1" if i % 50 == 0 else None,
			"tags": ["perf"] if i % 5 == 0 else [], "touches": [f"src/{list(arch)[i % 4]}/**" if i % 20 != 1 else "lib/tool.py"],
			"docs": ["docs/api.md"] if i % 4 == 0 else [], "components": ["store"] if i % 9 == 0 else [],
			"milestone": "v1" if i % 2 else "v2", "body": "Some text.", "created": "2026-11-01", "updated": "2026-11-10",
		}
		if t["status"] in ("doing", "review", "done"):
			t["blocked_by"] = []
		if i % 25 == 1 and t["status"] == "todo":
			t.update(waiting_on="Which one?", asked_by="backend-1", asked_at="2026-11-10T10:00:00+00:00")
		if t["status"] == "review":
			t["result"] = {"summary": "did it", "files": [], "refs": [], "by": "backend-1", "at": "2026-11-10T10:00:00+00:00"}
		if t["status"] == "done":
			t["done_at"] = "2026-11-10T10:00:00+00:00"
		write(tdir / f"{tid}.json", json.dumps(t))
	write(tdir / "files" / "API-1" / "notes.txt", "attached\n")
	s = Store(tdir)
	for agent in ("backend-1", "backend-2", "frontend-1"):
		s.claim(agent)
	return tdir

# POST routes that read the board (CORE-77, CORE-78, AI-39): the ticket form's hints and a create, whose reply adds similar tickets,
# suggested touches and doc checks. Measured after warm-up (repo_index() reused for REPO_TTL; similar() reuses the board the request
# already read; the create's write path is in the count). Numbers: Windows py3.13.0 / Linux not measured yet.
HINT = {"title": "ticket 12 store work", "body": "Change src/store/m1.py and m2.py; see docs/api.md", "done_when": ["src/web/ works"],
        "docs": ["docs/guide.md", "docs/nope.md", "docs/*.md", "docs/guide.md#part"], "touches": ["src/ui/**"]}
POST_BUDGETS = {
	"/api/b/big/tickets/hints": (HINT, 65, "43 / 43"),
	"/api/b/big/tickets": ({**HINT, "prefix": "API"}, 851, "567 / 564"),  # ~530 of it is the create's one board read
}


class PerfTest(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.tmp = tempfile.mkdtemp()
		root = Path(cls.tmp)
		make_project(root)
		other = root / "other" / "tickets"
		write(other / "unblockd.json", json.dumps({"id": "other", "title": "Other"}))
		for i in range(1, 6):
			write(other / f"OT-{i}.json", json.dumps({"id": f"OT-{i}", "title": f"other {i}", "status": "todo"}))
		from unblockd import web
		cls.web, cls.old = web, web.BOARDS
		web.BOARDS = Boards([str(root)])
		cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

	@classmethod
	def tearDownClass(cls):
		cls.srv.shutdown()
		cls.srv.server_close()
		cls.web.BOARDS = cls.old
		shutil.rmtree(cls.tmp, ignore_errors=True)

	def get(self, path):
		c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port)
		try:
			c.request("GET", path)
			r = c.getresponse()
			body = r.read()
		finally:
			c.close()
		self.assertEqual(r.status, 200, f"{path}: {body[:300]!r}")
		return body

	def test_filesystem_calls_per_route(self):
		for path in BUDGETS:  # warm: the 4 s poll's steady state, not a cold start
			self.get(path)
			self.get(path)
		counter, got = Counter(), {}
		with ExitStack() as stack:
			for p in counter.patches():
				stack.enter_context(p)
			for path in BUDGETS:
				counter.n = 0
				self.get(path)
				got[path] = counter.n
		if os.environ.get("UNBLOCKD_PERF_PRINT"):
			print(f"\nfilesystem calls per warm GET ({sys.platform}, Python {sys.version.split()[0]}):", file=sys.stderr)
			for path, n in got.items():
				print(f"  {n:6}  {path}", file=sys.stderr)
		for path, (budget, measured) in BUDGETS.items():
			with self.subTest(route=path):
				self.assertLessEqual(got[path], budget, f"GET {path} made {got[path]} filesystem calls, budget {budget} "
				                     f"(measured {measured}). A route touching the disk per request again? See tests/test_perf.py.")

	def test_a_warm_knowledge_reads_no_doc(self):
		"""CORE-67: GET knowledge's suggestions come from the mention index kept per doc stamp; with no doc changed it opens none
		(it read every repo doc, up to 400, on every call). Opens are not in the call budgets above, so they are counted here."""
		self.get("/api/b/big/knowledge")
		n = [0]

		def counted(real):
			def f(p, *a, **k):
				if str(p).endswith((".md", ".txt")):
					n[0] += 1
				return real(p, *a, **k)
			return f

		with mock.patch.object(io, "open", counted(io.open)), mock.patch.object(os, "open", counted(os.open)):
			self.get("/api/b/big/knowledge")
		self.assertEqual(n[0], 0)

	def post(self, path, body):
		c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port)
		try:
			c.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
			r = c.getresponse()
			got = r.read()
		finally:
			c.close()
		self.assertIn(r.status, (200, 201), f"{path}: {got[:300]!r}")
		return json.loads(got)

	def test_filesystem_calls_per_post_route(self):
		for path, (body, _, _) in POST_BUDGETS.items():  # warm
			self.post(path, body)
		counter, got = Counter(), {}
		with ExitStack() as stack:
			for p in counter.patches():
				stack.enter_context(p)
			for path, (body, _, _) in POST_BUDGETS.items():
				counter.n = 0
				reply = self.post(path, body)
				got[path] = counter.n
		self.assertEqual(reply["suggested_touches"], ["src/store/m1.py", "docs/api.md", "src/web/", "docs/guide.md"], reply)  # m2.py: 4 files have that name
		self.assertEqual(reply["similar"], [reply["id"].split("-")[0] + "-" + str(int(reply["id"].split("-")[1]) - 1)], reply)  # the warm-up's twin
		self.assertEqual([d["path"] for d in reply["docs_checked"]], ["docs/nope.md"], reply)
		if os.environ.get("UNBLOCKD_PERF_PRINT"):
			print(f"\nfilesystem calls per warm POST ({sys.platform}, Python {sys.version.split()[0]}):", file=sys.stderr)
			for path, n in got.items():
				print(f"  {n:6}  POST {path}", file=sys.stderr)
		for path, (_, budget, measured) in POST_BUDGETS.items():
			with self.subTest(route=path):
				self.assertLessEqual(got[path], budget, f"POST {path} made {got[path]} filesystem calls, budget {budget} (measured {measured}).")


# Sign-in on (users.py): what a signed-in person's polls cost. The users, roles and keys come from memory (users.py caches), so
# these are the board reads of the same routes; /api/me adds one board scan to list the person's boards. A member of "big" only:
# /api/boards and /api/needs list it alone ("other" filtered out). Numbers: Windows py3.13.0 / Linux not measured yet.
USERS_BUDGETS = {
	"/api/me": (17, "10 / 11"),
	"/api/boards": (800, "533 / 531"),  # with each board's needs count (the overview), cached like /api/needs
	"/api/needs": (800, "533 / 531"),
	"/api/b/big/tickets": (795, "530 / 528"),
}


class UsersPerfTest(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		from unblockd import system as sy
		from unblockd import users as us
		from unblockd import web
		cls.tmp = tempfile.mkdtemp()
		root = Path(cls.tmp)
		make_project(root)
		other = root / "other" / "tickets"
		write(other / "unblockd.json", json.dumps({"id": "other", "title": "Other"}))
		cls.sys = sy.System(str(root / "sys.db"))
		u = us.Users(cls.sys)
		u.add("ann")
		cls.sys.c.q("UPDATE us_users SET must_change = 0 WHERE name = 'ann'")
		u.set_member("big", "ann", "member")
		cls.key = u.add_key("ann")["secret"]
		cls.web, cls.old = web, (web.BOARDS, web.USERS)
		web.BOARDS, web.USERS = Boards([str(root)]), u
		cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

	@classmethod
	def tearDownClass(cls):
		cls.srv.shutdown()
		cls.srv.server_close()
		cls.web.BOARDS, cls.web.USERS = cls.old
		cls.sys.close()
		shutil.rmtree(cls.tmp, ignore_errors=True)

	def get(self, path):
		c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port)
		try:
			c.request("GET", path, headers={"Authorization": f"Bearer {self.key}"})
			r = c.getresponse()
			body = r.read()
		finally:
			c.close()
		self.assertEqual(r.status, 200, f"{path}: {body[:300]!r}")
		return body

	def test_filesystem_calls_per_route_signed_in(self):
		for path in USERS_BUDGETS:
			self.get(path)
			self.get(path)
		self.assertEqual([b["id"] for b in json.loads(self.get("/api/boards"))], ["big"])
		counter, got = Counter(), {}
		with ExitStack() as stack:
			for p in counter.patches():
				stack.enter_context(p)
			for path in USERS_BUDGETS:
				counter.n = 0
				self.get(path)
				got[path] = counter.n
		if os.environ.get("UNBLOCKD_PERF_PRINT"):
			print(f"\nfilesystem calls per warm GET, signed in ({sys.platform}, Python {sys.version.split()[0]}):", file=sys.stderr)
			for path, n in got.items():
				print(f"  {n:6}  {path}", file=sys.stderr)
		for path, (budget, measured) in USERS_BUDGETS.items():
			with self.subTest(route=path):
				self.assertLessEqual(got[path], budget, f"GET {path} (signed in) made {got[path]} filesystem calls, budget {budget} (measured {measured}).")


# CORE-170: one archived board and ten small boards next to the big one (state rows exist, so every listing computes the
# location keys from the paths its scan already resolved; the git-worktree check runs once per folder per process): measured
# on Windows py3.13. Without that cache it was 1137 / 801 / 304: the two board routes catch a cost per board again.
ARCHIVED_BUDGETS = {
	"/api/boards": (1211, "807 / 775"),
	"/api/b/big/tickets": (854, "569 / 559"),
	"/api/b/other/tickets": (110, "73 / 63"),
}


class ArchivedPerfTest(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		from unblockd import system as sy
		from unblockd import web
		cls.tmp = tempfile.mkdtemp()
		root = Path(cls.tmp)
		make_project(root)
		other = root / "other" / "tickets"
		write(other / "unblockd.json", json.dumps({"id": "other", "title": "Other"}))
		for i in range(1, 6):
			write(other / f"OT-{i}.json", json.dumps({"id": f"OT-{i}", "title": f"other {i}", "status": "todo"}))
		for n in range(10):  # ten more small boards: a cost per board per listing shows in every route below
			d = root / f"small{n}" / "tickets"
			write(d / "unblockd.json", json.dumps({"id": f"small{n}", "title": f"Small {n}"}))
			write(d / "S-1.json", json.dumps({"id": "S-1", "title": "one", "status": "todo"}))
		cls.sys = sy.System(str(root / "sys.db"))
		cls.web, cls.old = web, web.BOARDS
		web.BOARDS = Boards([str(root)], system=cls.sys)
		web.BOARDS.set_state("other", "archived")
		cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

	@classmethod
	def tearDownClass(cls):
		cls.srv.shutdown()
		cls.srv.server_close()
		cls.web.BOARDS = cls.old
		cls.sys.close()
		shutil.rmtree(cls.tmp, ignore_errors=True)

	get = PerfTest.get

	def test_filesystem_calls_with_an_archived_board(self):
		rows = {b["id"]: b["state"] for b in json.loads(self.get("/api/boards"))}
		self.assertEqual((len(rows), rows["big"], rows["other"], rows["small0"]), (12, "active", "archived", "active"))
		for path in ARCHIVED_BUDGETS:
			self.get(path)
			self.get(path)
		counter, got = Counter(), {}
		with ExitStack() as stack:
			for p in counter.patches():
				stack.enter_context(p)
			for path in ARCHIVED_BUDGETS:
				counter.n = 0
				self.get(path)
				got[path] = counter.n
		if os.environ.get("UNBLOCKD_PERF_PRINT"):
			print(f"\nfilesystem calls per warm GET, one archived board ({sys.platform}, Python {sys.version.split()[0]}):", file=sys.stderr)
			for path, n in got.items():
				print(f"  {n:6}  {path}", file=sys.stderr)
		for path, (budget, measured) in ARCHIVED_BUDGETS.items():
			with self.subTest(route=path):
				self.assertLessEqual(got[path], budget, f"GET {path} (an archived board) made {got[path]} filesystem calls, budget {budget} (measured {measured}).")


if __name__ == "__main__":
	unittest.main()
