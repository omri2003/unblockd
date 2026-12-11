"""AI-62: a heartbeat with a step label is timed (runtime doc `steps`, never ticket JSON); once a label has enough runs the
heartbeat reply and the claim reply suggest how long it usually takes, for heartbeat(until=)."""
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from unblockd import store as st
from unblockd.store import Store


class StepTimesTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.d = Path(self.tmp.name) / "p" / "tickets"
		self.d.mkdir(parents=True)
		(self.d / "unblockd.json").write_text(json.dumps({"title": "T", "lease_max_minutes": 60}), encoding="utf-8")
		self.s = Store(self.d)
		self.t = self.s.create({"title": "work"}, prefix="W")["id"]
		self.s.claim("w-1", self.t)
		self.clock = time.time()

	def tearDown(self):
		self.tmp.cleanup()

	def at(self, minutes):
		"""Move the store's clock to `minutes` after the start."""
		return mock.patch.object(st.time, "time", return_value=self.clock + minutes * 60)

	def beat(self, minutes, step=None, **kw):
		with self.at(minutes):
			return self.s.heartbeat(self.t, "w-1", "working", step=step, **kw)

	def runs(self):
		return self.s.backend.get_doc("steps").get("runs", {})

	def test_no_history_no_suggestion_then_median_times_one_and_a_half(self):
		r = self.beat(0, "Unit tests")
		self.assertNotIn("step_hint", r)
		self.beat(4, "unit tests")  # the same step again: still running
		self.beat(6, "ui smoke")  # ends unit tests (6 min), starts ui smoke
		self.assertEqual(self.runs(), {"unit tests": [6.0]})
		with self.at(9):
			self.s.add_note(self.t, "w-1", "smoke passed")  # a note ends it too
		self.assertEqual(self.runs()["ui smoke"], [3.0])
		self.beat(10, "UNIT-tests!")  # labels are normalised
		self.beat(12)  # a heartbeat with no step ends it
		self.assertEqual(self.runs()["unit tests"], [6.0, 2.0])
		self.assertNotIn("step_hint", self.beat(13, "unit tests"))  # 2 runs: still no suggestion
		with self.at(17):
			self.s.complete(self.t, "w-1", "done")  # complete ends it: 3 runs now
		self.assertEqual(self.runs()["unit tests"], [6.0, 2.0, 4.0])
		self.s.update(self.t, {"status": "todo"})
		self.s.claim("w-1", self.t)
		with self.at(20):
			r = self.s.heartbeat(self.t, "w-1", "again", step="unit tests")
		h = r["step_hint"]
		self.assertEqual((h["step"], h["runs"], h["median_minutes"], h["suggest_minutes"]), ("unit tests", 3, 4.0, 6.0))
		self.assertAlmostEqual(datetime.fromisoformat(h["until"]).timestamp(), self.clock + 26 * 60, delta=1)  # now + 6 min
		self.assertNotIn("steps", json.dumps(self.s.get(self.t)))  # runtime only: never in ticket JSON

	def test_claim_reply_lists_known_steps_and_the_cap_holds(self):
		self.s.backend.put_doc("steps", {"runs": {"docker build": [50, 55, 58, 60], "lint": [1, 1], "unit tests": [0.2, 0.3, 0.4]}})
		self.s.release(self.t, "w-1")
		c = self.s.claim("w-1", self.t)
		self.assertEqual([(x["step"], x["runs"]) for x in c["step_times"]], [("docker build", 4), ("unit tests", 3)])  # lint: too few runs
		build = c["step_times"][0]
		self.assertEqual((build["median_minutes"], build["suggest_minutes"]), (56.5, 60.0))  # 84.75 capped at lease_max_minutes
		self.assertEqual(c["step_times"][1]["suggest_minutes"], 1.0)  # at least a minute

	def test_a_step_longer_than_the_lease_cap_is_not_learned_and_no_runs_means_no_step_times(self):
		self.beat(0, "render")
		self.beat(90, "upload")  # 90 min > lease_max_minutes 60: the worker forgot to end it
		self.assertNotIn("render", self.runs())
		other = self.s.create({"title": "more"}, prefix="W")["id"]
		self.assertNotIn("step_times", self.s.claim("w-2", other))  # nothing learned yet: no step_times at all

	def test_cli_and_rest_pass_step(self):
		import threading
		import urllib.request
		from http.server import ThreadingHTTPServer
		from unblockd import web
		from unblockd.boards import Boards
		from unblockd.cli import Remote
		self.s.backend.put_doc("steps", {"runs": {"unit tests": [2, 2, 2]}})
		web.BOARDS = Boards([self.tmp.name])
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		try:
			r = Remote(f"http://127.0.0.1:{srv.server_port}").heartbeat(self.t, "w-1", "tests", step="unit tests")
			self.assertEqual(r["step_hint"]["suggest_minutes"], 3.0)
		finally:
			srv.shutdown()
			srv.server_close()


if __name__ == "__main__":
	unittest.main()
