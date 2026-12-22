"""Archive and delete boards with a 24 h undo (CORE-170, boards.py "Archive and delete"): the upgrade step, read-only archived
boards on every front door (REST, MCP, local and remote CLI), deleted boards hidden and restorable, the purge (trash folder, git
repo intact, one purger, a failed rename stays deleting, a database board exported then dropped), roles and worker refusals."""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from unblockd import boards as bd
from unblockd import cli, web
from unblockd import connectors as cn
from unblockd import store as st
from unblockd import system as sy
from unblockd.boards import Boards
from unblockd.store import Store

from .test_access import Env

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
MSG = ("board alpha is archived: an admin of alpha can unarchive it from the board menu "
       "(or: python -m unblockd.cli boards unarchive alpha)")


class Clock:
	"""boards.NOW, moved by hand."""

	def __init__(self, tc: unittest.TestCase):
		self.t = T0
		p = mock.patch.object(bd, "NOW", lambda: self.t)
		p.start()
		tc.addCleanup(p.stop)
		bd._RETRY.clear()
		tc.addCleanup(bd._RETRY.clear)

	def later(self, hours: float) -> None:
		self.t += timedelta(hours=hours)


def _mcp():
	try:
		from unblockd import mcp_server as m
	except ImportError:
		return None
	return m


class UpgradeTest(unittest.TestCase):
	def test_step_3_adds_the_state_table(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			f = Path(d) / "s.db"
			with mock.patch.object(sy, "STEPS", sy.STEPS[:2]):
				s = sy.System(str(f))
				self.assertEqual(s.info()["schema"], 2)
				s.close()
			s = sy.System(str(f))
			self.assertEqual(s.info()["schema"], len(sy.STEPS))
			self.assertEqual(s.board_states(), {})
			s.close()
			db = sqlite3.connect(f)
			cols = [r[1] for r in db.execute("PRAGMA table_info(us_board_state)")]
			db.close()
			self.assertEqual(cols, ["org", "location", "board", "state", "purge_after", "changed", "changed_by", "error", "token"])


class ArchiveTest(unittest.TestCase):
	"""Sign-in off (solo install): every write on an archived board refused, reads fine."""

	def setUp(self):
		self.clock = Clock(self)
		self.e = Env(self, users=False, system=True)
		self.e.alpha.create({"title": "first"}, tid="A-1")

	def patch(self, bid, state, **kw):
		return self.e.req("PATCH", f"/api/boards/{bid}", {"state": state, **kw})

	def test_archive_refuses_every_write_and_unarchive_undoes_it(self):
		e = self.e
		code, body, _ = self.patch("alpha", "archived")
		self.assertEqual((code, body), (200, {"id": "alpha", "state": "archived"}))
		self.assertEqual(self.patch("alpha", "archived")[:2], (200, {"id": "alpha", "state": "archived"}))  # same again: no change
		rows = {r["id"]: r for r in e.req("GET", "/api/boards")[1]}
		self.assertEqual((rows["alpha"]["state"], rows["alpha"]["tickets"], rows["beta"]["state"]), ("archived", 1, "active"))
		self.assertEqual(e.req("GET", "/api/b/alpha/tickets")[0], 200)
		self.assertEqual(e.req("GET", "/api/b/alpha/tickets/A-1")[0], 200)
		self.assertEqual(e.req("GET", "/api/b/alpha/meta")[0], 200)
		writes = (("POST", "/api/b/alpha/tickets", {"prefix": "A", "title": "no"}), ("PATCH", "/api/b/alpha/tickets/A-1", {"priority": "P1"}),
		          ("POST", "/api/b/alpha/tickets/A-1/notes", {"text": "x"}), ("POST", "/api/b/alpha/claim", {"agent": "backend-1"}),
		          ("POST", "/api/b/alpha/tickets/A-1/claim", {"agent": "backend-2"}), ("POST", "/api/b/alpha/tickets/A-1/files", {"name": "a.txt", "content": "x"}),
		          ("DELETE", "/api/b/alpha/tickets/A-1/files/a.txt", None), ("PATCH", "/api/b/alpha/config", {"changes": {"wip_limit": 3}}),
		          ("PUT", "/api/b/alpha/docs/docs/new.md", {"text": "x"}), ("DELETE", "/api/b/alpha/tickets/A-1", None),
		          ("POST", "/api/b/alpha/architecture/components", {"key": "api", "title": "API"}), ("DELETE", "/api/b/alpha/overlaps", None),
		          ("POST", "/api/b/alpha/profiles", {"profile": {"name": "ui"}}))
		for m, p, b in writes:
			code, body, _ = e.req(m, p, b)
			self.assertEqual((code, body), (400, {"error": MSG}), f"{m} {p}")
		self.assertEqual(Store(e.root / "alpha" / "tickets").get("A-1")["notes"], [])
		self.assertFalse((e.root / "alpha" / "docs" / "new.md").exists())
		self.assertEqual(e.req("GET", "/api/needs")[1], [])
		self.assertEqual(self.patch("alpha", "active")[:2], (200, {"id": "alpha", "state": "active"}))
		self.assertEqual(e.req("POST", "/api/b/alpha/tickets/A-1/notes", {"text": "x"})[0], 200)
		audit = [(a, t) for a, t in e.sys.c.q("SELECT action, target FROM us_audit WHERE action LIKE 'board.%' ORDER BY at")]
		self.assertEqual(audit, [("board.archive", "alpha"), ("board.unarchive", "alpha")])

	def test_reads_never_fail_on_an_expired_claim(self):
		e = self.e
		e.alpha.claim("backend-1", tid="A-1")
		f = e.alpha.rt / "claims.json"
		claims = json.loads(f.read_text(encoding="utf-8"))
		claims["A-1"]["heartbeat_at"] = claims["A-1"]["claimed_at"] = "2020-01-01T00:00:00+00:00"
		f.write_text(json.dumps(claims), encoding="utf-8")
		before = f.read_bytes()
		self.assertEqual(self.patch("alpha", "archived")[0], 200)
		code, ts, _ = e.req("GET", "/api/b/alpha/tickets")
		self.assertEqual(code, 200)
		self.assertIsNone(ts[0]["claim"])  # an expired claim is not listed
		self.assertEqual(e.req("GET", "/api/b/alpha/next")[0], 200)
		self.assertEqual(f.read_bytes(), before)  # nothing written: the sweep is skipped

	def test_boards_cache_changes_with_the_state(self):
		e = self.e
		_, _, h1 = e.req("GET", "/api/boards")
		self.patch("alpha", "archived")
		_, rows, h2 = e.req("GET", "/api/boards")
		self.assertNotEqual(dict(h1)["ETag"], dict(h2)["ETag"])
		self.assertEqual(rows[0]["state"], "archived")

	def test_mcp(self):
		m = _mcp()
		if m is None:
			self.skipTest("mcp not installed")
		self.patch("alpha", "archived")
		with mock.patch.object(m, "BOARDS", self.e.boards), mock.patch.object(m, "USERS", None):
			self.assertEqual({r["id"]: r["state"] for r in m.list_boards()}, {"alpha": "archived", "beta": "active"})
			self.assertEqual([t["id"] for t in m.list_tickets(board="alpha")], ["A-1"])
			for call in (lambda: m.create_ticket(title="no", prefix="A", board="alpha", by="omri"), lambda: m.add_note(id="A-1", text="x", board="alpha", by="omri"),
			             lambda: m.attach_file(id="A-1", name="a.txt", content="x", board="alpha"),
			             lambda: m.claim_ticket(id="A-1", agent="backend-1", board="alpha")):
				with self.assertRaises(Exception) as c:
					call()
				self.assertIn("board alpha is archived", str(c.exception))
			self.patch("alpha", "deleting")
			self.assertEqual([(r["id"], r["state"]) for r in m.list_boards()], [("alpha", "deleting"), ("beta", "active")])
			with self.assertRaisesRegex(Exception, "^no board 'alpha'"):
				m.list_tickets(board="alpha")

	def test_cli_local_and_remote(self):
		e = self.e
		env = {"UNBLOCKD_SYSTEM_DB": e.sys.url, "UNBLOCKD_SYSTEM_DB_FILE": "", "UNBLOCKD_ROOT": str(e.root), "TICKETS_DIR": "",
		       "UNBLOCKD_BOARDS": "", "UNBLOCKD_URL": ""}

		def run(*args, url=""):
			out = io.StringIO()
			with mock.patch.dict(os.environ, {**env, "UNBLOCKD_URL": url}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
				code = cli.main(["--json", *args])
			return code, json.loads(out.getvalue())
		self.assertEqual(run("boards", "archive", "alpha"), (0, {"id": "alpha", "state": "archived"}))
		d = str(e.root / "alpha" / "tickets")
		self.assertEqual(run("--dir", d, "list")[0], 0)
		code, err = run("--dir", d, "note", "A-1", "hi")
		self.assertEqual((code, err["error"]), (1, MSG))
		code, err = run("--dir", d, "create", "--prefix", "A", "--title", "no")
		self.assertEqual((code, err["error"]), (1, MSG))
		rem = cli.Remote(e.origin, board="alpha")
		with self.assertRaisesRegex(st.TicketError, "board alpha is archived"):
			rem.add_note("A-1", "human", "x")
		self.assertEqual(rem.get("A-1")["id"], "A-1")
		self.assertEqual(run("boards", "unarchive", "alpha", url=e.origin), (0, {"id": "alpha", "state": "active"}))
		self.assertEqual(run("--dir", d, "note", "A-1", "hi")[0], 0)
		self.assertEqual(run("boards", "delete", "alpha")[1]["state"], "deleting")
		code, err = run("--dir", d, "list")
		self.assertEqual(code, 1)
		self.assertIn("board alpha is deleted", err["error"])
		self.assertEqual(run("boards", "restore", "alpha")[1], {"id": "alpha", "state": "active"})

	def test_no_system_database(self):
		e = Env(self, users=False, system=False)
		code, body, _ = e.req("PATCH", "/api/boards/alpha", {"state": "archived"})
		self.assertEqual((code, body), (400, {"error": bd.NEEDS_SYSTEM}))
		self.assertEqual(e.req("GET", "/api/b/alpha/tickets")[0], 200)
		self.assertEqual(e.req("GET", "/api/boards")[1][0]["state"], "active")

	def test_bad_requests(self):
		self.assertEqual(self.patch("alpha", "gone")[:2], (400, {"error": "state must be one of active, archived, deleting"}))
		self.assertEqual(self.e.req("PATCH", "/api/boards/alpha", {"state": "archived", "x": 1})[0], 400)
		self.assertEqual(self.patch("nope", "archived")[0], 404)
		self.assertEqual(self.e.req("GET", "/api/boards/alpha")[:2], (404, {"error": "not found"}))

	def test_worker_shaped_by_refused(self):
		code, body, _ = self.patch("alpha", "deleting", by="backend-1")
		self.assertEqual(code, 400)
		self.assertIn("is a worker: ask a person", body["error"])
		self.assertEqual(self.e.req("GET", "/api/boards")[1][0]["state"], "active")


class DeleteTest(unittest.TestCase):
	def setUp(self):
		self.clock = Clock(self)
		self.e = Env(self, users=False, system=True)
		self.e.alpha.create({"title": "first"}, tid="A-1")

	def patch(self, bid, state):
		return self.e.req("PATCH", f"/api/boards/{bid}", {"state": state})

	def test_delete_hides_and_restore_brings_it_back(self):
		e = self.e
		code, body, _ = self.patch("alpha", "deleting")
		self.assertEqual(code, 200)
		self.assertEqual(body, {"id": "alpha", "state": "deleting", "purge_after": "2026-12-02T12:00:00Z",
		                        "trash": (e.root.resolve() / ".unblockd-trash").as_posix()})
		rows = e.req("GET", "/api/boards")[1]
		self.assertEqual(rows[0], {"id": "alpha", "title": "Alpha", "state": "deleting", "purge_after": "2026-12-02T12:00:00Z"})
		for p in ("/api/b/alpha/tickets", "/api/b/alpha/meta", "/api/needs?board=alpha"):
			self.assertEqual(e.req("GET", p)[0], 404, p)
		self.assertNotIn("alpha", e.boards.all())
		self.assertEqual(list(Boards([str(e.root)], system=e.sys).all()), ["beta"])  # a rescan keeps it hidden
		self.clock.later(23.9)
		self.assertEqual(list(e.boards.all()), ["beta"])
		self.assertTrue((e.root / "alpha" / "tickets" / "A-1.json").is_file())
		self.assertEqual(self.patch("alpha", "active")[:2], (200, {"id": "alpha", "state": "active"}))
		self.assertEqual([t["id"] for t in e.req("GET", "/api/b/alpha/tickets")[1]], ["A-1"])

	def test_a_new_board_may_not_take_a_deleted_ones_id(self):
		self.patch("beta", "deleting")
		self.assertEqual(self.e.req("POST", "/api/boards", {"id": "beta"})[0], 400)

	def test_purge_moves_the_folder_to_the_trash_with_its_git_repo(self):
		e = self.e
		d = e.root / "alpha" / "tickets"
		git = shutil.which("git")
		if git:
			g = lambda *a: subprocess.run([git, "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *a],  # noqa: E731
			                              check=True, capture_output=True, text=True)
			g("init", "-q")
			g("add", "-A")
			g("commit", "-qm", "tickets")
		self.patch("alpha", "deleting")
		self.clock.later(24)
		self.assertTrue(d.exists())  # a listing never purges (CORE-170 review): the purger thread / CLI does
		self.assertEqual(e.boards.purge_due()[0]["trash"], (e.root.resolve() / ".unblockd-trash" / "alpha-20261202T120000Z" / "tickets").as_posix())
		self.assertEqual(list(e.boards.all()), ["beta"])
		self.assertFalse(d.exists())
		self.assertEqual((e.root / ".unblockd-trash" / ".gitignore").read_text(encoding="utf-8"), "*\n")  # never committed by `git add -A`
		self.assertFalse((dst_lock := e.root / ".unblockd-trash" / "alpha-20261202T120000Z" / "tickets" / ".unblockd" / "lock").exists(), dst_lock)
		self.assertTrue((e.root / "alpha").is_dir())  # nothing above tickets/ is touched
		dst = e.root / ".unblockd-trash" / "alpha-20261202T120000Z" / "tickets"
		self.assertTrue((dst / "A-1.json").is_file())
		if git:
			self.assertEqual(subprocess.run([git, "-C", str(dst), "log", "--format=%s"], capture_output=True, text=True).stdout.strip(), "tickets")
		self.assertEqual(e.sys.board_states(), {})
		self.assertEqual([a for (a,) in e.sys.c.q("SELECT action FROM us_audit ORDER BY at")], ["board.delete", "board.purge"])
		self.assertEqual(list(Boards([str(e.root)], system=e.sys).all()), ["beta"])  # the trash is a dot folder: never scanned

	def test_purge_waits_for_a_listing_and_cli_purge(self):
		e = self.e
		self.patch("alpha", "deleting")
		env = {"UNBLOCKD_SYSTEM_DB": e.sys.url, "UNBLOCKD_SYSTEM_DB_FILE": "", "UNBLOCKD_ROOT": str(e.root), "TICKETS_DIR": "", "UNBLOCKD_BOARDS": ""}

		def run(*args):
			out = io.StringIO()
			with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
				code = cli.main(["--json", "system", "purge", *args])
			return code, json.loads(out.getvalue()) if out.getvalue().strip() else None
		code, got = run()
		self.assertEqual((code, got), (0, [{"id": "alpha", "state": "deleting", "purge_after": "2026-12-02T12:00:00Z"}]))
		with contextlib.redirect_stderr(io.StringIO()) as err:
			code, got = run("--now", "alpha")  # --now needs --yes
		self.assertEqual(code, 1)
		self.assertIn("add --yes if you mean it", err.getvalue() + json.dumps(got))
		code, got = run("--now", "alpha", "--yes")
		self.assertEqual(code, 0)
		self.assertEqual(got[0]["id"], "alpha")
		self.assertTrue(got[0]["trash"].endswith("/.unblockd-trash/alpha-20261201T120000Z/tickets"))
		with contextlib.redirect_stderr(io.StringIO()):
			self.assertEqual(run("--now", "alpha", "--yes")[0], 1)  # gone

	def test_two_purgers_one_purge(self):
		e = self.e
		self.patch("alpha", "deleting")
		self.clock.later(25)
		got, gate = [], threading.Barrier(6)
		renames = []
		real = os.rename

		def rename(a, b):
			renames.append(a)
			return real(a, b)

		def go():
			b = Boards([str(e.root)], system=sy.System(e.sys.url))
			b._discover()
			row = {**e.sys.board_states()[bd.where_key(e.root / "alpha" / "tickets")], "where": bd.where_key(e.root / "alpha" / "tickets")}
			gate.wait()
			got.append(b.purge("alpha", e.root / "alpha" / "tickets", row))
			b.system.close()
		with mock.patch.object(bd.os, "rename", rename):
			ts = [threading.Thread(target=go) for _ in range(6)]
			for t in ts:
				t.start()
			for t in ts:
				t.join()
		self.assertEqual(len(renames), 1)
		self.assertEqual(len([g for g in got if g is not None]), 1)
		self.assertEqual(len([p for p in (e.root / ".unblockd-trash").iterdir() if p.name != ".gitignore"]), 1)

	def test_a_failed_rename_stays_deleting_whole(self):
		e = self.e
		self.patch("alpha", "deleting")
		self.clock.later(25)
		with mock.patch.object(bd.os, "rename", side_effect=PermissionError("in use")), contextlib.redirect_stderr(io.StringIO()) as err:
			msg = f"can't move {(e.root / 'alpha' / 'tickets').resolve().as_posix()} into the trash (a file in use?): in use"
			self.assertEqual(e.boards.purge_due()[0], {"id": "alpha", "error": msg})
			self.assertEqual(list(e.boards.all()), ["beta"])
			e.boards.purge_due()  # not tried again before RETRY_S
		self.assertEqual(err.getvalue().count("moving it to the trash failed"), 1)
		row = next(iter(e.sys.board_states().values()))
		self.assertEqual((row["state"], row["error"]), ("deleting", msg))
		self.assertTrue((e.root / "alpha" / "tickets" / "A-1.json").is_file())
		self.assertFalse((e.root / "alpha" / "tickets" / ".unblockd" / "lock").exists())  # the board lock taken for the rename is let go
		self.assertEqual([p.name for p in (e.root / ".unblockd-trash").iterdir()], [".gitignore"])
		self.assertEqual(self.patch("alpha", "active")[0], 200)  # still restorable
		self.assertEqual(list(e.boards.all()), ["alpha", "beta"])

	def test_retried_after_a_failure(self):
		e = self.e
		self.patch("alpha", "deleting")
		self.clock.later(25)
		with mock.patch.object(bd.os, "rename", side_effect=PermissionError("in use")), contextlib.redirect_stderr(io.StringIO()):
			e.boards.purge_due()
		bd._RETRY.clear()  # RETRY_S passed
		e.boards.purge_due()
		self.assertEqual(e.sys.board_states(), {})
		self.assertFalse((e.root / "alpha" / "tickets").exists())

	def test_env_listed_board_cannot_be_deleted(self):
		e = self.e
		b = Boards([], [str(e.root / "alpha" / "tickets")], system=e.sys)
		with self.assertRaisesRegex(st.TicketError, "^board alpha comes from TICKETS_DIR / UNBLOCKD_BOARDS: remove it from that list and restart the server$"):
			b.set_state("alpha", "deleting")
		self.assertEqual(b.set_state("alpha", "archived")["state"], "archived")
		self.assertTrue(b.get("alpha").archived)

	def test_registered_folder_outside_the_roots_is_only_unregistered(self):
		e = self.e
		other = e.root.parent / (e.root.name + "-other") / "tickets"
		other.mkdir(parents=True)
		self.addCleanup(shutil.rmtree, other.parent, True)
		(other / "unblockd.json").write_text(json.dumps({"id": "ops", "title": "Ops"}), encoding="utf-8")
		e.boards.register("ops", str(other))
		out = e.boards.set_state("ops", "deleting")
		self.assertEqual(out["unregister"], True)
		self.clock.later(25)
		e.boards.purge_due()
		self.assertEqual(list(e.boards.all()), ["alpha", "beta"])
		self.assertTrue((other / "unblockd.json").is_file())
		self.assertEqual(e.sys.boards(), [])

	def _db_board(self):
		e = self.e
		url = "sqlite:///" + (e.root / "db" / "boards.db").as_posix()
		(e.root / "db").mkdir()
		e.boards.register("pay", url + "#pay")
		s = e.boards.get("pay")
		s.create({"title": "money"}, tid="PAY-1")
		be = s.backend
		be.repo_write("docs/pay.md", b"# Pay\nhow money moves\n")  # a doc (CORE-94: stored in the database)
		be.repo_write("docs/arch/ledger.md", b"# Ledger\n\n## Connections\n")  # an architecture note (a component)
		be.put_doc("prs", {"PAY-1": {"state": "open"}})
		return s

	def test_a_database_board_is_exported_then_dropped(self):
		e = self.e
		s = self._db_board()
		n_events = len(list(s.backend.events_newest_first()))
		e.boards.set_state("pay", "deleting")
		self.clock.later(25)
		real_drop, seen = type(s.backend).drop, []

		def drop(be):  # rows go only once everything is in the trash
			base = e.boards.trash_dir() / "pay-20261202T130000Z"
			seen.append(((base / "tickets" / "PAY-1.json").is_file(), (base / "docs" / "pay.md").is_file(),
			             (base / "docs" / "arch" / "ledger.md").is_file()))
			return real_drop(be)
		with mock.patch.object(type(s.backend), "drop", drop):
			got = e.boards.purge_due()
		self.assertEqual(seen, [(True, True, True)], got)
		self.assertNotIn("error", got[0])
		self.assertNotIn("pay", e.boards.all())
		base = e.boards.trash_dir() / "pay-20261202T130000Z"
		dst = base / "tickets"
		self.assertEqual(json.loads((dst / "PAY-1.json").read_text(encoding="utf-8"))["title"], "money")
		self.assertEqual((base / "docs" / "pay.md").read_bytes(), b"# Pay\nhow money moves\n")
		self.assertEqual((base / "docs" / "arch" / "ledger.md").read_bytes(), b"# Ledger\n\n## Connections\n")
		self.assertEqual(json.loads((dst / ".unblockd" / "prs.json").read_text(encoding="utf-8")), {"PAY-1": {"state": "open"}})
		self.assertEqual(len((dst / ".unblockd" / "activity.jsonl").read_text(encoding="utf-8").splitlines()), n_events)
		db = sqlite3.connect(e.root / "db" / "boards.db")
		self.addCleanup(db.close)
		for tb in ("ub_tickets", "ub_repo", "ub_docs"):
			self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {tb} WHERE board = 'pay'").fetchone()[0], 0, tb)
		self.assertEqual(e.sys.boards(), [])

	def test_a_failed_export_keeps_the_database_board(self):
		e = self.e
		self._db_board()
		e.boards.set_state("pay", "deleting")
		self.clock.later(25)
		be = e.boards.open(dict(e.boards.registered())["pay"], create=False).backend
		real = type(be).repo_read
		short = lambda self, paths: {p: d for p, d in real(self, paths).items() if "arch" not in p}  # noqa: E731 - a doc lost on the way
		with mock.patch.object(type(be), "repo_read", short), contextlib.redirect_stderr(io.StringIO()):
			got = e.boards.purge_due()
		self.assertEqual(got[0]["error"], "read 1 of the board's 2 docs and architecture notes")
		self.assertFalse((e.boards.trash_dir() / "pay-20261202T130000Z").exists())  # the half copy is removed
		self.assertEqual(next(iter(e.sys.board_states().values()))["state"], "deleting")
		e.boards.set_state("pay", "active")
		be = e.boards.get("pay").backend
		self.assertEqual([t["id"] for t in e.boards.get("pay").list()], ["PAY-1"])
		self.assertEqual(sorted(be.repo_list()), ["docs/arch/ledger.md", "docs/pay.md"])

	def test_a_board_that_changes_during_its_export_is_not_dropped(self):
		e = self.e
		s = self._db_board()
		e.boards.set_state("pay", "deleting")
		self.clock.later(25)
		real = bd.export_db

		def export(src, base, touch=lambda: None):
			v = real(src, base, touch)
			s.create({"title": "late"}, tid="PAY-2")  # a writer that opened the board before the delete
			return v
		with mock.patch.object(bd, "export_db", export), contextlib.redirect_stderr(io.StringIO()):
			got = e.boards.purge_due()
		self.assertIn("changed while it was exported", got[0]["error"])
		self.assertEqual(sorted(e.boards.open(dict(e.boards.registered())["pay"], create=False).backend.repo_list()), ["docs/arch/ledger.md", "docs/pay.md"])

	def test_deleting_a_database_board_needs_a_safe_trash(self):
		e = self.e
		self._db_board()
		with mock.patch.object(Boards, "trash_dir", lambda self: None):
			with self.assertRaisesRegex(st.TicketError, "needs a folder for its export: set UNBLOCKD_TRASH"):
				e.boards.set_state("pay", "deleting")
		with mock.patch.dict(os.environ, {"UNBLOCKD_TRASH": str(e.root / "keep")}):
			self.assertEqual(e.boards.trash_dir(), (e.root / "keep").absolute())
		with mock.patch.object(bd, "_mounts", lambda: [("/data", "ext4")]), mock.patch.object(bd, "volume_of", lambda p, m: None):
			with self.assertRaisesRegex(st.TicketError, "inside the container, not on a mounted volume"):
				e.boards.set_state("pay", "deleting")
		self.assertEqual(e.sys.board_states(), {})


class RolesTest(unittest.TestCase):
	"""Sign-in on: board.archive / board.delete are an admin's (board admin or server admin), never a worker's."""

	def setUp(self):
		self.clock = Clock(self)
		self.e = e = Env(self, users=True, system=True)
		self.view = e.person("vic", {"alpha": "viewer"})
		self.mem = e.person("ann", {"alpha": "member"})
		self.adm = e.person("ada", {"alpha": "admin"})
		self.root = e.person("sam", admin=True)
		self.out = e.person("olga", {"beta": "admin"})

	def patch(self, key, state, bid="alpha", **kw):
		return self.e.req("PATCH", f"/api/boards/{bid}", {"state": state, **kw}, key=key)

	def test_who_may(self):
		self.assertEqual(self.patch(self.out, "archived")[:2], (404, {"error": "no such board"}))
		self.assertEqual(self.patch(self.out, "archived", bid="nope")[:2], (404, {"error": "no such board"}))
		for k in (self.view, self.mem):
			code, body, _ = self.patch(k, "archived")
			self.assertEqual(code, 403)
			self.assertIn("make you an admin", body["error"])
			self.assertEqual(self.patch(k, "deleting")[0], 403)
		self.assertEqual(self.patch(self.adm, "archived")[:2], (200, {"id": "alpha", "state": "archived"}))
		self.assertEqual(self.patch(self.root, "active")[:2], (200, {"id": "alpha", "state": "active"}))
		can = self.e.req("GET", "/api/me", key=self.adm)[1]["boards"]["alpha"]["can"]
		self.assertTrue({"board.archive", "board.delete"} <= set(can))
		self.assertNotIn("board.delete", self.e.req("GET", "/api/me", key=self.mem)[1]["boards"]["alpha"]["can"])
		audit = [(a["actor"], a["action"]) for a in self.e.users.audit() if a["action"].startswith("board.")]
		self.assertEqual(sorted(audit), [("ada", "board.archive"), ("sam", "board.unarchive")])

	def test_worker_shaped_by_under_a_key_refused(self):
		code, body, _ = self.patch(self.adm, "deleting", by="backend-1")
		self.assertEqual(code, 400)
		self.assertIn("'backend-1' is a worker", body["error"])

	def test_deleted_board_is_seen_only_by_who_may_restore_it_and_members_are_kept(self):
		e = self.e
		code, body, _ = self.patch(self.adm, "deleting")
		self.assertEqual((code, set(body)), (200, {"id", "state", "purge_after"}))  # no server paths for a board admin
		self.assertEqual([r["id"] for r in e.req("GET", "/api/boards", key=self.view)[1]], [])
		self.assertEqual([(r["id"], r["state"]) for r in e.req("GET", "/api/boards", key=self.adm)[1]], [("alpha", "deleting")])
		self.assertEqual([(r["id"], r["state"]) for r in e.req("GET", "/api/boards", key=self.root)[1]], [("alpha", "deleting"), ("beta", "active")])
		self.assertEqual(e.req("GET", "/api/b/alpha/tickets", key=self.adm)[:2], (404, {"error": "no such board"}))
		self.assertEqual(self.patch(self.view, "active")[:2], (404, {"error": "no such board"}))
		self.assertEqual(self.patch(self.adm, "active")[:2], (200, {"id": "alpha", "state": "active"}))
		self.assertEqual(e.req("GET", "/api/b/alpha/tickets", key=self.view)[0], 200)  # the viewer's role came back with it
		self.patch(self.adm, "deleting")
		self.clock.later(25)
		e.boards.purge_due()
		self.assertEqual([r["id"] for r in e.req("GET", "/api/boards", key=self.root)[1]], ["beta"])
		e.users.forget()
		self.assertEqual(e.users.roles("vic"), {})  # purged: its members go

	def test_mcp_list_boards_shows_a_deleted_board_only_to_its_admins(self):
		m = _mcp()
		if m is None:
			self.skipTest("mcp not installed")
		from types import SimpleNamespace as NS
		ctx = lambda key: NS(request_context=NS(request=NS(headers={"authorization": f"Bearer {key}"})))  # noqa: E731
		self.patch(self.adm, "deleting")
		with mock.patch.object(m, "USERS", self.e.users), mock.patch.object(m, "BOARDS", self.e.boards):
			self.assertEqual([r["id"] for r in m.list_boards(mcp_ctx=ctx(self.view))], [])
			self.assertEqual([r["id"] for r in m.list_boards(mcp_ctx=ctx(self.adm))], ["alpha"])


if __name__ == "__main__":
	unittest.main()


class ReviewFixTest(unittest.TestCase):
	"""CORE-170 review: races, fail-closed state reads, leftover rows, worktrees, the purger thread, CLI guards."""

	def setUp(self):
		self.clock = Clock(self)
		self.e = Env(self, users=False, system=True)
		self.e.alpha.create({"title": "first"}, tid="A-1")
		self.key = bd.where_key(self.e.root / "alpha" / "tickets")

	def cli(self, *args, url=""):
		e = self.e
		env = {"UNBLOCKD_SYSTEM_DB": e.sys.url, "UNBLOCKD_SYSTEM_DB_FILE": "", "UNBLOCKD_ROOT": str(e.root), "TICKETS_DIR": "",
		       "UNBLOCKD_BOARDS": "", "UNBLOCKD_URL": url}
		out = io.StringIO()
		with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
			code = cli.main(["--json", *args])
		return code, json.loads(out.getvalue()) if out.getvalue().strip() else None

	# (2) a purge claim committed between the read and the write
	def test_state_write_refused_while_purging_or_changed_meanwhile(self):
		e = self.e
		e.boards.set_state("alpha", "deleting")
		e.sys.c.q("UPDATE us_board_state SET state = 'purging' WHERE location = ?", (self.key,))
		for state in ("active", "archived"):
			with self.assertRaisesRegex(st.TicketError, "is being moved to the trash right now: try again in a minute"):
				e.sys.set_board_state(self.key, "alpha", state, "2026-12-01T12:00:00Z", "ann", expect="deleting")
		self.assertEqual(e.sys.board_states()[self.key]["state"], "purging")
		e.sys.c.q("UPDATE us_board_state SET state = 'deleting' WHERE location = ?", (self.key,))
		with self.assertRaisesRegex(st.TicketError, "is deleting now \\(it changed meanwhile\\)"):
			e.sys.set_board_state(self.key, "alpha", "archived", "2026-12-01T12:00:00Z", "ann", expect="active")

	def test_postgres_reads_the_state_row_for_update(self):
		e, seen = self.e, []
		real = type(e.sys.c).q

		def q(c, sql, args=()):  # Postgres statements on SQLite: record them, run what SQLite understands
			seen.append(sql)
			if sql.startswith("SET LOCAL"):
				return []
			return real(c, "BEGIN IMMEDIATE" if sql == "BEGIN" else sql.removesuffix(" FOR UPDATE"), args)
		c = e.sys.c
		with mock.patch.object(type(c), "q", q), mock.patch.object(c, "kind", "postgres"):
			try:
				e.sys.set_board_state(self.key, "alpha", "archived", "2026-12-01T12:00:00Z", "ann", expect="active")
			except Exception:  # noqa: BLE001 - anything else Postgres-only; the statement is what is checked
				pass
		self.assertTrue(any(s.startswith("SELECT state FROM us_board_state") and s.endswith("FOR UPDATE") for s in seen), seen)

	# (3) the purger thread, never a listing
	def test_listing_never_purges_and_the_purger_thread_does(self):
		e = self.e
		e.boards.set_state("alpha", "deleting")
		self.clock.later(25)
		e.boards.listing()
		e.boards.summary(deleting=True)
		self.assertTrue((e.root / "alpha" / "tickets" / "A-1.json").is_file())
		with mock.patch.object(bd, "PURGE_EVERY_S", 3600), contextlib.redirect_stdout(io.StringIO()):
			t = bd.start_purger(e.boards)
			for _ in range(200):
				if not (e.root / "alpha" / "tickets").exists():
					break
				threading.Event().wait(0.05)
		self.assertTrue(t.daemon)
		self.assertFalse((e.root / "alpha" / "tickets").exists())
		self.assertIsNone(bd.start_purger(Boards([str(e.root)])))  # no system database: no thread

	def test_web_main_and_http_mcp_start_the_purger(self):
		import inspect
		self.assertIn("bd.start_purger(BOARDS)", inspect.getsource(web.main))
		m = _mcp()
		if m is not None:
			self.assertIn("bd.start_purger(BOARDS)", inspect.getsource(m.main))

	def test_a_long_export_keeps_its_claim_and_checks_it(self):
		e = self.e
		s = e.boards.get("alpha")
		for i in range(2, 5):
			s.create({"title": f"t{i}"}, tid=f"A-{i}")
		e.boards.set_state("alpha", "deleting")
		self.clock.later(25)
		real, calls = type(e.sys).touch_purge, []

		def touch(sys_, where, now, token):
			calls.append(where)
			return real(sys_, where, now, token)
		with mock.patch.object(bd, "TOUCH_S", 0), mock.patch.object(type(e.sys), "touch_purge", touch):
			got = e.boards.purge_due()
		self.assertIn("trash", got[0])
		self.assertGreaterEqual(len(calls), 1)  # at least the final check under the board lock, right before the rename

	# (N1) the claim is an owner token: a purge that lost it moves and drops nothing
	def test_a_files_purge_that_lost_its_claim_moves_nothing(self):
		e = self.e
		e.boards.set_state("alpha", "deleting")
		self.clock.later(25)
		real = bd._rename_locked

		def taken_over(src, dst, check):  # another process re-claimed it (STALE_S passed), failed, and an admin restored it
			e.sys.c.q("UPDATE us_board_state SET token = 'other' WHERE location = ?", (self.key,))
			e.sys.purge_failed(self.key, "x", "other")
			e.boards.set_state("alpha", "active")
			return real(src, dst, check)
		with mock.patch.object(bd, "_rename_locked", taken_over):
			got = e.boards.purge_due()
		self.assertIn("taken over or the board was restored meanwhile; nothing was moved", got[0]["error"])
		self.assertTrue((e.root / "alpha" / "tickets" / "A-1.json").is_file())
		self.assertFalse((e.root / "alpha" / "tickets" / ".unblockd" / "lock").exists())
		self.assertEqual(e.sys.board_states(), {})  # still the restore's: active
		self.assertEqual([t["id"] for t in e.boards.get("alpha").list()], ["A-1"])

	def test_a_database_purge_that_lost_its_claim_drops_nothing(self):
		e = self.e
		url = "sqlite:///" + (e.root / "db" / "boards.db").as_posix()
		(e.root / "db").mkdir()
		e.boards.register("pay", url + "#pay")
		e.boards.get("pay").create({"title": "money"}, tid="PAY-1")
		e.boards.set_state("pay", "deleting")
		self.clock.later(25)
		key = e.boards.listing()["deleting"]["pay"][1]["where"]
		real = bd.export_db

		def slow(src, base, touch=lambda: None):
			v = real(src, base, touch)
			e.sys.c.q("UPDATE us_board_state SET token = 'other' WHERE location = ?", (key,))  # re-claimed meanwhile
			e.sys.purge_failed(key, "x", "other")
			e.boards.set_state("pay", "active")  # the admin restored it: 200
			return v
		with mock.patch.object(bd, "export_db", slow):
			got = e.boards.purge_due()
		self.assertIn("nothing was moved", got[0]["error"])
		self.assertEqual([t["id"] for t in e.boards.get("pay").list()], ["PAY-1"])
		self.assertFalse((e.boards.trash_dir() / "pay-20261202T130000Z").exists())
		self.assertEqual(e.sys.board_states(), {})

	def test_purge_done_needs_its_own_token_and_keeps_a_live_ids_members(self):
		e = self.e
		e.users.add("zed")
		e.users.set_member("alpha", "zed", "viewer")
		e.sys.set_board_state(self.key, "alpha", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
		self.assertTrue(e.sys.claim_purge(self.key, "2026-12-01T12:00:00Z", "2026-12-02T00:00:00Z", "2026-12-01T00:00:00Z", "mine"))
		self.assertFalse(e.sys.purge_done(self.key, "alpha", "2026-12-01T12:00:00Z", "theirs"))
		self.assertEqual(e.sys.board_states()[self.key]["state"], "purging")
		self.assertTrue(e.sys.purge_done(self.key, "alpha", "2026-12-01T12:00:00Z", "mine", keep_members=True))
		self.assertEqual(e.sys.board_states(), {})
		self.assertEqual(e.sys.c.q("SELECT username FROM us_members WHERE board = 'alpha'"), [("zed",)])

	def test_a_board_that_takes_over_the_purged_id_does_not_inherit_its_members(self):
		e = self.e
		e.users.add("zed")
		e.users.set_member("alpha", "zed", "admin")
		other = e.root / "alpha2" / "tickets"  # listed as alpha-2 while alpha exists; becomes alpha once alpha is moved away
		other.mkdir(parents=True)
		(other / "unblockd.json").write_text(json.dumps({"id": "alpha", "title": "Other"}), encoding="utf-8")
		self.assertIn("alpha-2", e.boards.all())
		e.boards.set_state("alpha", "deleting")
		self.clock.later(25)
		with contextlib.redirect_stderr(io.StringIO()) as err:
			self.assertIn("trash", e.boards.purge_due()[0])
		self.assertIn("alpha", e.boards.all())  # the other board has the id now
		self.assertEqual(e.sys.c.q("SELECT username FROM us_members WHERE board = 'alpha'"), [])  # zed is not its admin
		self.assertIn("another board is listed as alpha now", err.getvalue())

	def test_an_unlisted_row_keeps_the_members_of_a_live_board_with_that_id(self):
		e = self.e
		e.users.add("zed")
		e.users.set_member("alpha", "zed", "viewer")
		gone = bd.where_key(e.root / "old" / "tickets")  # an earlier "alpha" whose folder is gone
		e.sys.set_board_state(gone, "alpha", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
		self.assertEqual(e.boards.purge_due()[0], {"id": "alpha", "note": "its location was already gone"})
		self.assertEqual(e.sys.c.q("SELECT username FROM us_members WHERE board = 'alpha'"), [("zed",)])

	# (4) states that can't be read: read-only, never "all active"
	def test_unreadable_states_fail_closed(self):
		e = self.e
		e.boards.set_state("alpha", "archived")
		e.boards.listing()  # a good read
		with mock.patch.object(type(e.sys), "board_states", side_effect=RuntimeError("db down")), contextlib.redirect_stderr(io.StringIO()):
			L = e.boards.listing()  # inside STATE_TTL_S: the last good map
			self.assertIsNone(L["error"])
			self.assertIn("alpha", L["archived"])
			with mock.patch.object(bd, "STATE_TTL_S", 0):
				L = e.boards.listing()
				self.assertIn("can't read board states from the system database", L["error"])
				s = e.boards.get("beta", L)
				with self.assertRaisesRegex(st.TicketError, "can't read board states .*db down: writes are refused until it can be read"):
					s.create({"title": "x"})
				with self.assertRaisesRegex(st.TicketError, "can't read board states"):
					e.boards.set_state("beta", "archived")
				self.assertEqual(e.req("POST", "/api/b/beta/tickets", {"title": "x"})[0], 400)

	def test_listing_hands_state_to_open_not_the_instance(self):
		e = self.e
		e.boards.set_state("alpha", "archived")
		L = e.boards.listing()
		e.boards.set_state("alpha", "active")
		e.boards.listing()  # another thread's newer listing must not change what L opens
		self.assertTrue(e.boards._open("alpha", L["boards"]["alpha"], L).archived)
		self.assertFalse(hasattr(e.boards, "_archived_at"))

	def test_cli_refuses_writes_when_states_cant_be_read(self):
		d = str(self.e.root / "alpha" / "tickets")
		with mock.patch.object(sy, "peek_states", side_effect=st.TicketError("can't read board states from the system database x: down")):
			code, err = self.cli("--dir", d, "note", "A-1", "hi")
			self.assertEqual(code, 1)
			self.assertIn("can't read board states", err["error"])
			self.assertEqual(self.cli("--dir", d, "list")[0], 0)  # reads still work

	# (5) the rename holds the board lock
	def test_purge_waits_for_the_board_lock(self):
		e = self.e
		from unblockd import files
		e.boards.set_state("alpha", "deleting")
		self.clock.later(25)
		lock = e.alpha.backend.runtime() / "lock"
		lock.write_text("", encoding="utf-8")  # a writer holds the board
		with mock.patch.object(files, "BUSY_S", 0.2), contextlib.redirect_stderr(io.StringIO()):
			got = e.boards.purge_due()
		self.assertIn("the board is busy", got[0]["error"])
		self.assertTrue((e.root / "alpha" / "tickets" / "A-1.json").is_file())
		self.assertTrue(lock.exists())  # still the writer's
		lock.unlink()
		bd._RETRY.clear()
		self.assertIn("trash", e.boards.purge_due()[0])

	# (6) a leftover row never hides or trashes a new board at that location
	def test_create_clears_a_leftover_state_row(self):
		e = self.e
		e.sys.set_board_state(bd.where_key(e.root / "gamma" / "tickets"), "gamma", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T13:00:00Z")
		e.boards.create("gamma", "Gamma")
		self.assertIn("gamma", e.boards.all())
		self.assertNotIn(bd.where_key(e.root / "gamma" / "tickets"), e.sys.board_states())

	def test_register_clears_a_leftover_state_row(self):
		e = self.e
		other = e.root.parent / (e.root.name + "-ops") / "tickets"
		other.mkdir(parents=True)
		self.addCleanup(shutil.rmtree, other.parent, True)
		e.sys.set_board_state(bd.where_key(other), "ops", "archived", "2026-12-01T12:00:00Z")
		e.boards.register("ops", str(other))
		self.assertEqual(e.boards.listing()["archived"], {})

	def test_a_purging_row_whose_board_is_gone_is_finished(self):
		e = self.e
		gone = bd.where_key(e.root / "old" / "tickets")
		e.sys.set_board_state(gone, "old", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
		e.sys.c.q("UPDATE us_board_state SET state = 'purging', changed = '2026-12-01T00:00:00Z' WHERE location = ?", (gone,))
		got = e.boards.purge_due()
		self.assertEqual(got, [{"id": "old", "note": "its location was already gone"}])
		self.assertEqual(e.sys.board_states(), {})

	# (7) a linked git worktree shares the main checkout's state
	def test_a_worktree_cli_sees_the_main_checkouts_state(self):
		from .test_worktree import fake_worktree
		main, wt = fake_worktree(self.e.root / "repo")
		self.assertEqual(bd.where_key(wt / "tickets"), (main / "tickets").resolve().as_posix())

	# (8) + (10) a delete that could never be purged is refused up front
	def test_a_tickets_folder_on_another_mount_is_refused(self):
		e = self.e
		real = os.stat
		# resolved once, outside the fake: resolve() calls os.stat itself (Python 3.11)
		target = (e.root / "alpha" / "tickets").resolve()

		def stat(p, *a, **k):
			r = real(p, *a, **k)
			if Path(p) == target:
				return os.stat_result((r.st_mode, r.st_ino, r.st_dev + 1, *tuple(r)[3:]))
			return r
		with mock.patch.object(bd.os, "stat", stat):
			with self.assertRaisesRegex(st.TicketError, "on another disk or mount .* archive the board instead"):
				e.boards.set_state("alpha", "deleting")
		self.assertEqual(e.sys.board_states(), {})

	def test_a_linked_tickets_folder_is_refused(self):
		e = self.e
		real = e.root.parent / (e.root.name + "-real") / "tickets"
		real.mkdir(parents=True)
		self.addCleanup(shutil.rmtree, real.parent, True)
		(real / "unblockd.json").write_text(json.dumps({"id": "lnk", "title": "Lnk"}), encoding="utf-8")
		(e.root / "lnk").mkdir()
		try:
			os.symlink(real, e.root / "lnk" / "tickets", target_is_directory=True)
		except OSError:
			try:
				import _winapi  # Windows without the symlink right: a junction, which the check covers too
				_winapi.CreateJunction(str(real), str(e.root / "lnk" / "tickets"))
			except (ImportError, OSError):
				self.skipTest("can't create a symlink here")
		with self.assertRaisesRegex(st.TicketError, "is a link: unblockd moves only real folders"):
			e.boards.set_state("lnk", "deleting")

	# (11) people only, and the remote CLI sends who
	def test_cli_boards_refuse_a_worker_and_remote_sends_by(self):
		code, err = self.cli("boards", "delete", "alpha", "--agent", "backend-1")
		self.assertEqual(code, 1)
		self.assertIn("is a worker: ask a person", err["error"])
		code, got = self.cli("boards", "archive", "alpha", "--by", "omri", url=self.e.origin)
		self.assertEqual((code, got), (0, {"id": "alpha", "state": "archived"}))
		row = self.e.sys.c.q("SELECT actor FROM us_audit WHERE action = 'board.archive'")
		self.assertEqual(row, [("omri",)])
		code, err = self.cli("boards", "unarchive", "alpha", "--by", "backend-2", url=self.e.origin)
		self.assertEqual(code, 1)

	# (12)
	def test_deleted_to_archived_is_refused(self):
		e = self.e
		e.boards.set_state("alpha", "deleting")
		with self.assertRaisesRegex(st.TicketError, "^board alpha is deleted: restore it first \\(state active\\), then archive it$"):
			e.boards.set_state("alpha", "archived")
		self.assertEqual(e.req("PATCH", "/api/boards/alpha", {"state": "archived"})[0], 400)

	# (13)
	def test_migrate_into_an_archived_board_and_remove_board_clear(self):
		e = self.e
		url = "sqlite:///" + (e.root / "db" / "boards.db").as_posix()
		(e.root / "db").mkdir()
		e.boards.register("pay", url + "#pay")
		e.boards.set_state("pay", "archived")
		code, err = self.cli("migrate", "--from", str(e.root / "alpha" / "tickets"), "--to", url + "#pay")
		self.assertEqual(code, 1)
		self.assertIn("is board pay, which is archived: unarchive it first", err["error"])
		self.assertEqual(self.cli("system", "remove-board", "pay")[0], 0)
		self.assertEqual(e.sys.board_states(), {})


class SecondReviewTest(unittest.TestCase):
	"""CORE-170 second review: unlocated rows, purging rows vs new boards, key cache, orphan folders, export details."""

	def setUp(self):
		self.clock = Clock(self)
		self.e = Env(self, users=False, system=True)
		self.e.alpha.create({"title": "first"}, tid="A-1")

	def _db(self, board="pay"):
		e = self.e
		(e.root / "db").mkdir(exist_ok=True)
		return "sqlite:///" + (e.root / "db" / "boards.db").as_posix() + "#" + board

	# N2: an unlisted row is finished only when its board is really gone
	def test_unlisted_rows_wait_while_the_registry_cant_be_read(self):
		e = self.e
		gone = bd.where_key(e.root / "old" / "tickets")
		e.sys.set_board_state(gone, "old", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
		with mock.patch.object(type(e.sys), "locations", side_effect=RuntimeError("registry down")), contextlib.redirect_stderr(io.StringIO()):
			self.assertEqual([g for g in e.boards.purge_due() if g["id"] == "old"], [])
		self.assertEqual(e.sys.board_states()[gone]["state"], "deleting")
		self.assertEqual(e.boards.purge_due(), [{"id": "old", "note": "its location was already gone"}])

	def test_an_unlisted_database_board_that_still_exists_is_kept(self):
		e = self.e
		loc = self._db()
		e.boards.register("pay", loc)
		e.boards.get("pay").create({"title": "money"}, tid="PAY-1")
		e.sys.set_board_state(cn.describe(loc), "pay", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
		e.sys.c.q("DELETE FROM us_boards WHERE id = 'pay'")  # unregistered behind unblockd's back
		with contextlib.redirect_stderr(io.StringIO()):
			got = e.boards.purge_due()
		self.assertIn("is no longer registered: register it again", got[0]["error"])
		self.assertEqual(e.sys.board_states()[cn.describe(loc)]["state"], "deleting")
		self.assertEqual(sorted(cn.open_backend(loc, create=False).tickets()), ["PAY-1"])
		gone = self._db("never")  # no such board in that database: really gone
		e.sys.set_board_state(cn.describe(gone), "never", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
		bd._RETRY.clear()
		with contextlib.redirect_stderr(io.StringIO()):
			got = {g["id"]: g for g in e.boards.purge_due()}
		self.assertEqual(got["never"], {"id": "never", "note": "its location was already gone"})

	# N3: a purging row is never cleared by a new board
	def test_create_and_register_wait_for_a_purge_in_progress(self):
		e = self.e
		d = e.root / "gamma" / "tickets"
		e.sys.set_board_state(bd.where_key(d), "gamma", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
		e.sys.c.q("UPDATE us_board_state SET state = 'purging' WHERE board = 'gamma'")
		with self.assertRaisesRegex(st.TicketError, "is being moved to the trash right now: try again in a minute"):
			e.boards.create("gamma", "Gamma")
		self.assertFalse(d.exists())
		other = e.root.parent / (e.root.name + "-ops") / "tickets"
		other.mkdir(parents=True)
		self.addCleanup(shutil.rmtree, other.parent, True)
		e.sys.set_board_state(bd.where_key(other), "ops", "deleting", "2026-12-01T12:00:00Z", "", "2026-12-01T12:00:00Z")
		e.sys.c.q("UPDATE us_board_state SET state = 'purging' WHERE board = 'ops'")
		with self.assertRaisesRegex(st.TicketError, "is being moved to the trash right now"):
			e.boards.register("ops", str(other))
		self.assertEqual(e.sys.boards(), [])
		self.assertEqual(e.sys.board_states()[bd.where_key(other)]["state"], "purging")

	# N4: the worktree check once per folder per process
	def test_where_key_checks_for_a_worktree_once_per_folder(self):
		from unblockd import files
		bd._KEYS.clear()
		d = self.e.root / "alpha" / "tickets"
		with mock.patch.object(files, "linked_worktree", wraps=files.linked_worktree) as lw:
			k = [bd.where_key(d) for _ in range(5)]
		self.assertEqual(lw.call_count, 1)
		self.assertEqual(len(set(k)), 1)

	# N6: a writer that opened the board before it moved writes nothing
	def test_a_board_moved_away_is_not_created_again(self):
		e = self.e
		s = e.boards.get("alpha")
		e.boards.set_state("alpha", "deleting")
		self.clock.later(25)
		self.assertIn("trash", e.boards.purge_due()[0])
		with self.assertRaisesRegex(st.TicketError, "this board's folder is gone: .*alpha/tickets"):
			s.create({"title": "late"})
		with self.assertRaisesRegex(st.TicketError, "this board's folder is gone"):
			s.backend.runtime()
		self.assertFalse((e.root / "alpha" / "tickets").exists())

	def test_the_branch_syncer_skips_a_board_that_moved_away(self):
		from unblockd import branches
		e = self.e
		L = e.boards.listing()
		shutil.move(str(e.root / "alpha" / "tickets"), str(e.root / "moved"))
		sync = branches.Syncer(e.boards)
		with mock.patch.object(e.boards, "listing", lambda: L), mock.patch.object(sync.scanner, "scan", lambda store: {"branches": []}):
			sync.poll()
		self.assertFalse((e.root / "alpha" / "tickets").exists())

	# minor: what the fingerprint covers, hidden deleted boards, docs under tickets/
	def test_an_attachment_changed_during_the_export_blocks_the_drop(self):
		e = self.e
		e.boards.register("pay", self._db())
		s = e.boards.get("pay")
		s.create({"title": "money"}, tid="PAY-1")
		s.backend.put_attachment("PAY-1", "a.txt", b"one")
		e.boards.set_state("pay", "deleting")
		self.clock.later(25)
		real = bd.export_db

		def export(src, base, touch=lambda: None):
			v = real(src, base, touch)
			src.put_attachment("PAY-1", "a.txt", b"two")  # same name, new content
			return v
		with mock.patch.object(bd, "export_db", export), contextlib.redirect_stderr(io.StringIO()):
			got = e.boards.purge_due()
		self.assertIn("changed while it was exported", got[0]["error"])

	def test_a_doc_under_tickets_is_exported_inside_the_board(self):
		e = self.e
		e.boards.register("pay", self._db())
		s = e.boards.get("pay")
		s.create({"title": "money"}, tid="PAY-1")
		s.backend.repo_write("tickets/README.md", b"# the board\n")
		e.boards.set_state("pay", "deleting")
		self.clock.later(25)
		got = e.boards.purge_due()[0]
		self.assertIn("trash", got)
		self.assertEqual((Path(got["trash"]) / "README.md").read_bytes(), b"# the board\n")

	def test_deleted_boards_stay_hidden_while_states_cant_be_read(self):
		e = self.e
		e.boards.set_state("alpha", "deleting")
		e.boards.listing()  # the last good read
		with mock.patch.object(type(e.sys), "board_states", side_effect=RuntimeError("db down")), mock.patch.object(bd, "STATE_TTL_S", 0), \
		     contextlib.redirect_stderr(io.StringIO()):
			L = e.boards.listing()
		self.assertTrue(L["error"])
		self.assertNotIn("alpha", L["boards"])
		self.assertIn("beta", L["boards"])


class ThirdReviewTest(unittest.TestCase):
	"""CORE-170 third review: a board in the system database's file, step 4 on an older table, a pending -wal."""

	def setUp(self):
		self.clock = Clock(self)

	# M1
	def test_a_board_in_the_system_databases_own_file_cant_be_deleted(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			f = Path(d) / "one.db"
			system = sy.System(str(f))
			self.addCleanup(system.close)
			b = Boards([], system=system)
			b.register("pay", "sqlite:///" + f.as_posix() + "#pay")
			b.get("pay").create({"title": "money"}, tid="PAY-1")
			with self.assertRaisesRegex(st.TicketError, "^board pay lives in the system database's own file: move it to another "
			                            "database with `python -m unblockd.cli migrate` first, or archive it$"):
				b.set_state("pay", "deleting")
			self.assertEqual(b.set_state("pay", "archived")["state"], "archived")
			other = sy.System(str(Path(d) / "sys2.db"))  # the same board seen from another system database: allowed
			self.addCleanup(other.close)
			self.assertFalse(Boards([], system=other)._in_system_file("sqlite:///" + f.as_posix() + "#pay"))

	# M2
	def test_a_step_3_table_without_token_upgrades_and_purges(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			f = Path(d) / "s.db"
			with mock.patch.object(sy, "STEPS", sy.STEPS[:3]):
				s = sy.System(str(f))
				self.assertEqual(s.info()["schema"], 3)
				s.close()
			db = sqlite3.connect(f)
			self.assertNotIn("token", [r[1] for r in db.execute("PRAGMA table_info(us_board_state)")])
			db.close()
			s = sy.System(str(f))
			self.addCleanup(s.close)
			self.assertEqual(s.info()["schema"], 4)
			root = Path(d) / "root"
			(root / "alpha" / "tickets").mkdir(parents=True)
			(root / "alpha" / "tickets" / "unblockd.json").write_text(json.dumps({"id": "alpha", "title": "A"}), encoding="utf-8")
			b = Boards([str(root)], system=s)
			b.set_state("alpha", "deleting")
			self.clock.later(25)
			self.assertIn("trash", b.purge_due()[0])
			self.assertEqual(s.board_states(), {})

	def test_step_4_skips_a_table_that_already_has_token(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			f = Path(d) / "s.db"
			with mock.patch.object(sy, "STEPS", sy.STEPS[:3]):
				s = sy.System(str(f))
				s.info()
				s.c.q("ALTER TABLE us_board_state ADD COLUMN token TEXT NOT NULL DEFAULT ''")  # a table made with token already
				s.close()
			s = sy.System(str(f))
			self.addCleanup(s.close)
			self.assertEqual(s.info()["schema"], 4)

	# M3
	def test_immutable_fallback_refuses_a_pending_wal(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			f = Path(d) / "s.db"
			url = "sqlite:///" + f.as_posix()
			s = sy.System(url)
			s.board_states()
			s.close()
			Path(str(f) + "-wal").write_bytes(b"x" * 100)  # a change not yet in the main file
			real = sqlite3.connect

			def connect(target, *a, **k):
				if "immutable=1" not in target:
					raise sqlite3.OperationalError("unable to open database file")
				return real(target, *a, **k)
			with mock.patch.object(sqlite3, "connect", connect):
				with self.assertRaisesRegex(st.TicketError, "give this user write access to that folder, or run the command through the server"):
					sy.peek_states(url)
				Path(str(f) + "-wal").write_bytes(b"")  # checkpointed: empty
				self.assertEqual(sy.peek_states(url), {})


class PeekTest(unittest.TestCase):
	"""(9) the local CLI's state read: no upgrade, no file created, a missing table = no state."""

	def test_peek_states(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			f = Path(d) / "s.db"
			url = "sqlite:///" + f.as_posix()
			self.assertIsNone(sy.peek_states(url))
			self.assertFalse(f.exists())  # never created
			sqlite3.connect(f).close()
			self.assertEqual(sy.peek_states(url), {})  # no table yet (and none made)
			db = sqlite3.connect(f)
			self.assertEqual(db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0], 0)
			db.close()
			x = Path(d) / "x" / "tickets"
			s = sy.System(url)
			s.set_board_state(bd.where_key(x), "x", "archived", "2026-12-01T12:00:00Z")
			s.close()
			with mock.patch.dict(os.environ, {"UNBLOCKD_SYSTEM_DB": url}):
				self.assertEqual(bd.state_for(str(x))["state"], "archived")
				self.assertIsNone(bd.state_for(str(Path(d) / "y" / "tickets")))
			bad = Path(d) / "bad.db"
			bad.write_bytes(b"not a database" * 100)
			with self.assertRaisesRegex(st.TicketError, "^can't read board states from the system database .*: DatabaseError"):
				sy.peek_states("sqlite:///" + bad.as_posix())

	def test_peek_retries_read_only_folders_as_immutable(self):
		with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
			url = "sqlite:///" + (Path(d) / "s.db").as_posix()
			s = sy.System(url)
			s.board_states()  # creates the file
			s.close()
			real, seen = sqlite3.connect, []

			def connect(target, *a, **k):
				seen.append(target)
				if "immutable=1" not in target:
					raise sqlite3.OperationalError("unable to open database file")
				return real(target, *a, **k)
			with mock.patch.object(sqlite3, "connect", connect):
				self.assertEqual(sy.peek_states(url), {})
			self.assertEqual(len(seen), 2)
			with mock.patch.object(sqlite3, "connect", side_effect=sqlite3.OperationalError("unable to open database file")):
				with self.assertRaisesRegex(st.TicketError, "give this user write access to that folder, or run the command through the server"):
					sy.peek_states(url)
