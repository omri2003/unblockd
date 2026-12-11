"""API-7: the "While you were away" digest on the server: one row per ticket, grouped like the UI groups it, since ISO / 24h / monday,
read newest first and stopping at since; Store, REST, Remote and the CLI."""
import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd import cli
from unblockd import store as stm
from unblockd.boards import Boards
from unblockd.store import Store, TicketError


def board(root: Path, cfg: dict | None = None) -> Path:
	d = root / "p" / "tickets"
	d.mkdir(parents=True)
	(d / "unblockd.json").write_text(json.dumps({"id": "p", **(cfg or {})}), encoding="utf-8")
	return d


def sections(d: dict) -> dict:
	return {s["key"]: [r["id"] for r in s["rows"]] for s in d["sections"]}


class DigestStore(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = board(Path(self.tmp.name), {"review": True})
		self.s = Store(self.dir)

	def tearDown(self):
		self.tmp.cleanup()

	def mk(self, title):
		return self.s.create({"title": title}, prefix="A")["id"]

	def test_groups_one_row_per_ticket(self):
		new, fin, rev, run, stuck, asked = (self.mk(x) for x in ("new", "fin", "rev", "run", "stuck", "asked"))
		self.s.update(fin, {"status": "done"}, by="omri")  # by hand: a done event
		self.s.claim("w-1", tid=rev)
		self.s.complete(rev, "w-1", "did it. More text")  # review board: lands in review
		self.s.claim("w-2", tid=run, note="on it")
		self.s.claim("w-3", tid=stuck)
		self.s.release(stuck, "w-3", "no access")
		self.s.claim("w-4", tid=asked)
		self.s.ask(asked, "w-4", "which one?")  # waits in Needs you: created in the window, so New
		d = self.s.digest()
		self.assertEqual(sections(d), {"review": [rev], "stuck": [stuck], "finished": [fin], "in_progress": [run], "new": [asked, new]})
		self.assertEqual(d["counts"], {"review": 1, "stuck": 1, "finished": 1, "in_progress": 1, "new": 2})
		rows = {r["id"]: r for s in d["sections"] for r in s["rows"]}
		self.assertEqual((rows[rev]["event"], rows[rev]["agent"], rows[rev]["note"]), ("complete", "w-1", "did it. More text"))
		self.assertEqual((rows[fin]["event"], rows[fin]["agent"], rows[fin]["hand"]), ("done", "omri", False))
		self.assertTrue(rows[fin]["unreported"])
		self.assertEqual(rows[run]["claim_note"], "on it")
		self.assertEqual((rows[stuck]["event"], rows[stuck]["note"]), ("release", "no access"))
		self.assertEqual([s["key"] for s in d["sections"]], ["review", "stuck", "finished", "in_progress", "new"])
		self.assertFalse(d["truncated"])

	def test_status_disagrees_then_status_decides(self):
		a, b = self.mk("a"), self.mk("b")
		self.s.claim("w-1", tid=a)
		raw = json.loads((self.dir / f"{a}.json").read_text(encoding="utf-8"))  # a git pull / hand edit: no event
		raw["status"] = "done"
		(self.dir / f"{a}.json").write_text(json.dumps(raw), encoding="utf-8")
		self.s.claim("w-2", tid=b)
		self.s.update(b, {"status": "todo"})  # back by hand: drops the claim, logs no claim-ending digest event
		rows = {r["id"]: r for s in self.s.digest()["sections"] for r in s["rows"]}
		got = sections(self.s.digest())
		self.assertEqual(got["finished"], [a])
		self.assertTrue(rows[a]["hand"])
		self.assertEqual((rows[a]["event"], rows[a]["agent"]), ("created", ""))  # its created event in the window is the row's time
		self.assertEqual(got["new"], [b])  # still open, created in the window

	def test_deleted_ticket_and_since(self):
		a = self.mk("a")
		self.s.delete(a)
		self.assertEqual(sum(self.s.digest()["counts"].values()), 0)
		self.mk("b")
		later = datetime.fromtimestamp(time.time() + 5, timezone.utc).isoformat()
		self.assertEqual(sum(self.s.digest(later)["counts"].values()), 0)
		self.assertEqual(self.s.digest("7d")["counts"]["new"], 1)

	def test_reads_newest_first_and_stops_at_since(self):
		base = time.time() - 3600
		clock = iter(datetime.fromtimestamp(base + i * 10, timezone.utc).isoformat(timespec="seconds") for i in range(1000))
		with mock.patch.object(stm, "_now", lambda: next(clock)):  # one event every 10 s
			for i in range(30):
				self.mk(f"t{i}")
		evs = list(self.s.backend.events_newest_first())
		cut = evs[9]["ts"]  # the 10th newest
		seen = []
		real = self.s.backend.events_newest_first

		def counting(*a, **k):
			for e in real(*a, **k):
				seen.append(e)
				yield e
		with mock.patch.object(self.s.backend, "events_newest_first", counting):
			d = self.s.digest(cut)
		self.assertEqual(len(seen), 11)  # the 10 at or after cut, plus the one that stopped it
		self.assertEqual(d["counts"]["new"], 10)
		with mock.patch.object(stm, "DIGEST_EVENTS", 5):
			d = self.s.digest("24h")
		self.assertTrue(d["truncated"])
		self.assertEqual(d["counts"]["new"], 5)

	def test_since_forms(self):
		now = datetime(2026, 11, 19, 15, 30, tzinfo=timezone.utc).timestamp()  # a Thursday
		self.assertEqual(stm._since_floor("24h", now), now - 86400)
		self.assertEqual(stm._since_floor(None, now), now - 86400)
		self.assertEqual(stm._since_floor("7d", now), now - 7 * 86400)
		self.assertEqual(stm._since_floor("monday", now), datetime(2026, 11, 16, tzinfo=timezone.utc).timestamp())
		self.assertEqual(stm._since_floor("2026-11-19T10:00:00Z", now), datetime(2026, 11, 19, 10, tzinfo=timezone.utc).timestamp())
		self.assertEqual(stm._since_floor("2026-11-19T10:00:00", now), datetime(2026, 11, 19, 10, tzinfo=timezone.utc).timestamp())
		with self.assertRaisesRegex(TicketError, "24h, 7d, week"):
			stm._since_floor("yesterday", now)

	def test_week_starts_on_the_boards_day(self):  # API-25
		now = datetime(2026, 11, 19, 15, 30, tzinfo=timezone.utc).timestamp()  # a Thursday
		day = lambda d: datetime(2026, 11, d, tzinfo=timezone.utc).timestamp()
		self.assertEqual(stm._since_floor("week", now), day(16))  # default monday
		self.assertEqual(stm._since_floor("week", now, "sunday"), day(15))
		self.assertEqual(stm._since_floor("week", now, "saturday"), day(14))
		self.assertEqual(stm._since_floor("monday", now, "sunday"), day(16))  # the old keyword keeps meaning Monday
		sun = datetime(2026, 11, 22, 9, tzinfo=timezone.utc).timestamp()  # a Sunday: a Sunday week starts today
		self.assertEqual(stm._since_floor("week", sun, "sunday"), day(22))
		self.assertEqual(stm._since_floor("week", sun), day(16))
		self.assertEqual(self.s.config["week_start"], "monday")
		self.s.update_board({"week_start": "sunday"})
		self.assertEqual(Store(self.dir).config["week_start"], "sunday")
		with self.assertRaisesRegex(TicketError, "week_start must be one of"):
			self.s.update_board({"week_start": "friday"})


class DigestFrontDoors(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = board(Path(self.tmp.name))
		from unblockd import web
		web.BOARDS = Boards([str(Path(self.tmp.name))])
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.r = cli.Remote(f"http://127.0.0.1:{self.srv.server_port}")

	def tearDown(self):
		self.srv.shutdown()
		self.srv.server_close()
		self.tmp.cleanup()

	def test_rest_remote_and_cli(self):
		t = self.r.create({"title": "h"}, prefix="A")
		got = self.r.digest("24h")
		self.assertEqual(sections(got)["new"], [t["id"]])
		with self.assertRaisesRegex(TicketError, "since must be"):
			self.r.digest("soon")
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			code = cli.main(["--dir", str(self.dir), "digest", "--since", "monday"])
		self.assertEqual(code, 0)
		self.assertEqual(sections(json.loads(out.getvalue()))["new"], [t["id"]])


if __name__ == "__main__":
	unittest.main()
