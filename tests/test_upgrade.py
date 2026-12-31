"""Built-in database upgrades + `db status` / `db upgrade` (CORE-38): an older database is upgraded on start, all or nothing
on SQL; a newer one is refused; UNBLOCKD_AUTO_UPGRADE=0 leaves it to `db upgrade`. SQLite always; Postgres / MongoDB when
UNBLOCKD_TEST_PG / UNBLOCKD_TEST_MONGO(_RS) are set; the Mongo step runner also against a small fake."""
import contextlib
import hashlib
import inspect
import io
import json
import os
import re
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from unblockd import cli, sql, upgrade
from unblockd import mongo as mg
from unblockd import system as sy
from unblockd.errors import TicketError
from unblockd.store import Store

PG = os.environ.get("UNBLOCKD_TEST_PG")
MONGO = os.environ.get("UNBLOCKD_TEST_MONGO_RS") or os.environ.get("UNBLOCKD_TEST_MONGO")
EXTRA = "CREATE TABLE ub_extra (x TEXT); INSERT INTO ub_extra (x) VALUES ('{NOW}')"
S = sql.SCHEMA  # the schema a database this unblockd makes has (one more step below = what an upgrade adds)


class SqlUpgradeTest(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
		self.addCleanup(tmp.cleanup)
		self.addCleanup(sql.disconnect)
		self.tmp = Path(tmp.name)
		self.file = self.tmp / "b.db"
		self.url = "sqlite:///" + self.file.as_posix()
		Store(self.url + "#pay").create({"title": "made by schema 1"}, prefix="PAY")  # a database an older unblockd made
		sql.disconnect()
		env = mock.patch.dict(os.environ, {upgrade.ENV: ""})
		env.start()
		self.addCleanup(env.stop)

	def raw(self, q):
		db = sqlite3.connect(self.file)
		try:
			return db.execute(q).fetchall()
		finally:
			db.close()

	def test_an_older_database_upgrades_on_start(self):
		err = io.StringIO()
		with mock.patch.object(sql, "STEPS", sql.STEPS + [EXTRA]), contextlib.redirect_stderr(err):
			self.assertEqual(Store(self.url + "#pay").list()[0]["title"], "made by schema 1")
		self.assertEqual(self.raw("SELECT v FROM ub_meta WHERE k = 'schema'"), [(str(sql.SCHEMA + 1),)])
		self.assertEqual(len(self.raw("SELECT x FROM ub_extra")), 1)
		self.assertIn(f"upgraded {self.url} from schema {S} to {S + 1}", err.getvalue())

	def test_all_or_nothing(self):
		bad = "CREATE TABLE ub_extra (x TEXT); CREATE TABLE ub_extra (x TEXT)"  # the second statement fails
		with mock.patch.object(sql, "STEPS", sql.STEPS + [bad]), self.assertRaises(Exception):
			Store(self.url + "#pay")
		self.assertEqual(self.raw("SELECT v FROM ub_meta WHERE k = 'schema'"), [(str(S),)])
		self.assertEqual(self.raw("SELECT name FROM sqlite_master WHERE name = 'ub_extra'"), [])
		with mock.patch.object(sql, "STEPS", sql.STEPS + [EXTRA]), contextlib.redirect_stderr(io.StringIO()):  # the refused connection was not kept
			Store(self.url + "#pay")
		self.assertEqual(self.raw("SELECT v FROM ub_meta WHERE k = 'schema'"), [(str(S + 1),)])

	def test_a_newer_database_is_refused(self):
		self.raw("SELECT 1")
		db = sqlite3.connect(self.file)
		db.execute("UPDATE ub_meta SET v = '7' WHERE k = 'schema'")
		db.commit()
		db.close()
		with self.assertRaisesRegex(TicketError, rf"set up by a newer unblockd \(schema 7, this one knows {S}\): upgrade unblockd"):
			Store(self.url + "#pay")
		self.assertIn("newer", sql.schema(self.url)["error"])  # status reports it instead

	def test_automatic_off_then_db_upgrade(self):
		with mock.patch.dict(os.environ, {upgrade.ENV: "0"}), mock.patch.object(sql, "STEPS", sql.STEPS + [EXTRA]):
			with self.assertRaisesRegex(TicketError, f"schema {S} and this unblockd needs {S + 1}; automatic upgrades are off .*db upgrade"):
				Store(self.url + "#pay")
			fresh = "sqlite:///" + (self.tmp / "new.db").as_posix()
			self.assertEqual(Store(fresh + "#n").list(), [])  # a new database is set up either way
			self.assertEqual(sql.schema(self.url), {"database": self.url, "kind": "sqlite", "schema": S, "latest": S + 1})
			out = io.StringIO()
			with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
				self.assertEqual(cli.main(["db", "upgrade", "--url", self.url]), 0)
			self.assertEqual(json.loads(out.getvalue())[0]["upgraded_from"], S)
			self.assertEqual(len(Store(self.url + "#pay").list()), 1)
		self.assertIn("newer unblockd", sql.schema(self.url)["error"])  # steps unpatched again: the database is now ahead of this code

	def test_cli_status_lists_every_database(self):
		sysfile = self.tmp / "sys" / "system.db"
		missing = "sqlite:///" + (self.tmp / "never.db").as_posix()
		env = {"UNBLOCKD_SYSTEM_DB": str(sysfile), "UNBLOCKD_BOARDS": os.pathsep.join([self.url + "#pay", missing + "#x"]), "TICKETS_DIR": "", "UNBLOCKD_ROOT": ""}
		out = io.StringIO()
		with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
			self.assertEqual(cli.main(["db", "status"]), 0)
		rows = json.loads(out.getvalue())
		self.assertEqual([r["schema"] for r in rows], [0, S, 0])
		self.assertIn("not created yet", rows[0]["note"])
		self.assertFalse(sysfile.exists())  # status changes nothing
		self.assertFalse((self.tmp / "never.db").exists())
		with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
			self.assertEqual(cli.main(["db", "upgrade"]), 0)
		self.assertTrue(sysfile.exists())
		sy.System(str(sysfile)).close()

	def test_waiting_while_another_server_upgrades(self):
		holder = sqlite3.connect(self.file, isolation_level=None)  # another unblockd, mid-upgrade: it holds the write lock
		self.addCleanup(holder.close)
		holder.execute("BEGIN IMMEDIATE")
		with mock.patch.object(sql, "BUSY_S", 1), mock.patch.object(sql, "STEPS", sql.STEPS + [EXTRA]):
			with self.assertRaisesRegex(TicketError, rf"^another unblockd is upgrading {self.url}; try again in a minute$"):
				sql.connect(self.url)
		holder.execute("ROLLBACK")
		with mock.patch.object(sql, "BUSY_S", 1):
			sql.connect(self.url)  # a current database is only read: the held lock never stops it
			sql.disconnect()
			holder.execute("BEGIN IMMEDIATE")
			sql.connect(self.url)

	def test_a_current_read_only_database_connects(self):
		os.chmod(self.file, stat.S_IREAD)
		self.addCleanup(os.chmod, self.file, stat.S_IREAD | stat.S_IWRITE)
		sql.connect(self.url)  # no DDL, no write transaction when nothing is missing
		self.assertEqual(sql.schema(self.url)["schema"], sql.SCHEMA)
		sql.disconnect()
		with mock.patch.object(sql, "STEPS", sql.STEPS + [EXTRA]):
			with self.assertRaisesRegex(TicketError, rf"needs an upgrade \(schema {S} to {S + 1}\) and this database user can't change its "
			                            r"schema .*: run `python -m unblockd.cli db upgrade` as the database owner"):
				sql.connect(self.url)


class InsufficientPrivilege(Exception):  # the name psycopg gives Postgres' 42501
	pass


class _FakePg:
	"""A Postgres connection that records statements; DDL is refused like for an app user without CREATE rights."""
	kind = "postgres"

	def __init__(self, have):
		self.have, self.sent = have, []

	def begin(self):
		self.sent.append("BEGIN")

	def end(self, ok):
		self.sent.append("COMMIT" if ok else "ROLLBACK")

	def q(self, stmt, args=()):
		self.sent.append(stmt)
		if stmt.startswith("SELECT to_regclass"):
			return [("ub_meta",)]
		if stmt.startswith("SELECT v FROM"):
			return [(str(self.have),)]
		if stmt.startswith(("CREATE", "INSERT")):
			raise InsufficientPrivilege("permission denied for schema public")
		return [(None,)]


class PostgresPrivilegeTest(unittest.TestCase):
	def test_current_schema_needs_no_create_right(self):
		c = _FakePg(1)
		self.assertEqual(upgrade.sql(c, "ub_meta", ["CREATE TABLE a (x TEXT)"], "pg")["schema"], 1)
		self.assertFalse([s for s in c.sent if s.startswith(("CREATE", "BEGIN", "SELECT pg_advisory"))], c.sent)

	def test_upgrade_without_the_right_says_who_can(self):
		c = _FakePg(1)
		with mock.patch.dict(os.environ, {upgrade.ENV: ""}):
			with self.assertRaisesRegex(TicketError, r"^pg needs an upgrade \(schema 1 to 2\) .*permission denied for schema public.*"
			                            r"run `python -m unblockd.cli db upgrade` as the database owner$"):
				upgrade.sql(c, "ub_meta", ["CREATE TABLE a (x TEXT)", "CREATE TABLE b (x TEXT)"], "pg")
		self.assertEqual(c.sent[-1], "ROLLBACK")


# Released steps, never to be edited (a change is a NEW step appended to STEPS). sha256 of each step's SQL text (sql.py,
# system.py) or of its function's source (mongo.py). A new release adds its steps' hashes here.
RELEASED = {
	"sql": ["2dd1092658bbe54d642014f446cf948ffbb5f0b9a9ec97922c094993bc02164c"],
	"system": ["f35c5c7dc7e3e01ad0b31610de3781460ba0ddab8f2365de412d5f1ac8fb3c3a"],
	"mongo": ["e9eda0e739591f20826ef69d7e3159fae62d050ce597f4ff39f6d4d7e68c719b"],
}


def unsafe(step) -> list[str]:
	"""Why this SQL step can't run in upgrade.sql: one transaction for all steps, statements cut at every ';'. A step that is a
	function sends its own statements (nothing is cut, '?' is its parameter): only what no transaction takes is looked for."""
	quoted = re.compile(r"'(?:[^']|'')*'|\"[^\"]*\"|\$(\w*)\$.*?\$\1\$|--[^\n]*|/\*.*?\*/", re.S)
	bare = quoted.sub(" ", step) if isinstance(step, str) else ""
	rules = (("CONCURRENTLY", r"\bCONCURRENTLY\b"), ("ALTER TYPE ... ADD VALUE", r"\bALTER\s+TYPE\b[^;]*\bADD\s+VALUE\b"), ("VACUUM", r"\bVACUUM\b"),
	         ("its own transaction", r"(?:^|;)\s*(?:BEGIN|COMMIT|ROLLBACK|END)\b"))
	if not isinstance(step, str):
		return [why for why, rx in rules[:3] if re.search(rx, inspect.getsource(step), re.I)]
	return (["';' inside quotes or a comment"] if any(";" in m.group() for m in quoted.finditer(step)) else []) + \
		(["'?' (read as a parameter on Postgres)"] if "?" in step else []) + [why for why, rx in rules if re.search(rx, bare, re.I)]


def _good_step(c, now):
	for name in ("a", "b"):
		c.q("INSERT INTO t VALUES (?); ", (name,))


def _bad_step(c, now):
	c.q("CREATE INDEX CONCURRENTLY i ON t (a)")


class SafeStepsTest(unittest.TestCase):
	def test_a_step_that_is_a_function(self):
		self.assertEqual((unsafe(_good_step), unsafe(_bad_step)), ([], ["CONCURRENTLY"]))

	def test_every_step_runs_in_one_transaction(self):
		for name, steps in (("sql", sql.STEPS), ("system", sy.STEPS)):
			for n, step in enumerate(steps):
				self.assertEqual(unsafe(step), [], f"{name}.py STEPS[{n}]: see the rule in upgrade.py's docstring")

	def test_what_is_refused(self):
		for step, why in (("CREATE INDEX concurrently i ON t (a)", ["CONCURRENTLY"]),
		                  ("ALTER TYPE mood\n\tADD VALUE 'ok'", ["ALTER TYPE ... ADD VALUE"]),
		                  ("INSERT INTO t VALUES ('a;b')", ["';' inside quotes or a comment"]),
		                  ("INSERT INTO t VALUES ('it''s; b')", ["';' inside quotes or a comment"]),
		                  ("CREATE FUNCTION f() AS $$ BEGIN; END $$", ["';' inside quotes or a comment"]),
		                  ("CREATE TABLE t (a TEXT) -- first; then", ["';' inside quotes or a comment"]),
		                  ("VACUUM t", ["VACUUM"]),
		                  ("CREATE TABLE t (a TEXT); COMMIT", ["its own transaction"]),
		                  ("CREATE TRIGGER g AFTER INSERT ON t BEGIN DELETE FROM u; END", ["its own transaction"]),
		                  ("DELETE FROM t WHERE a ? 'k'", ["'?' (read as a parameter on Postgres)"]),
		                  ("UPDATE t SET a = 'why?'", ["'?' (read as a parameter on Postgres)"]),
		                  ("CREATE TABLE t (a TEXT); INSERT INTO t VALUES ('CONCURRENTLY'); ALTER TYPE x RENAME TO y; ALTER TABLE t ADD value TEXT", [])):
			self.assertEqual(unsafe(step), why, step)


class ReleasedStepsTest(unittest.TestCase):
	def test_released_steps_never_change(self):
		mods = {"sql": (sql, "unblockd/sql.py"), "system": (sy, "unblockd/system.py"), "mongo": (mg, "unblockd/mongo.py")}
		for name, hashes in RELEASED.items():
			mod, path = mods[name]
			steps = mod.STEPS
			self.assertGreaterEqual(len(steps), len(hashes), f"{path}: a released upgrade step was removed")
			for n, want in enumerate(hashes):
				step = steps[n]
				text = step if isinstance(step, str) else inspect.getsource(step)
				got = hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()
				self.assertEqual(got, want, f"{path}: released upgrade step {n + 1} (STEPS[{n}]) was edited. Databases already at "
				                 "this schema never run it again: put it back as it was and append the change as a new step")


class SystemUpgradeTest(unittest.TestCase):
	def test_system_database_upgrades_and_refuses_newer(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			s = sy.System(str(Path(d) / "s.db"))
			s.info()
			s.close()
			step = "CREATE TABLE us_example (org TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY (org, id))"  # how a later step adds a table
			with mock.patch.object(sy, "STEPS", sy.STEPS + [step]), contextlib.redirect_stderr(io.StringIO()):
				self.assertEqual(s.info()["boards"], 0)
				s.c.q("SELECT org, id FROM us_example")
				s.close()
			with self.assertRaisesRegex(TicketError, "the system database .* newer unblockd"):
				s.info()
			s.close()


class BoardStateTokenTest(unittest.TestCase):
	def test_schema_3_without_token_upgrades_to_4_and_purges(self):
		"""A system database that applied step 3 (us_board_state without `token`) gets it from step 4; claims then work."""
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			f = Path(d) / "s.db"
			with mock.patch.object(sy, "STEPS", sy.STEPS[:3]):
				s = sy.System(str(f))
				self.assertEqual(s.info()["schema"], 3)
				s.set_board_state("/x/tickets", "x", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
				s.close()
			s = sy.System(str(f))
			try:
				self.assertEqual(s.info()["schema"], 4)
				self.assertTrue(s.claim_purge("/x/tickets", "2026-12-02T00:00:00Z", "2026-12-02T00:00:00Z", "2026-12-01T00:00:00Z", "t1"))
				self.assertTrue(s.purge_done("/x/tickets", "x", "2026-12-02T00:00:00Z", "t1"))
				self.assertEqual(s.board_states(), {})
			finally:
				s.close()


class _Coll:
	def __init__(self):
		self.docs = {}

	def find_one(self, q):
		return self.docs.get(q["_id"])

	def update_one(self, q, u, upsert=False):
		d = self.docs.setdefault(q["_id"], {"_id": q["_id"], "v": 0})
		d["v"] = max(d["v"], u["$max"]["v"])


class _Db:
	def __init__(self):
		self.ub_meta = _Coll()
		self.ran = []


class MongoRunnerTest(unittest.TestCase):
	def test_steps_one_at_a_time(self):
		db = _Db()
		steps = [lambda d: d.ran.append(1), lambda d: d.ran.append(2)]
		self.assertEqual(upgrade.mongo(db, steps, "m")["schema"], 2)
		self.assertEqual(db.ran, [1, 2])
		db.ub_meta.docs["schema"]["v"] = 1
		boom = [lambda d: d.ran.append(1), lambda d: d.ran.append(2), lambda d: 1 / 0]
		with self.assertRaises(ZeroDivisionError):
			upgrade.mongo(db, boom, "m")
		self.assertEqual(db.ub_meta.docs["schema"]["v"], 2)  # the steps that finished count: the next start resumes at step 3
		with mock.patch.dict(os.environ, {upgrade.ENV: "0"}):
			with self.assertRaisesRegex(TicketError, "automatic upgrades are off"):
				upgrade.mongo(db, boom, "m")
		db.ub_meta.docs["schema"]["v"] = 9
		with self.assertRaisesRegex(TicketError, "newer unblockd"):
			upgrade.mongo(db, steps, "m")
		self.assertIn("newer", upgrade.mongo(db, steps, "m", "status")["error"])


@unittest.skipUnless(PG, "set UNBLOCKD_TEST_PG to a Postgres URL")
class PostgresUpgradeTest(unittest.TestCase):
	def test_status_and_upgrade(self):
		sql.connect(PG)
		self.addCleanup(sql.disconnect)
		self.assertEqual(sql.schema(PG)["kind"], "postgres")
		self.assertEqual(sql.schema(PG, "upgrade")["schema"], sql.SCHEMA)


@unittest.skipUnless(MONGO, "set UNBLOCKD_TEST_MONGO to a MongoDB URL")
class MongoUpgradeTest(unittest.TestCase):
	def test_status(self):
		self.assertEqual(mg.schema(MONGO, "upgrade")["schema"], mg.SCHEMA)
		self.assertEqual(mg.schema(MONGO)["kind"], "mongo")


if __name__ == "__main__":
	unittest.main()
