"""Several boards behind one server. A board = one tickets folder (+ its unblockd.json).

Where boards come from (both may be used, both are rescanned on every call):
- UNBLOCKD_ROOT: folder(s) of projects, os.pathsep separated. Every <root>/tickets/ and
  <root>/<project>/tickets/ that has an unblockd.json is a board. Opt-in on purpose: a random
  "tickets" folder in some repo is not a board until you put the config there.
- TICKETS_DIR / UNBLOCKD_BOARDS: explicit tickets folders (os.pathsep separated), config optional, or database locations
  (`sqlite:///x.db#payments`, `postgres://u:p@host:5432/db#payments`, `mongodb://...#payments`; see connectors). A
  database board is listed even before it has a row: its row is created on first use, like a folder's config is optional.

A folder board's id is the config's "id", else its project folder's name; a database board's id is its #board. The first
board is the default.

Archive and delete (CORE-170): a board's state lives in the system database (us_board_state), keyed by its LOCATION (where_key:
the resolved folder, or the database location with the password hidden), never by its id (ids are slugs and get -2 on a clash).
No row = active. archived = listed, read-only (Store.archived: every write refused, reads fine). deleting = left out of all()
(every front door answers "no such board"), restorable until purge_after (24 h). After that the purger (start_purger: a daemon
thread of the web server and the HTTP MCP server; CLI `system purge` for cron) purges it, never a request: a folder under an
UNBLOCKD_ROOT is renamed under its board lock into <root>/.unblockd-trash/<id>-<stamp>/tickets (never deleted: it may be its own
git repo); a registered folder elsewhere is only unregistered; a registered database board is exported to a folder (export_db)
and dropped only when the export read back the same. A failed purge stays deleting and is tried again RETRY_S later. States
that can't be read (and no good read within STATE_TTL_S) = every board read-only, never "all active".
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from . import connectors as cn
from . import store as st
from . import system as sy
from .files import FileBackend, Look, each, peek, text


MOUNTINFO = Path("/proc/self/mountinfo")  # module attributes so tests can point them at fakes
DOCKERENV = Path("/.dockerenv")


def _mounts() -> list[tuple[str, str]] | None:
	"""[(mount point, root inside its source)] of this process, or None when not in a container (or not Linux).
	Only inside a container does "/" mean a filesystem that vanishes when the container is recreated."""
	if not (DOCKERENV.exists() or os.environ.get("container")):
		return None
	try:
		lines = MOUNTINFO.read_text(encoding="utf-8").splitlines()
	except OSError:
		return None
	esc = lambda s: re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)  # mountinfo writes a space as \040 
	return [(esc(f[4]), esc(f[3])) for f in (line.split(" - ")[0].split() for line in lines) if len(f) >= 5]


def volume_of(p: Path, mounts: list[tuple[str, str]]) -> tuple[str, str] | None:
	"""The mount (point, source root) that holds p, i.e. the longest mount point above it; None = only the container's own "/"."""
	s = p.as_posix()
	best = max((m for m in mounts if m[0] != "/" and (s == m[0] or s.startswith(m[0].rstrip("/") + "/"))), key=lambda m: len(m[0]), default=None)
	return best


UNDO_S = 24 * 3600  # a deleted board can be restored this long
TRASH = ".unblockd-trash"  # a dot folder: the scan skips it
RETRY_S = 60  # a purge that failed is tried again after this (per process)
STALE_S = 300  # a purging row not touched for this long was left by a process that died: taken again
TOUCH_S = 30  # a long export refreshes its claim this often
PURGE_EVERY_S = 300  # the purger thread's round
STATE_TTL_S = 30  # a failed state read may use the last good one this old
NOW = lambda: datetime.now(timezone.utc)  # noqa: E731 - tests replace it
NEEDS_SYSTEM = "archiving and deleting boards needs the system database (UNBLOCKD_SYSTEM_DB)"
STATES = ("active", "archived", "deleting")
_RETRY: dict[str, float] = {}  # location -> monotonic time a failed purge may run again


# Reuse of the folder scan (which projects have a board, their ids and real paths): every request lists the boards, and the scan is
# most of a small request's filesystem calls. 0 = scan on every call (CLI, MCP, tests); a server may set a few seconds. Never reused:
# the registered boards and the archive / delete states (read per listing), a board's own settings. Dropped by every change made through
# this object, and before "no board" is answered (get, needs), so a board added by another process is found at once.
DISCOVER_REUSE_S = 0.0
SLOW_CONFIG_MS = 0.4  # every unblockd.json took longer than this to read: slow storage (over() then reads boards side by side)
OVER = 8  # boards read side by side


def iso(d: datetime) -> str:
	return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def where_key(p, resolved: Path | None = None, look: Look | None = None) -> str:
	"""The key a board's state is stored under: its resolved folder (POSIX), or its database location with the password hidden.
	A folder inside a linked git worktree is keyed as the main checkout's same folder (like its runtime state, files.FileBackend.rt),
	so a CLI in a worktree sees the board's state too. resolved = p.resolve() when the caller has it already. The worktree check
	(a walk up the parents) is done once per folder per process (_KEYS): every listing keys every board. look = the listing's view of
	the disk: the parent folders boards share are asked about once."""
	if isinstance(p, str):
		return cn.describe(p)
	rp = resolved or Path(p).resolve()
	k = _KEYS.get(rp)
	if k is None:
		from .files import linked_worktree  # noqa: PLC0415 - looked up per call, so a test can count it
		wt = linked_worktree(rp, look)
		k = (wt[1] / rp.relative_to(wt[0]) if wt else rp).as_posix()
		if len(_KEYS) >= 4096:
			_KEYS.clear()
		_KEYS[rp] = k
	return k


_KEYS: dict = {}  # resolved folder -> where_key


def archived_msg(bid: str) -> str:
	return (f"board {bid} is archived: an admin of {bid} can unarchive it from the board menu "
	        f"(or: python -m unblockd.cli boards unarchive {bid})")


def deleted_msg(bid: str, purge_after: str) -> str:
	return (f"board {bid} is deleted: an admin of {bid} can restore it until {purge_after} "
	        f"(python -m unblockd.cli boards restore {bid}); after that its tickets go to the trash")


def _slug(s: str) -> str:
	s = re.sub(r"[^a-z0-9_-]+", "-", s.lower()).strip("-")
	return s[:40] or "board"


class Boards:
	def __init__(self, roots: list[str] | None = None, dirs: list[str] | None = None, legacy: list[str] | None = None,
	             system: sy.System | None = None):
		self.roots = [Path(r) for r in (roots or []) if r]
		self.dirs = [d if cn.is_db(d) else Path(d) for d in (dirs or []) if d]  # a Path, or a database location (str)
		self.legacy = legacy or []
		self.system = system  # the system database (CORE-34): its registered boards are listed after the scanned ones
		self._from_system: set[str] = set()  # ids the last listing took from it (register() reads it)
		self._found: tuple | None = None  # (time.monotonic() before the scan, _scan()'s list): DISCOVER_REUSE_S
		self._gen = 0  # forget() calls: a scan that started before one is not kept
		self._listed: frozenset = frozenset()  # the folders the last scan found: opening one never creates it
		self._slow = False  # were they on slow storage?
		self._good: tuple | None = None  # (last state map read, monotonic time): a failed read may use it for STATE_TTL_S

	def registered(self) -> list[tuple[str, object]]:
		"""[(id, location)] from the system database; [] when there is none, or it can't be read (said once on stderr: the
		scanned boards must keep working)."""
		return self._registered()[0]

	def _registered(self) -> tuple[list, str | None]:
		"""(registered(), the error that emptied it, or None)."""
		if self.system is None:
			return [], None
		try:
			return [(bid, loc if cn.is_db(loc) or isinstance(loc, sy.Broken) else Path(loc)) for bid, loc in self.system.locations()], None
		except Exception as e:  # noqa: BLE001 - a broken system database hides only the registered boards
			sy.warn_once(f"{self.system.where}: {e}; registered boards are not listed")
			return [], str(e)

	def forget(self) -> None:
		"""Scan again on the next listing (after this object changed what there is to find)."""
		self._gen += 1
		self._found = None

	def _scan(self, fresh: bool = False) -> list:
		"""[(location, its resolved path (a database location: itself), its unblockd.json's text or None)]."""
		had, gen, now = self._found, self._gen, time.monotonic()
		if had is not None and not fresh and now - had[0] < DISCOVER_REUSE_S:
			return had[1]
		found: list[tuple] = [(d, True) for d in self.dirs]  # (location, listed without an unblockd.json too)
		for r in self.roots:
			try:
				with os.scandir(r) as it:  # a folder's own type bits: no stat per project
					names = [e.name for e in it if not e.name.startswith(".") and e.is_dir()]
			except (FileNotFoundError, NotADirectoryError):
				continue
			found += [(c, False) for c in [r / "tickets"] + sorted(r / n / "tickets" for n in names)]
		ms = []

		def config(x: tuple) -> tuple[bool, str | None]:  # (is it a board?, its settings' text)
			p, bare = x
			t0 = time.perf_counter()
			try:
				return True, text(peek(p / st.CONFIG_FILE)[1])
			except OSError as e:
				if not isinstance(e, (FileNotFoundError, NotADirectoryError)) and (p / st.CONFIG_FILE).is_file():
					raise
				return bare and p.is_dir(), None
			finally:
				ms.append((time.perf_counter() - t0) * 1000)
		folders = [x for x in found if not isinstance(x[0], str)]
		got = dict(zip((p for p, _ in folders), each(config, folders)))
		self._slow = bool(ms) and min(ms) > SLOW_CONFIG_MS
		look = self._look()
		look.warm((p.absolute() for p, (ok, _) in got.items() if ok), parents=True)
		uniq, seen = [], set()
		for p, _ in found:
			if isinstance(p, str):
				k, cfg = p, None
			elif got[p][0]:
				k, cfg = look.resolve(p.absolute()), got[p][1]
			else:
				continue
			if k not in seen:
				seen.add(k)
				uniq.append((p, k, cfg))
		self._listed = frozenset(p for p, _, _ in uniq if not isinstance(p, str))
		if gen == self._gen:
			self._found = (now, uniq)
		return uniq

	def _look(self) -> Look:
		return Look(Path(os.sep), self._slow)

	def over(self, fn, boards: dict) -> list:
		"""[fn(board id) for each of `boards` {id: location}], in that order. On slow storage folder boards are read side by side (eight
		boards one after another took 1.5-7 s); database boards one by one in this thread (a connection belongs to its thread)."""
		side = [b for b, p in boards.items() if isinstance(p, Path)] if self._slow else []
		if len(side) < 2:
			return [fn(b) for b in boards]
		with ThreadPoolExecutor(min(OVER, len(side)), "unblockd-boards") as ex:
			jobs = {b: ex.submit(copy_context().run, fn, b) for b in side}  # the context: who is asking (access.ACTOR)
			return [jobs[b].result() if b in jobs else fn(b) for b in boards]

	def all(self) -> dict:
		"""id -> tickets folder (Path) or database location (str), in discovery order, deleted boards left out. Never connects
		to a board's database."""
		return self.listing()["boards"]

	def states(self) -> tuple[dict, str | None]:
		"""({location key: state row}, error). One query. A failed read uses the last good map if it is younger than STATE_TTL_S;
		else error = "can't read board states ...": the listing then makes every board read-only (fail closed: an archived board
		must not become writable, a deleted one must not come back writable, because the database hiccuped)."""
		if self.system is None:
			return {}, None
		try:
			m = self.system.board_states()
		except Exception as e:  # noqa: BLE001
			good = self._good
			if good is not None and time.monotonic() - good[1] < STATE_TTL_S:
				return good[0], None
			msg = f"can't read board states from the system database {self.system.where}: {e}"
			sy.warn_once(msg)
			# boards last known as deleted stay hidden until a read succeeds (every other board is read-only meanwhile)
			return ({k: v for k, v in good[0].items() if v["state"] != "archived"} if good is not None else {}), msg
		self._good = (m, time.monotonic())
		return m, None

	def listing(self, fresh: bool = False) -> dict:
		"""One consistent board list, a new dict per call (nothing shared between threads): {boards (as all()), order (every id,
		deleted ones too, in discovery order), registered (ids from the system database), archived {id: row}, deleting {id:
		(location, row)}, states {location key: row} (every row), keys {id: location key}, error (states unreadable), reg_error
		(the registered boards could not be read)}. Never
		purges. fresh = scan the folders now, whatever DISCOVER_REUSE_S. The state is ONE system query; location keys are computed only when some board is not active, from the paths
		the scan already resolved."""
		out, reg, res, reg_error = self._discover(fresh)
		states, err = self.states()
		archived, deleting, keys = {}, {}, {}
		if states:
			look = self._look()
			if self._slow:
				look.warm(d / ".git" for k in res.values() if k not in _KEYS for d in (k, *k.parents))
			for bid, p in out.items():
				if isinstance(p, sy.Broken):
					continue
				k = keys[bid] = where_key(p, res.get(bid), look)
				row = states.get(k)
				if row is None:
					continue
				row = {**row, "where": k}
				if row["state"] == "archived":
					archived[bid] = row
				else:
					deleting[bid] = (p, row)
		order = list(out)
		for bid in deleting:
			out.pop(bid)
		return {"boards": out, "order": order, "registered": reg, "archived": archived, "deleting": deleting, "states": states,
		        "keys": keys, "error": err, "reg_error": reg_error}

	@staticmethod
	def _due(row: dict) -> bool:
		now = NOW()
		if row["state"] == "purging":
			return row["changed"] <= iso(now - timedelta(seconds=STALE_S))
		return row["purge_after"] <= iso(now) and _RETRY.get(row["where"], 0) <= time.monotonic()

	def _discover(self, fresh: bool = False) -> tuple[dict, set, dict, str | None]:
		"""(id -> location, ids from the system database, id -> resolved folder, the registry's read error or None)."""
		out: dict = {}
		res: dict = {}
		for p, k, cfg in self._scan(fresh):
			bid = None
			if isinstance(p, str):
				try:
					bid = cn.split(p)[1]
				except st.TicketError:  # no #board: listed under a placeholder id, opening it says what is missing
					bid = "board"
			if cfg is not None:
				try:
					bid = json.loads(cfg).get("id")
				except (json.JSONDecodeError, AttributeError):
					bid = None
			bid = _slug(bid or k.parent.name)  # bid is always set for a database location
			base, n = bid, 2
			while bid in out:
				bid, n = f"{base}-{n}", n + 1
			out[bid] = p
			if not isinstance(p, str):
				res[bid] = k
		seen = {p if isinstance(p, str) else res[b] for b, p in out.items()}
		reg = set()
		regs, reg_error = self._registered()
		look = self._look()
		look.warm((p.absolute() for _, p in regs if isinstance(p, Path)), parents=True)
		for bid, p in regs:  # registered boards keep their id (a clash with a scanned board gets -2)
			k = look.resolve(p.absolute()) if isinstance(p, Path) else p
			if not isinstance(p, sy.Broken) and k in seen:
				continue  # already listed by scanning
			base, n = bid, 2
			while bid in out:
				bid, n = f"{base}-{n}", n + 1
			out[bid] = p
			reg.add(bid)
			if not isinstance(p, sy.Broken):
				seen.add(k)
				if not isinstance(p, str):
					res[bid] = k
		self._from_system = reg
		return out, reg, res, reg_error

	def get(self, board: str | None = None, L: dict | None = None) -> st.Store:
		if DISCOVER_REUSE_S:  # a board that came or went since the reused scan: look again before saying no
			L = L or self.listing()
			try:
				if L["boards"]:
					return self._get(board, L)
			except st.NotFound:
				pass
			L = self.listing(fresh=True)
		return self._get(board, L or self.listing())

	def _get(self, board: str | None, L: dict) -> st.Store:
		boards = L["boards"]
		if not boards:
			raise st.TicketError("no boards: set UNBLOCKD_ROOT to a folder of projects or TICKETS_DIR to a tickets folder")
		if board is None:
			bid = next(iter(boards))
			return self._open(bid, boards[bid], L)
		if board not in boards:
			raise st.NotFound(f"no board {board!r}. Boards: {', '.join(boards)}")
		return self._open(board, boards[board], L)

	def open(self, where, create: bool = True, bid: str | None = None) -> st.Store:
		"""The Store for one entry of all(): a folder or a database location. create=False: a database board must already exist
		(a registered board: a typo in its #board must say so, not quietly open a new empty board)."""
		if isinstance(where, sy.Broken):
			raise st.TicketError(str(where))
		if create or not cn.is_db(where):
			s = st.Store(where, self.legacy, backend=FileBackend(where, create=False) if where in self._listed else None)
		else:
			try:
				backend = cn.open_backend(where, create=False)
			except st.NotFound as e:
				raise st.TicketError(f"{e}: registered board {bid} points at a board that does not exist; fix its location or "
				                     f"`system remove-board {bid}`") from None
			s = st.Store(backend=backend, legacy_files=self.legacy)
		return s

	def _open(self, bid: str, where, L: dict | None = None) -> st.Store:
		"""open() for the board listed as bid: a registered one is never created by opening it. L = the listing it came from: an
		archived board's Store (or every Store, when the states can't be read) is read-only (Store.archived: every write refused)."""
		s = self.open(where, create=bid not in (L["registered"] if L is not None else self._from_system), bid=bid)
		if L is not None:
			if L["error"]:
				s.archived = f"{L['error']}: writes are refused until it can be read"
			elif bid in L["archived"]:
				s.archived = archived_msg(bid)
		return s

	def summary(self, deleting: bool = False) -> list[dict]:
		"""Every board with its counts and `state` (active / archived). deleting=True adds the deleted boards ({id, title, state,
		purge_after}): for callers that filter them to who may restore them (MCP list_boards)."""
		L = self.listing()
		every, reg = L["boards"], L["registered"]  # registered: the entries that came from the system database

		def row(bid: str) -> dict:
			extra = {"registered": True} if bid in reg else {}
			if bid in L["deleting"]:
				p, state = L["deleting"][bid]
				return {"id": bid, "title": self._title(bid, p, L), "state": "deleting", "purge_after": state["purge_after"], **extra}
			p = every[bid]
			extra["state"] = "archived" if bid in L["archived"] else "active"
			try:
				s = self._open(bid, p, L)
				ts = s.list()
				return {"id": bid, "title": s.config["title"], "path": cn.describe(str(p)), "tickets": len(ts),
				        "open": sum(t["status"] != "done" for t in ts),
				        "ready": sum(t["effective_status"] == "todo" for t in ts), **extra}
			except st.TicketError as e:  # a broken config shouldn't hide the other boards
				return {"id": bid, "title": bid, "path": "" if isinstance(p, sy.Broken) else cn.describe(str(p)), "error": str(e), **extra}
		return self.over(row, {b: every[b] if b in every else L["deleting"][b][0] for b in L["order"] if deleting or b in every})

	def needs(self, board: str | None = None) -> list[dict]:
		"""What waits on a person, per board: [{id, title, items}] (Store.needs), boards with items only. board = just that one
		(unknown -> NotFound); None = every board, and a broken config hides only its own board. An archived board is read-only:
		nothing on it can be answered, so it has no items. GET /api/needs and MCP needs_you."""
		L = self.listing()
		if board is not None and board not in L["boards"] and DISCOVER_REUSE_S:
			L = self.listing(fresh=True)
		boards = L["boards"]
		if board is not None and board not in boards:
			raise st.NotFound(f"no board {board!r}. Boards: {', '.join(boards)}")

		def one(bid: str) -> dict | None:
			try:
				s = self._open(bid, boards[bid], L)
				items = s.needs()
			except st.TicketError:
				if board is not None:
					raise
				return None
			gated = s.gated()  # claim_gate: ready tickets nobody marked go yet (CORE-90)
			return {"id": bid, "title": s.config["title"], "items": items, **({"gated": gated} if gated else {})} if items or gated else None
		return [x for x in self.over(one, {b: p for b, p in boards.items() if board in (None, b) and b not in L["archived"]}) if x]

	def databases(self) -> list:
		"""Every database URL boards live in (UNBLOCKD_BOARDS / TICKETS_DIR entries, registered boards, connectors), each once,
		for `db status` / `db upgrade`. A connector that can't be read is listed as (name, error)."""
		urls, out = [], []
		def add(u):
			if u not in urls:
				urls.append(u)
		for d in self.dirs:
			if isinstance(d, str):
				try:
					add(cn.split(d)[0])
				except st.TicketError:
					pass
		known = self.system is not None and self.system.exists()
		for _, loc in self.registered() if known else ():
			if isinstance(loc, str) and not isinstance(loc, sy.Broken) and cn.is_db(loc):
				add(cn.split(loc)[0])
		if known:
			for c in self.system.connectors():
				try:
					add(self.system.connector_url(c["name"]))
				except st.TicketError as e:
					out.append((c["name"], str(e)))
		return urls + out

	def register(self, board_id: str, location: str = "", connector: str | None = None, title: str = "") -> dict:
		"""Add a board to the system database (CORE-34): refused when the id is already in the board list."""
		if self.system is None:
			raise st.TicketError("no system database")
		L = self.listing(fresh=True)
		if board_id in L["order"] and board_id not in L["registered"]:
			raise st.TicketError(f"board {board_id} is already listed (found by scanning): pick another id")
		got = self.system.add_board(board_id, location, connector, title)
		self.forget()
		where = dict(self.registered()).get(board_id)  # a database board is created HERE, on purpose, never later by opening it
		if where is not None and not isinstance(where, sy.Broken):
			try:
				self.system.clear_board_state(where_key(where))  # a new registration starts active, whatever its location was before
			except BaseException:
				self.system.remove_board(board_id)  # a board being moved to the trash there right now: register nothing
				raise
		try:
			s = self.open(where)
			got["tickets"] = len(s._board())
			if getattr(s.backend, "created", False):
				got["new"] = True
				got["hint"] = "a new empty board was created there; if you meant an existing one, check the #board name"
		except st.TicketError as e:
			got["warnings"] = [f"registered, but it can't be opened yet: {e}"]
		return got

	def create(self, board_id: str, title: str = "", root: str | None = None) -> dict:
		"""New board under a root (default the first): <root>/<id>/tickets/unblockd.json. In a container, a root that is not on a mounted
		volume is refused: the board would live in the container's own filesystem and vanish when it is recreated. The reply adds
		`path` and, in a container, `host_path` (the folder on the mounted source, best effort)."""
		if not self.roots:
			raise st.TicketError("this server has no folder for new boards: restart it with UNBLOCKD_ROOT=<a folder> "
			                     "(each new board goes in <folder>/<id>/tickets)")
		if not st.NAME_RE.match(board_id or ""):
			raise st.TicketError(f"bad board id {board_id!r}: lowercase a-z, 0-9, - _ (max 40)")
		if root:
			hits = [r for r in self.roots if r.as_posix().rstrip("/") == str(root).replace("\\", "/").rstrip("/")]
			if not hits:
				raise st.TicketError(f"root {root!r} is not one of the server's UNBLOCKD_ROOT folders: {', '.join(r.as_posix() for r in self.roots)}")
			base = hits[0]
		else:
			base = self.roots[0]
		mounts = _mounts()
		vol = None
		if mounts is not None:
			vol = volume_of(base.absolute(), mounts)
			if vol is None:
				ok = [r.as_posix() for r in self.roots if volume_of(r.absolute(), mounts)]
				raise st.TicketError(f"{base.as_posix()} is inside the container, not on a mounted volume: a board created there vanishes when "
				                     "the container is recreated. " + (f"Pass root= one of the mounted roots: {', '.join(ok)}" if ok else
				                     "Mount a host folder (compose `volumes: - <host folder>:/projects`) and set UNBLOCKD_ROOT to it"))
		if board_id in self.taken():
			raise st.TicketError(f"board {board_id} already exists")
		d = base / board_id / "tickets"
		if (d / st.CONFIG_FILE).exists():
			raise st.TicketError(f"{d / st.CONFIG_FILE} already exists")
		if self.system is not None:  # a state row left at this location (an earlier board's) must not hide or trash the new one
			try:
				self.system.clear_board_state(where_key(d))
			except st.TicketError:
				raise  # being moved to the trash right now
			except Exception as e:  # noqa: BLE001
				raise st.TicketError(f"can't clear the old state of {d.as_posix()} in the system database ({e}): try again") from None
		d.mkdir(parents=True, exist_ok=True)
		cfg = {"id": board_id, "title": (title or board_id).strip()[:80]}
		(d / st.CONFIG_FILE).write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8", newline="\n")
		self.forget()
		out = {**next(b for b in self.summary() if b["id"] == board_id), "path": d.as_posix(),
		       "agents_md": agents_md(board_id, d.as_posix()),
		       "agents_md_hint": "paste agents_md into the project's CLAUDE.md / AGENTS.md (or run `python -m unblockd.cli --dir <path> agents-md --write CLAUDE.md`) so every agent session claims, heartbeats and completes"}
		if vol:
			rel = d.absolute().as_posix()[len(vol[0].rstrip("/")):]
			out["host_path"] = vol[1].rstrip("/") + rel  # where the mount's source has it (on Docker Desktop a /run/desktop/... style path)
		return out

	# ---------- archive and delete (CORE-170) ----------
	def taken(self) -> set:
		"""Every id in use, deleted boards too (a new board must not take a deleted one's id: its members would go)."""
		return set(self.listing(fresh=True)["order"])

	def _title(self, bid: str, p, L: dict | None = None) -> str:
		try:
			return self._open(bid, p, L).config["title"]
		except st.TicketError:
			return bid

	def _env_listed(self, p) -> bool:
		"""Listed by TICKETS_DIR / UNBLOCKD_BOARDS: it would be listed again at the next start, so it can't be deleted."""
		if isinstance(p, str):
			return p in self.dirs
		rp = p.resolve()
		return any(not isinstance(d, str) and d.resolve() == rp for d in self.dirs)

	def _root_of(self, p) -> Path | None:
		"""The UNBLOCKD_ROOT (resolved) a folder board really sits in (<root>/tickets or <root>/<project>/tickets), else None."""
		if isinstance(p, str):
			return None
		rp = p.resolve()
		for r in self.roots:
			rr = r.resolve()
			if rp.parent == rr or rp.parent.parent == rr:
				return rr
		return None

	def _registered_id(self, p) -> str | None:
		key = where_key(p)
		return next((rid for rid, loc in self.registered() if not isinstance(loc, sy.Broken) and where_key(loc) == key), None)

	def trash_dir(self) -> Path | None:
		"""Where a deleted database board's export goes: UNBLOCKD_TRASH, else <SQLite system database folder>/trash. None = no
		safe place (a Postgres system database without UNBLOCKD_TRASH): deleting a database board is then refused."""
		v = os.environ.get("UNBLOCKD_TRASH")
		if v:
			return Path(v).expanduser().absolute()
		url = self.system.url if self.system is not None else ""
		return Path(url[len("sqlite:///"):]).parent / "trash" if url.startswith("sqlite:///") else None

	def _in_system_file(self, p: str) -> bool:
		"""A SQLite database board stored in the very file of a SQLite system database."""
		url, sysurl = cn.split(p)[0], self.system.url if self.system is not None else ""
		if not (url.startswith("sqlite:///") and sysurl.startswith("sqlite:///")):
			return False
		from urllib.parse import unquote  # noqa: PLC0415
		f = lambda u: os.path.normcase(str(Path(unquote(u[len("sqlite:///"):].split("?")[0])).resolve()))  # noqa: E731
		return f(url) == f(sysurl)

	def _plan(self, bid: str, p) -> dict:
		"""What purging this board will do: {trash: folder} or {unregister, note}. Raises (how to fix) when a purge could never
		succeed, so the delete is refused up front instead of failing 24 h later."""
		if self._env_listed(p):
			raise st.TicketError(f"board {bid} comes from TICKETS_DIR / UNBLOCKD_BOARDS: remove it from that list and restart the server")
		if isinstance(p, str):
			if self._registered_id(p) is None:
				raise st.TicketError(f"board {bid} comes from TICKETS_DIR / UNBLOCKD_BOARDS: remove it from that list and restart the server")
			if self._in_system_file(p):  # its drop holds the file's write lock while the purge must write its claim there
				raise st.TicketError(f"board {bid} lives in the system database's own file: move it to another database with `python -m "
				                     "unblockd.cli migrate` first, or archive it")
			t = self.trash_dir()
			if t is None:
				raise st.TicketError(f"deleting database board {bid} needs a folder for its export: set UNBLOCKD_TRASH to a folder the server "
				                     "keeps (a SQLite system database uses the trash folder next to it), then delete it again")
			mounts = _mounts()
			if mounts is not None and volume_of(t, mounts) is None:
				raise st.TicketError(f"{t.as_posix()} is inside the container, not on a mounted volume: board {bid}'s export would vanish when "
				                     "the container is recreated. Set UNBLOCKD_TRASH to a folder on a mounted volume")
			return {"trash": t.as_posix()}
		a = Path(os.path.abspath(p))
		if a.is_symlink() or getattr(a, "is_junction", lambda: False)():
			raise st.TicketError(f"board {bid}'s tickets folder {a.as_posix()} is a link: unblockd moves only real folders to the trash. "
			                     "Archive the board instead, or remove the link by hand")
		root = self._root_of(p)
		if root is not None:
			try:
				same = os.stat(p.resolve()).st_dev == os.stat(root).st_dev
			except OSError as e:
				raise st.TicketError(f"board {bid}: can't read {p.as_posix()} ({e.strerror or e})") from None
			if not same:
				raise st.TicketError(f"board {bid}'s tickets folder is on another disk or mount than {root.as_posix()}, so it can't be moved "
				                     f"into {TRASH} there: archive the board instead")
			return {"trash": (root / TRASH).as_posix()}
		if self._registered_id(p) is not None:
			return {"unregister": True, "note": f"only unregistered: the folder {p.as_posix()} stays where it is"}
		raise st.TicketError(f"board {bid} is not inside an UNBLOCKD_ROOT folder (its real path is {p.resolve().as_posix()}) and not "
		                     "registered, so there is nowhere to move it: archive it instead")

	def set_state(self, bid: str, state: str, by: str = "") -> dict:
		"""archived <-> active, active | archived -> deleting (restorable until purge_after = now + 24 h), deleting -> active
		(restore: members kept). deleting -> archived is refused (restore first). The same state again = no change. A worker-shaped
		`by` (an agent profile's name) is refused: a person's action. Who may: the caller's check (web: board.archive /
		board.delete; the local CLI is trusted). -> {id, state, purge_after?, trash? | unregister?, note?}"""
		if state not in STATES:
			raise st.TicketError(f"state must be one of {', '.join(STATES)}")
		if self.system is None:
			raise st.TicketError(NEEDS_SYSTEM)
		L = self.listing(fresh=True)
		if L["error"]:
			raise st.TicketError(L["error"])
		if bid in L["deleting"]:
			p, row = L["deleting"][bid]
			cur = "deleting"
		elif bid in L["boards"]:
			p = L["boards"][bid]
			row = L["archived"].get(bid)
			cur = row["state"] if row else "active"
		else:
			raise st.NotFound(f"no board {bid!r}. Boards: {', '.join(L['boards'])}")
		if isinstance(p, sy.Broken):
			raise st.TicketError(f"board {bid} can't be opened ({p}): fix it, or unregister it with `system remove-board {bid}`")
		if row is not None and row["state"] == "purging":
			raise st.TicketError(f"board {bid} is being moved to the trash right now: try again in a minute")
		who = str(by or "").strip()
		if who:
			try:
				worker = self._open(bid, p).profile_of(who)
			except st.TicketError:
				worker = None
			if worker:
				raise st.TicketError(f"archiving and deleting a board is a person's action, and {who!r} is a worker: ask a person")
		if cur == state:
			plan = {}
			if cur == "deleting":
				try:
					plan = self._plan(bid, p)
				except st.TicketError:  # it can no longer be carried out: the purge will say so; the state stays as it is
					pass
			return {"id": bid, "state": cur, **({"purge_after": row["purge_after"], **plan} if cur == "deleting" else {})}
		if cur == "deleting" and state == "archived":
			raise st.TicketError(f"board {bid} is deleted: restore it first (state active), then archive it")
		plan = self._plan(bid, p) if state == "deleting" else {}
		now = NOW()
		after = iso(now + timedelta(seconds=UNDO_S)) if state == "deleting" else ""
		action = {"archived": "board.archive", "deleting": "board.delete"}.get(state) or ("board.restore" if cur == "deleting" else "board.unarchive")
		key = L["keys"].get(bid) or where_key(p)
		try:
			self.system.set_board_state(key, bid, state, iso(now), who, after, action, expect=cur)
		except st.TicketError:
			raise
		except Exception as e:  # noqa: BLE001 - the database refused: say so, change nothing
			raise st.TicketError(f"the system database {self.system.where} refused the change ({type(e).__name__}): try again") from None
		_RETRY.pop(key, None)
		self.forget()
		return {"id": bid, "state": state, **({"purge_after": after, **plan} if state == "deleting" else {})}

	def unregister(self, bid: str) -> dict:
		"""`system remove-board`: the registration, its members and any archived / deleted state of its location go."""
		if self.system is None:
			raise st.TicketError("no system database")
		loc = dict(self.registered()).get(bid)
		if loc is not None and not isinstance(loc, sy.Broken):
			self.system.clear_board_state(where_key(loc))
		self.forget()
		return self.system.remove_board(bid)

	def purge(self, bid: str, p, row: dict, force: bool = False) -> dict | None:
		"""Purge one deleted board if this process wins the claim (one conditional UPDATE in the system database): None when
		another process has it (or it is not due). force = skip the wait (CLI `system purge --now ID --yes`). A failure puts it back
		to deleting (restorable, tried again after RETRY_S), logged once; nothing is half-deleted: a folder is moved in one rename
		under its board lock, a database board is dropped only after its export was read back and the board did not change
		meanwhile. p None = a state row no board list has any more. -> {id, trash | unregistered, ...} or {id, error}."""
		now = NOW()
		where = row["where"]
		due = "9999-12-31T23:59:59Z" if force else iso(now)
		token = uuid.uuid4().hex  # this purge's claim: every step checks the row still carries it
		try:
			if not self.system.claim_purge(where, iso(now), due, iso(now - timedelta(seconds=STALE_S)), token):
				return None
		except Exception as e:  # noqa: BLE001 - can't claim = can't purge
			sy.warn_once(f"{self.system.where}: can't claim board {bid} for purging: {e}")
			return None
		last = [time.monotonic()]

		def touch(final: bool = False):
			"""Keep the claim fresh during a long export (so it is never taken again while it runs) and make sure it is still
			ours; final = always ask (right before the rename or the drop, under the board lock). Lost = raise, change nothing."""
			if final or time.monotonic() - last[0] >= TOUCH_S:
				last[0] = time.monotonic()
				if not self.system.touch_purge(where, iso(NOW()), token):
					raise _Lost(f"board {bid}: its purge was taken over or the board was restored meanwhile; nothing was moved")
		try:
			done = self._dispose(bid, p, where, NOW().strftime("%Y%m%dT%H%M%SZ"), touch)
		except _Lost as e:
			return {"id": bid, "error": str(e)}  # the row belongs to someone else now: leave it alone
		except Exception as e:  # noqa: BLE001 - the board stays deleting, whole
			msg = str(e) or type(e).__name__
			_RETRY[where] = time.monotonic() + RETRY_S
			try:
				self.system.purge_failed(where, msg, token)
			except Exception:  # noqa: BLE001 - a purging row left behind is taken again after STALE_S
				pass
			sy.warn_once(f"board {bid}: moving it to the trash failed ({msg}); it stays deleted (restorable) and is tried again later")
			return {"id": bid, "error": msg}
		reg = done.pop("_registered", None)
		self.forget()
		try:
			# Members are stored per board id, so they can't be told apart from those of a board that took the id meanwhile.
			# A board purged from its place: its id's members go (fail closed; a new board under that id is said in the log).
			# A row no listing had (p None): the id may belong to a live board now, whose members stay.
			L = self.listing()
			live = {b for b, k in L["keys"].items() if k != where} | {b for b in L["order"] if b not in L["keys"] and b != reg}
			keep = p is None and bid in live
			if not self.system.purge_done(where, bid, iso(NOW()), token, reg, json.dumps(done, ensure_ascii=False), keep_members=keep):
				sy.warn_once(f"board {bid}: moved to the trash, but its state row changed meanwhile; its members were kept")
			elif p is not None and bid in live:
				sy.warn_once(f"board {bid}: moved to the trash; another board is listed as {bid} now and the members of {bid} were "
				             "removed with it: add that board's members again")
		except Exception as e:  # noqa: BLE001 - moved, but the row stays purging: taken again after STALE_S, which finds it gone
			sy.warn_once(f"board {bid}: moved to the trash, but the system database refused the bookkeeping ({e}); it is finished later")
		_RETRY.pop(where, None)
		return {"id": bid, **done}

	def _dispose(self, bid: str, p, where: str, stamp: str, touch) -> dict:
		"""Move the board out of unblockd. Raises (changing nothing) when it can't."""
		if p is None:  # no board list has this location any more: finished only when it is really gone
			if cn.is_db(where):
				try:
					cn.open_backend(where, create=False)
				except st.NotFound:
					return {"note": "its location was already gone"}
				except Exception as e:  # noqa: BLE001 - can't tell (a hidden password, the database down): leave the row
					raise st.TicketError(f"{where} is no longer registered and can't be checked ({e}): register it again, then restore "
					                     "or delete the board again") from None
				raise st.TicketError(f"{where} is no longer registered: register it again, then restore or delete the board again")
			if Path(where).exists():
				raise st.TicketError(f"{where} is no longer listed as a board (its unblockd.json or its root is gone): put it back, then "
				                     "restore or delete the board again")
			return {"note": "its location was already gone"}
		reg = self._registered_id(p)
		if isinstance(p, str):  # a database board: export, read it back, then drop
			self._plan(bid, p)
			try:
				src = cn.open_backend(p, create=False)
			except st.NotFound:
				return {"_registered": reg, "unregistered": True, "note": "its database board was already gone"}
			base = self.trash_dir() / f"{bid}-{stamp}"
			if base.exists():
				raise st.TicketError(f"{base.as_posix()} already exists: try again in a second")
			try:
				v0 = export_db(src, base, touch)
				touch()
				with src.lock():
					if _fingerprint(src, touch) != v0:
						raise st.TicketError("the board changed while it was exported: tried again later")
					touch(final=True)  # still ours, under the board lock, right before anything goes
					src.drop()
			except BaseException:
				shutil.rmtree(base, ignore_errors=True)  # only the copy made above; the board is untouched
				raise
			return {"_registered": reg, "trash": (base / "tickets").as_posix(), "unregistered": True}
		root = self._root_of(p)
		if root is None:
			self._plan(bid, p)  # says why when it is neither under a root nor registered
			return {"_registered": reg, "unregistered": True, "folder": p.as_posix(), "note": "the folder stays where it is"}
		src = p.resolve()
		if not src.exists():
			return {"_registered": reg, "trash": None, "note": "the tickets folder was already gone"}
		trash = root / TRASH
		trash.mkdir(exist_ok=True)
		if not (trash / ".gitignore").is_file():  # a root inside a git working tree: `git add -A` never picks the trash up
			(trash / ".gitignore").write_text("*\n", encoding="utf-8")
		dst = trash / f"{bid}-{stamp}" / "tickets"
		if dst.exists():
			raise st.TicketError(f"{dst.as_posix()} already exists: try again in a second")
		dst.parent.mkdir(parents=True, exist_ok=True)
		try:
			_rename_locked(src, dst, lambda: touch(final=True))
		except BaseException:
			try:
				dst.parent.rmdir()
			except OSError:
				pass
			raise
		return {"_registered": reg, "trash": dst.as_posix()}

	def purge_due(self, only: str | None = None, force: bool = False) -> list[dict]:
		"""Purge every deleted board that is due (the server's purger thread, CLI `system purge`). only = that deleted board;
		force = without waiting for its 24 h (--now). -> what each purge did, then the boards still deleted."""
		if self.system is None:
			raise st.TicketError(NEEDS_SYSTEM)
		L = self.listing(fresh=True)
		if L["error"]:
			raise st.TicketError(L["error"])
		out = []
		if only is not None:
			if only not in L["deleting"]:
				raise st.NotFound(f"no deleted board {only!r}" + (f" (deleted boards: {', '.join(L['deleting'])})" if L["deleting"] else ""))
			p, row = L["deleting"][only]
			got = self.purge(only, p, row, force=force) if force or self._due(row) else {"id": only, "state": "deleting", "purge_after": row["purge_after"]}
			out.append(got or {"id": only, "error": "another process is purging it right now"})
		else:
			located = {row["where"]: (bid, p) for bid, (p, row) in L["deleting"].items()}
			for where, row in L["states"].items():
				if row["state"] == "archived":
					continue
				row = {**row, "where": where}
				if not self._due(row):
					continue
				bid, p = located.get(where, (row["board"], None))
				if p is None and L["reg_error"]:  # the registry can't be read: an unlisted row may be a registered board
					continue
				got = self.purge(bid, p, row)
				if got is not None:
					out.append(got)
		seen = {g["id"] for g in out}
		left = [{"id": b, "state": "deleting", "purge_after": r["purge_after"], **({"error": r["error"]} if r.get("error") else {})}
		        for b, (_, r) in self.listing()["deleting"].items() if b not in seen]
		return out + left


class _Lost(st.TicketError):
	"""This process's purge claim is no longer in the row."""


def _rename_locked(src: Path, dst: Path, check=lambda: None) -> None:
	"""os.rename(src, dst) while holding the board's lock file (files.FileBackend.lock's rules: exclusive create, a stale one
	stolen, BUSY_S wait), so a writer that opened the board earlier can't write while it moves. The lock is closed before the
	rename (Windows can't move a folder with a file open in it) and removed after, wherever it ended up. check() runs while
	the lock is held, right before the rename (the purge claim is still ours); raising there moves nothing."""
	from .files import BUSY_S, LOCK_STALE, FileBackend, steal_stale  # noqa: PLC0415
	lock = FileBackend(src).runtime() / "lock"
	deadline = time.monotonic() + BUSY_S
	while True:
		try:
			os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
			break
		except PermissionError:  # Windows: a delete still pending
			if time.monotonic() > deadline:
				raise st.TicketError(f"can't create {lock} (permission denied for 10 s)") from None
			time.sleep(0.01)
		except FileExistsError:
			try:
				if time.time() - lock.stat().st_mtime > LOCK_STALE:
					steal_stale(lock)
			except FileNotFoundError:
				continue
			if time.monotonic() > deadline:
				raise st.TicketError("the board is busy (another write holds its lock): tried again later") from None
			time.sleep(0.05)
	try:
		check()
		try:
			os.rename(src, dst)  # one rename: all of it moves, or nothing does (Windows: a file open there = PermissionError)
		except OSError as e:
			why = "a file in use?" if isinstance(e, PermissionError) else "different disk?"
			raise st.TicketError(f"can't move {src.as_posix()} into the trash ({why}): {e.strerror or e}") from None
	except BaseException:
		lock.unlink(missing_ok=True)
		raise
	try:
		moved = dst / lock.relative_to(src)
	except ValueError:  # the lock lives outside the folder (a linked git worktree keeps it in the main checkout)
		moved = lock
	moved.unlink(missing_ok=True)


def export_db(src, base: Path, touch=lambda: None):
	"""Copy a database board, everything it has, into a folder (the purge of a deleted database board): <base>/tickets = the
	board as a files board (settings, tickets as stored, attachments, images), <base>/tickets/.unblockd/activity.jsonl = the
	WHOLE history (not capped), <base>/tickets/.unblockd/<name>.json = every runtime document, and the board's docs and
	architecture notes at their repo paths beside tickets/ (docs/...). Everything is read back and compared; any difference
	raises (the board is then left as it was). -> _fingerprint(src) of what was copied (the caller compares it again under the
	board lock before it drops anything)."""
	from .files import FileBackend  # noqa: PLC0415
	if base.exists():
		raise st.TicketError(f"{base.as_posix()} already exists: try again in a second")
	v0 = _fingerprint(src, touch)
	tdir = base / "tickets"
	fb = FileBackend(tdir)
	cfg = src.read_config()[0]
	if cfg is not None:
		fb.write_config(cfg)
	repo = (cfg or {}).get("media") == "repo"
	tickets = src.tickets()
	ids = sorted(tickets)
	files, imgs = {}, {}
	for i in ids:
		fb.write(tickets[i])
		for f in src.list_attachments(i):
			files[(i, f["name"])] = d = src.get_attachment(i, f["name"])
			fb.put_attachment(i, f["name"], d)
		for m in src.media_list(i, repo=repo):
			imgs[(i, m["name"])] = d = src.media_get(i, m["name"], repo=repo)
			fb.media_put(i, m["name"], d, repo=repo)
		touch()
	rt = fb.runtime()
	events = list(src.events_newest_first())[::-1]
	with open(rt / "activity.jsonl", "w", encoding="utf-8", newline="\n") as f:
		for e in events:
			f.write(json.dumps(e, ensure_ascii=False) + "\n")
	touch()
	docs = {n: src.get_doc(n) for n in getattr(src, "doc_names", lambda: [])()}
	for n, d in docs.items():
		if not re.match(r"^[A-Za-z0-9_.-]{1,100}$", n) or n in ("claims", "lock"):
			raise st.TicketError(f"can't export runtime document {n!r}: unexpected name")
		(rt / f"{n}.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
	paths = sorted(src.repo_list())
	data = src.repo_read(paths) if paths else {}
	if sorted(data) != paths:
		raise st.TicketError(f"read {len(data)} of the board's {len(paths)} docs and architecture notes")
	for path, d in data.items():
		rel = PurePosixPath(path)
		if rel.is_absolute() or not rel.parts or ".." in rel.parts or ":" in rel.parts[0]:
			raise st.TicketError(f"can't export the board's file {path!r}: not a plain repo path")
		out = base.joinpath(*rel.parts)  # a doc under tickets/ lands inside the exported board, beside its tickets
		if out.exists() and (not out.is_file() or out.read_bytes() != d):
			raise st.TicketError(f"can't export the board's file {path!r}: the exported board already has a different {path}")
		out.parent.mkdir(parents=True, exist_ok=True)
		out.write_bytes(d)
		touch()
	# read everything back
	back = FileBackend(tdir)
	bad = [] if sorted(back.tickets()) == ids else ["(ticket list differs)"]
	got = back.tickets()
	bad += [i for i in ids if got.get(i) != tickets[i]]
	bad += [f"{i}/{n}" for (i, n), d in files.items() if back.get_attachment(i, n) != d]
	bad += [f"{i}/media/{n}" for (i, n), d in imgs.items() if back.media_get(i, n, repo=repo) != d]
	if (rt / "activity.jsonl").read_text(encoding="utf-8").count("\n") != len(events):
		bad.append("(history)")
	bad += [f"doc {n}" for n, d in docs.items() if json.loads((rt / f"{n}.json").read_text(encoding="utf-8")) != d]
	bad += [p for p, d in data.items() if base.joinpath(*PurePosixPath(p).parts).read_bytes() != d]
	if cfg is not None and back.read_config()[0] != cfg:
		bad.append("(settings)")
	if bad:
		raise st.TicketError(f"the export to {base.as_posix()} differs for {', '.join(map(str, bad[:10]))}")
	return v0


def _fingerprint(src, touch=lambda: None) -> tuple:
	"""What a board holds, to see whether it changed while it was exported: settings, tickets, attachments (name + content
	hash), image names, docs and architecture notes (repo versions), runtime documents, the number of history events."""
	cfg = src.read_config()[0]
	repo = (cfg or {}).get("media") == "repo"
	ts = src.tickets()
	files, imgs = {}, {}
	for i in ts:
		files[i] = sorted((f["name"], hashlib.sha256(src.get_attachment(i, f["name"])).hexdigest()) for f in src.list_attachments(i))
		imgs[i] = sorted(m["name"] for m in src.media_list(i, repo=repo))
		touch()
	return (cfg, ts, files, imgs, src.repo_list(), {n: src.get_doc(n) for n in getattr(src, "doc_names", lambda: [])()},
	        sum(1 for _ in src.events_newest_first()))


def start_purger(boards) -> threading.Thread | None:
	"""The purger (web.main, the HTTP MCP server): a daemon thread that purges due deleted boards at start (a server that was
	down at the deadline purges then) and every PURGE_EVERY_S after. Never inside a request. None without a system database."""
	if boards.system is None:
		return None

	def run():
		while True:
			try:
				for got in boards.purge_due():
					if "trash" in got or "unregistered" in got or "note" in got:
						print(f"purge: board {got['id']} moved out of unblockd: {got.get('trash') or got.get('note') or 'unregistered'}", flush=True)
			except Exception as e:  # noqa: BLE001 - tried again next round
				sy.warn_once(f"purge: {e}")
			time.sleep(PURGE_EVERY_S)
	t = threading.Thread(target=run, daemon=True, name="unblockd-purge")
	t.start()
	return t


def state_for(location) -> dict | None:
	"""The state row of one board location ({board, state, purge_after, ...}), None = active (or no system database yet): the
	local CLI asks this before every command. Read-only and quick (system.peek_states: no upgrade, a short timeout); states
	that can't be read raise TicketError (the CLI then refuses writes)."""
	states = sy.peek_states(sy.env("UNBLOCKD_SYSTEM_DB"))
	if not states:
		return None
	return states.get(where_key(location if cn.is_db(location) else Path(location)))


AGENTS_MD_START = "<!-- unblockd:agents-md start -->"
AGENTS_MD_END = "<!-- unblockd:agents-md end -->"
# The tools named here are WORK_LOOP.md's own steps (tests/test_agents_md.py fails when one is not in WORK_LOOP.md or the MCP tool set):
# this block is the short pointer every session reads (CLAUDE.md / AGENTS.md), the protocol stays in unblockd://work-loop.
NL, LF, CRLF = chr(10), bytes([10]), bytes([13, 10])
AGENTS_MD_TOOLS = ("claim_next", "claim_ticket", "heartbeat", "complete", "ask_human", "release")


def agents_md(board: str, location: str = "tickets") -> str:
	"""The <= 15-line block for a project's CLAUDE.md / AGENTS.md (AI-55): which board, claim -> heartbeat -> complete / ask_human,
	the CLI form for agents without MCP. `location` = the --dir the CLI takes (folder or database URL + #board, password hidden)."""
	loc = cn.describe(location) if cn.is_db(location) else location
	cli = f"python -m unblockd.cli --dir {loc}"
	return NL.join((
		AGENTS_MD_START,
		f"## Tickets: unblockd board `{board}`",
		"Work on this repo is tracked as tickets. Follow the worker protocol (MCP prompt `work_loop`, resource unblockd://work-loop); in short:",
		"1. Claim before you start: `claim_next(agent=<profile>-<n>)` or `claim_ticket(id, agent)`. Never build on a ticket you did not claim.",
		"2. Read the ticket, ALL its notes and its `context` first; `done_when` is the bar for done.",
		"3. `heartbeat(id, agent, note)` at least every 5 minutes: a silent claim expires and the ticket goes back to todo.",
		"4. Finish with `complete(id, agent, summary, files, refs)`: cause -> fix -> tests; NOT verified: ... Never move a ticket to done with update.",
		"5. A decision only a human can make: `ask_human(id, agent, question)`. Can't finish: `release(id, agent, reason)`.",
		f"Without MCP: `{cli} claim --agent NAME [--id ID]`, `heartbeat ID --agent NAME --note ...`,",
		"`complete ID --agent NAME --summary ... --file PATH --ref PR`, `ask ID --agent NAME --question ...` (other machine: set UNBLOCKD_URL).",
		AGENTS_MD_END,
	)) + NL


def write_agents_md(path: str | Path, block: str) -> dict:
	"""Append `block` to a CLAUDE.md / AGENTS.md. Refused when the start marker is already there; every existing byte stays as it was
	(only bytes are appended, matching the file's CRLF line endings when it uses them). A missing file is created."""
	p = Path(path)
	old = p.read_bytes() if p.exists() else b""
	if AGENTS_MD_START.encode() in old:
		raise st.TicketError(f"{p.as_posix()} already has the unblockd block (between {AGENTS_MD_START} and {AGENTS_MD_END}): edit or delete it there, then run again")
	nl = CRLF if CRLF in old else LF
	add = block.encode("utf-8").replace(LF, nl)
	if old:
		add = (b"" if old.endswith(LF) else nl) + nl + add
	with open(p, "ab") as f:
		f.write(add)
	return {"written": p.as_posix(), "lines": block.count(NL)}


def entries(value: str, sep: str = os.pathsep) -> list[str]:
	"""Split a list of board locations. On Linux/macOS the separator is ":", which database URLs contain
	(postgres://u:p@host:5432/db#b): a piece that starts a URL is joined with the next ones up to the one holding its #board."""
	parts, out, i = value.split(sep), [], 0
	while i < len(parts):
		cur = parts[i]
		if sep == ":" and i + 1 < len(parts) and cur + ":" in cn.DB_SCHEMES_NAMES and parts[i + 1].startswith("//"):
			while "#" not in cur and i + 1 < len(parts):
				i += 1
				cur += ":" + parts[i]
		if cur:
			out.append(cur)
		i += 1
	return out


def from_env() -> Boards:
	sep = os.pathsep
	env = os.environ
	dirs = entries(sy.env("UNBLOCKD_BOARDS", ""))  # _FILE forms too: these may hold database addresses with passwords
	if sy.env("TICKETS_DIR"):
		dirs.insert(0, sy.env("TICKETS_DIR"))
	roots = [r for r in env.get("UNBLOCKD_ROOT", "").split(sep) if r]
	if not dirs and not roots:
		dirs = ["tickets"]
	return Boards(roots, dirs, [p for p in env.get("UNBLOCKD_LEGACY", "").split(sep) if p], system=sy.from_env())
