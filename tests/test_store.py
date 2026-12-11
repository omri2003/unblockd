"""python -m unittest  (stdlib only)"""
import json
import multiprocessing
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from unblockd.store import Conflict, NotFound, Store, TicketError


def _make(args):
	d, n = args
	s = Store(Path(d))
	return [s.create({"title": "x"}, prefix="R")["id"] for _ in range(n)]


class StoreTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		legacy = Path(self.tmp.name) / "OLD.md"
		legacy.write_text("old:BUG-9 and BUG-12 were 2D bugs", encoding="utf-8")
		self.s = Store(Path(self.tmp.name) / "tickets", [str(legacy)])

	def tearDown(self):
		self.tmp.cleanup()

	def test_removed_fields_load_and_go_on_next_write(self):  # CORE-165: pillar_step and section are gone
		self.s.create({"title": "old one"}, tid="OLD-1")
		f = self.s.dir / "OLD-1.json"
		raw = json.loads(f.read_text(encoding="utf-8"))
		self.assertNotIn("pillar_step", raw); self.assertNotIn("section", raw)  # a new ticket never gets them
		raw.update(pillar_step=2, section="combat")  # a file written before the removal
		f.write_text(json.dumps(raw), encoding="utf-8")
		self.assertEqual(self.s.get("OLD-1")["title"], "old one")  # loads fine
		self.s.update("OLD-1", {"priority": "P1"})
		raw = json.loads(f.read_text(encoding="utf-8"))
		self.assertEqual(raw["priority"], "P1"); self.assertNotIn("pillar_step", raw); self.assertNotIn("section", raw)
		for k, v in (("section", "x"), ("pillar_step", 1)):
			with self.assertRaisesRegex(TicketError, "unknown field"):
				self.s.update("OLD-1", {k: v})

	def test_parent_groups_tickets_with_progress(self):
		e = self.s.create({"title": "epic"}, tid="E-1")
		self.s.create({"title": "a", "parent": "E-1"}, tid="E-2")
		self.s.create({"title": "b", "parent": "E-1", "status": "done"}, tid="E-3")
		e = self.s.get("E-1")
		self.assertEqual((e["children"], e["progress"], e["parent"]), (["E-2", "E-3"], {"done": 1, "total": 2}, None))
		self.assertEqual([t["id"] for t in self.s.list(parent="E-1")], ["E-2", "E-3"])
		self.assertEqual(e["effective_status"], "todo")  # a group is not a blocker
		self.assertEqual(self.s.get("E-2")["children"], [])
		self.s.update("E-2", {"parent": None})
		self.assertEqual(self.s.get("E-1")["progress"], {"done": 1, "total": 1})

	def test_review_needs_a_result(self):  # CORE-19: a reviewer must have something to check; the rule is about the data, not the caller
		t = self.s.create({"title": "x"}, prefix="R")
		with self.assertRaisesRegex(TicketError, "has no result.*complete"):
			self.s.update(t["id"], {"status": "review"})
		with self.assertRaisesRegex(TicketError, "has no result"):
			self.s.update(t["id"], {"status": "review"}, agent="claude")
		self.assertEqual(self.s.get(t["id"])["status"], "todo")
		with self.assertRaisesRegex(TicketError, "has no result"):
			self.s.create({"title": "y", "status": "review"}, prefix="R")
		with self.assertRaisesRegex(TicketError, "#1: .*has no result"):
			self.s.create_many([{"title": "z", "prefix": "R", "status": "review"}])
		self.s.claim("w-1", tid=t["id"])
		self.s.complete(t["id"], "w-1", "did it")  # done, with a result
		self.assertEqual(self.s.update(t["id"], {"status": "review"})["status"], "review")  # Undo of a move / of Approve: still works
		self.assertEqual(self.s.update(t["id"], {"priority": "P1"})["status"], "review")  # already in review: other edits fine

	def test_rev_counts_writes_and_guards_updates(self):
		t = self.s.create({"title": "x"}, tid="R-1")
		self.assertEqual(t["rev"], 1)
		self.assertEqual(self.s.update("R-1", {"title": "y"})["rev"], 2)
		self.assertEqual(self.s.update("R-1", {"title": "z"}, expected_rev=2)["rev"], 3)  # fresh rev: ok
		with self.assertRaises(Conflict) as cm:
			self.s.update("R-1", {"title": "stale"}, expected_rev=2)
		self.assertIn("reload", str(cm.exception))
		self.assertIsInstance(cm.exception, TicketError)
		self.assertEqual(self.s.get("R-1")["title"], "z")  # the stale write changed nothing
		with self.assertRaises(TicketError):
			self.s.update("R-1", {"rev": 99})  # read-only
		p = Path(self.tmp.name) / "tickets" / "R-1.json"
		d = json.loads(p.read_text())
		del d["rev"]
		p.write_text(json.dumps(d))  # an old file without rev reads as 0
		self.assertEqual(self.s.get("R-1")["rev"], 0)
		self.assertEqual(self.s.update("R-1", {"title": "w"}, expected_rev=0)["rev"], 1)

	def test_claim_and_complete_bump_rev_but_heartbeat_does_not(self):
		self.s.create({"title": "x"}, tid="R-2")
		self.s.claim("a-1", tid="R-2")
		r = self.s.get("R-2")["rev"]
		self.s.heartbeat("R-2", "a-1", "still here")
		self.assertEqual(self.s.get("R-2")["rev"], r)  # heartbeats live in claims.json
		self.s.complete("R-2", "a-1", "done it")
		self.assertGreater(self.s.get("R-2")["rev"], r)
		with self.assertRaises(Conflict):  # the human's form was opened before complete() landed
			self.s.update("R-2", {"body": "my edit"}, expected_rev=r)

	def test_split_sets_parent_on_the_parts(self):
		self.s.create({"title": "big"}, tid="E-1")
		r = self.s.split("E-1", ["a", "b"])
		self.assertEqual([k["parent"] for k in r["children"]], ["E-1", "E-1"])
		self.assertEqual(r["parent"]["progress"], {"done": 0, "total": 2})

	def test_split_twice_refused_until_children_are_done(self):
		self.s.create({"title": "big"}, tid="E-1")
		self.s.split("E-1", ["a", "b"])
		with self.assertRaisesRegex(TicketError, r"E-1 is already split into E-2, E-3: work those, or split one of them"):
			self.s.split("E-1", ["c", "d"])
		self.s.update("E-2", {"status": "done"})
		self.s.update("E-3", {"status": "done"})
		self.assertEqual(len(self.s.split("E-1", ["c", "d"])["children"]), 2)

	def test_created_and_deleted_log_the_actor(self):
		self.s.create({"title": "x"}, tid="E-1", agent="backend-1")
		self.s.create({"title": "y"}, tid="E-2")
		self.s.delete("E-1", agent="backend-1")
		ev = {(e["event"], e["ticket"]): e["agent"] for e in self.s.activity(limit=10)}
		self.assertEqual((ev["created", "E-1"], ev["created", "E-2"], ev["deleted", "E-1"]), ("backend-1", None, "backend-1"))

	def test_delete_cleans_up_and_reports_who_points_at_it(self):
		self.s.create({"title": "gone"}, tid="E-1")
		self.s.create({"title": "waits", "blocked_by": ["E-1"]}, tid="E-2")
		self.s.create({"title": "part", "parent": "E-1"}, tid="E-3")
		self.s.create({"title": "other"}, tid="E-4")
		self.s.claim("w-1", tid="E-1")
		files = self.s.dir / "files" / "E-1"
		files.mkdir(parents=True)
		(files / "spec.md").write_text("x", encoding="utf-8")
		r = self.s.delete("E-1")
		self.assertEqual((r["id"], r["referenced_by"]), ("E-1", ["E-2", "E-3"]))
		self.assertFalse(files.exists())
		self.assertEqual(self.s.agents_now()["working"], [])  # claim gone with it
		self.assertEqual([e["event"] for e in self.s.activity("E-1")[:2]], ["deleted", "dropped"])
		self.assertEqual(self.s.get("E-2")["missing_blockers"], ["E-1"])  # not edited
		self.assertEqual(self.s.delete("E-4")["referenced_by"], [])
		with self.assertRaises(NotFound):
			self.s.delete("E-1")

	def test_activity_rotates_and_reads_across_the_old_file(self):
		self.s.create({"title": "x"}, tid="E-1")
		with mock.patch("unblockd.store.ACTIVITY_MAX", 300):
			for i in range(12):
				self.s._log("note", "E-1", "a", f"n{i}")
		rt = self.s.dir / ".unblockd"
		self.assertTrue((rt / "activity.1.jsonl").exists())
		self.assertLess((rt / "activity.jsonl").stat().st_size, 600)  # bounded
		notes = [e["note"] for e in self.s.activity("E-1", limit=100)]
		self.assertEqual(notes[:3], ["n11", "n10", "n9"])  # newest first, continuing into .1
		nums = [int(n[1:]) for n in notes if n.startswith("n")]
		self.assertEqual(nums, sorted(nums, reverse=True))
		self.assertGreater(len(nums), 3)  # more than the current file holds (cap fits ~3 lines)
		self.assertEqual(len(self.s.activity(limit=2)), 2)
		self.assertEqual(len(self.s.activity(since="2999-01-01T00:00:00Z")), 0)
		self.assertGreater(len(self.s.activity(since="2000-01-01T00:00:00Z", limit=100)), 3)

	def test_parent_refusals(self):
		self.s.create({"title": "a"}, tid="E-1")
		self.s.create({"title": "b", "parent": "E-1"}, tid="E-2")
		self.s.create({"title": "c", "parent": "E-2"}, tid="E-3")
		for tid, par in (("E-1", "E-1"), ("E-1", "E-3"), ("E-1", "E-2"), ("E-3", "NOPE-9")):
			with self.assertRaises(TicketError, msg=f"{tid} -> {par}"):
				self.s.update(tid, {"parent": par})
		with self.assertRaises(TicketError):
			self.s.create({"title": "x", "parent": "NOPE-9"}, tid="E-4")
		self.assertFalse(self.s.dir.joinpath("E-4.json").exists())

	def test_parallel_creates_lose_nothing(self):
		d = Path(self.tmp.name) / "tickets"
		with multiprocessing.Pool(6) as pool:
			ids = sum(pool.map(_make, [(str(d), 10)] * 6), [])
		self.assertEqual(len(ids), len(set(ids)), "same id handed out twice")
		self.assertEqual(len(list(d.glob("R-*.json"))), 60)

	def test_crud_and_next_id_continues_legacy_numbering(self):
		t = self.s.create({"title": "Search ignores accents", "priority": "P1"}, prefix="BUG")
		self.assertEqual(t["id"], "BUG-13")  # legacy file had BUG-12
		self.assertEqual(self.s.update("BUG-13", {"status": "doing"})["status"], "doing")
		self.assertEqual(len(self.s.list(status="doing")), 1)
		self.s.delete("BUG-13")
		with self.assertRaises(NotFound):
			self.s.get("BUG-13")

	def test_doing_refused_while_blockers_are_open(self):
		self.s.create({"title": "base"}, tid="UI-1")
		self.s.create({"title": "top", "blocked_by": ["UI-1"]}, tid="UI-2")
		with self.assertRaisesRegex(TicketError, "UI-2 is blocked by UI-1 .still open"):
			self.s.update("UI-2", {"status": "doing"})
		self.s.update("UI-1", {"status": "done"})
		self.assertEqual(self.s.update("UI-2", {"status": "doing"})["status"], "doing")
		self.s.create({"title": "late blocker"}, tid="UI-3")
		self.s.update("UI-2", {"blocked_by": ["UI-3"]})  # already doing: not a transition
		self.assertEqual(self.s.update("UI-2", {"title": "renamed", "status": "doing"})["title"], "renamed")

	def test_wip_limit_validated(self):
		(Path(self.tmp.name) / "tickets" / "unblockd.json").write_text('{"wip_limit": 0}')
		with self.assertRaisesRegex(TicketError, "wip_limit"):
			Store(Path(self.tmp.name) / "tickets")

	def test_done_window_days_default_and_validated(self):
		self.assertEqual(self.s.config["done_window_days"], 7)
		cfg = Path(self.tmp.name) / "tickets" / "unblockd.json"
		cfg.write_text('{"done_window_days": 30}')
		self.assertEqual(Store(cfg.parent).config["done_window_days"], 30)
		for bad in ("0", "-1", "1.5", '"7"', "true"):
			cfg.write_text('{"done_window_days": %s}' % bad)
			with self.assertRaisesRegex(TicketError, "done_window_days"):
				Store(cfg.parent)

	def test_done_at_is_set_on_the_transition_to_done_and_read_only(self):
		self.s.create({"title": "a"}, tid="D-1")
		self.assertEqual(self.s.get("D-1")["done_at"], "")
		self.assertTrue(self.s.update("D-1", {"status": "done"})["done_at"].endswith("+00:00"))
		self.assertEqual(self.s.update("D-1", {"status": "todo"})["done_at"], "")
		self.assertTrue(self.s.create({"title": "b", "status": "done"}, tid="D-2")["done_at"])
		with self.assertRaisesRegex(TicketError, "done_at"):
			self.s.update("D-1", {"done_at": "2020-01-01T00:00:00+00:00"})
		self.s.create({"title": "c"}, tid="D-3")
		self.s.claim("worker", "D-3")
		self.assertTrue(self.s.complete("D-3", "worker", "did it")["done_at"])

	def test_open_blocker_makes_todo_pending_and_done_clears_it(self):
		self.s.create({"title": "Cultivation"}, tid="PORT-1")
		self.s.create({"title": "Essence", "blocked_by": ["PORT-1"]}, tid="EMP-12")
		e = self.s.get("EMP-12")
		self.assertEqual((e["effective_status"], e["open_blockers"]), ("pending", ["PORT-1"]))
		self.assertEqual(self.s.get("PORT-1")["blocks"], ["EMP-12"])
		self.s.update("PORT-1", {"status": "done"})
		self.assertEqual(self.s.get("EMP-12")["effective_status"], "todo")

	def test_pending_is_derived_only(self):
		with self.assertRaisesRegex(TicketError, "derived.*ask_human"):
			self.s.create({"title": "x", "status": "pending"}, tid="P-1")
		self.s.create({"title": "y"}, tid="P-2")
		with self.assertRaisesRegex(TicketError, "derived"):
			self.s.update("P-2", {"status": "pending"})
		path = self.s.dir / "P-2.json"  # an old file that stored pending reads as todo, and is claimable once waiting_on is clear
		path.write_text(json.dumps({**json.loads(path.read_text()), "status": "pending"}))
		self.assertEqual((self.s.get("P-2")["status"], self.s.get("P-2")["effective_status"]), ("todo", "todo"))
		self.assertEqual(self.s.claim("w-1")["id"], "P-2")

	def test_rejects_blocking_loops(self):
		self.s.create({"title": "A"}, tid="CMB-1")
		self.s.create({"title": "B", "blocked_by": ["CMB-1"]}, tid="CMB-2")
		self.s.create({"title": "C", "blocked_by": ["CMB-2"]}, tid="CMB-3")
		with self.assertRaisesRegex(TicketError, "CMB-1 → CMB-3 → CMB-2 → CMB-1|loop"):
			self.s.update("CMB-1", {"blocked_by": ["CMB-3"]})
		with self.assertRaisesRegex(TicketError, "itself"):
			self.s.update("CMB-1", {"blocked_by": ["CMB-1"]})
		self.assertEqual(self.s.get("CMB-1")["blocked_by"], [])  # refused change left nothing behind
		self.s.update("CMB-3", {"blocked_by": ["CMB-1", "CMB-2"]})  # diamond, not a loop: fine

	def test_rejects_bad_input(self):
		for bad in ("../etc/passwd", "bug-1", "BUG-1/x", ""):
			with self.assertRaises(TicketError):
				self.s.get(bad)
		with self.assertRaises(TicketError):
			self.s.create({"title": "x", "status": "maybe"}, tid="BUG-1")
		with self.assertRaises(TicketError):
			self.s.create({"title": "x", "colour": "red"}, tid="BUG-1")
		with self.assertRaises(TicketError):
			self.s.create({"title": "   "}, tid="BUG-1")
		self.s.create({"title": "x"}, tid="BUG-1")
		with self.assertRaises(TicketError):
			self.s.create({"title": "dup"}, tid="BUG-1")


class DerivedTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = Path(self.tmp.name)
		self.s = Store(self.dir)

	def tearDown(self):
		self.tmp.cleanup()

	def test_unblocks_is_transitive_and_ignores_done(self):
		self.s.create({"title": "root"}, tid="A-1")
		self.s.create({"title": "b", "blocked_by": ["A-1"]}, tid="A-2")
		self.s.create({"title": "c", "blocked_by": ["A-2"]}, tid="A-3")
		self.s.create({"title": "d", "blocked_by": ["A-1", "A-3"]}, tid="A-4")  # diamond: counted once
		self.assertEqual(self.s.get("A-1")["unblocks"], 3)
		self.assertEqual(self.s.get("A-4")["unblocks"], 0)
		self.s.update("A-3", {"status": "done"})
		self.assertEqual(self.s.get("A-1")["unblocks"], 2)  # A-2 and A-4 still open, A-3 done

	def test_missing_blockers(self):
		(self.dir / "B-2.json").write_text('{"id":"B-2","title":"x","status":"todo","blocked_by":["B-99"],"updated":"2026-01-01"}', encoding="utf-8")
		t = self.s.get("B-2")
		self.assertEqual(t["missing_blockers"], ["B-99"])
		self.assertEqual(t["open_blockers"], [])

	def test_unknown_blocker_refused_but_old_dangling_tolerated(self):
		self.s.create({"title": "a"}, tid="B-1")
		with self.assertRaisesRegex(TicketError, "no ticket B-99 on this board"):
			self.s.create({"title": "x", "blocked_by": ["B-1", "B-99"]}, tid="B-2")
		self.assertFalse((self.dir / "B-2.json").exists())
		self.s.create({"title": "x", "blocked_by": ["B-1"]}, tid="B-2")
		with self.assertRaisesRegex(TicketError, "B-98"):
			self.s.update("B-2", {"blocked_by": ["B-1", "B-98"]})
		self.s.delete("B-1")  # B-2's blocker is gone: still editable, id kept
		self.s.update("B-2", {"blocked_by": ["B-1"], "title": "y"})
		with self.assertRaisesRegex(TicketError, "B-97"):
			self.s.update("B-2", {"blocked_by": ["B-1", "B-97"]})
		self.s.split("B-2", ["p", "q"])  # children inherit the dangling id without being refused

	def test_stale_days_only_for_doing(self):
		from datetime import date, timedelta
		old = (date.today() - timedelta(days=9)).isoformat()
		for tid, status in (("C-1", "doing"), ("C-2", "todo")):
			(self.dir / f"{tid}.json").write_text(
				f'{{"id":"{tid}","title":"x","status":"{status}","blocked_by":[],"updated":"{old}"}}', encoding="utf-8")
		self.assertEqual(self.s.get("C-1")["stale_days"], 9)
		self.assertIsNone(self.s.get("C-2")["stale_days"])
		self.s.update("C-1", {"body": "touched"})
		self.assertEqual(self.s.get("C-1")["stale_days"], 0)

	def test_next_ready_ranks_by_priority_times_unblocks(self):
		self.s.create({"title": "p1 alone", "priority": "P1"}, tid="N-1")           # 4 * 1 = 4
		self.s.create({"title": "p2 unlocks 3", "priority": "P2"}, tid="N-2")       # 2 * 4 = 8
		for i in (3, 4, 5):
			self.s.create({"title": f"waits {i}", "blocked_by": ["N-2"]}, tid=f"N-{i}")
		self.s.create({"title": "doing", "status": "doing", "priority": "P0"}, tid="N-6")  # not ready
		ids = [t["id"] for t in self.s.next_ready()]
		self.assertEqual(ids[:2], ["N-2", "N-1"])
		self.assertNotIn("N-6", ids)
		self.assertNotIn("N-3", ids)  # blocked
		self.assertEqual(self.s.next_ready(limit=1)[0]["score"], 8)
		self.assertEqual(self.s.next_ready(owner="Me"), [])


class CapabilityFieldsTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		(Path(self.tmp.name) / "sk.md").write_text("skill", encoding="utf-8")
		d = Path(self.tmp.name) / "tickets"
		d.mkdir()
		self.cfg = {"skills": {"a": {"path": "sk.md"}, "b": {"path": "sk.md"}}, "mcp": {"db": {"hint": "h"}}}
		(d / "unblockd.json").write_text(json.dumps(self.cfg), encoding="utf-8")
		self.d, self.s = d, Store(d)

	def tearDown(self):
		self.tmp.cleanup()

	def test_names_are_checked_against_the_registry(self):
		t = self.s.create({"title": "x", "skills": ["a", "a"], "mcp": ["db"]}, prefix="BUG")
		self.assertEqual((t["skills"], t["mcp"]), (["a"], ["db"]))
		with self.assertRaisesRegex(TicketError, "unknown skills zzz: this board's skills are a, b"):
			self.s.update("BUG-1", {"skills": ["zzz"]})
		with self.assertRaisesRegex(TicketError, "unknown mcp x"):
			self.s.create({"title": "y", "mcp": ["x"]}, prefix="BUG")
		self.assertEqual(self.s.create({"title": "plain"}, prefix="BUG")["skills"], [])  # old tickets / no selection

	def test_removed_registry_entry_keeps_the_ticket_editable_and_split_copies(self):
		self.s.create({"title": "big", "skills": ["a"], "mcp": ["db"]}, prefix="BUG")
		(self.d / "unblockd.json").write_text(json.dumps({"skills": {"b": {"path": "sk.md"}}}), encoding="utf-8")
		s = Store(self.d)  # "a" and "db" are gone from the registry
		s.update("BUG-1", {"skills": ["a", "b"], "title": "bigger"})
		kids = s.split("BUG-1", ["one", "two"])["children"]
		self.assertEqual([(k["skills"], k["mcp"]) for k in kids], [(["a", "b"], ["db"])] * 2)


class CliTest(unittest.TestCase):
	def test_create_note_update_list(self):
		import io, contextlib, json
		from unblockd import cli
		with tempfile.TemporaryDirectory() as d:
			def call(*a):
				buf = io.StringIO()
				with contextlib.redirect_stdout(buf):
					code = cli.main(["--dir", d, *a])
				return code, (json.loads(buf.getvalue()) if code == 0 else None)
			code, t = call("create", "--prefix", "BUG", "--title", "Probe", "--json", '{"priority": "P2"}')
			self.assertEqual((code, t["id"], t["priority"]), (0, "BUG-1", "P2"))
			code, t = call("note", "BUG-1", "first finding")
			self.assertEqual(t["notes"][-1]["text"], "first finding")
			code, t = call("update", "BUG-1", "--json", '{"status": "done"}')
			self.assertEqual(t["status"], "done")
			code, ls = call("list", "--status", "done")
			self.assertEqual([x["id"] for x in ls], ["BUG-1"])
			with contextlib.redirect_stderr(io.StringIO()):
				self.assertEqual(call("update", "BUG-1", "--json", '{"status": "maybe"}')[0], 1)

	def test_errors_are_json_when_read_by_a_program(self):
		"""API-24: a worker parsing stdout got plain text on stderr for a refused claim. Not a terminal (or --json): one JSON object."""
		import io, contextlib, json
		from unblockd import cli

		class Tty(io.StringIO):
			def isatty(self):
				return True
		with tempfile.TemporaryDirectory() as d:
			def call(*a, out=None):
				out, err = out or io.StringIO(), io.StringIO()
				with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
					code = cli.main(["--dir", d, *a])
				return code, out.getvalue(), err.getvalue()
			self.assertEqual(call("create", "--prefix", "BUG", "--title", "a")[0], 0)
			self.assertEqual(call("claim", "--id", "BUG-1", "--agent", "w-1")[0], 0)
			for args, code in ((("claim", "--id", "BUG-1", "--agent", "w-2"), "refused"), (("get", "NOPE-1"), "not_found"),
			                   (("update", "BUG-1", "--rev", "99", "--json", '{"title": "b"}'), "conflict"), (("claim",), "usage"),
			                   (("update", "BUG-1", "--json", "{not json"), "refused")):
				rc, out, err = call(*args)
				got = json.loads(out)  # the whole of stdout is one object
				self.assertEqual((rc, sorted(got), got["code"], err), (1, ["code", "error"], code, ""), args)
			self.assertIn("claimed by w-1", call("claim", "--id", "BUG-1", "--agent", "w-2")[1])
			rc, out, err = call("get", "NOPE-1", out=Tty())  # a person at a terminal: unchanged
			self.assertEqual((rc, out, err.strip()), (1, "", "error: no ticket NOPE-1"))
			out, err = Tty(), io.StringIO()
			with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
				rc = cli.main(["--json", "--dir", d, "get", "NOPE-1"])  # --json asks for it at a terminal too
			self.assertEqual((rc, json.loads(out.getvalue())["code"], err.getvalue()), (1, "not_found", ""))
			with contextlib.redirect_stdout(Tty()), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
				cli.main(["--dir", d, "claim"])  # argparse's own message and exit 2 at a terminal
			self.assertEqual(e.exception.code, 2)
			self.assertEqual(json.loads(call("update", "BUG-1", "--rev", "2", "--json", '{"title": "b"}')[1])["title"], "b")  # the right rev passes

	def test_piped_output_is_utf8(self):
		# Windows pipes default to cp1252: printing a ticket with "→" used to crash AFTER the command ran (a claim was taken, the output lost)
		import os, subprocess, sys
		with tempfile.TemporaryDirectory() as d:
			env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
			r = subprocess.run([sys.executable, "-m", "unblockd.cli", "--dir", d, "create", "--prefix", "BUG", "--title", "Slash 1 → Slash 2"],
			                   capture_output=True, env=env, cwd=Path(__file__).resolve().parents[1])
			self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
			self.assertEqual(json.loads(r.stdout.decode("utf-8"))["title"], "Slash 1 → Slash 2")

	def test_skill_and_mcp_flags(self):
		import io, contextlib
		from unblockd import cli
		with tempfile.TemporaryDirectory() as d:
			(Path(d) / "sk.md").write_text("s", encoding="utf-8")
			(Path(d) / "tickets").mkdir()
			(Path(d) / "tickets" / "unblockd.json").write_text(json.dumps({"skills": {"a": {"path": "sk.md"}, "b": {"path": "sk.md"}}, "mcp": {"db": {"hint": "h"}}}))
			def call(*a):
				buf = io.StringIO()
				with contextlib.redirect_stdout(buf):
					self.assertEqual(cli.main(["--dir", str(Path(d) / "tickets"), *a]), 0)
				return json.loads(buf.getvalue())
			t = call("create", "--prefix", "BUG", "--title", "x", "--skill", "a", "--skill", "b", "--mcp", "db")
			self.assertEqual((t["skills"], t["mcp"]), (["a", "b"], ["db"]))
			self.assertEqual(call("update", "BUG-1", "--skill", "b")["skills"], ["b"])  # sets, does not add



class ConfigTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = Path(self.tmp.name) / "tickets"
		self.dir.mkdir()

	def tearDown(self):
		self.tmp.cleanup()

	def _store(self, cfg):
		(self.dir / "unblockd.json").write_text(json.dumps(cfg), encoding="utf-8")
		return Store(self.dir)

	def test_defaults_without_a_config_file(self):
		s = Store(self.dir)
		self.assertEqual(s.create({"title": "x"}, prefix="BUG")["owner"], "Claude")  # first agent owner
		self.assertEqual(s.config["pillars"], [])
		s.update("BUG-1", {"pillar": "ANYTHING"})  # no pillars configured: free text

	def test_owners_and_pillars_are_validated(self):
		s = self._store({"owners": [{"name": "Dana", "kind": "human"}, {"name": "Bot", "kind": "agent"}],
		                 "pillars": [{"key": "UI", "name": "Interface"}]})
		t = s.create({"title": "x", "pillar": "UI"}, prefix="UI")
		self.assertEqual(t["owner"], "Bot")
		with self.assertRaisesRegex(TicketError, "one of Dana, Bot"):
			s.update(t["id"], {"owner": "Claude"})
		with self.assertRaisesRegex(TicketError, "one of UI"):
			s.update(t["id"], {"pillar": "ART"})
		s.update(t["id"], {"pillar": None})

	def test_agent_profile_keys_and_owner_kind_are_validated(self):
		owners = [{"name": "Omri", "kind": "human"}]
		with self.assertRaisesRegex(TicketError, "agent backend: unknown key.*effort.*Allowed: color, components, docs, evidence_views, instructions, lease_minutes, mcp, model, name, pillars, skills, tags"):
			self._store({"owners": owners, "agents": [{"name": "backend", "effort": "x"}]})
		for kind in ("Human", None):
			with self.assertRaisesRegex(TicketError, "owner Omri: kind must be"):
				self._store({"owners": [{"name": "Omri", "kind": kind}]})
		self._store({"owners": owners, "agents": [{"name": "backend", "model": "m", "instructions": "i"}]})

	def test_config_legacy_files_and_bad_config(self):
		(self.dir / "OLD.md").write_text("BUG-41 was here", encoding="utf-8")
		self.assertEqual(self._store({"legacy_files": ["OLD.md"]}).next_id("BUG"), "BUG-42")
		with self.assertRaisesRegex(TicketError, "unknown key"):
			self._store({"titel": "typo"})
		(self.dir / "unblockd.json").write_text("{nope", encoding="utf-8")
		with self.assertRaisesRegex(TicketError, "not valid JSON"):
			Store(self.dir)


if __name__ == "__main__":
	unittest.main()


class FileModeTest(unittest.TestCase):
	"""CORE-75: tickets were written through mkstemp (0600) and os.replace kept that, so a root server left files other users couldn't read."""
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.s = Store(Path(self.tmp.name) / "tickets")
		self.addCleanup(self.tmp.cleanup)

	def test_new_ticket_gets_the_default_mode_and_a_rewrite_keeps_the_old_one(self):
		import os
		from unblockd import files
		modes = []
		real = os.chmod
		with mock.patch.object(files.os, "chmod", side_effect=lambda p, m: (modes.append(m), real(p, m))):
			self.s.create({"title": "x"}, tid="BUG-1")
		self.assertEqual(modes, [0o666 & ~files._UMASK])  # what open() gives a new file (0644 under umask 022)
		p = Path(self.tmp.name) / "tickets" / "BUG-1.json"
		old = os.stat(p).st_mode & 0o777
		modes.clear()
		with mock.patch.object(files.os, "chmod", side_effect=lambda p, m: (modes.append(m), real(p, m))):
			self.s.update("BUG-1", {"title": "y"})
		self.assertEqual(modes, [old])

	@unittest.skipUnless(hasattr(__import__("os"), "geteuid"), "POSIX modes (Windows has only a read-only flag)")
	def test_posix_modes(self):
		import os
		from unblockd import files
		self.s.create({"title": "x"}, tid="BUG-1")
		p = Path(self.tmp.name) / "tickets" / "BUG-1.json"
		self.assertEqual(os.stat(p).st_mode & 0o777, 0o666 & ~files._UMASK)
		os.chmod(p, 0o640)
		self.s.update("BUG-1", {"title": "y"})
		self.assertEqual(os.stat(p).st_mode & 0o777, 0o640)
		self.assertEqual(self.s.get("BUG-1")["title"], "y")


class UnroutableTest(unittest.TestCase):
	"""CORE-82: a ticket no agent profile takes says so on create / update / create_many."""
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = Path(self.tmp.name) / "tickets"
		self.dir.mkdir()
		(self.dir / "unblockd.json").write_text(json.dumps({
			"owners": [{"name": "Omri", "kind": "human"}, {"name": "Claude", "kind": "agent"}],
			"pillars": [{"key": "CORE", "name": "Core"}, {"key": "UI", "name": "UI"}],
			"agents": [{"name": "backend", "pillars": ["CORE"]}, {"name": "frontend", "pillars": ["UI"], "tags": ["css"]}]}), encoding="utf-8")
		self.s = Store(self.dir)

	def tearDown(self):
		self.tmp.cleanup()

	def test_create_without_pillar_warns_with_what_to_set(self):
		w = self.s.create({"title": "x", "owner": "Claude"}, prefix="CORE")["warnings"]
		self.assertEqual(len(w), 1)
		self.assertIn("no agent profile takes CORE-1", w[0])
		self.assertIn("CORE/UI", w[0])
		self.assertIn("css", w[0])
		self.assertNotIn("warnings", self.s.create({"title": "y", "owner": "Claude", "pillar": "CORE"}, prefix="CORE"))
		self.assertNotIn("warnings", self.s.create({"title": "z", "owner": "Claude", "tags": ["agent:frontend"]}, prefix="UI"))
		self.assertNotIn("warnings", self.s.create({"title": "p", "owner": "Omri"}, prefix="CORE"))  # a person's ticket: theirs

	def test_update_warns_while_unroutable_and_stops_once_fixed(self):
		t = self.s.create({"title": "x", "owner": "Claude", "pillar": "UI"}, prefix="UI")
		self.assertIn("no agent profile", self.s.update(t["id"], {"pillar": None})["warnings"][0])
		self.assertIn("no agent profile", self.s.update(t["id"], {"priority": "P1"})["warnings"][0])  # still says so
		self.assertNotIn("warnings", self.s.update(t["id"], {"tags": ["css"]}))

	def test_create_many_warns_per_item(self):
		got = self.s.create_many([{"title": "a", "prefix": "CORE", "owner": "Claude", "pillar": "CORE"},
		                          {"title": "b", "prefix": "CORE", "owner": "Claude", "blocked_by": ["#1"]}])
		self.assertEqual(list(got["warnings"]), ["#2"])
		self.assertIn("no agent profile takes CORE-2", got["warnings"]["#2"][0])

	def test_board_without_profiles_never_warns(self):
		(self.dir / "unblockd.json").write_text(json.dumps({"owners": [{"name": "Claude", "kind": "agent"}]}), encoding="utf-8")
		s = Store(self.dir)
		t = s.create({"title": "x"}, prefix="BUG")
		self.assertNotIn("warnings", t)
		self.assertNotIn("warnings", s.update(t["id"], {"priority": "P1"}))
		self.assertNotIn("warnings", s.create_many([{"title": "y", "prefix": "BUG"}]))


class TextResultTest(unittest.TestCase):  # CORE-99: a result written by hand as plain text broke list_boards (AttributeError in _unreported)
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)  # runs last: after the SQLite case's disconnect (Windows can't delete an open file)
		self.root = Path(self.tmp.name)

	def _check(self, s, raw, put):
		"""raw() = the ticket as stored (text); put(doc) stores a hand-edited ticket bypassing the store."""
		s.create({"title": "hand closed", "status": "done"}, tid="FND-43")
		s.create({"title": "dropped"}, tid="FND-44")
		for tid, res in (("FND-43", "  Fixed by hand in the app.  "), ("FND-44", ["not", "a", "result"])):
			doc = json.loads(raw(tid))
			doc["result"] = res
			put(tid, doc)
		before = raw("FND-43")
		got = s.get("FND-43")
		self.assertEqual(got["result"], {"summary": "Fixed by hand in the app."})
		self.assertNotIn("unreported", got)
		self.assertIsNone(s.get("FND-44")["result"])
		self.assertEqual({x["id"] for x in s.list()}, {"FND-43", "FND-44"})
		s.needs()
		self.assertEqual(raw("FND-43"), before)  # reading never rewrites
		s.update("FND-43", {"priority": "P2"})
		self.assertEqual(json.loads(raw("FND-43"))["result"], {"summary": "Fixed by hand in the app."})  # the next write saves the dict

	def test_files_board(self):
		from unblockd.boards import Boards
		d = self.root / "app" / "tickets"
		d.mkdir(parents=True)
		(d / "unblockd.json").write_text('{"title": "App"}', encoding="utf-8")  # opt-in: Boards lists it
		s = Store(d)
		f = lambda tid: d / f"{tid}.json"
		self._check(s, lambda tid: f(tid).read_text(encoding="utf-8"),
		            lambda tid, doc: f(tid).write_text(json.dumps(doc, indent=2), encoding="utf-8"))
		row = [b for b in Boards([str(self.root)]).summary() if b["id"] == "app"]
		self.assertEqual((len(row), row[0].get("error"), row[0]["tickets"]), (1, None, 2))  # one bad ticket no longer breaks the board list

	def test_sqlite_board(self):
		import sqlite3

		from unblockd import sql
		self.addCleanup(sql.disconnect)
		db = self.root / "b.db"
		s = Store(f"sqlite:///{db}#pay")

		def raw(tid):
			c = sqlite3.connect(db)
			try:
				return c.execute("SELECT doc FROM ub_tickets WHERE board = 'pay' AND id = ?", (tid,)).fetchone()[0]
			finally:
				c.close()

		def put(tid, doc):  # a hand edit in the database: the row and its ver change, so the cache re-reads it
			c = sqlite3.connect(db)
			try:
				c.execute("UPDATE ub_boards SET version = version + 1 WHERE board = 'pay'")
				c.execute("UPDATE ub_tickets SET doc = ?, ver = (SELECT version FROM ub_boards WHERE board = 'pay') WHERE board = 'pay' AND id = ?",
				          (json.dumps(doc), tid))
				c.commit()
			finally:
				c.close()
		self._check(s, raw, put)
