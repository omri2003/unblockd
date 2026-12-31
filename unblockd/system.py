"""The system database: unblockd's own data, separate from every board's tickets (CORE-34).

Where: `UNBLOCKD_SYSTEM_DB` (or `UNBLOCKD_SYSTEM_DB_FILE`, a file holding it: Docker / Kubernetes secrets) = a SQLite file path,
`sqlite:///path.db` or `postgres://user:pass@host/db`. Unset: a SQLite file at ~/.unblockd/system.db (the Docker image sets
/data/system.db), created on first use, so a fresh install needs no setup.

What it holds (tables prefixed us_, so it may share a database with boards, whose tables are ub_):
- us_meta: the schema version.
- us_orgs: organisations. Only "default" for now; every other row names its org, so organisations, users and memberships
  (CORE-69) are new tables added by an upgrade step, not a rewrite of these.
- us_connectors: named database addresses boards can live in, and S3-compatible buckets database boards keep attachments in
  (kind s3, CORE-35: s3.py; the password = the secret access key) ({org, name, kind sqlite|postgres|mongo|s3, url without password,
  secret = the password encrypted with the secret key (secret.py, CORE-41), created}). us_meta key_check = a known text
  encrypted with that key: a changed or lost key is told apart from a broken password.
- us_boards: the registered boards ({org, id, title, connector, location, settings JSON, created}). connector NULL: location
  is the board's whole location (a folder path or a database URL + #board, no password); connector set: location is the
  board's key in that connector's database.
- us_users, us_members, us_keys, us_sessions, us_audit (step 2): local users and their per-board roles (users.py, access.py).
- us_board_state (step 3): archived and deleted boards ({org, location, board, state archived|deleting|purging, purge_after,
  changed, changed_by, error, token (step 4)}); no row = active (boards.py "Archive and delete"). token = the purging process's claim.

Registered boards appear in the board list after the boards found by scanning (UNBLOCKD_ROOT, TICKETS_DIR, UNBLOCKD_BOARDS).
Connections are per thread (sql._Conn: SQLite in WAL mode, or psycopg), like the SQL connector's.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from .errors import NotFound, TicketError

ORG = "default"
_LOCAL = threading.local()

# Numbered upgrade steps (upgrade.py, CORE-38): STEPS[n] takes a database from schema n to n + 1. SCHEMA = len(STEPS).
# Never edit a released step: add one. "{BLOB}" is BLOB on SQLite, BYTEA on Postgres; "{NOW}" the time it runs.
STEPS = [
	"""
	CREATE TABLE IF NOT EXISTS us_orgs (id TEXT PRIMARY KEY, name TEXT NOT NULL, created TEXT NOT NULL);
	CREATE TABLE IF NOT EXISTS us_connectors (org TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL,
		secret TEXT, created TEXT NOT NULL, PRIMARY KEY (org, name));
	CREATE TABLE IF NOT EXISTS us_boards (org TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', connector TEXT,
		location TEXT NOT NULL, settings TEXT NOT NULL DEFAULT '{}', created TEXT NOT NULL, PRIMARY KEY (org, id));
	INSERT INTO us_orgs (id, name, created) VALUES ('default', 'Default', '{NOW}') ON CONFLICT (id) DO NOTHING;
	""",
	# Local users (users.py): people, their per-board roles, personal keys, browser sessions and the admin log. Secrets are never
	# stored in clear: passwords as scrypt, keys and session ids as sha256. The user column is `username` (USER is reserved in Postgres).
	"""
	CREATE TABLE IF NOT EXISTS us_users (org TEXT NOT NULL, name TEXT NOT NULL, display TEXT NOT NULL DEFAULT '', pw TEXT NOT NULL,
		server_admin INTEGER NOT NULL DEFAULT 0, disabled INTEGER NOT NULL DEFAULT 0, must_change INTEGER NOT NULL DEFAULT 0,
		created TEXT NOT NULL, pw_changed TEXT NOT NULL DEFAULT '', pw_expires TEXT NOT NULL DEFAULT '', PRIMARY KEY (org, name));
	CREATE TABLE IF NOT EXISTS us_members (org TEXT NOT NULL, board TEXT NOT NULL, username TEXT NOT NULL,
		role TEXT NOT NULL CHECK (role IN ('viewer', 'member', 'admin')), added_by TEXT NOT NULL DEFAULT '', created TEXT NOT NULL,
		PRIMARY KEY (org, board, username));
	CREATE TABLE IF NOT EXISTS us_keys (org TEXT NOT NULL, id TEXT NOT NULL, username TEXT NOT NULL, hash TEXT NOT NULL,
		label TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'personal', created TEXT NOT NULL, last_used TEXT NOT NULL DEFAULT '',
		revoked TEXT NOT NULL DEFAULT '', PRIMARY KEY (org, id));
	CREATE INDEX IF NOT EXISTS us_keys_hash ON us_keys (hash);
	CREATE TABLE IF NOT EXISTS us_sessions (hash TEXT PRIMARY KEY, org TEXT NOT NULL, username TEXT NOT NULL, created TEXT NOT NULL,
		expires TEXT NOT NULL, last_seen TEXT NOT NULL DEFAULT '');
	CREATE INDEX IF NOT EXISTS us_sessions_user ON us_sessions (org, username);
	CREATE TABLE IF NOT EXISTS us_audit (org TEXT NOT NULL, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
		target TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '');
	INSERT INTO us_meta (k, v) VALUES ('users_version', '0') ON CONFLICT (k) DO NOTHING;
	""",
	# Archived and deleted boards (boards.py "Archive and delete"): one row per board that is not active, keyed by the board's
	# location (ids are slugs that may change), so a scanned board stays hidden after a rescan. purging = one process is moving it.
	"""
	CREATE TABLE IF NOT EXISTS us_board_state (org TEXT NOT NULL, location TEXT NOT NULL, board TEXT NOT NULL,
		state TEXT NOT NULL CHECK (state IN ('archived', 'deleting', 'purging')), purge_after TEXT NOT NULL DEFAULT '',
		changed TEXT NOT NULL, changed_by TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', PRIMARY KEY (org, location));
	""",
]


def _step_4(c) -> None:
	"""The purging process's claim token on us_board_state (boards.Boards.purge). Added only when missing."""
	if c.kind == "postgres":
		c.q("ALTER TABLE us_board_state ADD COLUMN IF NOT EXISTS token TEXT NOT NULL DEFAULT ''")
	elif "token" not in {r[1] for r in c.q("PRAGMA table_info(us_board_state)")}:
		c.q("ALTER TABLE us_board_state ADD COLUMN token TEXT NOT NULL DEFAULT ''")


STEPS.append(_step_4)
SCHEMA = len(STEPS)


def env(name: str, default: str | None = None) -> str | None:
	"""A setting from the environment: NAME, or the contents of the file NAME_FILE names (Docker / Kubernetes secrets; one
	trailing newline and surrounding spaces dropped). Both set = refused: which one wins would be a guess."""
	val, path = os.environ.get(name) or None, os.environ.get(name + "_FILE") or None
	if val and path:
		raise TicketError(f"both {name} and {name}_FILE are set: keep one")
	if path:
		try:
			return Path(path).read_text(encoding="utf-8").strip()
		except OSError as e:
			raise TicketError(f"{name}_FILE={path}: can't read it ({e.strerror or e})") from None
		except UnicodeDecodeError:  # PowerShell 5.1's `>` writes UTF-16
			raise TicketError(f"{name}_FILE={path}: not UTF-8 text (the wrong file, or saved as UTF-16): save it as UTF-8") from None
	return val if val is not None else default


def default_url() -> str:
	return "sqlite:///" + (Path.home() / ".unblockd" / "system.db").as_posix()


def normalize(url: str) -> str:
	"""sqlite:///..., postgres://... as given (postgresql:// -> postgres://); a bare path = a SQLite file."""
	url = url.strip()
	if url.startswith("postgresql://"):
		url = "postgres://" + url[len("postgresql://"):]
	if url.startswith(("mongodb://", "mongodb+srv://")):
		raise TicketError("the system database is SQLite or Postgres (MongoDB can hold boards, not unblockd's own data)")
	if url.startswith(("sqlite:///", "postgres://")):
		return url
	if "://" in url:
		raise TicketError(f"unsupported system database {_redact(url)!r}: a file path, sqlite:///path.db or postgres://user:pass@host/db")
	return "sqlite:///" + Path(url).expanduser().absolute().as_posix()


def _redact(url: str) -> str:
	from .sql import redact  # noqa: PLC0415
	return redact(url)


def _now() -> str:
	return datetime.now(timezone.utc).isoformat(timespec="seconds")


def kind_of(url: str) -> str:
	if url.startswith(("s3://", "s3+http://")):
		return "s3"  # a bucket for attachments (CORE-35), not a database
	return "sqlite" if url.startswith("sqlite:") else "mongo" if url.startswith("mongodb") else "postgres"


class System:
	"""The system database at one URL. Nothing connects until the first call."""

	def __init__(self, url: str | None = None):
		self.url = normalize(url or default_url())
		self.where = _redact(self.url)

	@property
	def c(self):
		conns = getattr(_LOCAL, "conns", None)
		if conns is None:
			conns = _LOCAL.conns = {}
		c = conns.get(self.url)
		if c is None:
			from . import sql  # noqa: PLC0415 - the same connection class as the SQL connector
			if self.url.startswith("sqlite:///"):
				Path(self.url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
			c = sql._Conn(self.url)
			try:
				self._upgrade(c)
			except BaseException:
				c.db.close()
				raise
			conns[self.url] = c
		return c

	def exists(self) -> bool:
		"""False only for a SQLite file nobody created yet (status commands must not create it)."""
		return not self.url.startswith("sqlite:///") or Path(self.url[len("sqlite:///"):]).exists()

	def close(self) -> None:
		c = getattr(_LOCAL, "conns", {}).pop(self.url, None)
		if c is not None:
			c.db.close()

	def _tx(self):
		return _Tx(self.c)

	def _upgrade(self, c, mode: str = "auto") -> dict:
		from . import upgrade  # noqa: PLC0415
		return upgrade.sql(c, "us_meta", STEPS, f"the system database {self.where}", mode)

	def schema(self, mode: str = "status") -> dict:
		"""db status / db upgrade, on a connection of its own."""
		from . import sql  # noqa: PLC0415
		if self.url.startswith("sqlite:///"):
			f = Path(self.url[len("sqlite:///"):])
			if mode == "status" and not f.exists():
				return {"database": f"the system database {self.where}", "kind": "sqlite", "schema": 0, "latest": SCHEMA, "note": "not created yet: the first start creates it"}
			f.parent.mkdir(parents=True, exist_ok=True)
		c = sql._Conn(self.url)
		try:
			return self._upgrade(c, mode)
		finally:
			c.db.close()

	# ---------- read ----------
	def info(self) -> dict:
		c = self.c
		return {"url": self.where, "kind": c.kind, "schema": int(c.q("SELECT v FROM us_meta WHERE k = 'schema'")[0][0]),
		        "boards": c.q("SELECT COUNT(*) FROM us_boards")[0][0], "connectors": c.q("SELECT COUNT(*) FROM us_connectors")[0][0]}

	def boards(self, org: str = ORG) -> list[dict]:
		rows = self.c.q("SELECT id, title, connector, location, settings, created FROM us_boards WHERE org = ? ORDER BY created, id", (org,))
		return [{"id": i, "title": t, "connector": cn, "location": loc, "settings": json.loads(s or "{}"), "created": cr}
		        for i, t, cn, loc, s, cr in rows]

	def connectors(self, org: str = ORG) -> list[dict]:
		rows = self.c.q("SELECT name, kind, url, secret, created FROM us_connectors WHERE org = ? ORDER BY name", (org,))
		return [{"name": n, "kind": k, "url": u, "has_password": bool(s), "created": cr} for n, k, u, s, cr in rows]

	def _connector(self, name: str, org: str = ORG) -> tuple:
		row = self.c.q("SELECT url, secret FROM us_connectors WHERE org = ? AND name = ?", (org, name))
		if not row:
			raise NotFound(f"no connector {name!r} in the system database ({', '.join(c['name'] for c in self.connectors(org)) or 'none yet'})")
		return row[0]

	def connector_url(self, name: str, org: str = ORG) -> str:
		"""The connector's address to connect with: its stored password (decrypted, CORE-41) put back in. Never shown: every
		message about it goes through connectors.describe, which hides it."""
		url, secret = self._connector(name, org)
		if not secret:
			return url
		from . import secret as sk  # noqa: PLC0415
		try:
			return with_password(url, sk.decrypt(self, secret))
		except TicketError as e:
			raise TicketError(f"connector {name}: {e}") from None

	def set_password(self, name: str, password: str | None, org: str = ORG) -> dict:
		"""Store (encrypted) or clear a connector's password: after a lost key, or when the database's password changes."""
		self._connector(name, org)
		enc = self._encrypt(password, rekey=True) if password else None
		with self._tx() as c:
			c.q("UPDATE us_connectors SET secret = ? WHERE org = ? AND name = ?", (enc, org, name))
		return next(x for x in self.connectors(org) if x["name"] == name)

	def _encrypt(self, password: str, rekey: bool = False) -> str:
		"""Encrypt with the secret key, after checking it is the key earlier passwords were stored with (us_meta key_check):
		a new connector under another key is refused (it would mix keys). rekey (set_password = re-entering after a lost key):
		the check moves to this key; passwords not re-entered yet keep saying the key is wrong."""
		from . import secret as sk  # noqa: PLC0415
		row = self.c.q("SELECT v FROM us_meta WHERE k = 'key_check'")
		ok = False
		if row:
			try:
				ok = sk.decrypt(self, row[0][0]) == sk.CHECK
			except TicketError:
				if not rekey:
					raise
		out = sk.encrypt(self, password)
		if not ok:
			with self._tx() as c:
				c.q("INSERT INTO us_meta (k, v) VALUES ('key_check', ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", (sk.encrypt(self, sk.CHECK),))
		return out

	def key_status(self) -> dict:
		"""For the start-up line and `system key`: where the key comes from, its fingerprint (none before the first key), how many
		passwords are stored, and `error` when the key can't be used or does not read them. Never the key."""
		from . import secret as sk  # noqa: PLC0415
		n = self.c.q("SELECT COUNT(*) FROM us_connectors WHERE secret IS NOT NULL")[0][0]
		out = {"key": sk.source(self), "passwords": n}
		try:
			if (fp := sk.fingerprint(self)):
				out["fingerprint"] = fp
		except TicketError as e:
			out["error"] = str(e)
		row = self.c.q("SELECT v FROM us_meta WHERE k = 'key_check'")
		if row and n:
			try:
				sk.decrypt(self, row[0][0])
			except TicketError as e:
				out["error"] = str(e)
		return out

	def locations(self, org: str = ORG) -> list[tuple[str, str]]:
		"""[(board id, location to open)] in registration order. A board whose connector can't be used is listed with a location
		that says why when opened (so it shows as a broken board, never hides the others)."""
		out = []
		for b in self.boards(org):
			if not b["connector"]:
				out.append((b["id"], b["location"]))
				continue
			try:
				out.append((b["id"], f"{self.connector_url(b['connector'], org)}#{b['location']}"))
			except TicketError as e:
				out.append((b["id"], Broken(str(e))))
		return out

	# ---------- write ----------
	def add_connector(self, name: str, url: str, password: str | None = None, org: str = ORG) -> dict:
		"""Register a database address. A password (in the URL or given) is taken out of the address and stored encrypted with
		the secret key (CORE-41): no API ever returns it (connectors() says has_password)."""
		from . import connectors as cn  # noqa: PLC0415
		from .store import NAME_RE  # noqa: PLC0415
		if not NAME_RE.match(name or ""):
			raise TicketError(f"bad connector name {name!r}: lowercase a-z, 0-9, - _ (max 40)")
		url = (url or "").strip()
		if url.startswith("postgresql://"):
			url = "postgres://" + url[len("postgresql://"):]
		from . import s3  # noqa: PLC0415
		if s3.is_s3(url):
			s3.Bucket(url)  # says what is missing (host, bucket, access key id)
		elif not cn.is_db(url) or "#" in url:
			raise TicketError("a connector is a database address without #board: sqlite:///path.db, postgres://user@host/db or mongodb://host/db, "
			                  f"or a bucket for attachments: s3://ACCESS_KEY_ID@host/bucket (got {cn.describe(url) if not s3.is_s3(url) else s3.redact(url)!r})")
		inline = _password(url)
		if inline is not None:
			if password:
				raise TicketError("give the password once: in the address or separately, not both")
			from urllib.parse import unquote  # noqa: PLC0415
			password, url = unquote(inline), with_password(url, None)
		if self.c.q("SELECT 1 FROM us_connectors WHERE org = ? AND name = ?", (org, name)):
			raise TicketError(f"connector {name} already exists: remove it first")
		enc = self._encrypt(password) if password else None  # before the row: no key / no cryptography = nothing stored
		with self._tx() as c:
			if c.q("SELECT 1 FROM us_connectors WHERE org = ? AND name = ?", (org, name)):
				raise TicketError(f"connector {name} already exists: remove it first")
			c.q("INSERT INTO us_connectors (org, name, kind, url, secret, created) VALUES (?, ?, ?, ?, ?, ?)", (org, name, kind_of(url), url, enc, _now()))
		return next(x for x in self.connectors(org) if x["name"] == name)

	def remove_connector(self, name: str, org: str = ORG) -> dict:
		with self._tx() as c:
			self._connector(name, org)
			used = [i for (i,) in c.q("SELECT id FROM us_boards WHERE org = ? AND connector = ? ORDER BY id", (org, name))]
			if used:
				raise TicketError(f"connector {name} holds registered boards ({', '.join(used)}): remove those first")
			c.q("DELETE FROM us_connectors WHERE org = ? AND name = ?", (org, name))
		return {"removed": name}

	def add_board(self, bid: str, location: str = "", connector: str | None = None, title: str = "", org: str = ORG) -> dict:
		"""Register a board. location = a folder or a database URL + #board; with connector = the board's key in that database
		(default: bid). Only the registration: a folder must exist; a database board is created by boards.Boards.register (never later by opening it)."""
		from . import connectors as cn  # noqa: PLC0415
		from .store import NAME_RE  # noqa: PLC0415
		if not NAME_RE.match(bid or ""):
			raise TicketError(f"bad board id {bid!r}: lowercase a-z, 0-9, - _ (max 40)")
		location = (location or "").strip()
		if connector:
			if kind_of(self._connector(connector, org)[0]) == "s3":
				raise TicketError(f"connector {connector} is a bucket: boards live in a database connector; "
				                  f"a database board sends its attachments to the bucket with the board setting attachments: {{\"s3\": \"{connector}\"}}")
			location = location or bid
			if not NAME_RE.match(location):
				raise TicketError(f"bad board key {location!r} in connector {connector}: lowercase a-z, 0-9, - _ (max 40)")
		elif not location:
			raise TicketError("give the board's location (a folder or a database URL + #board) or a connector")
		elif cn.is_db(location):
			cn.split(location)  # says what is missing when there is no #board
			if _password(location) is not None:
				raise TicketError("a password in a board's address is not stored: add the database as a connector, then register the board with it")
		else:
			p = Path(location).expanduser()
			if not p.is_dir():
				raise TicketError(f"no folder {p.absolute().as_posix()}: create it (with an unblockd.json) first")
			location = p.absolute().as_posix()
		with self._tx() as c:
			if c.q("SELECT 1 FROM us_boards WHERE org = ? AND id = ?", (org, bid)):
				raise TicketError(f"board {bid} is already registered: remove it first")
			c.q("INSERT INTO us_boards (org, id, title, connector, location, settings, created) VALUES (?, ?, ?, ?, ?, '{}', ?)",
			    (org, bid, (title or "").strip()[:80], connector or None, location, _now()))
		return next(b for b in self.boards(org) if b["id"] == bid)

	def remove_board(self, bid: str, org: str = ORG) -> dict:
		"""Unregister: the board's tickets stay where they are. Its members go with it (sign-in, users.py), so a board added later
		under the same id starts with nobody."""
		with self._tx() as c:
			if not c.q("SELECT 1 FROM us_boards WHERE org = ? AND id = ?", (org, bid)):
				raise NotFound(f"no registered board {bid!r}")
			c.q("DELETE FROM us_boards WHERE org = ? AND id = ?", (org, bid))
			if c.q("SELECT 1 FROM us_members WHERE org = ? AND board = ?", (org, bid)):
				c.q("DELETE FROM us_members WHERE org = ? AND board = ?", (org, bid))
				c.q("INSERT INTO us_meta (k, v) VALUES ('users_version', ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", (secrets.token_hex(8),))
		return {"removed": bid, "note": "only the registration: the board's tickets are untouched"}

	# ---------- archived and deleted boards (boards.py "Archive and delete"; times are UTC ISO with a Z, compared as text) ----------
	def board_states(self, org: str = ORG) -> dict:
		"""{location: {board, state, purge_after, changed, changed_by, error}} of every board that is not active: ONE query (the
		board list reads it on every call; the table holds only archived and deleted boards)."""
		rows = self.c.q("SELECT location, board, state, purge_after, changed, changed_by, error FROM us_board_state WHERE org = ?", (org,))
		return {loc: {"board": b, "state": s, "purge_after": p, "changed": ch, "changed_by": by, "error": e} for loc, b, s, p, ch, by, e in rows}

	def set_board_state(self, location: str, board: str, state: str, now: str, by: str = "", purge_after: str = "",
	                    action: str = "", expect: str | None = None, org: str = ORG) -> None:
		"""Set one board's state (active = its row goes) and write the us_audit line, in one transaction. The row is read FOR
		UPDATE on Postgres (SQLite: the transaction already holds the write lock), so a purge claim can't commit in between: a
		board being moved to the trash (purging) is refused, and so is one whose state is no longer `expect` (what the caller
		saw: active = no row)."""
		with self._tx() as c:
			lock = " FOR UPDATE" if c.kind == "postgres" else ""
			row = c.q(f"SELECT state FROM us_board_state WHERE org = ? AND location = ?{lock}", (org, location))
			cur = row[0][0] if row else "active"
			if cur == "purging":
				raise TicketError(f"board {board} is being moved to the trash right now: try again in a minute")
			if expect is not None and cur != expect:
				raise TicketError(f"board {board} is {cur} now (it changed meanwhile): reload and try again")
			if state == "active":
				c.q("DELETE FROM us_board_state WHERE org = ? AND location = ? AND state <> 'purging'", (org, location))
			else:
				c.q("INSERT INTO us_board_state (org, location, board, state, purge_after, changed, changed_by, error) VALUES (?, ?, ?, ?, ?, ?, ?, '') "
				    "ON CONFLICT (org, location) DO UPDATE SET board = excluded.board, state = excluded.state, purge_after = excluded.purge_after, "
				    "changed = excluded.changed, changed_by = excluded.changed_by, error = '' WHERE us_board_state.state <> 'purging'",
				    (org, location, board, state, purge_after, now, by or ""))
			if action:
				c.q("INSERT INTO us_audit (org, at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?, ?)",
				    (org, _audit_at(now), by or "", action, board, purge_after and f"purge after {purge_after}"))

	def clear_board_state(self, location: str, org: str = ORG) -> None:
		"""Forget any state of a location: a NEW board made there (create, a re-registration) must not inherit an old row. A
		board being moved to the trash there right now is refused (its purge would remove the new board's members)."""
		with self._tx() as c:
			lock = " FOR UPDATE" if c.kind == "postgres" else ""
			if c.q(f"SELECT 1 FROM us_board_state WHERE org = ? AND location = ? AND state = 'purging'{lock}", (org, location)):
				raise TicketError(f"{location} is being moved to the trash right now: try again in a minute")
			c.q("DELETE FROM us_board_state WHERE org = ? AND location = ? AND state <> 'purging'", (org, location))

	def _count(self, sql: str, args: tuple) -> int:
		"""Run one UPDATE / DELETE on its own and return how many rows it changed."""
		c = self.c
		return c.db.execute(sql.replace("?", "%s") if c.kind == "postgres" else sql, args).rowcount

	def touch_purge(self, location: str, now: str, token: str, org: str = ORG) -> bool:
		"""The purge holder is still at work (a long export): its claim is not stale. False = the claim is no longer this
		process's (another one took it over, or the board was restored): the caller must stop and change nothing."""
		return self._count("UPDATE us_board_state SET changed = ? WHERE org = ? AND location = ? AND state = 'purging' AND token = ?",
		                   (now, org, location, token)) == 1

	def claim_purge(self, location: str, now: str, due: str, stale: str, token: str, org: str = ORG) -> bool:
		"""Take one due board for purging: ONE conditional UPDATE (deleting -> purging where purge_after <= due; or a purging row
		left by a process that died, changed before `stale`), which stores `token`. Only the process whose UPDATE changed the row
		purges it, and it checks the token is still its own (touch_purge) right before it moves or drops anything."""
		return self._count("UPDATE us_board_state SET state = 'purging', changed = ?, token = ? WHERE org = ? AND location = ? AND "
		                   "((state = 'deleting' AND purge_after <= ?) OR (state = 'purging' AND changed <= ?))",
		                   (now, token, org, location, due, stale)) == 1

	def purge_failed(self, location: str, error: str, token: str, org: str = ORG) -> None:
		"""Back to deleting (restorable, tried again later), with the error kept for the listing. Only while the claim is ours."""
		self.c.q("UPDATE us_board_state SET state = 'deleting', error = ? WHERE org = ? AND location = ? AND state = 'purging' AND token = ?",
		         (error[:500], org, location, token))

	def purge_done(self, location: str, board: str, now: str, token: str, registered: str | None = None, detail: str = "",
	               keep_members: bool = False, org: str = ORG) -> bool:
		"""The board is gone from unblockd: its state row, its members (they are kept while archived or deleting) and, for a
		registered board, its registration, in one transaction with the audit line. Only when the row is still this purge's
		(token): else nothing changes and the result is False. keep_members = leave the id's members (a row no listing had, whose id a live board has now)."""
		with self._tx() as c:
			lock = " FOR UPDATE" if c.kind == "postgres" else ""
			if not c.q(f"SELECT 1 FROM us_board_state WHERE org = ? AND location = ? AND state = 'purging' AND token = ?{lock}",
			           (org, location, token)):
				return False
			c.q("DELETE FROM us_board_state WHERE org = ? AND location = ?", (org, location))
			if registered:
				c.q("DELETE FROM us_boards WHERE org = ? AND id = ?", (org, registered))
			if not keep_members and c.q("SELECT 1 FROM us_members WHERE org = ? AND board = ?", (org, board)):
				c.q("DELETE FROM us_members WHERE org = ? AND board = ?", (org, board))
				c.q("INSERT INTO us_meta (k, v) VALUES ('users_version', ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v", (secrets.token_hex(8),))
			c.q("INSERT INTO us_audit (org, at, actor, action, target, detail) VALUES (?, ?, 'server', 'board.purge', ?, ?)",
			    (org, _audit_at(now), board, detail[:500]))
		return True


def _audit_at(z: str) -> str:
	"""A ...Z time as us_audit writes its times (users.py: ISO with microseconds and +00:00), so the log sorts as one."""
	return datetime.fromisoformat(z.replace("Z", "+00:00")).isoformat(timespec="microseconds")


class Broken(str):
	"""A location that can't be opened; opening it raises its message (boards.Boards.open)."""


def with_password(url: str, password: str | None) -> str:
	"""url with its password replaced by `password` (None = removed). The user name and everything else stay as written."""
	from urllib.parse import quote  # noqa: PLC0415
	scheme, sep, rest = url.partition("://")
	cut = min([i for i in (rest.find("/"), rest.find("?"), rest.find("#")) if i >= 0], default=len(rest))
	netloc, tail = rest[:cut], rest[cut:]
	user, at, host = netloc.rpartition("@")
	user = user.split(":", 1)[0] if at else ""
	if password is None:
		return f"{scheme}{sep}{user + '@' if user else ''}{host}{tail}"
	return f"{scheme}{sep}{user}:{quote(password, safe='')}@{host}{tail}"


def _password(url: str) -> str | None:
	from urllib.parse import urlsplit  # noqa: PLC0415
	try:
		return urlsplit(url.split("#")[0]).password
	except ValueError:
		return None


class _Tx:
	def __init__(self, c):
		self.c = c

	def __enter__(self):
		self.c.begin()
		return self.c

	def __exit__(self, et, ev, tb):
		self.c.end(et is None)
		return False


_WARNED: set[str] = set()


def warn_once(msg: str) -> None:
	if msg not in _WARNED:
		_WARNED.add(msg)
		print(f"unblockd: system database: {msg}", file=sys.stderr, flush=True)


def peek_states(url: str | None = None, timeout_s: float = 3, org: str = ORG) -> dict | None:
	"""us_board_state as {location: row}, read WITHOUT the upgrade check (the local CLI asks this on every command: it must never
	create, upgrade or wait long on the system database). None = no system database file yet; {} = no table yet (nothing
	archived). Unreachable or unreadable = TicketError "can't read board states ...": the caller refuses writes."""
	url = normalize(url or env("UNBLOCKD_SYSTEM_DB") or default_url())
	q = "SELECT location, board, state, purge_after, changed, changed_by, error FROM us_board_state WHERE org = ?"
	try:
		if url.startswith("sqlite:///"):
			import sqlite3  # noqa: PLC0415
			from urllib.parse import quote, unquote  # noqa: PLC0415
			f = Path(unquote(url[len("sqlite:///"):]))
			if not f.exists():
				return None
			def read(opts: str):
				db = sqlite3.connect(f"file:{quote(f.as_posix())}?{opts}", uri=True, timeout=timeout_s)
				try:
					return db.execute(q, (org,)).fetchall()
				finally:
					db.close()
			try:
				try:
					rows = read("mode=ro")
				except sqlite3.OperationalError as e:
					if "no such table" in str(e) or not re.search(r"unable to open|readonly|read-only", str(e)):
						raise
					# mode=ro still writes -shm / -wal beside a WAL database: a folder this user can't write. Read the file as it is,
					# but only when no change waits in its -wal file (immutable would not see it: an archive could read as active).
					how = ("this user can't open it (its folder must be writable for SQLite to read it safely); give this user write "
					       "access to that folder, or run the command through the server (UNBLOCKD_URL)")
					wal = Path(str(f) + "-wal")
					try:
						pending = wal.is_file() and wal.stat().st_size > 0
					except OSError:
						pending = True
					if pending:
						raise TicketError(f"{e}: {how}") from None
					try:
						rows = read("mode=ro&immutable=1")
					except sqlite3.OperationalError as e2:
						if "no such table" in str(e2):
							raise
						raise TicketError(f"{e2}: {how}") from None
			except sqlite3.OperationalError as e:
				if "no such table" in str(e):
					return {}
				raise
		else:
			try:
				import psycopg  # noqa: PLC0415
			except ImportError:
				raise TicketError("the system database is on Postgres, which needs the psycopg package") from None
			with psycopg.connect(url, autocommit=True, connect_timeout=max(1, int(timeout_s))) as db:
				try:
					rows = db.execute(q.replace("?", "%s"), (org,)).fetchall()
				except psycopg.errors.UndefinedTable:
					return {}
	except TicketError as e:
		raise TicketError(f"can't read board states from the system database {_redact(url)}: {e}") from None
	except Exception as e:  # noqa: BLE001 - any driver error: unknown state, so writes are refused
		raise TicketError(f"can't read board states from the system database {_redact(url)}: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}") from None
	return {loc: {"board": b, "state": s, "purge_after": p, "changed": ch, "changed_by": by, "error": e} for loc, b, s, p, ch, by, e in rows}


def from_env() -> System:
	return System(env("UNBLOCKD_SYSTEM_DB"))
