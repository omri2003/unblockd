"""Perf guard (CORE-64): how many filesystem calls each GET route makes on a warm ~500-ticket board.

Wall-clock tests are flaky; counting is not. On a Docker Desktop bind mount every one of these calls costs ~0.6 ms
(docs/reference.md), so a route that starts touching the disk per ticket or per file again shows up here as a failed
budget instead of a slow board.

What counts as one call: os.stat / os.lstat / os.scandir / os.listdir / DirEntry.stat() and the os.path checks
(exists, isfile, isdir, islink, lexists, getsize, getmtime, realpath). Only the outermost one counts, so Path.exists()
is one call whether the Python version implements it with os.stat (3.12) or os.path.exists (3.13), and
Path.resolve() is one call although posix realpath lstats every path component. Reads (open) are not counted.

Budgets are about 1.5x the count measured on origin/main (the number in the comment), so a doubling fails. When a fix
makes a route cheaper, lower its budget to ~1.5x the new count. Print the counts:
    UNBLOCKD_PERF_PRINT=1 python -m unittest tests.test_perf
"""
import http.client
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

# route -> (budget, measured on origin/main 1c0258d: Windows py3.13.0 / Linux py3.12.3 (WSL, native disk)).
# What the numbers say today: ~30 calls to find the board (Boards scans UNBLOCKD_ROOT on every call); a route that reads
# the tickets adds ~1 per ticket file (the cache's stamp check in Store._scan); GET tickets/<id> pays that twice and
# knowledge three times. Budgets = ceil(1.5 x the larger of the two), at least 2.
BUDGETS = {
	"/api/boards": (861, "574 / 564"),
	"/api/needs": (867, "578 / 568"),
	"/api/b/big/meta": (50, "33 / 29"),
	"/api/b/big/git": (50, "33 / 29"),
	"/api/b/big/next": (812, "541 / 537"),
	"/api/b/big/plan": (812, "541 / 537"),
	"/api/b/big/agents": (806, "537 / 533"),
	"/api/b/big/activity": (53, "35 / 31"),
	"/api/b/big/digest?since=7d": (815, "543 / -"),  # API-7, measured on its branch (Windows): one board read like tickets
	"/api/b/big/knowledge": (951, "634 / -"),  # AI-116: + one unresolved [[wikilink]] per fixture doc, Windows py3.13 (was 609 / not measured: CORE-67 board with lib/tool.py)
	"/api/b/big/files": (197, "124 / 131"),
	"/api/b/big/tools": (50, "33 / 29"),
	"/api/b/big/roadmap": (812, "541 / 537"),
	"/api/b/big/overlaps": (50, "33 / -"),  # CORE-91: one runtime doc, no ticket read
	"/api/b/big/architecture": (924, "577 / 616"),
	"/api/b/big/doc?path=docs/guide.md": (78, "52 / -"),  # AI-116: + one unresolved [[wikilink]] per fixture doc, Windows py3.13 (was 40 / 39)
	"/api/b/big/doc?wiki=1&path=docs/guide.md": (78, "52 / -"),  # UI-132: what the doc viewer sends; wiki comes from the same pass
	"/api/b/big/docs/docs/guide.md": (56, "37 / -"),  # API-20: a doc to edit (text + sha); measured on Windows only
	"/api/b/big/tickets": (812, "541 / 537"),
	"/api/b/big/tickets?status=todo": (812, "541 / 537"),
	"/api/b/big/tickets?fields=touches,done_when&limit=20": (812, "541 / 537"),  # AI-47, CORE-52, AI-45 rows (CORE-92): measured on main + worker-turns
	"/api/b/big/tickets?limit=20": (812, "541 / 537"),
	"/api/b/big/tickets?touches=src/store/m1.py": (812, "541 / 537"),
	"/api/b/big/tickets?component=store": (824, "549 / 548"),
	"/api/b/big/docs?path=docs/guide.md&path=docs/api.md&path=docs/ui.md": (129, "86 / -"),  # AI-116: + one unresolved [[wikilink]] per fixture doc, Windows py3.13 (was 54 / 59)
	"/api/b/big/tickets/API-7": (1574, "1049 / 1045"),
	"/api/b/big/tickets/API-7/context": (869, "579 / -"),  # AI-116: + one unresolved [[wikilink]] per fixture doc, Windows py3.13 (was 574 / 591)
	"/api/b/big/tickets/API-7/context?content=0": (873, "582 / -"),  # AI-116: + one unresolved [[wikilink]] per fixture doc, Windows py3.13 (was 577 / 597)
	"/api/b/big/tickets/API-7/context?ticket=1": (869, "579 / -"),  # AI-116: + one unresolved [[wikilink]] per fixture doc, Windows py3.13 (was 569 / -);  FB-7: body + notes from the same store.get (Windows py3.13 only)
	"/api/b/big/tickets/API-7/context?brief=1": (873, "582 / -"),  # AI-116: + one unresolved [[wikilink]] per fixture doc, Windows py3.13 (was 572 / -);  FB-7: no doc text, outlines re-read the sent docs (Windows py3.13 only)
	"/api/b/big/tickets/API-1/files/notes.txt": (51, "34 / 30"),
	"/api/tickets": (66, "44 / 40"),  # the default board: "other", 5 tickets
	"/": (2, "0 / 0"),
}


class Counter:
	"""Counts filesystem calls made while patched; nested calls (os.path.exists -> os.stat) count once."""

	def __init__(self):
		self.n = 0
		self.local = threading.local()

	def wrap(self, f):
		def counted(*a, **k):
			depth = getattr(self.local, "d", 0)
			if depth == 0:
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
		ps = [mock.patch.object(os, name, self.wrap(getattr(os, name))) for name in ("stat", "lstat", "listdir")]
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
		write(proj / "docs" / f"{name}.md", f"# {name}\n\nSee [the guide](guide.md) and [[No such note]].\n\n## Part\n\nText.\n")  # AI-116: a wikilink that resolves nowhere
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
	"/api/b/big/tickets/hints": (HINT, 74, "49 / -"),
	"/api/b/big/tickets": ({**HINT, "prefix": "API"}, 2364, "1576 / -"),  # ~1550 of it is the create itself (3 board reads); the help adds ~25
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
		ctx = "/api/b/big/tickets/API-7/context"
		self.assertEqual(got[ctx + "?ticket=1"], got[ctx], "context?ticket=1 must read the ticket text from the same store.get: 0 extra filesystem calls")
		doc = "path=docs/guide.md"
		self.assertEqual(got["/api/b/big/doc?wiki=1&" + doc], got["/api/b/big/doc?" + doc], "doc?wiki=1 must fill wiki in the same pass as links: 0 extra filesystem calls")  # UI-132
		for path, (budget, measured) in BUDGETS.items():
			with self.subTest(route=path):
				self.assertLessEqual(got[path], budget, f"GET {path} made {got[path]} filesystem calls, budget {budget} "
				                     f"(measured {measured}). A route touching the disk per request again? See tests/test_perf.py.")

	def test_a_warm_knowledge_reads_no_doc(self):
		"""CORE-67: GET knowledge's suggestions come from the mention index kept per doc stamp; with no doc changed it opens none
		(it read every repo doc, up to 400, on every call). Opens are not in the call budgets above, so they are counted here."""
		import io
		self.get("/api/b/big/knowledge")
		n, real = [0], io.open

		def counted(f, *a, **k):
			if str(f).endswith((".md", ".txt")):
				n[0] += 1
			return real(f, *a, **k)

		with mock.patch.object(io, "open", counted):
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


class UpdatePerfTest(unittest.TestCase):
	"""AI-101: context()'s `update` on a git board. The context budgets above are unchanged (the big board has no git: `update` is []
	after one cached rev-parse). Warm, `update` runs no git and stats each listed doc once (its sections are re-read only when that
	stamp changed): measured 1 call for 1 doc (Windows py3.13); budget = 1 per doc."""

	def test_warm_update_makes_no_git_call_and_one_stat_per_listed_doc(self):
		from tests.test_cochange import Repo, history
		from unblockd import branches, cochange
		from unblockd import knowledge as kn
		with tempfile.TemporaryDirectory() as tmp:
			r = Repo(Path(tmp) / "p")
			history(r)
			write(r.root / "tickets" / "unblockd.json", json.dumps({"id": "p"}))
			s = Store(r.root / "tickets")
			tid = s.create({"title": "Claims heartbeat", "touches": ["a.py"]}, prefix="T")["id"]
			want = len(kn.context(s, tid)["update"])  # warm: HEAD read, model built
			self.assertEqual(want, 1)
			counter, runs, real = Counter(), [], branches.subprocess.run
			got = {}
			for name, up in (("with", cochange.update), ("without", lambda root, t: [])):
				counter.n = 0
				with ExitStack() as stack:
					for p in counter.patches():
						stack.enter_context(p)
					stack.enter_context(mock.patch.object(cochange, "update", up))
					if name == "without":
						stack.enter_context(mock.patch.object(cochange, "hub_docs", lambda root: []))
					stack.enter_context(mock.patch.object(branches.subprocess, "run", lambda *a, **k: runs.append(a[0]) or real(*a, **k)))
					kn.context(s, tid)
				got[name] = counter.n
			self.assertEqual(runs, [])
			self.assertLessEqual(got["with"] - got["without"], want, got)

	def test_warm_hub_docs_make_no_filesystem_call(self):
		"""AI-106: update_hubs comes from the cached model (hubs computed once per model): measured 0 calls; budget 0."""
		from tests.test_cochange import PAD, Repo
		from unblockd import cochange
		from unblockd import knowledge as kn
		cochange._HEAD.clear()
		cochange._MODEL.clear()
		with tempfile.TemporaryDirectory() as tmp:
			r = Repo(Path(tmp) / "p")
			for i in range(cochange.HUB_MIN_COMMITS):
				r.commit({f"f{i}.py": "x", "hub.md": f"# hub {i}\n" + PAD})
			write(r.root / "tickets" / "unblockd.json", json.dumps({"id": "p"}))
			s = Store(r.root / "tickets")
			tid = s.create({"title": "x", "touches": ["f1.py"]}, prefix="T")["id"]
			self.assertEqual(kn.context(s, tid)["update_hubs"], [{"path": "hub.md", "share": 1.0}])  # warm
			counter, got = Counter(), {}
			for name, fn in (("with", cochange.hub_docs), ("without", lambda root: [])):
				counter.n = 0
				with ExitStack() as stack:
					for p in counter.patches():
						stack.enter_context(p)
					stack.enter_context(mock.patch.object(cochange, "hub_docs", fn))
					kn.context(s, tid)
				got[name] = counter.n
			self.assertLessEqual(got["with"] - got["without"], 0, got)

	def test_a_ticket_with_no_touches_costs_reads_per_other_live_claim_not_per_ticket(self):
		"""AI-104: named_files / touch_clashes read the claims and one ticket per OTHER live claim, never the board: on 40 tickets
		and 1 other live claim measured +1 call (Windows py3.13; the claims and ticket reads are cached); budget 3, not 40."""
		from tests.test_cochange import Repo, history
		from unblockd import knowledge as kn
		with tempfile.TemporaryDirectory() as tmp:
			r = Repo(Path(tmp) / "p")
			history(r)
			write(r.root / "tickets" / "unblockd.json", json.dumps({"id": "p"}))
			s = Store(r.root / "tickets")
			for i in range(40):
				s.create({"title": f"filler {i}", "touches": [f"x{i}.py"]}, prefix="F")
			held = s.create({"title": "held", "touches": ["a.py"]}, prefix="T")["id"]
			tid = s.create({"title": "Fix the bug in a.py"}, prefix="T")["id"]
			s.claim("w-1", tid=held)
			self.assertEqual(kn.context(s, tid)["touch_clashes"][0]["id"], held)  # warm
			counter, got = Counter(), {}
			for name, fn in (("with", kn._untouched), ("without", lambda *a: None)):
				counter.n = 0
				with ExitStack() as stack:
					for p in counter.patches():
						stack.enter_context(p)
					stack.enter_context(mock.patch.object(kn, "_untouched", fn))
					kn.context(s, tid)
				got[name] = counter.n
			self.assertLessEqual(got["with"] - got["without"], 3, got)


# Sign-in on (users.py): what a signed-in person's polls cost. The users, roles and keys come from memory (users.py caches), so
# these are the board reads of the same routes; /api/me adds one board scan to list the person's boards. A member of "big" only:
# /api/boards and /api/needs list it alone ("other" filtered out). Numbers: Windows py3.13.0 / Linux not measured yet.
USERS_BUDGETS = {
	"/api/me": (24, "16 / -"),
	"/api/boards": (822, "548 / -"),  # with each board's needs count (the overview), cached like /api/needs
	"/api/needs": (822, "548 / -"),
	"/api/b/big/tickets": (819, "546 / -"),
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
	"/api/boards": (1382, "921 / -"),
	"/api/b/big/tickets": (878, "585 / -"),
	"/api/b/other/tickets": (132, "88 / -"),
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
