"""Local users: people who sign in to the web board with a password and reach the API with personal keys (stdlib only).

Kept in the system database (system.py step 2): us_users, us_members (role per board), us_keys, us_sessions, us_audit.
- Sign-in is on when UNBLOCKD_USERS=1 or at least one user exists when the server starts (decide()); it never turns off while
  the server runs. Off (the default): nothing here is read on a request.
- Passwords: scrypt (n=2**14, r=8, p=1, 32 bytes, 16-byte salt), at least PW_MIN characters. At most SCRYPT_SLOTS hashes run at
  once (more = Busy, HTTP 429). An unknown or disabled name costs the same time and gets the same reply as a wrong password.
- Failed sign-ins slow down per (name, address) and per name: after THROTTLE_AFTER failures each try waits 2^n s, at most
  THROTTLE_CAP s (Throttled, HTTP 429). Never a hard lock. A try counts as a failure from the moment it starts (so parallel
  tries can't slip past the count) until it succeeds. The same for the current password of a password change.
  `python -m unblockd.cli users unlock NAME` clears a name's count on every running server (within VERSION_S).
- Sessions: a random cookie value; only its sha256 is stored. SESSION_S (14 days) from sign-in; a password change, reset or
  disable ends that person's sessions.
- Personal keys: `ubk_<id>_<secret>`; only the sha256 of the whole key is stored, the key is shown once.
- The first admin (bootstrap): with sign-in on and no user yet, the server creates `admin` (server admin, must change the
  password) with a random password, printed once in the start log and written to <system db folder>/initial-admin-password.
  Only one of several servers starting at once creates it (one transaction under the database's write lock). That password
  stops working 24 h after it was made unless it was changed: `python -m unblockd.cli users reset admin` makes a new one.
  Every one-time password (a new user's, a reset) expires the same way (BOOT_S).
- Reads are cached in memory up to CACHE_S (sessions and keys: only ones that exist, at most CACHE_MAX each); every users write changes us_meta users_version, which each process looks at
  at most every VERSION_S, so a change made by another process (the CLI) counts within seconds.
"""
from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import os
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import system as sy
from .access import ROLES, Actor
from .errors import NotFound, TicketError

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
PW_MIN = 10
PW_MAX = 1000
N, R, P, DKLEN = 2**14, 8, 1, 32
SCRYPT_SLOTS = 4
SLOT_WAIT_S = 2  # how long a password check waits for a free slot before answering "busy"
SESSION_S = 14 * 24 * 3600
COOKIE = "unblockd_session"
CACHE_S = 10
VERSION_S = 2
TOUCH_S = 600  # last_seen / last_used are written at most this often
BOOT_S = 24 * 3600  # the first admin's password works this long unless changed
BOOT_FILE = "initial-admin-password"
THROTTLE_AFTER = 5
THROTTLE_CAP = 300
THROTTLE_FORGET = 900  # a failure older than this no longer counts
THROTTLE_MAX = 10_000  # entries kept (least recently failed dropped first)
CACHE_MAX = 10_000  # sessions / keys kept in memory per process (least recently used dropped first)
KEY_RE = re.compile(r"^ubk_([A-Za-z0-9]{8})_([A-Za-z0-9_-]{32})$")
ENV = "UNBLOCKD_USERS"

_SLOTS = threading.BoundedSemaphore(SCRYPT_SLOTS)
_DUMMY: list[str] = []


class Throttled(TicketError):
	def __init__(self, msg: str, retry_after_s: int):
		super().__init__(msg)
		self.retry_after_s = retry_after_s


class Unavailable(TicketError):
	"""The system database could not be read while sign-in is on (HTTP 503): never answered as if sign-in were off."""


def _now() -> datetime:
	return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
	return d.isoformat(timespec="seconds")


def _when(s: str) -> datetime | None:
	try:
		return datetime.fromisoformat(s) if s else None
	except ValueError:
		return None


def _sha(s: str) -> str:
	return hashlib.sha256(s.encode()).hexdigest()


def hash_password(pw: str) -> str:
	salt = os.urandom(16)
	h = hashlib.scrypt(pw.encode(), salt=salt, n=N, r=R, p=P, dklen=DKLEN)
	return f"scrypt${N}${R}${P}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def check_password(stored: str, pw: str) -> bool:
	try:
		kind, n, r, p, salt, h = stored.split("$")
		if kind != "scrypt":
			return False
		want = base64.b64decode(h)
		got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=len(want))
	except (ValueError, TypeError):
		return False
	return hmac.compare_digest(got, want)


def _dummy() -> str:
	if not _DUMMY:
		_DUMMY.append(hash_password(secrets.token_urlsafe(16)))
	return _DUMMY[0]


def _slotted(fn, *args):
	"""Run one scrypt (hash or check) in one of SCRYPT_SLOTS: a flood of sign-ins, password changes or resets can't take every
	CPU; busy = Throttled (429)."""
	if not _SLOTS.acquire(timeout=SLOT_WAIT_S):
		raise Throttled("the server is busy checking passwords; try again in a second", 1)
	try:
		return fn(*args)
	finally:
		_SLOTS.release()


def new_password() -> str:
	return secrets.token_urlsafe(15)  # 20 characters


def check_new_password(pw) -> str:
	if not isinstance(pw, str) or len(pw) < PW_MIN:
		raise TicketError(f"the new password must have at least {PW_MIN} characters")
	if len(pw) > PW_MAX:
		raise TicketError(f"the new password is too long (at most {PW_MAX} characters)")
	return pw


def _busy(e: Exception) -> bool:
	"""sql._Conn.q's message for a lock wait that ran out."""
	return str(e).startswith("another claim is in progress")


def wanted() -> str | None:
	"""UNBLOCKD_USERS: "on", "off" or None (unset: on when a user exists)."""
	v = (os.environ.get(ENV) or "").strip().lower()
	return "on" if v in ("1", "on", "true", "yes") else "off" if v in ("0", "off", "false", "no") else None


def scrypt_ok() -> bool:
	return hasattr(hashlib, "scrypt")


class Throttle:
	"""Failed sign-ins per key, in a bounded LRU."""

	def __init__(self, cap: int = THROTTLE_MAX):
		self.cap, self.d, self.lock = cap, collections.OrderedDict(), threading.Lock()

	def _left(self, keys, now: float) -> int:
		left = 0
		for k in keys:
			e = self.d.get(k)
			if e and e[1] > now:
				left = max(left, int(e[1] - now + 0.999))
		return left

	def wait(self, keys) -> int:
		"""Seconds left before another try is allowed (0 = go)."""
		with self.lock:
			return self._left(keys, time.monotonic())

	def reserve(self, keys) -> int:
		"""Start a try: the seconds left to wait (nothing counted), or 0 after counting this try as a failure under the same lock,
		so tries running in parallel all count; ok() clears the count when the try succeeds."""
		now = time.monotonic()
		with self.lock:
			left = self._left(keys, now)
			if left:
				return left
			for k in keys:
				n, _, last = self.d.get(k, (0, 0.0, now))
				n = 1 if now - last > THROTTLE_FORGET else n + 1
				until = now + min(THROTTLE_CAP, 2 ** (n - THROTTLE_AFTER + 1)) if n >= THROTTLE_AFTER else 0.0
				self.d[k] = (n, until, now)
				self.d.move_to_end(k)
			while len(self.d) > self.cap:
				self.d.popitem(last=False)
		return 0

	def fail(self, keys) -> None:
		"""Count one failure (as reserve() does when the try starts)."""
		self.reserve(keys)

	def ok(self, keys) -> None:
		with self.lock:
			for k in keys:
				self.d.pop(k, None)

	def clear(self, name: str) -> None:
		"""Forget every count about `name` (users unlock)."""
		with self.lock:
			for k in [k for k in self.d if len(k) > 1 and k[1] == name]:
				del self.d[k]


class Users:
	"""The users of one system database (org "default"). profiles = a function returning every agent profile name on every
	board (a user may not be named like one: that name is worker-shaped)."""

	def __init__(self, system: sy.System, profiles=None, org: str = sy.ORG, boards=None):
		self.sys, self.org = system, org
		self.profiles = profiles or (lambda: set())
		self.board_ids = boards  # a function returning the ids of the boards that exist (None = not checked: tests, the CLI checks itself)
		self._unlocks: dict = {}  # us_meta unlock:<name> -> the value already applied here
		self.throttle = Throttle()
		self._lock = threading.Lock()
		self._ver, self._ver_at = None, 0.0
		self._snap, self._snap_at = None, 0.0
		self._sessions = collections.OrderedDict()  # session hash -> (username, expires, fetched); only sessions that exist
		self._keys = collections.OrderedDict()  # key hash -> ((id, username), fetched); only keys that exist
		self._touched: dict = {}  # session / key hash -> when last_seen / last_used was last written

	# ---------- the database ----------
	def _q(self, sql: str, args=()) -> list[tuple]:
		try:
			return self.sys.c.q(sql, args)
		except TicketError as e:  # the connection's own lock-wait message (sql._Conn.q): a busy database is a 503 too
			raise Unavailable(f"users can't be read from the system database ({e}): try again shortly") from None
		except Exception as e:  # noqa: BLE001 - a database that can't be read: 503, never "open"
			raise Unavailable(f"users can't be read from the system database ({type(e).__name__}): try again shortly") from None

	def _write(self, fn, actor: str = "", action: str = "", target: str = "", detail: str = ""):
		"""fn(c) inside one transaction that also records the audit line and bumps users_version; the caches drop at once."""
		try:
			with self.sys._tx() as c:
				out = fn(c)
				if action:
					c.q("INSERT INTO us_audit (org, at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?, ?)",
					    (self.org, _now().isoformat(timespec="microseconds"), actor or "", action, target or "", (detail or "")[:500]))
				c.q("INSERT INTO us_meta (k, v) VALUES ('users_version', ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", (secrets.token_hex(8),))
		except TicketError as e:
			if _busy(e):
				raise Unavailable(f"the system database is busy ({e}): try again shortly") from None
			raise
		except Exception as e:  # noqa: BLE001
			raise Unavailable(f"the system database refused the change ({type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''})") from None
		self.forget()
		return out

	def forget(self) -> None:
		with self._lock:
			self._snap, self._ver_at = None, 0.0
			self._sessions.clear()
			self._keys.clear()

	def _sync(self) -> None:
		"""Drop the caches when another process changed users (users_version), looked at most every VERSION_S."""
		now = time.monotonic()
		if now - self._ver_at < VERSION_S:
			return
		row = self._q("SELECT v FROM us_meta WHERE k = 'users_version'")
		v = row[0][0] if row else None
		changed = False
		with self._lock:
			self._ver_at = now
			if v != self._ver:
				changed = self._ver is not None
				self._ver, self._snap = v, None
				self._sessions.clear()
				self._keys.clear()
		if changed:
			for k, val in self._q("SELECT k, v FROM us_meta WHERE k LIKE 'unlock:%'"):
				if self._unlocks.get(k) != val:
					self._unlocks[k] = val
					self.throttle.clear(k[len("unlock:"):])

	def _users(self) -> tuple[dict, dict]:
		"""({name: user row}, {name: {board: role}}), cached up to CACHE_S."""
		self._sync()
		snap = self._snap
		if snap is not None and time.monotonic() - self._snap_at < CACHE_S:
			return snap
		rows = self._q("SELECT name, display, pw, server_admin, disabled, must_change, created, pw_changed, pw_expires FROM us_users WHERE org = ?", (self.org,))
		users = {r[0]: {"name": r[0], "display": r[1], "pw": r[2], "server_admin": bool(r[3]), "disabled": bool(r[4]),
		                "must_change": bool(r[5]), "created": r[6], "pw_changed": r[7], "pw_expires": r[8]} for r in rows}
		roles: dict = {}
		for b, u, role in self._q("SELECT board, username, role FROM us_members WHERE org = ?", (self.org,)):
			roles.setdefault(u, {})[b] = role
		snap = (users, roles)
		with self._lock:
			self._snap, self._snap_at = snap, time.monotonic()
		return snap

	def count(self) -> int:
		return int(self._q("SELECT COUNT(*) FROM us_users WHERE org = ?", (self.org,))[0][0])

	def get(self, name: str) -> dict | None:
		return self._users()[0].get(name)

	def names(self) -> set[str]:
		return set(self._users()[0])

	def roles(self, name: str) -> dict:
		return dict(self._users()[1].get(name, {}))

	def actor(self, name: str, via: str = "session", **extra) -> Actor | None:
		u = self.get(name)
		if u is None or u["disabled"]:
			return None
		return Actor(name=name, server_admin=u["server_admin"], roles=self.roles(name), via=via, must_change=u["must_change"],
		             display=u["display"], **extra)

	# ---------- users ----------
	def check_name(self, name) -> str:
		if not isinstance(name, str) or not NAME_RE.match(name):
			raise TicketError(f"bad user name {str(name)[:60]!r}: lowercase a-z, 0-9, . _ - (max 40), starting with a letter or digit")
		if any(name == p or name.startswith(p + "-") for p in self.profiles()):
			raise TicketError("that name is an agent profile's worker name; pick another")
		return name

	def public(self, u: dict) -> dict:
		return {"name": u["name"], "display": u["display"], "server_admin": u["server_admin"], "disabled": u["disabled"],
		        "must_change": u["must_change"], "created": u["created"], "boards": self.roles(u["name"])}

	def list(self) -> list[dict]:
		return [self.public(u) for _, u in sorted(self._users()[0].items())]

	def add(self, name: str, display: str = "", server_admin: bool = False, by: str = "", password: str | None = None) -> dict:
		"""A new user with a one-time password (they choose their own at first sign-in). Returns {name, password, ...}."""
		self.check_name(name)
		pw = password or new_password()
		if password is not None:
			check_new_password(password)
		stored, when = _slotted(hash_password, pw), _now()
		now, expires = _iso(when), _iso(when + timedelta(seconds=BOOT_S))

		def run(c):
			if c.q("SELECT 1 FROM us_users WHERE org = ? AND name = ?", (self.org, name)):
				raise TicketError(f"user {name} already exists")
			c.q("INSERT INTO us_users (org, name, display, pw, server_admin, disabled, must_change, created, pw_changed, pw_expires) "
			    "VALUES (?, ?, ?, ?, ?, 0, 1, ?, '', ?)", (self.org, name, str(display or "").strip()[:80], stored, int(bool(server_admin)), now, expires))
		self._write(run, by, "user.add", name, "server admin" if server_admin else "")
		return {**self.public(self.get(name)), "password": pw}

	def _admins(self, c, but: str) -> int:
		return int(c.q("SELECT COUNT(*) FROM us_users WHERE org = ? AND server_admin = 1 AND disabled = 0 AND name != ?", (self.org, but))[0][0])

	def update(self, name: str, display=None, disabled=None, server_admin=None, reset_password: bool = False, by: str = "") -> dict:
		"""Change a user: display, disabled, server_admin, reset_password (a new one-time password, returned once). Disabling or
		resetting ends their sessions; disabling also stops their keys. The last enabled server admin can't be disabled or demoted."""
		if self.get(name) is None:
			raise NotFound(f"no user {name}")
		pw = new_password() if reset_password else None
		stored = _slotted(hash_password, pw) if pw else None
		what = []

		def run(c):
			if (disabled or server_admin is False) and self._admins(c, name) == 0 and \
					c.q("SELECT 1 FROM us_users WHERE org = ? AND name = ? AND server_admin = 1 AND disabled = 0", (self.org, name)):
				raise TicketError(f"{name} is the last server admin: make someone else a server admin first")
			if display is not None:
				c.q("UPDATE us_users SET display = ? WHERE org = ? AND name = ?", (str(display).strip()[:80], self.org, name))
				what.append("display")
			if server_admin is not None:
				c.q("UPDATE us_users SET server_admin = ? WHERE org = ? AND name = ?", (int(bool(server_admin)), self.org, name))
				what.append(f"server_admin={'on' if server_admin else 'off'}")
			if disabled is not None:
				c.q("UPDATE us_users SET disabled = ? WHERE org = ? AND name = ?", (int(bool(disabled)), self.org, name))
				what.append("disabled" if disabled else "enabled")
				if disabled:
					c.q("DELETE FROM us_sessions WHERE org = ? AND username = ?", (self.org, name))
			if stored:
				c.q("UPDATE us_users SET pw = ?, must_change = 1, pw_changed = ?, pw_expires = ? WHERE org = ? AND name = ?",
				    (stored, _iso(_now()), _iso(_now() + timedelta(seconds=BOOT_S)), self.org, name))
				c.q("DELETE FROM us_sessions WHERE org = ? AND username = ?", (self.org, name))
				what.append("password reset")
		self._write(run, by, "user.update", name, ", ".join(what))
		return {**self.public(self.get(name)), **({"password": pw} if pw else {})}

	def remove(self, name: str, by: str = "", every: bool = False) -> dict:
		"""Delete a user with their memberships, keys and sessions. The last user only with every=True (sign-in then turns off
		at the next restart)."""
		if self.get(name) is None:
			raise NotFound(f"no user {name}")

		def run(c):
			n = int(c.q("SELECT COUNT(*) FROM us_users WHERE org = ?", (self.org,))[0][0])
			if n == 1 and not every:
				raise TicketError(f"{name} is the last user: removing it turns sign-in off (after a restart); pass --all to do that")
			if n > 1 and self._admins(c, name) == 0 and c.q("SELECT 1 FROM us_users WHERE org = ? AND name = ? AND server_admin = 1 AND disabled = 0", (self.org, name)):
				raise TicketError(f"{name} is the last server admin: make someone else a server admin first")
			for t in ("us_members", "us_keys", "us_sessions"):
				c.q(f"DELETE FROM {t} WHERE org = ? AND username = ?", (self.org, name))
			c.q("DELETE FROM us_users WHERE org = ? AND name = ?", (self.org, name))
			if n == 1:
				c.q("DELETE FROM us_meta WHERE k = 'users_on'")  # removed on purpose: sign-in may turn off
			return n - 1
		left = self._write(run, by, "user.remove", name)
		return {"removed": name, "users_left": left, **({"note": "no users left: restart the server to turn sign-in off"} if not left else {})}

	# ---------- passwords and sign-in ----------
	def verify(self, name, password, ip: str = "") -> dict:
		"""Sign-in: the user, or Throttled / TicketError("wrong name or password"). Same time and reply for an unknown, disabled or
		wrong one. An expired first-admin password says how to get a new one, only to someone who knows it."""
		name = str(name or "").strip().lower()[:80]
		password = password if isinstance(password, str) else ""
		keys = (("n", name), ("ni", name, ip))
		self._sync()  # first: an unlock made elsewhere (users unlock) counts for this try
		left = self.throttle.reserve(keys)  # counted as a failure until it succeeds
		if left:
			raise Throttled(f"too many failed sign-ins; try again in {left} s", left)
		u = self.get(name) if NAME_RE.match(name) else None
		ok = _slotted(check_password, u["pw"] if u else _dummy(), password[:PW_MAX])
		if not ok or u is None or u["disabled"]:
			raise TicketError("wrong name or password")
		self.throttle.ok(keys)
		exp = _when(u["pw_expires"])
		if exp and exp <= _now():
			raise TicketError(f"this one-time password expired; ask a server admin for a new one (on the server run: python -m unblockd.cli users reset {name})")
		return u

	def unlock(self, name: str, by: str = "") -> dict:
		"""Clear the failed sign-in count for `name` on every server using this database (applied within VERSION_S)."""
		name = str(name or "").strip().lower()[:80]
		self.throttle.clear(name)
		self._write(lambda c: c.q("INSERT INTO us_meta (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v",
		                          (f"unlock:{name}", secrets.token_hex(8))), by, "user.unlock", name)
		return {"unlocked": name, "note": "running servers forget its failed sign-ins within a few seconds"}

	def change_password(self, name: str, old: str, new: str, keep: str | None = None) -> dict:
		"""The user's own change: the old password must match. Ends every other session (keep = this session's hash) and deletes
		the first-admin password file."""
		u = self.get(name)
		check_new_password(new)
		keys = (("pw", name),)
		left = self.throttle.reserve(keys)  # the current password is guessed like a sign-in: slowed the same way
		if left:
			raise Throttled(f"too many wrong current passwords; try again in {left} s", left)
		if u is None or not isinstance(old, str) or not _slotted(check_password, u["pw"], old[:PW_MAX]):
			raise TicketError("the current password is wrong")
		self.throttle.ok(keys)
		if new == old:
			raise TicketError("choose a new password, not the current one")
		stored = _slotted(hash_password, new)

		def run(c):
			c.q("UPDATE us_users SET pw = ?, must_change = 0, pw_changed = ?, pw_expires = '' WHERE org = ? AND name = ?",
			    (stored, _iso(_now()), self.org, name))
			c.q("DELETE FROM us_sessions WHERE org = ? AND username = ? AND hash != ?", (self.org, name, keep or ""))
		self._write(run, name, "password.change", name)
		self._drop_boot_file(name)
		return {}

	# ---------- sessions ----------
	def new_session(self, name: str) -> str:
		token = secrets.token_urlsafe(32)
		now = _now()
		self._write(lambda c: c.q("INSERT INTO us_sessions (hash, org, username, created, expires, last_seen) VALUES (?, ?, ?, ?, ?, ?)",
		                          (_sha(token), self.org, name, _iso(now), _iso(now + timedelta(seconds=SESSION_S)), _iso(now))))
		return token

	def session_actor(self, token: str | None) -> Actor | None:
		if not token or len(token) > 200:
			return None
		h = _sha(token)
		self._sync()
		hit = self._sessions.get(h)
		if hit is None or time.monotonic() - hit[2] > CACHE_S:
			row = self._q("SELECT username, expires FROM us_sessions WHERE hash = ? AND org = ?", (h, self.org))
			if not row:
				return None  # not cached: random cookies can't fill the memory
			hit = (row[0][0], row[0][1], time.monotonic())
			self._remember(self._sessions, h, hit)
		name, expires, _ = hit
		exp = _when(expires)
		if name is None or exp is None or exp <= _now():
			return None
		self._touch(h, "UPDATE us_sessions SET last_seen = ? WHERE hash = ?")
		return self.actor(name, "session", session=h)

	def _remember(self, cache, h: str, hit) -> None:
		with self._lock:
			cache[h] = hit
			cache.move_to_end(h)
			while len(cache) > CACHE_MAX:
				cache.popitem(last=False)

	def drop_session(self, token: str | None) -> None:
		"""Sign out: the session row goes and users_version changes, so every server sharing the database drops it at once."""
		if token:
			h = _sha(token)
			self._write(lambda c: c.q("DELETE FROM us_sessions WHERE hash = ?", (h,)))

	def _touch(self, h: str, sql: str) -> None:
		now = time.monotonic()
		if now - self._touched.get(h, -TOUCH_S) < TOUCH_S:
			return
		self._touched[h] = now
		if len(self._touched) > THROTTLE_MAX:
			self._touched.clear()
		try:
			self._q(sql, (_iso(_now()), h))
		except TicketError:
			pass  # a busy database: the next touch writes it

	# ---------- personal keys ----------
	def add_key(self, name: str, label: str = "", by: str = "") -> dict:
		"""A personal key for `name`: {id, label, kind, created, secret}. The secret is shown once; only its sha256 is kept."""
		if self.get(name) is None:
			raise NotFound(f"no user {name}")
		label = str(label or "").strip()[:80]
		kid = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
		secret = f"ubk_{kid}_{secrets.token_urlsafe(24)}"
		now = _iso(_now())
		self._write(lambda c: c.q("INSERT INTO us_keys (org, id, username, hash, label, kind, created, last_used, revoked) VALUES (?, ?, ?, ?, ?, 'personal', ?, '', '')",
		                          (self.org, kid, name, _sha(secret), label, now)), by or name, "key.add", name, f"{kid} {label}")
		return {"id": kid, "label": label, "kind": "personal", "created": now, "secret": secret}

	def keys(self, name: str | None = None) -> list[dict]:
		rows = self._q("SELECT id, username, label, kind, created, last_used FROM us_keys WHERE org = ? AND revoked = '' "
		               + ("AND username = ? " if name else "") + "ORDER BY created, id", (self.org, name) if name else (self.org,))
		return [{"id": i, **({} if name else {"user": u}), "label": lb, "kind": k, "created": cr, "last_used": lu} for i, u, lb, k, cr, lu in rows]

	def revoke_key(self, kid: str, owner: str | None = None, by: str = "") -> dict:
		"""Revoke key `kid` (owner set: only theirs; someone else's = "no key")."""
		row = self._q("SELECT username FROM us_keys WHERE org = ? AND id = ? AND revoked = ''", (self.org, str(kid)))
		if not row or (owner is not None and row[0][0] != owner):
			raise NotFound(f"no key {str(kid)[:20]}")
		self._write(lambda c: c.q("UPDATE us_keys SET revoked = ? WHERE org = ? AND id = ?", (_iso(_now()), self.org, kid)),
		            by or row[0][0], "key.revoke", row[0][0], kid)
		return {"revoked": kid}

	def key_actor(self, key: str | None) -> Actor | None:
		if not key or not KEY_RE.match(key):
			return None
		h = _sha(key)
		self._sync()
		hit = self._keys.get(h)
		if hit is None or time.monotonic() - hit[1] > CACHE_S:
			row = self._q("SELECT id, username FROM us_keys WHERE hash = ? AND org = ? AND revoked = ''", (h, self.org))
			if not row:
				return None  # not cached: made-up keys can't fill the memory
			hit = ((row[0][0], row[0][1]), time.monotonic())
			self._remember(self._keys, h, hit)
		kid, name = hit[0]
		self._touch(h, "UPDATE us_keys SET last_used = ? WHERE hash = ?")
		return self.actor(name, "key", key_id=kid)

	# ---------- members ----------
	def members(self, board: str) -> list[dict]:
		users, roles = self._users()
		return [{"user": u, "display": users[u]["display"] if u in users else "", "role": r[board]}
		        for u, r in sorted(roles.items()) if board in r]

	def set_member(self, board: str, name: str, role: str, by: str = "", new: bool = False) -> dict:
		"""Give `name` `role` on `board`. new = the board is being created now (it does not exist yet): rows an earlier board of
		that id left behind are dropped first, so they grant nothing on the new one. Otherwise the board must exist."""
		if role not in ROLES:
			raise TicketError(f"role must be one of {', '.join(ROLES)}")
		if self.get(name) is None:
			raise NotFound(f"no user {name}")
		if not new and self.board_ids is not None and board not in self.board_ids():
			raise NotFound(f"no board {board}")

		def run(c):
			if new:
				c.q("DELETE FROM us_members WHERE org = ? AND board = ?", (self.org, board))
			c.q("INSERT INTO us_members (org, board, username, role, added_by, created) VALUES (?, ?, ?, ?, ?, ?) "
			    "ON CONFLICT (org, board, username) DO UPDATE SET role = excluded.role", (self.org, board, name, role, by or "", _iso(_now())))
		self._write(run, by, "member.set", f"{board}/{name}", role)
		return {"board": board, "user": name, "role": role}

	def remove_member(self, board: str, name: str, by: str = "") -> dict:
		if not self._q("SELECT 1 FROM us_members WHERE org = ? AND board = ? AND username = ?", (self.org, board, name)):
			raise NotFound(f"{name} is not a member of {board}")
		self._write(lambda c: c.q("DELETE FROM us_members WHERE org = ? AND board = ? AND username = ?", (self.org, board, name)),
		            by, "member.remove", f"{board}/{name}")
		return {"board": board, "removed": name}

	def audit(self, limit: int = 100) -> list[dict]:
		rows = self._q("SELECT at, actor, action, target, detail FROM us_audit WHERE org = ? ORDER BY at DESC LIMIT ?", (self.org, int(limit)))
		return [{"at": a, "actor": ac, "action": x, "target": t, "detail": d} for a, ac, x, t, d in rows]

	# ---------- the first admin ----------
	def boot_file(self) -> Path | None:
		url = self.sys.url
		return Path(url[len("sqlite:///"):]).parent / BOOT_FILE if url.startswith("sqlite:///") else None

	def _drop_boot_file(self, name: str) -> None:
		f = self.boot_file()
		if name == "admin" and f is not None:
			try:
				f.unlink()
			except OSError:
				pass

	def bootstrap(self) -> str | None:
		"""With no user at all: create `admin` (server admin, must change the password, the password expiring in BOOT_S) and
		return its password; None when a user exists (always, for every server but the one that created it). The count and the
		insert are one transaction under the database's write lock (SQLite BEGIN IMMEDIATE, Postgres an advisory lock)."""
		pw = new_password()
		stored, now = hash_password(pw), _now()
		import zlib  # noqa: PLC0415

		def run():
			c = self.sys.c
			c.begin()
			ok = False
			try:
				if c.kind == "postgres":
					c.q("SELECT pg_advisory_xact_lock(?)", (zlib.crc32(b"us_users"),))
				if int(c.q("SELECT COUNT(*) FROM us_users WHERE org = ?", (self.org,))[0][0]):
					ok = True
					return False
				c.q("INSERT INTO us_users (org, name, display, pw, server_admin, disabled, must_change, created, pw_changed, pw_expires) "
				    "VALUES (?, 'admin', 'Admin', ?, 1, 0, 1, ?, '', ?) ON CONFLICT (org, name) DO NOTHING",
				    (self.org, stored, _iso(now), _iso(now + timedelta(seconds=BOOT_S))))
				c.q("INSERT INTO us_audit (org, at, actor, action, target, detail) VALUES (?, ?, 'server', 'user.add', 'admin', 'first admin')", (self.org, _iso(now)))
				c.q("INSERT INTO us_meta (k, v) VALUES ('users_version', ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", (secrets.token_hex(8),))
				ok = True
				return True
			finally:
				c.end(ok)
		try:
			made = run()
		except TicketError:
			raise
		except Exception as e:  # noqa: BLE001
			raise Unavailable(f"could not create the first admin in {self.sys.where}: {e}") from None
		self.forget()
		if not made:
			return None
		f = self.boot_file()
		if f is not None:
			try:
				f.unlink(missing_ok=True)  # a file (or link) planted there first is never written through or keeps its mode
				fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # Windows: only the read-only bit follows the mode
				with os.fdopen(fd, "w", encoding="utf-8") as fh:
					fh.write(pw + "\n")
			except OSError as e:
				print(f"unblockd: could not write {f}: {e}", file=sys.stderr, flush=True)
		return pw


def banner(pw: str, where: Path | None) -> str:
	"""The framed block the start log shows the first admin's password in (once)."""
	lines = ["Sign-in is on and there were no users: created the first admin.", "  user:     admin", f"  password: {pw}",
	         "It works for 24 hours, once: you choose your own at the first sign-in.",
	         (f"Also written to {where.as_posix()} (deleted when the password changes)." if where else "Not written to a file: the system database is not a local file."),
	         "Lost it? On the server: python -m unblockd.cli users reset admin"]
	w = max(len(x) for x in lines)
	bar = "+" + "-" * (w + 2) + "+"
	return "\n".join([bar] + [f"| {x.ljust(w)} |" for x in lines] + [bar])


START_TRIES, START_WAIT_S = 5, 2.0  # the users read at start is tried this often, this far apart (~10 s) before refusing


def _state(u: Users) -> tuple[int, bool]:
	"""(users, users_on marker) as the start reads them."""
	n = u.count()
	marked = bool(u._q("SELECT 1 FROM us_meta WHERE k = 'users_on' AND v = '1'"))
	return n, marked


def decide(system: sy.System | None, profiles=None, boards=None) -> Users | None:
	"""Is sign-in on for this server (decided once, at start)? UNBLOCKD_USERS=1: on; UNBLOCKD_USERS=0: off; unset: on when a
	user exists or sign-in was on before (us_meta users_on). Fail closed: when the users can't be read (tried START_TRIES times,
	START_WAIT_S apart) the start is refused, unless UNBLOCKD_USERS is unset and the system database is a SQLite file that does
	not exist yet (a new install: nobody ever turned sign-in on). Returns the Users, or None (off)."""
	want = wanted()
	if want == "off":
		return None
	if system is None:
		if want == "on":
			raise SystemExit(f"refusing to start: {ENV}=1 needs the system database (UNBLOCKD_SYSTEM_DB)")
		return None
	if want is None and not system.exists():
		return None  # nothing was ever stored: no user, sign-in never on
	u = Users(system, profiles, boards=boards)
	err = None
	for i in range(START_TRIES):
		try:
			n, marked = _state(u)
			break
		except Exception as e:  # noqa: BLE001 - a busy / unreachable database: try again, then refuse
			err = e
			if i + 1 < START_TRIES:
				time.sleep(START_WAIT_S)
	else:
		raise SystemExit(f"refusing to start: the system database {system.where} can't be read ({err}), so it is unknown whether "
		                 f"sign-in must be on. Fix the database (or set {ENV}=0 to run without sign-in on purpose)") from None
	if want != "on" and n == 0 and not marked:
		return None
	if not scrypt_ok():
		raise SystemExit("refusing to start: sign-in needs hashlib.scrypt (Python built with OpenSSL 1.1+)")
	return u


def profile_names(boards) -> set[str]:
	"""Every agent profile name on every board (a user may not be named like one)."""
	out: set[str] = set()
	for bid, p in boards.all().items():
		try:
			out |= {a["name"] for a in boards._open(bid, p).config["agents"]}
		except TicketError:
			pass
	return out


def start(boards) -> Users | None:
	"""At server start (web, HTTP MCP): decide whether sign-in is on; on with no user yet = create the first admin and print its
	password once. Returns the Users, or None (off)."""
	u = decide(boards.system, lambda: profile_names(boards), boards=lambda: set(boards.all()))
	if u is None:
		return None
	try:  # sign-in was on here: a later start with the users unreadable or gone must not quietly open the server
		u._write(lambda c: c.q("INSERT INTO us_meta (k, v) VALUES ('users_on', '1') ON CONFLICT (k) DO UPDATE SET v = excluded.v"))
	except TicketError as e:
		raise SystemExit(f"refusing to start: can't write to the system database {boards.system.where}: {e}") from None
	from . import store as st  # noqa: PLC0415
	st.USER_NAMES = u.names  # a new agent profile must not be named like a person (their actions would count as a worker's)
	if u.count() == 0:
		pw = u.bootstrap()
		if pw:
			print(banner(pw, u.boot_file()), flush=True)
	print(f"sign-in: on ({u.count()} users; {ENV})", flush=True)
	return u
