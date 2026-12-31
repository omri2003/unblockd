"""Fewer and overlapped filesystem calls (files.each, files.Look, files.peek, knowledge.graph, boards.over): what they return is what the
plain loop returned, a change on disk shows on the next call, and a request asks about each path once."""
import json
import os
import random
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from unblockd import boards as bd
from unblockd import files
from unblockd import knowledge as kn
from unblockd.store import NotFound, Store


def write(p: Path, text: str) -> Path:
	p.parent.mkdir(parents=True, exist_ok=True)
	p.write_text(text, encoding="utf-8", newline="")
	return p


class Spy:
	"""Counts the calls per path of os.stat, os.lstat, os.scandir and every open while active."""

	def __enter__(self):
		import io
		self.n: dict[str, Counter] = {k: Counter() for k in ("stat", "scandir", "open")}
		self.ps = []
		for mod, name, kind in ((os, "stat", "stat"), (os, "lstat", "stat"), (os, "scandir", "scandir"), (os, "open", "open"), (io, "open", "open")):
			self.ps.append(mock.patch.object(mod, name, self.wrap(getattr(mod, name), self.n[kind])))
		for p in self.ps:
			p.start()
		return self

	@staticmethod
	def wrap(real, count):
		def f(p=".", *a, **k):
			if not isinstance(p, int):
				count[os.path.normcase(os.path.abspath(p))] += 1
			return real(p, *a, **k)
		return f

	def __exit__(self, *a):
		for p in self.ps:
			p.stop()

	def of(self, kind: str, p: Path) -> int:
		return self.n[kind][os.path.normcase(os.path.abspath(p))]


class Tmp(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.root = Path(tmp.name).resolve()

	def slow_disk(self):
		"""Every stat pass and every folder says: slow storage, so everything goes through the pool."""
		for name, v in (("SLOW_STAT_MS", -1.0), ("SLOW_FIRST_MS", -1.0)):
			p = mock.patch.object(files, name, v)
			p.start()
			self.addCleanup(p.stop)
		self.addCleanup(files._STAT_MS.clear)
		self.addCleanup(files._FIRST.clear)

	def board(self, n: int = 30, project: str = "proj", **cfg) -> Path:
		d = self.root / project / "tickets"
		write(d / "unblockd.json", json.dumps({"id": project, "title": project, **cfg}))
		for i in range(1, n + 1):
			write(d / f"T-{i}.json", json.dumps({"id": f"T-{i}", "title": f"t{i}", "status": "todo"}))
		return d


class EachTest(Tmp):
	def test_same_results_in_order_and_really_overlapped(self):
		now, most, lock = [0], [0], threading.Lock()

		def f(x):
			with lock:
				now[0] += 1
				most[0] = max(most[0], now[0])
			time.sleep(0.002)
			with lock:
				now[0] -= 1
			return x * 2
		self.assertEqual(files.each(f, range(100)), [x * 2 for x in range(100)])
		self.assertGreater(most[0], 4)
		self.assertLessEqual(most[0], files.POOL)

	def test_fast_calls_never_reach_the_pool(self):
		with mock.patch.object(files, "SLOW_STAT_MS", 1000.0), mock.patch.object(files, "_pool", side_effect=AssertionError("pool used")):
			self.assertEqual(files.each(str, range(50)), [str(x) for x in range(50)])

	def test_the_first_items_error_is_raised(self):
		def f(x):
			if x in (7, 40):
				raise ValueError(x)
			return x
		for pool in (True, False):
			with self.assertRaises(ValueError) as e:
				files.each(f, range(60), pool)
			self.assertEqual(e.exception.args, (7,))

	def test_each_inside_a_job_does_not_wait_for_the_pool(self):
		got = []
		t = threading.Thread(target=lambda: got.append(files.each(lambda x: sum(files.each(lambda y: x + y, range(20), True)), range(200), True)), daemon=True)
		t.start()
		t.join(20)
		self.assertEqual(got, [[20 * x + 190 for x in range(200)]])  # not a deadlock


	def test_a_slow_item_holds_up_no_other(self):
		"""Shares fixed beforehand left every 24th item waiting behind it."""
		done, others = [], threading.Event()

		def f(x):
			if x == 0:
				return others.wait(5)
			done.append(x)
			if len(done) == 199:
				others.set()
		self.assertTrue(files.each(f, range(200), True)[0])


class PooledBoardTest(Tmp):
	def test_a_board_known_to_be_slow_waits_for_one_timed_stat_not_three(self):
		self.slow_disk()
		s, n, real = Store(self.board()), [], files._probe
		with mock.patch.object(files, "_probe", lambda fn, items: n.append(len(items)) or real(fn, items)):
			s.list()
		self.assertEqual(n[0], 1)

	@unittest.skipIf(files.WINDOWS, "Windows reads by path")
	def test_a_ticket_is_read_in_one_go_and_whole(self):
		d, real, n = self.board(1), os.read, []
		p = d / "T-1.json"
		with mock.patch.object(os, "read", lambda fd, k: n.append(k) or real(fd, k)):
			self.assertEqual(files.read_new(p)[1], p.read_bytes())
		self.assertEqual(n, [p.stat().st_size])  # no second read to learn that nothing follows
		with mock.patch.object(os, "read", lambda fd, k: real(fd, min(k, 7))):  # a file system that gives less than asked
			self.assertEqual(files.read_new(p)[1], p.read_bytes())
		read = files.read_new
		with mock.patch.object(files, "read_new", lambda q, *a, **k: (read(q)[0], p.read_bytes()[:20]) if str(q) == str(p) else read(q, *a, **k)):  # it grew after its stat
			self.assertEqual(Store(d).get("T-1")["title"], "t1")

	def test_a_pooled_pass_sees_every_change(self):
		self.slow_disk()
		d = self.board()
		s = Store(d)
		with mock.patch.object(files, "_pool", wraps=files._pool) as pool:
			self.assertEqual(len(s.list()), 30)
			self.assertGreater(pool.call_count, 0)
		write(d / "T-5.json", json.dumps({"id": "T-5", "title": "edited in place", "status": "todo"}))
		self.assertEqual(Store(d).get("T-5")["title"], "edited in place")
		write(d / "T-31.json", json.dumps({"id": "T-31", "title": "new", "status": "todo"}))
		(d / "T-1.json").unlink()
		self.assertEqual([t["id"] for t in Store(d).list()], sorted(f"T-{i}" for i in range(2, 32)))
		write(d / "files" / "T-2" / "n.txt", "x")
		self.assertEqual(Store(d).get("T-2")["files"], ["n.txt"])
		s.claim("w-1", tid="T-3")
		self.assertEqual(Store(d).get("T-3")["claim"]["agent"], "w-1")
		s.release("T-3", "w-1", "later")
		self.assertIsNone(Store(d).get("T-3")["claim"])

	def test_pooled_and_plain_give_the_same_board(self):
		d = self.board(review=True)
		plain = Store(d).list()
		files._RAW.clear()
		self.slow_disk()
		self.assertEqual(Store(d).list(), plain)

	def test_a_broken_ticket_still_says_so(self):
		self.slow_disk()
		d = self.board()
		write(d / "T-9.json", "{broken")
		with self.assertRaises(json.JSONDecodeError):
			Store(d).list()

	def test_a_new_ticket_is_opened_once_and_an_old_one_not_at_all(self):
		d = self.board()
		with Spy() as spy:
			Store(d).list()
			self.assertEqual({spy.of("open", d / f"T-{i}.json") for i in range(1, 31)}, {1})
		with Spy() as spy:
			Store(d).list()
			self.assertEqual(sum(spy.of("open", d / f"T-{i}.json") for i in range(1, 31)), 0)
			self.assertEqual(spy.of("open", d / "unblockd.json"), 1)  # written under KEPT_AGE_S ago: read again
			self.assertEqual(spy.of("scandir", d), 1)


class KeptTest(Tmp):
	def old(self, p: Path, s: str, age: float = 60) -> Path:
		write(p, s)
		os.utime(p, (time.time() - age,) * 2)
		return p

	def test_an_unchanged_file_is_not_opened_again_and_a_changed_one_is(self):
		p = self.old(self.root / "a.json", "one")
		self.assertEqual(files.peek(p)[1], b"one")
		with Spy() as spy:
			self.assertEqual(files.peek(p)[1], b"one")
		self.assertEqual(spy.of("open", p), 0)
		self.old(p, "two", 50)  # same size
		self.assertEqual(files.peek(p)[1], b"two")
		os.replace(self.old(self.root / "b", "six", 50), p)  # same size and mtime: another file
		self.assertEqual(files.peek(p)[1], b"six")
		p.unlink()
		with self.assertRaises(FileNotFoundError):
			files.peek(p)

	def test_a_file_just_written_is_never_trusted(self):
		p = write(self.root / "a.json", "one")
		st = os.stat(p)
		self.assertEqual(files.peek(p)[1], b"one")
		write(p, "two")
		os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))  # a second write inside one clock tick: the stamp says nothing
		self.assertEqual(files.peek(p)[1], b"two")

	def test_under_the_lock_claims_are_read_from_the_disk(self):
		d = self.board()
		s = Store(d)
		self.old(d / ".unblockd" / "claims.json", "{}")
		self.assertEqual(s._claims(), {})
		with Spy() as spy:
			s._locked(s._claims)
		self.assertEqual(spy.of("open", d / ".unblockd" / "claims.json"), 1)

	def test_needs_reads_the_claims_once_not_per_note(self):
		"""One open and one stat of claims.json per done ticket with notes (207 opens on a 507-ticket board)."""
		d = self.board(0)
		for i in range(40):
			write(d / f"T-{i}.json", json.dumps({"id": f"T-{i}", "title": "t", "status": "done", "done_at": "2026-11-01T00:00:00+00:00", "notes": [
				{"by": "omri", "at": "2026-11-02T00:00:00+00:00", "kind": "note", "text": "late", "n": 1}]}))
		s = Store(d)
		self.old(d / ".unblockd" / "claims.json", "{}")
		self.assertEqual((len(s.needs()), s.needs_count()), (40, 40))
		with Spy() as spy:
			s.needs()
		p = d / ".unblockd" / "claims.json"
		self.assertLessEqual(spy.of("open", p) + spy.of("stat", p), 4)


class LookTest(Tmp):
	def test_resolve_is_path_resolve(self):
		write(self.root / "p" / "docs" / "a.md", "x")
		write(self.root / "out" / "secret.md", "x")
		base = self.root / "p"
		names = ["docs/a.md", "docs/../docs/a.md", "docs/none/../a.md", "none/x/y", "docs/a.md/z", "../out/secret.md", "../p/docs/a.md", ".", "docs/./a.md"]
		try:
			os.symlink(self.root / "out", base / "link", target_is_directory=True)
			os.symlink(base / "docs" / "a.md", base / "docs" / "l.md")
			names += ["link/secret.md", "link/../docs/a.md", "docs/l.md", "link", "docs/l.md/../a.md"]
		except OSError:
			pass  # Windows without the right to make links
		look = files.Look(base)
		look.warm([base / n for n in names], parents=True)
		for n in names:
			with self.subTest(n):
				self.assertEqual(look.resolve(base / n), (base / n).resolve())
				self.assertEqual(look.is_file(base / n), (base / n).is_file())
				self.assertEqual(look.is_dir(base / n), (base / n).is_dir())

	def test_fetch_reads_each_file_once_and_never_through_a_link(self):
		a, big = write(self.root / "a.md", "text"), write(self.root / "big.md", "x" * 50)
		look = files.Look(self.root)
		with Spy() as spy:
			look.fetch([a, a, big, self.root / "none.md", self.root], 10)
			look.warm([a, big])
			self.assertEqual((look.data(a), look.data(big), look.data(self.root / "none.md")), (b"text", None, None))
			self.assertEqual((look.stat(big).st_size, look.stat(self.root / "none.md"), look.is_dir(self.root)), (50, None, True))
			self.assertEqual(spy.of("open", a), 1)
		try:
			os.symlink(a, self.root / "l.md")
		except OSError:
			self.skipTest("no right to make links")
		look.fetch([self.root / "l.md"], 10)
		if not files.WINDOWS:
			self.assertIsNone(look.data(self.root / "l.md"))
		self.assertEqual(look.resolve(self.root / "l.md"), a)


class WalkTest(Tmp):
	def test_listing_ahead_gives_the_same_walk(self):
		rnd = random.Random(3)
		for i in range(120):
			parts = [rnd.choice(("a", "b", "c", ".hid", "node_modules", "d.x")) for _ in range(rnd.randint(0, 5))]
			write(self.root.joinpath(*parts, f"f{i}.md"), "x")
		want = kn._walk(self.root, None, False)
		self.assertGreater(len(want[0]), 40)
		self.assertEqual(kn._walk(self.root, None, True), want)
		for cap in (1, 7, 30, len(want[0])):
			with mock.patch.object(kn, "LIST_MAX", cap):
				self.assertEqual(kn._walk(self.root, None, True), kn._walk(self.root, None, False))

	def test_a_folder_is_listed_as_soon_as_its_parent_is(self):
		"""Folder a answers only after b/c/d was asked for: in batches b/c would wait for a."""
		for x in ("a/x", "b/c/d/x"):
			write(self.root / x, "")
		asked, real = threading.Event(), os.scandir

		def slow(p="."):
			name = os.path.basename(str(p))
			if name == "d":
				asked.set()
			if name == "a" and not asked.wait(5):
				raise AssertionError("b/c/d waited for a")
			return real(p)
		with mock.patch.object(os, "scandir", slow):
			self.assertEqual(kn._walk(self.root, None, True), (["a/x", "b/c/d/x"], False))

	def test_a_cut_walk_does_not_read_the_whole_repo(self):
		for i in range(200):
			write(self.root / f"d{i:03}" / "f.md", "x")
		with mock.patch.object(kn, "LIST_MAX", 5), Spy() as spy:
			self.assertEqual(kn._walk(self.root, None, True), ([f"d{i:03}/f.md" for i in range(5)], True))
		self.assertLess(sum(spy.n["scandir"].values()), 2 + 2 * files.POOL)

	def test_any_file_answers_like_the_glob(self):
		(self.root / "empty" / "x" / "y").mkdir(parents=True)
		write(self.root / "deep" / "x" / "y" / "f.py", "")
		write(self.root / "file.py", "")
		for g in ("empty/**", "deep/**", "deep/**/*", "none/**", "file.py/**", "deep/x/**"):
			plain = any(p.is_file() for pat in (g, g + "/**/*") for p in self.root.glob(pat))
			self.assertEqual(kn._match_file(self.root, g, files.Look(self.root)), plain, g)

	def test_mentions_are_found_like_the_regex_finds_them(self):
		rnd = random.Random(1)
		toks = ["src/", "src/a.py", "a.py", "./", "../", " ", "\n", "# ", "x", "/", ".", "é", "](", ")", "b c.md", "-", "`", "src/b"]
		names = [("path", "src/a.py"), ("folder", "src/"), ("file", "a.py"), ("path", "b c.md"), ("folder", "src/b/")]
		found = 0
		for _ in range(5000):
			t = "".join(rnd.choice(toks) for _ in range(rnd.randint(1, 14)))
			want = kn._mentions(t, "docs/T.md", names, {})
			found += len(want)
			self.assertEqual(kn._mentions_kept(kn._index(t, "docs/T.md"), names), want, t)
		self.assertGreater(found, 1000)


class GraphTest(Tmp):
	def project(self) -> Path:
		d = self.board(0, docs=["docs/guide.md"], agents=[{"name": "be", "tags": ["be"], "docs": ["docs/folder"]}], review=True)
		p = d.parent
		for n in ("guide", "api", "notes", "folder/one", "folder/two"):
			write(p / "docs" / f"{n}.md", f"# {n}\n[g](guide.md) [a](api.md) [n](../docs/notes.md) [x](none.md)\nsrc/m1.py\n")
		for k in ("store", "web"):
			write(p / "docs" / "arch" / f"{k}.md", f"---\npaths: src/{k}/**\n---\n# {k}\n\n## Connections\n- [web](web.md) — x\n- [store](store.md) — y\n")
		write(p / "src" / "m1.py", "")
		for i in range(1, 13):
			write(d / f"T-{i}.json", json.dumps({"id": f"T-{i}", "title": f"t{i}", "status": "done" if i > 10 else "todo", "tags": ["be"] if i % 2 else [],
			      "docs": ["docs/api.md", "docs/api.md#api", "docs/gone.md"] if i % 3 == 0 else [], "touches": ["src/m1.py"], "blocked_by": ["T-11", "T-12"] if i == 6 else [],
			      **({"result": {"summary": f"did {i}"}} if i > 10 else {})}))
		return d

	def cold(self):
		for c in (files._RAW, files._KEPT, kn._IDX, kn._INFO, kn._READ, kn._EXP, kn._COMPS, kn._HAS):
			c.clear()

	def test_each_file_and_folder_is_asked_once_per_graph(self):
		d = self.project()
		s = Store(d)
		docs = [p for p in (d.parent / "docs").rglob("*.md")]
		for first in (True, False):
			if first:
				self.cold()
			with Spy() as spy:
				kn.graph(s)
			for p in docs:
				self.assertLessEqual(spy.of("open", p), int(first), p)
				self.assertLessEqual(spy.of("stat", p), 1, p)  # was up to 9
			self.assertLessEqual(max(n for p, n in spy.n["scandir"].items() if "arch" not in p and "folder" not in p), 1)
			self.assertLessEqual(max(spy.n["scandir"].values()), 2)  # a folder entry, the notes: their own listing and the repo walk's

	def test_the_repo_is_walked_only_for_a_ticket_that_can_use_it(self):
		d = self.project()
		for slow in (False, True):
			if slow:
				self.slow_disk()
			for touches, walked in ((["src/m1.py"], 1), ([], 0)):
				for i in range(1, 13):
					t = json.loads((d / f"T-{i}.json").read_text(encoding="utf-8"))
					write(d / f"T-{i}.json", json.dumps({**t, "touches": touches}))
				with Spy() as spy:
					kn.graph(Store(d))
				self.assertEqual(spy.of("scandir", d.parent / "src"), walked)

	def test_suggest_apart(self):
		"""graph(hints=False) + graph(hints="only") = graph(), and neither does the other's work."""
		d = self.project()
		big = "x" * (kn.MAX_FILE + 1)
		write(d.parent / "docs" / "big.md", big)
		cases = {"T-1": {"docs": [], "tags": []}, "T-2": {"docs": ["docs/api.md#nope"]}, "T-4": {"docs": ["docs/big.md"]}, "T-5": {"docs": ["docs/gone.md"], "tags": []},
		         "T-7": {"docs": ["docs/api.md#api"], "tags": []}, "T-8": {"touches": []}, "T-10": {"docs": ["docs/folder"]}}
		for tid, new in cases.items():
			write(d / f"{tid}.json", json.dumps({**json.loads((d / f"{tid}.json").read_text(encoding="utf-8")), **new}))
		write(d / "files" / "T-1" / "big.txt", big)  # too big to inline: T-1 still has no doc
		src, unread = d.parent / "src", d.parent / "docs" / "notes.md"  # linked, sent to nobody: only suggest() reads it
		for slow in (False, True):
			if slow:
				self.slow_disk()
			self.cold()
			whole = kn.graph(Store(d))
			self.assertLessEqual({"T-1", "T-2", "T-4", "T-5"}, set(whole["suggest"]))
			for first in (True, False):
				if first:
					self.cold()
				with Spy() as spy:
					rest = kn.graph(Store(d), False)
				self.assertEqual((spy.of("scandir", src), spy.of("open", unread)), (0, 0))
				self.assertEqual(json.dumps(rest), json.dumps({**whole, "suggest": None}))
				if first:
					self.cold()
				self.assertEqual(json.dumps(kn.graph(Store(d), "only")), json.dumps({"suggest": whole["suggest"]}))
		for p in d.glob("T-*.json"):
			write(p, json.dumps({**json.loads(p.read_text(encoding="utf-8")), "touches": []}))
		self.cold()
		with Spy() as spy:
			self.assertEqual(kn.graph(Store(d), "only"), {"suggest": {}})
		self.assertEqual((spy.of("scandir", src), spy.of("open", d.parent / "docs" / "guide.md")), (0, 0))

	def test_a_linked_file_that_is_not_text_is_never_opened(self):
		d = self.project()
		for n in ("shot.png", "tool.exe"):
			write(d.parent / "docs" / n, "x")
		t = json.loads((d / "T-1.json").read_text(encoding="utf-8"))
		write(d / "T-1.json", json.dumps({**t, "docs": ["docs/shot.png", "docs/tool.exe"]}))
		with Spy() as spy:
			g = kn.graph(Store(d))
		self.assertEqual({x["path"]: x.get("error") or x.get("image") for x in g["docs"] if x["path"] in ("docs/shot.png", "docs/tool.exe")},
		                 {"docs/shot.png": True, "docs/tool.exe": "not a text file"})
		self.assertEqual([spy.of("open", d.parent / "docs" / n) for n in ("shot.png", "tool.exe")], [0, 0])

	def test_notes_and_tickets_are_read_side_by_side(self):
		self.slow_disk()
		d = self.project()
		for run, name in ((kn.graph, "components"), (kn.architecture, "_has_file")):
			s, met, real, lst = Store(d), threading.Barrier(2), getattr(kn, name), Store._board
			first = []

			def meet(fn):
				def f(*a, **k):
					if not first or first[0] is not fn and len(first) < 2:
						first.append(fn)
						met.wait(5)  # BrokenBarrierError: the other one had not started
					return fn(*a, **k)
				return f
			with self.subTest(run.__name__), mock.patch.object(kn, name, meet(real)), mock.patch.object(Store, "_board", meet(lst)):
				run(s)
			self.assertEqual(len(first), 2)

	def test_no_notes_no_ticket_read(self):
		self.slow_disk()
		for cfg in ({"architecture": None}, {"architecture": "docs/none"}):
			d = self.board(3, **cfg)
			s = Store(d)
			with self.subTest(cfg), Spy() as spy:
				self.assertEqual(kn.architecture(s)["components"], [])
				self.assertEqual(spy.of("scandir", d), 0)

	def test_globs_under_one_folder_ask_about_it_once(self):
		self.slow_disk()
		d = self.project()
		for i in range(20):
			write(d.parent / "docs" / "arch" / f"n{i}.md", f"---\npaths: src/deep/n{i}/**\n---\n# n\n")
			write(d.parent / "src" / "deep" / f"n{i}" / "f.py", "")
		s, n, real = Store(d), Counter(), files.Look._ask
		s.list()

		def ask(p):
			n[p] += 1
			time.sleep(0.005)  # long enough for every thread to ask before the first one knows
			return real(p)
		with mock.patch.object(files.Look, "_ask", staticmethod(ask)):
			kn.architecture(s)
		self.assertEqual(n[str(d.parent / "src" / "deep" / "n1")], 1)
		self.assertEqual({p: k for p, k in n.items() if k > 1}, {})

	def test_slow_and_plain_storage_give_the_same_graph(self):
		d = self.project()
		tid = "T-6"
		ask = lambda: json.dumps([kn.graph(Store(d)), kn.architecture(Store(d)), kn.context(Store(d), tid), kn.repo_files(Store(d))])
		want = ask()
		self.assertEqual(ask(), want)
		self.slow_disk()
		self.cold()
		self.assertEqual(ask(), want)
		self.assertEqual(ask(), want)  # now from the kept indexes, each checked against a stat
		# every kind of change shows on the next call
		p = d.parent / "docs"
		write(p / "none.md", "now here")
		write(p / "api.md", "# api\nshort\n")
		(p / "notes.md").unlink()
		write(p / "folder" / "three.md", "new")
		write(p / "arch" / "cli.md", "# cli\n")
		changed = ask()
		self.assertNotEqual(changed, want)
		self.cold()
		files.SLOW_STAT_MS, files.SLOW_FIRST_MS = 1000.0, 1000.0  # plain again (the patches of slow_disk() restore the real ones)
		self.assertEqual(ask(), changed)

	def test_context_reads_the_board_once_however_many_blockers(self):
		d = self.project()
		s, n, real = Store(d), [], files.FileBackend._pass
		with mock.patch.object(files.FileBackend, "_pass", lambda self, *a: n.append(1) or real(self, *a)):
			got = kn.context(s, "T-6")
		self.assertEqual(([u["id"] for u in got["upstream"]], len(n)), (["T-11", "T-12"], 1))


class OnceTest(Tmp):
	"""What a request already asked it does not ask again."""

	def arch_board(self, n: int = 30) -> Store:
		d = self.board(n, architecture="docs/arch", context_budget=300)
		for k in ("one", "two"):
			os.utime(write(d.parent / "docs" / "arch" / f"{k}.md", f"---\npaths: src/{k}/**\n---\n# {k}\nThe {k} part.\n"), (1, 1))  # not just written: kept
		return Store(d)

	def test_opening_a_board_asks_about_its_folder_once(self):
		d = self.board()
		with Spy() as spy:
			files.FileBackend(d)
		self.assertEqual(spy.of("stat", d), 1)

	def test_the_preview_reads_board_notes_and_docs_once(self):
		s = self.arch_board()
		doc = write(s.dir.parent / "docs" / "long.md", "# Long\n\n## A\n\n" + "text " * 200 + "\n\n## B\n\nmore\n")
		short = write(s.dir.parent / "docs" / "short.md", "# Short\n\n## A\n\n## B\n")
		for p in (doc, short):
			os.utime(p, (1, 1))  # not just written: its text is kept
		s.update("T-1", {"docs": ["docs/long.md", "docs/short.md"], "touches": ["src/one/x.py"]})
		plain = kn.context(s, "T-1")
		need = kn.fits_budget(s, "T-1", plain)
		self.assertGreater(need, 300)  # the doc did not fit, so context() is asked twice
		kn.context(s, "T-1")
		with Spy() as spy:
			seen = kn.reading(s)
			c = kn.context(s, "T-1", seen=seen)
			kn.preview_outlines(s, c, seen)
			self.assertEqual(kn.fits_budget(s, "T-1", c, seen), need)
		self.assertEqual(c["docs"], kn.preview_outlines(s, plain)["docs"])
		self.assertEqual(spy.of("scandir", s.dir), 1)
		self.assertEqual(spy.of("scandir", s.dir.parent / "docs" / "arch"), 1)
		self.assertEqual(next(d for d in c["docs"] if d["path"] == "docs/short.md")["outline"], ["# Short", "## A", "## B"])
		for p in (doc, short, s.dir.parent / "docs" / "arch" / "one.md"):
			self.assertEqual(spy.of("stat", p), 1, p)

	def test_a_write_reads_the_architecture_notes_once(self):
		s, notes = self.arch_board(), self.root / "proj" / "docs" / "arch"
		s.create({"title": "first"}, prefix="T")  # walks the repo for suggestions, then not again for REPO_TTL
		for what, f in (("create", lambda: s.create({"title": "new"}, prefix="T")), ("update", lambda: s.update("T-1", {"priority": "P1"})),
		                ("update_many", lambda: s.update_many([{"id": f"T-{i}", "changes": {"priority": "P1"}} for i in range(2, 9)]))):
			with Spy() as spy:
				got = f()
			self.assertEqual(spy.of("scandir", notes), 1, what)
			self.assertIn("is on no Map component", str(got["warnings"]), what)

	def test_a_write_sees_a_note_added_since_the_last_one(self):
		s = self.arch_board()
		s.update("T-1", {"touches": ["src/three/x.py"]})
		self.assertIn("warnings", s.update("T-1", {"priority": "P1"}))
		write(self.root / "proj" / "docs" / "arch" / "three.md", "---\npaths: src/three/**\n---\n# three\nThe part.\n")
		self.assertNotIn("warnings", s.update("T-1", {"priority": "P2"}))

	def test_a_batch_reads_the_board_once_for_its_reply(self):
		s, n = Store(self.board()), []
		two = [s.create({"title": f"big {i}"}, prefix="T")["id"] for i in (1, 2)]

		def boards(f):
			n.clear()
			with mock.patch.object(Store, "_board_now", lambda self, raw, real=Store._board_now: n.append(1) or real(self, raw)):
				f()
			return len(n)
		few, many = (boards(lambda: s.create_many([{"title": f"n{k} {i}", "prefix": "T"} for i in range(k)])) for k in (2, 20))
		self.assertEqual(few, many)
		few, many = (boards(lambda: s.split(t, [f"part {i}" for i in range(k)])) for t, k in zip(two, (2, 10)))
		self.assertEqual(few, many)

	def test_the_inbox_reads_the_board_once_however_many_tickets_are_held(self):
		s, n = Store(self.board()), []
		for i in (1, 2, 3):
			s.claim("claude-1", tid=f"T-{i}")
			s.add_note(f"T-{i}", "human", "please look")
		with mock.patch.object(Store, "_board_now", lambda self, raw, real=Store._board_now: n.append(1) or real(self, raw)):
			self.assertEqual(s.inbox("claude-1")["count"], 3)
		self.assertEqual(len(n), 1)

	def test_the_lock_checks_the_runtime_folder_once(self):
		s = Store(self.board())
		s.claim("claude-1", tid="T-1")
		with Spy() as spy, s.backend.lock():
			s.backend.save_claims(s.backend.claims())
			s.backend.append_event({"ts": "2026-11-10T10:00:00+00:00", "event": "note", "ticket": "T-1", "agent": "a", "note": ""}, lambda f: f())
		self.assertEqual(spy.of("stat", s.backend.rt / ".gitignore"), 1)

	def test_counting_routes_copy_no_ticket(self):
		s = self.arch_board()
		s._log("created", "T-1", None, "t1")
		s.set_profile({"name": "one", "components": ["one"]})
		import unblockd.store as st
		with mock.patch.object(st, "_copy", side_effect=AssertionError("copied a ticket")):
			self.assertEqual(s.roadmap()["unscheduled"]["total"], 30)
			self.assertEqual(s.profile_preview()["unrouted"]["count"], 30)
			self.assertEqual(s.digest("7d")["counts"]["new"], 1)
			self.assertEqual(len(kn.architecture(s)["unmapped"]["ids"]), 30)


class BoardsTest(Tmp):
	def test_boards_on_slow_storage_are_read_side_by_side_in_order(self):
		for i in range(6):
			self.board(3, f"p{i}")
		b = bd.Boards([str(self.root)])
		want = (b.summary(), b.needs())
		threads = set()
		with mock.patch.object(bd, "SLOW_CONFIG_MS", -1.0):
			self.assertEqual((b.summary(), b.needs()), want)
			got = b.over(lambda bid: threads.add(threading.current_thread().name) or bid, b.all())
		self.assertEqual(got, [f"p{i}" for i in range(6)])
		self.assertNotIn(threading.current_thread().name, threads)

	def test_each_config_is_read_once_per_listing(self):
		d = self.board(1)
		b = bd.Boards([str(self.root)], [str(self.root / "no" / "tickets")])
		with Spy() as spy:
			self.assertEqual(list(b.all()), ["proj"])
		self.assertEqual((spy.of("open", d / "unblockd.json"), spy.of("scandir", self.root)), (1, 1))

	def test_discovery_reuse_is_off_by_default(self):
		self.assertEqual(bd.DISCOVER_REUSE_S, 0.0)
		self.board(1, "a")
		b = bd.Boards([str(self.root)])
		self.assertEqual(list(b.all()), ["a"])
		self.board(1, "b")
		self.assertEqual(list(b.all()), ["a", "b"])

	def test_discovery_reuse(self):
		from unblockd import system as sy
		self.board(1, "a")
		sysdb = sy.System(str(self.root / "sys.db"))
		self.addCleanup(sysdb.close)
		b = bd.Boards([str(self.root)], system=sysdb)
		with mock.patch.object(bd, "DISCOVER_REUSE_S", 60.0):
			b.all()
			with Spy() as spy:
				b.get("a")
			self.assertEqual(spy.of("scandir", self.root), 0)
			self.board(1, "b")  # by another process: listed after the window, found at once when asked for
			self.assertEqual(list(b.all()), ["a"])
			self.assertEqual(b.get("b").config["title"], "b")
			self.assertEqual(list(b.all()), ["a", "b"])
			b.create("c", "C")
			self.assertEqual(list(b.all()), ["a", "b", "c"])
			b.set_state("c", "archived")  # states are never reused
			self.assertEqual(list(b.listing()["archived"]), ["c"])
			bd.Boards([str(self.root)], system=sysdb).set_state("b", "deleting")  # by another process
			self.assertEqual(list(b.all()), ["a", "c"])
			with self.assertRaises(NotFound):
				b.get("nope")

	def test_a_board_moved_away_is_not_created_again_by_a_reused_listing(self):
		d = self.board(1, "a")
		self.board(1, "b")
		b = bd.Boards([str(self.root)])
		with mock.patch.object(bd, "DISCOVER_REUSE_S", 60.0):
			b.all()
			os.rename(d.parent, self.root / ".gone")
			with self.assertRaises(NotFound):
				b.get("a")
			self.assertFalse(d.exists())
			self.assertEqual(list(b.all()), ["b"])


if __name__ == "__main__":
	unittest.main()
