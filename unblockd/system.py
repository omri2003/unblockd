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

Registered boards appear in the board list after the boards found by scanning (UNBLOCKD_ROOT, TICKETS_DIR, UNBLOCKD_BOARDS).
Connections are per thread (sql._Conn: SQLite in WAL mode, or psycopg), like the SQL connector's.
"""
from __future__ import annotations

import json
import os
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
]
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
		"""For the start-up line: where the key comes from, how many passwords are stored, and whether the key reads them."""
		from . import secret as sk  # noqa: PLC0415
		n = self.c.q("SELECT COUNT(*) FROM us_connectors WHERE secret IS NOT NULL")[0][0]
		out = {"key": sk.source(self), "passwords": n}
		row = self.c.q("SELECT v FROM us_meta WHERE k = 'key_check'")
		if row and n:
			try:
				sk.decrypt(self, row[0][0])
			except TicketError as e:
				out["error"] = str(e)
		return out

	def check_key(self) -> str | None:
		"""CORE-98: every server sharing this database must use the key its passwords were stored with. Raises KeyMismatch when
		passwords are stored and this key does not open key_check (web / mcp_server --http refuse to start on it). Returns a
		warning when it can't tell (no cryptography package here), else None (right key, no key_check yet, or no password)."""
		from . import secret as sk  # noqa: PLC0415
		row = self.c.q("SELECT v FROM us_meta WHERE k = 'key_check'")
		n = self.c.q("SELECT COUNT(*) FROM us_connectors WHERE secret IS NOT NULL")[0][0]
		if not row or not n:
			return None  # nothing is encrypted yet: the first stored password records the key
		try:
			import cryptography  # noqa: F401, PLC0415
		except ImportError:
			return f"can't check the secret key against {self.where}: the cryptography package is missing (pip install \"unblockd[secrets]\")"
		try:
			sk.key(self)  # too short, unreadable: its own message
		except TicketError as e:
			raise KeyMismatch(f"refusing to start: {e}") from None
		try:
			if sk.decrypt(self, row[0][0]) == sk.CHECK:
				return None
		except TicketError:
			pass
		raise KeyMismatch(
			f"refusing to start: the secret key ({sk.source(self)}) does not match the one the system database {self.where} "
			f"stored its {n} connector password(s) with. Every server sharing that database must use the same key: give this one "
			"the others' UNBLOCKD_SECRET_KEY (or put the old secret.key back). Key lost: re-enter each password with "
			"python -m unblockd.cli system set-password NAME --password-stdin, then start again.")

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
		"""Unregister: the board's tickets stay where they are."""
		with self._tx() as c:
			if not c.q("SELECT 1 FROM us_boards WHERE org = ? AND id = ?", (org, bid)):
				raise NotFound(f"no registered board {bid!r}")
			c.q("DELETE FROM us_boards WHERE org = ? AND id = ?", (org, bid))
		return {"removed": bid, "note": "only the registration: the board's tickets are untouched"}


class KeyMismatch(TicketError):
	"""The secret key does not open the system database's key_check (CORE-98): a server must not start with it."""


def refuse_wrong_key(system: System | None) -> None:
	"""web.main and mcp_server --http, at start: exit with System.check_key's how-to-fix message on a mismatched secret key.
	Any other problem (database unreachable, ...) is left to the start-up lines: the scanned boards still work."""
	if system is None:
		return
	try:
		warn = system.check_key()
	except KeyMismatch as e:
		raise SystemExit(str(e)) from None
	except Exception:  # noqa: BLE001
		return
	if warn:
		print(f"unblockd: {warn}", file=sys.stderr, flush=True)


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


def from_env() -> System:
	return System(env("UNBLOCKD_SYSTEM_DB"))
