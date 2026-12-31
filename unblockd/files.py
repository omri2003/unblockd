"""The files connector: one JSON file per ticket in a tickets folder (the default, and what a git repo holds).

Storage only. Every rule (validation, routing, claims logic, derived fields) lives in store.Store, which calls a
connector through the methods below; a database connector implements the same ones (see docs/reference.md, Connectors).
Runtime state (lock, claims.json, activity.jsonl, prs.json) lives in <tickets>/.unblockd, which ignores itself in git.
Stdlib only.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .errors import NotFound, TicketError

CONFIG_FILE = "unblockd.json"  # optional, next to the tickets
ID_RE = re.compile(r"^[A-Z0-9]+-\d+[a-z]?$")  # also the filename: blocks path traversal
ACTIVITY_MAX = 5_000_000  # bytes; past this activity.jsonl becomes activity.1.jsonl (one old file kept)
LOCK_STALE = 30  # seconds: a lock file older than this was left by a crash
BUSY_S = 10  # how long a write waits for the board lock before "try again"
_UMASK = os.umask(0)  # read once at import (os.umask is process-wide: setting it per write would race the web server's threads)
os.umask(_UMASK)
NEW_MODE = 0o666 & ~_UMASK  # what open() gives a new file: 0644 under the usual umask 022 (CORE-75)
WINDOWS = os.name == "nt"
REPLACE_WAIT = 5  # seconds replace() retries a Windows PermissionError (a reader has the target open) before giving up

# Per-process caches keyed by folder / file path, so every Store on the same folder (the web server builds one per request)
# shares them. Files stay the only truth: every read re-stats the folder and re-parses only files whose (inode, mtime, size)
# changed, so another process's write, a git pull or a hand edit is seen on the next call. Never written back.
_RAW: dict[tuple, dict] = {}  # (tickets folder, parse) -> {stem: (stamp, parsed ticket)}: a raw reader never shares a parsed cache
_LOG: dict[str, tuple] = {}  # activity file -> (inode, bytes parsed, [events oldest first])
_TIX: dict[tuple, tuple] = {}  # _RAW key -> (the _RAW dict, tickets() built from it)
_VER: dict[tuple, tuple] = {}  # _RAW key -> (that _RAW dict, its number from _GEN): version()'s ticket part
_GEN = itertools.count(1)
# Single-flight stat passes (CORE-85): one pass per folder at a time in this process; a thread that asks while a pass runs waits for
# it and reuses the NEXT pass that started after it asked (as fresh as its own would be), so 200 threads reading the board make a
# few passes, not 200. _PASS[key] = (passes started, last pass done)
_SCANQ: dict[tuple, threading.Lock] = {}
_PASS: dict[tuple, tuple] = {}
# Reuse of a fresh stat pass (CORE-60): one page load reads the same board ~4 times. A read OUTSIDE the lock may reuse the
# folder's last stat pass while it is younger than SCAN_REUSE_S and this process wrote no ticket since; under the lock every
# read stats again (claims and read-modify-writes must see other processes' writes). The reuse also needs the folder's own
# mtime_ns unchanged (ONE stat): os.replace, which every store write and git checkout uses, changes it, so another process's
# write is seen on the very next read; only an in-place editor save can wait out the window. 0 = always stat (CLI, MCP,
# tests); web.main sets 1 s.
SCAN_REUSE_S = 0.0
_SCANNED: dict[tuple, tuple] = {}  # _RAW key -> (time.monotonic() when its last pass started, _WROTE count then, folder mtime_ns then)
_WROTE: dict[str, int] = {}  # tickets folder -> ticket writes / locked steps by this process (any one drops the reuse)

# Slow storage (UI-81): on Docker Desktop (Windows / macOS) a bind-mounted project costs ~0.6 ms per file stat, ~75x a native
# disk (docs/reference.md "Docker Desktop"). _scan times the stats of every pass it really makes (no extra filesystem call:
# a reused pass is not timed) and keeps the last SLOW_PASSES per-file times of boards with >= SLOW_MIN tickets; storage() =
# their median. slow = inside a container AND median over SLOW_STAT_MS: a native board (Windows, macOS, Linux) is never
# flagged, and a Linux host's bind mount is native speed. Env UNBLOCKD_SLOW_STORAGE=1 / 0 forces it (demos, tests).
SLOW_STAT_MS = 0.1
SLOW_MIN = 10  # fewer ticket files than this: too few to judge, never measured
SLOW_PASSES = 3
_STAT_MS: dict[str, list] = {}  # tickets folder -> ms per file stat of its last SLOW_PASSES scans
_stat = lambda e: e.stat()  # the stat _scan times; tests swap in a slow one

# Overlapped filesystem calls: on that slow storage the cost is waiting, not CPU (620 stats: ~700 ms one after another, ~100 ms from
# 16 threads), so a loop over many files goes through each(). One pool per process; a native disk never uses it.
POOL = 24  # interleaved runs, 511 files on that mount: opens + reads 184 ms with 8 threads, 156 with 16, 155 with 24 (median, busy: 551, 450, 357)
_POOL: list = []  # [the executor], made on first use
_POOL_LOCK = threading.Lock()
_WORKER = threading.local()  # .on = this thread belongs to the pool: each() inside a job runs in line (waiting for the pool in it would deadlock)
SLOW_FIRST_MS = 0.4  # one stat alone must be this slow to say so (a cold native one takes up to ~0.2 ms, that mount's ~1.3)
_FIRST: dict[str, float] = {}  # tickets folder -> ms of the stat that opened it: slow()'s answer until a pass was timed


def _pool() -> ThreadPoolExecutor:
	with _POOL_LOCK:
		if not _POOL:
			_POOL.append(ThreadPoolExecutor(POOL, "unblockd-io", initializer=lambda: setattr(_WORKER, "on", True)))
		return _POOL[0]


def _probe(fn, items: list) -> tuple[list, list, bool]:
	"""(results, ms of each, slow?) of fn on the first 2 or 3 items: slow when two of them took over SLOW_STAT_MS."""
	out, ms = [], []
	for x in items[:3]:
		t0 = time.perf_counter()
		out.append(fn(x))
		ms.append((time.perf_counter() - t0) * 1000)
		over = sum(m > SLOW_STAT_MS for m in ms)
		if over == 2 or len(ms) - over == 2:
			break
	return out, ms, len(ms) > 1 and over == 2


def each(fn, items, pool: bool | None = None) -> list:
	"""[fn(x) for x in items], overlapped in the pool on slow storage: pool = the caller knows, None = the first 2 or 3 calls are
	timed. fn only reads the disk: no lock, no shared state, no request context. The error of the first item that failed is
	raised, as the plain loop would."""
	items, out = list(items), []
	if getattr(_WORKER, "on", False):
		pool = False
	if pool is None:
		out, _, pool = _probe(fn, items)
	rest = items[len(out):]
	if not pool or len(rest) < 2:
		return out + [fn(x) for x in rest]
	todo, got = deque(enumerate(rest)), [None] * len(rest)

	def work() -> None:  # one job per thread, not per item; each takes the next item when it is free
		while True:
			try:
				i, x = todo.popleft()
			except IndexError:
				return
			got[i] = _try(fn, x)
	for j in [_pool().submit(work) for _ in range(min(POOL, len(rest)))]:
		j.result()
	for v, e in got:
		if e is not None:
			raise e
		out.append(v)
	return out


def _try(fn, x) -> tuple:
	try:
		return fn(x), None
	except Exception as e:  # noqa: BLE001 - each() raises it in the caller's thread
		return None, e


def _sig(st: os.stat_result) -> tuple:
	return (st.st_ino, st.st_mtime_ns, st.st_size)


def read_new(p: str | os.PathLike, limit: int | None = None, follow: bool = True) -> tuple[os.stat_result, bytes | None]:
	"""(stat, bytes) of a file whose content is needed: on POSIX one open + fstat + read + close, no stat of the path first. The stat is
	never newer than the bytes. bytes None = not a regular file, or bigger than limit. follow=False: a symlink raises OSError."""
	if WINDOWS:
		st = _windows_retry(lambda: os.stat(p), p)
		if not stat.S_ISREG(st.st_mode) or (limit is not None and st.st_size > limit):
			return st, None
		return st, _windows_retry(lambda: Path(p).read_bytes(), p)
	fd = os.open(p, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | (0 if follow else os.O_NOFOLLOW))  # NONBLOCK: a fifo must not hang the open
	try:
		st = os.fstat(fd)
		if not stat.S_ISREG(st.st_mode) or (limit is not None and st.st_size > limit):
			return st, None
		data = b""  # up to st_size, not to the end: asking whether more follows is one more round trip (13% of such a read)
		while len(data) < st.st_size and (more := os.read(fd, st.st_size - len(data))):
			data += more
		return st, data
	finally:
		os.close(fd)


def text(data: bytes, errors: str = "strict") -> str:
	"""What read_text(encoding="utf-8") makes of these bytes."""
	s = data.decode("utf-8", errors)
	return s.replace("\r\n", "\n").replace("\r", "\n") if "\r" in s else s


# Small files read on every request (unblockd.json, claims.json, the runtime docs, a ticket's docs): their bytes are kept while the
# file has the same (inode, mtime, size), so an unchanged one costs one stat, not open + read + close.
_KEPT: dict[str, tuple] = {}  # path -> (stamp, bytes)
KEPT_FILE, KEPT_ALL = 1_000_000, 64_000_000  # bytes: a bigger file is never kept; past the total the cache starts over
KEPT_AGE_S = 2.0  # a file written less than this ago is not kept: a second write within one clock tick would leave the same stamp


def peek(p: str | os.PathLike, st: os.stat_result | None = None) -> tuple[os.stat_result, bytes]:
	"""(stat, bytes) of a small file, read again only when its stamp changed. st = its stat, when the caller just took it."""
	k = str(p)
	hit = _KEPT.get(k)
	if hit:
		st = st or _windows_retry(lambda: os.stat(p), p)
		if hit[0] == _sig(st):
			return st, hit[1]
	st, data = read_new(p)
	if data is None:  # not a file: the error open() + read() give
		data = Path(p).read_bytes()
	if len(data) <= KEPT_FILE and time.time() - st.st_mtime > KEPT_AGE_S:
		if sum(len(d) for _, d in list(_KEPT.values())) > KEPT_ALL:
			_KEPT.clear()
		_KEPT[k] = (_sig(st), data)
	else:
		_KEPT.pop(k, None)
	return st, data


class Look:
	"""One request's view of the disk under `base` (a resolved folder): each path is stat-ed at most once and each folder listed at
	most once, and warm() overlaps the stats a loop is about to need. Made per call and thrown away, never kept between requests."""

	def __init__(self, base: Path, slow: bool | None = None):
		self.slow = slow  # is this storage slow? None = warm() / fetch() time their first calls
		self.base, self._base = base, str(base)
		self._st: dict[str, os.stat_result | None] = {}  # path -> its lstat (Windows: stat), None = not there
		self._to: dict[str, os.stat_result | None] = {}  # a symlink -> the stat of what it points at
		self._real: dict[str, Path] = {}
		self._data: dict[str, bytes] = {}  # what fetch() read

	@staticmethod
	def _ask(p: str):
		try:
			return (os.stat if WINDOWS else os.lstat)(p)
		except (OSError, ValueError):
			return None

	def _one(self, p: str):
		if p not in self._st:
			self._st[p] = self._ask(p)
		return self._st[p]

	def stat(self, p: str | os.PathLike):
		"""os.stat(p), or None when it can't be stat-ed (missing, a broken link)."""
		p = str(p)
		st = self._one(p)
		if st is None or not stat.S_ISLNK(st.st_mode):
			return st
		if p not in self._to:
			try:
				self._to[p] = os.stat(p)
			except OSError:
				self._to[p] = None
		return self._to[p]

	def is_dir(self, p) -> bool:
		return (st := self.stat(p)) is not None and stat.S_ISDIR(st.st_mode)

	def is_file(self, p) -> bool:
		return (st := self.stat(p)) is not None and stat.S_ISREG(st.st_mode)

	def resolve(self, p: Path) -> Path:
		"""p.resolve(). Under base, on POSIX, from the lstats of its parts (shared by every path of the same folder and by stat()); a
		symlink on the way, or a path elsewhere, is left to Path.resolve()."""
		k = str(p)
		if k not in self._real:
			self._real[k] = self._resolve(k) or p.resolve()
		return self._real[k]

	def _resolve(self, k: str) -> Path | None:
		if WINDOWS or "\x00" in k:
			return None  # Windows also restores the names' case: only the real call does that
		if k == self._base:
			return self.base
		if not k.startswith(self._base.rstrip("/") + "/"):
			return None
		cur, gone = [self._base.rstrip("/")], False
		for part in k[len(cur[0]) + 1:].split("/"):
			if part == "..":
				if len(cur) == 1:
					return None
				cur.pop()
				gone = False
				continue
			if part in ("", "."):
				continue
			cur.append(part)
			if not gone:
				st = self._one("/".join(cur))
				if st is not None and stat.S_ISLNK(st.st_mode):
					return None
				gone = st is None  # nothing below it either
		return Path("/".join(cur) or "/")

	def warm(self, paths, parents: bool = False) -> None:
		"""Stat these now, overlapped on slow storage. parents = the folders between base and each too (what resolve() asks)."""
		todo: dict[str, None] = {}
		for p in paths:
			p = str(p)
			if parents:
				p = os.path.normpath(p)
				if not WINDOWS and p.startswith(root := self._base.rstrip("/") + "/"):
					i = len(root) - 1
					while (i := p.find("/", i + 1)) > 0:
						todo[p[:i]] = None
			todo[p] = None
		todo = [p for p in todo if p not in self._st]
		self._st.update(zip(todo, each(self._ask, todo, self.slow)))

	def fetch(self, paths, limit: int) -> None:
		"""Stat these files and read the ones up to `limit` bytes, in one go each: for files whose content is needed (data())."""
		each(lambda p: self._get(p, limit), [p for p in dict.fromkeys(map(str, paths)) if p not in self._st], self.slow)

	def _get(self, p: str, limit: int) -> None:
		try:
			st, data = read_new(p, limit, follow=False)
		except FileNotFoundError:
			st = data = None
		except (OSError, ValueError):  # a symlink, not readable: data() has nothing, the caller's own read says why
			st, data = self._ask(p), None
		if data is not None:
			self._data[p] = data
		self._st[p] = st  # last: who finds the stat finds the bytes

	def read(self, paths) -> None:
		"""Read these files (already stat-ed) unless fetch() did."""
		def ask(p: str) -> bytes | None:
			try:
				return Path(p).read_bytes()
			except OSError:
				return None
		todo = [p for p in dict.fromkeys(map(str, paths)) if p not in self._data]
		self._data.update((p, d) for p, d in zip(todo, each(ask, todo, self.slow)) if d is not None)

	def data(self, p: str | os.PathLike) -> bytes | None:
		"""The bytes fetch() or read() got, None when they didn't."""
		return self._data.get(str(p))


_CONTAINER: list = []  # in_container(), asked once per process


def in_container() -> bool:
	if not _CONTAINER:
		_CONTAINER.append(Path("/.dockerenv").exists() or bool(os.environ.get("container")))
	return _CONTAINER[0]


def slow(key: str) -> bool:
	"""Is this board (backend.key) on slow storage, by its last timed stat passes, or the stat that opened it?"""
	runs = _STAT_MS.get(key)
	return sorted(runs)[len(runs) // 2] > SLOW_STAT_MS if runs else _FIRST.get(key, 0) > SLOW_FIRST_MS


def storage(tickets_dir: str | os.PathLike, key: str | None = None) -> dict:
	"""{per_file_ms, passes, slow} for a files board, from the stat passes its reads already made (none yet: per_file_ms None)."""
	runs = _STAT_MS.get(key or str(Path(tickets_dir).resolve()), [])
	per = round(sorted(runs)[len(runs) // 2], 4) if runs else None
	force = os.environ.get("UNBLOCKD_SLOW_STORAGE", "")
	slow = force == "1" or (force != "0" and per is not None and per > SLOW_STAT_MS and in_container())
	return {"per_file_ms": per, "passes": len(runs), "slow": slow}


class FileBackend:
	"""A board stored as files. `parse` turns a ticket file's JSON into the stored form (the rules' upgrade of old files)."""
	kind = "files"
	busy_s = property(lambda self: BUSY_S)  # the lock wait (store.Store._locked's in-process queue waits as long)

	def __init__(self, tickets_dir: str | os.PathLike, parse=lambda t: t, create: bool = True):
		"""create=False: a missing folder is a NotFound (boards.Boards opens what it listed; it may just have been moved away)."""
		self.dir = Path(tickets_dir)
		full = self.dir.absolute()
		look = Look(Path(full.anchor))
		t0 = time.perf_counter()
		there = look.is_dir(full)
		ms = (time.perf_counter() - t0) * 1000
		if not there and not create:
			raise NotFound(f"this board's folder is gone: {self.dir.as_posix()}")
		if not there:
			self.dir.mkdir(parents=True, exist_ok=True)
			look = Look(look.base)  # it saw no folder
		self.parse = parse
		self._held = False  # inside lock(): the first _scan of the hold stats (CORE-60), later ones reuse it (_lraw, CORE-85)
		self._lraw = None  # the stat pass of the current lock hold, with this backend's own writes patched in
		self._v = None  # the number of the stat pass tickets() last returned (version())
		self._soon: dict[str, object] = {}  # path -> future of its peek() (or folder listing), asked ahead: ahead(), never while locked
		self._one = False  # inside ahead()
		look.slow = ms > SLOW_FIRST_MS
		if look.slow:  # what comes next, overlapped: the folder's real path, the .git of a worktree, the settings
			self._ask_ahead(self.dir / CONFIG_FILE)
			look.warm([full, *(d / ".git" for d in (full, *full.parents))], parents=True)
		real = look.resolve(full)
		self.key = str(real)
		_FIRST[self.key] = ms
		# runtime state: <tickets>/.unblockd, except in a linked git worktree, where it is the MAIN checkout's copy of the same
		# folder: every worktree then shares one lock and one claims.json (ticket files stay per branch)
		wt = linked_worktree(real, look)
		self.rt = (wt[1] / real.relative_to(wt[0]) if wt else self.dir) / ".unblockd"

	def _ask_ahead(self, *paths) -> None:
		self._soon = {str(p): _pool().submit(_peek_or_none, p) for p in paths}

	@contextmanager
	def ahead(self):
		"""While one decorated board is read (Store._board): each small file beside the tickets is read once, and on slow storage asked
		for now, so it arrives while the ticket files are read. Everything is read after this call started; under the lock nothing
		is shared."""
		if self._held:
			yield
			return
		self._soon = {}
		if slow(self.key):
			self._ask_ahead(self.rt / "claims.json", self.rt / "branches.json", self.rt / "branches_ignored.json")
			self._soon[str(self.dir / "files")] = _pool().submit(self._file_dirs)
		self._one = True
		try:
			yield
		finally:
			self._soon, self._one = {}, False

	def _near(self, p: Path) -> tuple | None:
		"""(stat, bytes) of a small file, None = missing: what was asked ahead, else read now (and shared inside ahead())."""
		k, soon = str(p), self._soon
		if k not in soon:
			got = _peek_or_none(p)
			if self._one:
				soon[k] = got
			return got
		if isinstance(soon[k], Future):
			soon[k] = soon[k].result()
		return soon[k]

	def small(self, p: Path) -> bytes:
		"""A small file's bytes (peek()); under the lock always read. Missing: FileNotFoundError."""
		if self._held:
			return _windows_retry(lambda: Path(p).read_bytes(), p)
		if (got := self._near(p)) is None:
			raise FileNotFoundError(str(p))
		return got[1]

	def stamp(self, p: Path) -> tuple | None:
		if self._held or not self._one:
			return _stamp(p)
		return _sig(got[0]) if (got := self._near(p)) else None

	def project_root(self) -> Path:
		"""The repo the board belongs to: repo docs, architecture notes and file suggestions are read from here."""
		return Path(self.key).parent

	# ---------- config ----------
	def read_config(self) -> tuple[dict | None, str]:
		"""(the board's own settings, or None when it has none; where they live, for error messages)."""
		path = self.dir / CONFIG_FILE
		try:
			data = self.small(path)
			self._soon.pop(str(path), None)  # asked when the board was opened: good for that one read
			return json.loads(text(data)), str(path)
		except (FileNotFoundError, NotADirectoryError):
			return None, str(path)
		except json.JSONDecodeError as e:
			raise TicketError(f"{path} is not valid JSON: {e}")

	def write_config(self, raw: dict) -> None:
		self._soon = {}
		p = self.dir / CONFIG_FILE
		tmp = p.with_suffix(".tmp")
		tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")  # LF on every OS: a committed config must not turn CRLF (CORE-87)
		replace(tmp, p)

	# ---------- tickets ----------
	def path(self, tid: str) -> Path:
		return self.dir / f"{tid}.json"

	def read_file(self, path: Path) -> dict:
		return self.parse(json.loads(read_text(path)))

	def tickets(self) -> dict[str, dict]:
		"""{id: ticket} for every ticket, in id order, re-parsing only the files that changed since the last call (any Store,
		this process). The dicts (and the {id: ticket} one itself, kept while nothing changed: CORE-85) are shared with the cache:
		callers copy before changing them."""
		raw, ck = self._scan(), (self.key, self.parse)
		hit = _TIX.get(ck)
		if hit is None or hit[0] is not raw:
			hit = _TIX[ck] = (raw, {k: t for k, (_, t) in raw.items()})
		return hit[1]

	def _scan(self) -> dict[str, tuple]:
		ck = (self.key, self.parse)
		if self._held and self._lraw is not None:  # CORE-85: one stat pass per lock hold (no other process writes meanwhile;
			return self._lraw  # this one's own writes patch it in, _patch)
		gen, last = _WROTE.get(self.key, 0), _SCANNED.get(ck)
		mt = os.stat(self.dir).st_mtime_ns if SCAN_REUSE_S else 0  # read before the pass: a write during it changes it
		if (last and last[1] == gen and last[2] == mt and not self._held and time.monotonic() - last[0] < SCAN_REUSE_S
				and ck in _RAW):
			return self._seen(ck, _RAW[ck])  # fresh, nothing written by this process since, no file added / replaced / removed (outside the lock only)
		asked = _PASS.get(ck, (0, 0))[0]  # passes started before this call: none of them is fresh enough
		with _SCANQ.setdefault(ck, threading.Lock()):
			began, done = _PASS.get(ck, (0, 0))
			if done > asked and ck in _RAW:  # a pass that started after this call asked has finished meanwhile
				raw = self._seen(ck, _RAW[ck])
				if self._held:
					self._lraw = raw
				return raw
			_PASS[ck] = (began + 1, done)
			raw = self._pass(ck, gen, mt)
			_PASS[ck] = (began + 1, began + 1)
			return raw

	def _pass(self, ck: tuple, gen: int, mt: int) -> dict[str, tuple]:
		started = time.monotonic()  # taken before the pass: a file changed during it is not older than the stamp says
		old, seen = _RAW.get(ck, {}), []
		with os.scandir(self.dir) as it:
			for e in it:
				name = e.name
				if name.endswith(".json") and ((stem := name[:-5]) in old or ID_RE.match(stem)):  # a name seen before already matched
					seen.append((stem, e))
		# UI-81: the first stats are timed (what storage() reports), one when the board is known to be slow; then the rest are overlapped,
		# each with its read when the file is new or changed
		known = slow(self.key)
		stats, times, pool = _probe(_stat, [e for _, e in seen[:1 if known else 3]])
		pool = pool or known and bool(times) and times[0] > SLOW_STAT_MS

		def ask(x: tuple, st: os.stat_result | None = None) -> tuple:
			stem, e = x
			hit = old.get(stem)
			if st is None and (hit or WINDOWS):
				st = _stat(e)
			if hit and hit[0] == (st.st_ino, st.st_mtime_ns, st.st_size):
				return hit
			if WINDOWS:  # DirEntry's stamp (it has no inode there), then the read
				return _sig(st), self.read_file(Path(e.path))
			st, data = read_new(e.path)
			if data is None:
				return _sig(st), self.read_file(Path(e.path))  # not a file: raises
			try:
				return _sig(st), self.parse(json.loads(text(data)))
			except ValueError:  # broken, or rewritten in place while it was read: the plain read decides (its stamp is the older one)
				return _sig(st), self.read_file(Path(e.path))
		if pool:
			got = each(lambda i: ask(seen[i], stats[i] if i < len(stats) else None), range(len(seen)), True)
		else:
			got = list(map(ask, seen, stats)) + [ask(x) for x in seen[len(stats):]]
		new = {stem: x for (stem, _), x in zip(seen, got)}
		if len(new) >= SLOW_MIN:
			_STAT_MS[self.key] = (_STAT_MS.get(self.key, []) + [sorted(times)[len(times) // 2]])[-SLOW_PASSES:]
		_SCANNED[ck] = (started, gen, mt)  # gen and mt read before the pass: a write during it drops the reuse
		if len(new) == len(old) and ck in _RAW and all(old.get(k) is v for k, v in new.items()):
			raw = self._seen(ck, _RAW[ck])  # nothing changed: the cached dict (and so the version) stays, no sort
		else:
			raw = self._publish(ck, dict(sorted(new.items())))
		if self._held:
			self._lraw = raw
		return raw

	def _publish(self, ck: tuple, raw: dict) -> dict:
		_RAW[ck] = raw
		self._v = next(_GEN)
		_VER[ck] = (raw, self._v)
		return raw

	def _seen(self, ck: tuple, raw: dict) -> dict:
		v = _VER.get(ck)
		if v is None or v[0] is not raw:  # the cache was emptied or replaced from outside: a new version
			return self._publish(ck, raw)
		self._v = v[1]
		return raw

	def _patch(self, tid: str, deleted: bool = False) -> None:
		"""Inside the lock, after this backend wrote or deleted tid: the hold's stat pass with that one file changed, so the next read
		in the same hold needs no new pass (CORE-85: a create read the 20,000-file folder 4 times under the lock)."""
		if not (self._held and self._lraw is not None):
			return
		raw = dict(self._lraw)
		if deleted:
			raw.pop(tid, None)
		else:
			p = self.path(tid)
			st = os.stat(p)
			new = tid not in raw
			raw[tid] = ((st.st_ino, st.st_mtime_ns, st.st_size), self.read_file(p))
			if new:
				raw = dict(sorted(raw.items()))
		self._lraw = self._publish((self.key, self.parse), raw)

	def _wrote(self) -> None:
		_WROTE[self.key] = _WROTE.get(self.key, 0) + 1  # the next read stats again (CORE-60)

	def version(self):
		"""Changes whenever a ticket, a claim or an attachment changed (read after tickets()): the derived board is rebuilt only then.
		The ticket part = the number of the stat pass tickets() returned (CORE-85: was a tuple of 20,000 stamps per call)."""
		return (self._v if self._v is not None else object(), self.stamp(self.rt / "claims.json"), self._files())

	def _file_dirs(self) -> list[os.DirEntry]:
		try:
			with os.scandir(self.dir / "files") as it:
				return [d for d in it if d.is_dir()]
		except (FileNotFoundError, NotADirectoryError):
			return []

	def _files(self) -> tuple:
		"""((ticket id, ((name, is a file), ...)), ...) of the attachments folder: the names themselves, a directory's mtime is not
		reliably bumped on every OS. Listed once inside ahead()."""
		k = str(self.dir / "files")
		soon = self._soon
		job = soon.get(k)
		if isinstance(job, tuple):
			return job
		ds = job.result() if job else self._file_dirs()

		def names(d: os.DirEntry) -> tuple:
			with os.scandir(d.path) as it:
				return d.name, tuple(sorted((f.name, f.is_file()) for f in it))
		got = tuple(sorted(each(names, ds, slow(self.key))))
		if self._one:
			soon[k] = got
		return got

	def exists(self, tid: str) -> bool:
		return self.path(tid).exists()

	def read(self, tid: str) -> dict | None:
		"""A fresh read of one ticket (not the cache), or None."""
		p = self.path(tid)
		try:
			return self.read_file(p)
		except FileNotFoundError:
			return None

	def write(self, t: dict) -> None:
		p = self.path(t["id"])
		try:
			mode = stat.S_IMODE(os.stat(p).st_mode)  # a rewrite keeps the file's mode
		except FileNotFoundError:
			mode = NEW_MODE
		fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
		with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
			json.dump(t, f, indent=2, ensure_ascii=False)
			f.write("\n")
		os.chmod(tmp, mode)  # mkstemp makes it 0600 and os.replace keeps that: a root server left tickets other users couldn't read (CORE-75)
		replace(tmp, p)  # atomic: a reader never sees half a file
		self._wrote()
		self._patch(t["id"])

	def delete(self, tid: str) -> None:
		"""The ticket, its attachments and its images (both media places: the setting may have changed)."""
		self.path(tid).unlink()
		self._wrote()
		self._patch(tid, deleted=True)
		for d in (self.dir / "files" / tid, self.dir / "media" / tid, self.rt / "media" / tid):
			shutil.rmtree(d, ignore_errors=True)

	def numbers(self, prefix: str) -> list[int]:
		"""Numbers already used by ids with this prefix (ART-23a counts as 23)."""
		pat = re.compile(rf"{re.escape(prefix)}-(\d+)")  # from the stat pass (CORE-85: a glob of the folder was a third of a create at 20,000)
		return [int(m.group(1)) for tid in self.tickets() if (m := pat.match(tid))]

	# ---------- the board lock ----------
	def gone(self) -> None:
		"""Refuse to go on when the board's folder is no longer there (moved to the trash while this process had it open):
		creating it again would put the write in an orphan folder nobody lists."""
		if not self.dir.is_dir():
			raise TicketError(f"this board's folder is gone: {self.dir.as_posix()} (deleted boards move to the trash); nothing was written")

	def runtime(self) -> Path:
		d = self.rt
		if self._held:  # lock() came through here, and its lock file keeps the folder there
			return d
		if not (d / ".gitignore").is_file():  # also when something else made the folder first: it holds a git mirror too, which must never show in git status
			self.gone()
			d.mkdir(parents=True, exist_ok=True)  # parallel first calls race here
			(d / ".gitignore").write_text("*\n", encoding="utf-8")
		return d

	@contextmanager
	def lock(self, steal=None):
		"""Hold the board lock: a file created exclusively, so two processes can't both hold it. `steal(lock_path)` removes a
		stale one (store.Store._steal: re-checks the age under a guard). Not re-entrant: store.Store makes it so."""
		steal = steal or steal_stale
		lock = self.runtime() / "lock"
		deadline = time.monotonic() + BUSY_S
		while True:
			try:
				fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
				break
			except PermissionError:  # Windows: the holder just deleted it and the delete is still pending; wait like for a held lock
				if time.monotonic() > deadline:
					raise TicketError(f"can't create {lock} (permission denied for 10 s): check the folder is writable")
				time.sleep(0.01)
				continue
			except FileExistsError:
				try:
					if time.time() - lock.stat().st_mtime > LOCK_STALE:  # left behind by a crash
						steal(lock)  # then fall through: deadline + sleep, so a stuck guard can't spin us
				except FileNotFoundError:
					continue
				if time.monotonic() > deadline:
					raise TicketError("another claim is in progress; try again")
				time.sleep(0.05)
		self._held, self._lraw, self._soon, one, self._one = True, None, {}, self._one, False
		try:
			self.gone()  # it may have been moved away while this process waited (a linked worktree keeps its lock elsewhere)
			yield
		finally:
			self._held, self._lraw, self._soon, self._one = False, None, {}, one
			self._wrote()  # a locked step may have written or deleted a ticket: drop the reuse (CORE-60)
			os.close(fd)
			lock.unlink(missing_ok=True)

	# ---------- claims ----------
	# Runtime state, not ticket content, so heartbeats never show up as changes in the project repo.
	def claims(self) -> dict:
		p = self.rt / "claims.json"
		try:
			return json.loads(text(self.small(p)))
		except (FileNotFoundError, NotADirectoryError):
			return {}
		except json.JSONDecodeError as e:
			raise TicketError(f"{p} is not valid JSON ({e}), so no claim can be read: fix it by hand, or delete {p}: claims are runtime state "
			                  "and live workers will re-claim (tickets they held stay 'doing' until then)")

	def save_claims(self, claims: dict) -> None:
		p = self.runtime() / "claims.json"
		tmp = p.with_suffix(".tmp")
		tmp.write_text(json.dumps(claims, indent=2), encoding="utf-8")
		replace(tmp, p)

	# ---------- activity ----------
	def append_event(self, line: dict, locked, cap: int = ACTIVITY_MAX) -> None:
		"""Append one event. `locked(fn)` runs fn under the board lock (re-entrant), for the rotation past `cap` bytes."""
		p = self.runtime() / "activity.jsonl"
		if (st := _stamp(p)) and st[2] > cap:
			locked(lambda: p.stat().st_size > cap and os.replace(p, p.with_name("activity.1.jsonl")))
		with open(p, "a", encoding="utf-8") as f:
			f.write(json.dumps(line, ensure_ascii=False) + "\n")

	def events_newest_first(self, ticket: str | None = None):
		"""Every event (only one ticket's: ticket=), newest first (stop iterating early to read less)."""
		for name in ("activity.jsonl", "activity.1.jsonl"):
			for e in reversed(_events(self.rt / name)):
				if ticket is None or e.get("ticket") == ticket:
					yield e

	def events_after(self, cursor):
		"""(events appended since `cursor`, new cursor). cursor None = start at the end now (history is never replayed).
		A rotation is followed: the rest of activity.1.jsonl first, then the new file from 0."""
		p = self.rt / "activity.jsonl"
		size = p.stat().st_size if p.exists() else 0
		off = size if cursor is None else cursor
		events = []
		if size < off:  # rotated (or truncated): first finish the old file, which append_event renamed to activity.1.jsonl
			old = p.with_name("activity.1.jsonl")
			if old.exists() and old.stat().st_size >= off:  # smaller = not our file (plain truncation)
				events += _read_from(old, off, old.stat().st_size)[0]
			off = 0
		if size > off:
			new, off = _read_from(p, off, size)
			events += new
		return events, off

	# ---------- attachments ----------
	def attachment_names(self) -> dict[str, list[str]]:
		return {d: [n for n, is_file in fs if is_file] for d, fs in self._files()}

	def list_attachments(self, tid: str) -> list[dict]:
		d = self.dir / "files" / tid
		if not d.is_dir():
			return []
		return [{"name": p.name, "bytes": p.stat().st_size} for p in sorted(d.iterdir()) if p.is_file()]

	def put_attachment(self, tid: str, name: str, data: bytes) -> None:
		d = self.dir / "files" / tid
		d.mkdir(parents=True, exist_ok=True)
		(d / name).write_bytes(data)

	def get_attachment(self, tid: str, name: str) -> bytes | None:
		p = self.dir / "files" / tid / name
		return p.read_bytes() if p.is_file() else None

	def delete_attachment(self, tid: str, name: str) -> bool:
		p = self.dir / "files" / tid / name
		if not p.is_file():
			return False
		p.unlink()
		return True

	# ---------- images (CORE-101, media.py): runtime folder (git-ignored) by default, tickets/media/<ID>/ with media: "repo" ----------
	def _media(self, tid: str, repo: bool) -> Path:
		return (self.dir if repo else self.rt) / "media" / tid

	def media_list(self, tid: str, repo: bool = False) -> list[dict]:
		d = self._media(tid, repo)
		return [{"name": p.name, "bytes": p.stat().st_size} for p in sorted(d.iterdir()) if p.is_file() and not p.name.startswith(".")] if d.is_dir() else []

	def media_put(self, tid: str, name: str, data: bytes, repo: bool = False) -> None:
		if not repo:
			self.runtime()  # writes the runtime folder's .gitignore (*): images stay out of git
		d = self._media(tid, repo)
		d.mkdir(parents=True, exist_ok=True)
		fd, tmp = tempfile.mkstemp(dir=d, prefix=".up-")
		with os.fdopen(fd, "wb") as f:
			f.write(data)
		os.chmod(tmp, NEW_MODE)
		replace(tmp, d / name)  # atomic: a reader never gets half an image

	def media_get(self, tid: str, name: str, repo: bool = False) -> bytes | None:
		p = self._media(tid, repo) / name
		return p.read_bytes() if p.is_file() else None

	def media_delete(self, tid: str, name: str, repo: bool = False) -> bool:
		p = self._media(tid, repo) / name
		if not p.is_file():
			return False
		p.unlink()
		return True

	# ---------- small runtime documents (e.g. the GitHub PR cache) ----------
	def get_doc(self, name: str) -> dict:
		try:
			return json.loads(text(self.small(self.rt / f"{name}.json")))
		except (OSError, ValueError):
			return {}

	def put_doc(self, name: str, doc: dict) -> None:
		d = self.rt
		d.mkdir(parents=True, exist_ok=True)
		(d / f"{name}.json").write_text(json.dumps(doc, indent=1), encoding="utf-8")


def _windows_retry(fn, path):
	"""fn(), retried on Windows while another thread or program has `path` open or is replacing it (CORE-86): there
	os.replace raises PermissionError over an open file, and an open() racing a replace does too; claims.json and ticket
	files are read without the board lock. Bounded by REPLACE_WAIT, then a TicketError saying what holds it. Elsewhere a
	PermissionError is real and raised at once."""
	deadline = time.monotonic() + REPLACE_WAIT
	while True:
		try:
			return fn()
		except PermissionError:
			if not WINDOWS:
				raise
			if time.monotonic() > deadline:
				raise TicketError(f"can't use {path}: another program kept it open for {REPLACE_WAIT} s (an editor, a virus "
				                  "scanner or a sync tool?): close it and try again") from None
			time.sleep(0.01)


def replace(tmp, dst) -> None:
	"""os.replace(tmp, dst) through _windows_retry; the temp file is removed when it fails."""
	try:
		_windows_retry(lambda: os.replace(tmp, dst), dst)
	except (OSError, TicketError):
		try:
			os.unlink(tmp)
		except OSError:
			pass
		raise


def read_text(path) -> str:
	"""Path(path).read_text(utf-8) through _windows_retry (a reader racing a replace)."""
	return _windows_retry(lambda: Path(path).read_text(encoding="utf-8"), path)


def steal_stale(lock: Path) -> None:
	"""Remove a stale lock. Only the holder of lock.steal may, and it re-checks the age under it: two processes that both
	read the same stale mtime can't then delete the fresh lock the first one just created."""
	guard = lock.with_name("lock.steal")
	try:
		fd = os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
	except FileExistsError:  # someone else is stealing; the caller retries. A guard left by a crash goes after LOCK_STALE too
		try:
			if time.time() - guard.stat().st_mtime > LOCK_STALE:
				guard.unlink()
		except FileNotFoundError:
			pass
		return
	try:
		if time.time() - lock.stat().st_mtime > LOCK_STALE:
			lock.unlink()
	except FileNotFoundError:
		pass
	finally:
		os.close(fd)
		guard.unlink(missing_ok=True)


def _events(p: Path) -> list[dict]:
	"""Parsed lines of one activity file, oldest first. The log only grows (or is renamed away by rotation), so a repeat call
	parses just the bytes appended since; a different inode or a shorter file = read it again. A half-written last line waits."""
	try:
		st = p.stat()
	except FileNotFoundError:
		return []
	ino, done, events = _LOG.get(str(p), (None, 0, []))
	if ino != st.st_ino or st.st_size < done:
		done, events = 0, []
	if st.st_size > done:
		with open(p, "rb") as f:
			f.seek(done)
			chunk = f.read(st.st_size - done)
		end = chunk.rfind(b"\n") + 1
		events = events + [e for e in (_jline(x) for x in chunk[:end].decode("utf-8", "replace").splitlines()) if e is not None]
		done += end
	_LOG[str(p)] = (st.st_ino, done, events)
	return events


def _read_from(p: Path, off: int, size: int) -> tuple[list, int]:
	with open(p, "rb") as f:
		f.seek(off)
		chunk = f.read(size - off)
	chunk = chunk[:chunk.rfind(b"\n") + 1]  # a half-written last line waits for the next call
	return [e for e in (_jline(x) for x in chunk.decode("utf-8", "replace").splitlines()) if e is not None], off + len(chunk)


def _jline(line: str) -> dict | None:
	try:
		e = json.loads(line)
	except json.JSONDecodeError:
		return None
	return e if isinstance(e, dict) else None


def _stamp(p: Path) -> tuple | None:
	try:
		st = p.stat()
	except FileNotFoundError:
		return None
	return (st.st_ino, st.st_mtime_ns, st.st_size)


def _peek_or_none(p: Path) -> tuple | None:
	try:
		return peek(p)
	except (FileNotFoundError, NotADirectoryError):
		return None


def linked_worktree(path: Path, look: Look | None = None) -> tuple[Path, Path] | None:
	"""(worktree root, main checkout root) when `path` is inside a linked git worktree (`git worktree add`: its .git is a FILE
	pointing at <main>/.git/worktrees/<name>, which has a `commondir`), else None (a normal checkout, a submodule, no git)."""
	look = look or Look(path)
	for d in (path, *path.parents):
		g = d / ".git"
		if look.is_dir(g):
			return None
		if look.is_file(g):
			m = re.match(r"gitdir:\s*(.+)", g.read_text(encoding="utf-8", errors="replace").strip())
			if not m:
				return None
			gd = Path(m[1].strip())
			gd = gd if gd.is_absolute() else d / gd
			cf = gd / "commondir"
			if not cf.is_file():
				return None  # a submodule: its own repo, nothing to share
			common = (gd / cf.read_text(encoding="utf-8").strip()).resolve()
			return (d, common.parent) if common.name == ".git" else None  # a bare repo has no main checkout
	return None
