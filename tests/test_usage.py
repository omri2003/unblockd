"""AI-65: complete(usage=) stores measured token counters in result.usage; a Claude Code hook sums them from the transcript.

The transcript below is made up by hand in the shape Claude Code writes (checked against a real one: assistant entries carry
message.usage + message.model + timestamp, and one reply is split over several entries that repeat message.id and usage)."""
import contextlib
import io
import json
import os
import shlex
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd import cli
from unblockd.boards import Boards
from unblockd.hooks import usage as hu
from unblockd.store import Store, TicketError

try:
	import mcp  # noqa: F401
except ImportError:
	mcp = None

U = {"input": 1200, "output": 340, "cache_read": 52000, "cache_write": 8100, "model": "claude-test-1", "source": "orchestrator"}


def entry(ts, mid, inp, out, cr=0, cw=0, model="claude-test-1", kind="assistant"):
	return {"type": kind, "timestamp": ts, "uuid": f"u-{mid}-{ts}", "requestId": f"req-{mid}", "isSidechain": False,
	        "message": {"id": mid, "role": "assistant", "model": model, "content": [{"type": "text", "text": "made-up reply"}],
	                    "usage": {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw,
	                              "service_tier": "standard"}}}


def transcript(path: Path) -> Path:
	lines = [
		{"type": "user", "timestamp": "2026-11-01T09:59:00.000Z", "message": {"role": "user", "content": "made-up prompt"}},
		entry("2026-11-01T09:59:30.000Z", "msg_before", 999, 999, 999, 999),  # before the claim: left out
		entry("2026-11-01T10:01:00.000Z", "msg_a", 3, 50, 1000, 200),
		entry("2026-11-01T10:01:01.000Z", "msg_a", 3, 50, 1000, 200),  # same reply, second content block: counted once
		{"type": "user", "timestamp": "2026-11-01T10:01:02.000Z", "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}},
		entry("2026-11-01T10:02:00.000Z", "msg_b", 5, 70, 2000, 0, model="claude-other-2"),
		entry("2026-11-01T10:02:30.000Z", "msg_c", 2, 30, 1500, 50),
		entry("2026-11-01T10:02:40.000Z", "msg_s", 0, 0, model="<synthetic>"),  # Claude Code's own message: no model ran
	]
	path.write_text("\n".join(json.dumps(x) for x in lines) + "\n{\"type\": \"assist", encoding="utf-8")  # + a half-written last line
	return path


class UsageStore(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.s = Store(Path(self.tmp.name) / "tickets")
		self.t = self.s.create({"title": "x"}, prefix="A")["id"]
		self.s.claim("w-1", tid=self.t)

	def tearDown(self):
		self.tmp.cleanup()

	def test_stored_in_result_only_at_complete(self):
		rev = self.s.get(self.t)["rev"]
		self.s.heartbeat(self.t, "w-1", "working")
		self.assertEqual(self.s.get(self.t)["rev"], rev)  # heartbeats never write the ticket
		got = self.s.complete(self.t, "w-1", "done it", usage={**U, "from": "2026-11-01T10:00:00Z", "to": "2026-11-01T10:30:00+00:00"})
		self.assertEqual(got["result"]["usage"], {**U, "from": "2026-11-01T10:00:00Z", "to": "2026-11-01T10:30:00+00:00"})
		self.assertEqual(self.s.get(self.t)["rev"], rev + 1)

	def test_absent_stays_absent(self):
		got = self.s.complete(self.t, "w-1", "done it")
		self.assertNotIn("usage", got["result"])

	def test_optional_counters_left_out(self):
		got = self.s.complete(self.t, "w-1", "done it", usage={"input": 10, "output": 2, "source": "a person"})
		self.assertEqual(got["result"]["usage"], {"input": 10, "output": 2, "source": "a person"})

	def test_bad_usage_refused_before_anything_changes(self):
		for u, msg in (("lots", "must be an object"), ({**U, "cost": 1}, "unknown keys cost"), ({"output": 1, "source": "x"}, "usage.input is missing"),
		               ({**U, "input": -1}, "whole number"), ({**U, "output": 1.5}, "whole number"), ({**U, "input": True}, "whole number"),
		               ({k: v for k, v in U.items() if k != "source"}, "usage.source is missing"), ({**U, "model": "a\nb"}, "one line"),
		               ({**U, "from": "yesterday"}, "UTC ISO"), ({**U, "from": "2026-11-01T11:00:00Z", "to": "2026-11-01T10:00:00Z"}, "after usage.to")):
			with self.assertRaisesRegex(TicketError, msg):
				self.s.complete(self.t, "w-1", "done it", usage=u)
		t = self.s.get(self.t)
		self.assertEqual((t["status"], t["result"], t["claim"]["agent"]), ("doing", None, "w-1"))

	def test_get_hands_out_a_copy(self):
		self.s.complete(self.t, "w-1", "done it", usage=U)
		self.s.get(self.t)["result"]["usage"]["input"] = 0
		self.assertEqual(self.s.get(self.t)["result"]["usage"]["input"], 1200)


class Transcript(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.path = transcript(Path(self.tmp.name) / "session.jsonl")

	def tearDown(self):
		self.tmp.cleanup()

	def test_sums_the_window_once_per_reply(self):
		got = hu.summarize(self.path, since="2026-11-01T10:00:00+00:00")
		self.assertEqual(got, {"input": 10, "output": 150, "cache_read": 4500, "cache_write": 250, "model": "claude-test-1+claude-other-2",
		                       "source": "claude-code-transcript", "from": "2026-11-01T10:00:00+00:00", "to": "2026-11-01T10:02:40+00:00"})
		got = hu.summarize(self.path, since="2026-11-01T10:00:00Z", until="2026-11-01T10:01:30Z")
		self.assertEqual((got["input"], got["output"], got["model"], got["to"]), (3, 50, "claude-test-1", "2026-11-01T10:01:30Z"))
		self.assertIsNone(hu.summarize(self.path, since="2026-11-02T00:00:00Z"))

	def test_result_is_what_complete_takes(self):
		s = Store(Path(self.tmp.name) / "tickets")
		t = s.create({"title": "x"}, prefix="A")["id"]
		s.claim("w-1", tid=t)
		got = s.complete(t, "w-1", "done", usage=hu.summarize(self.path, since="2026-11-01T10:00:00Z"))
		self.assertEqual(got["result"]["usage"]["source"], "claude-code-transcript")


class Hook(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		root = Path(self.tmp.name)
		self.dir = root / "tickets"
		self.s = Store(self.dir)
		self.t = self.s.create({"title": "x"}, prefix="A")["id"]
		self.s.claim("w-1", tid=self.t)
		c = json.loads((self.s.rt / "claims.json").read_text(encoding="utf-8"))
		c[self.t]["claimed_at"] = "2026-11-01T10:00:00+00:00"  # the fixture's window
		(self.s.rt / "claims.json").write_text(json.dumps(c), encoding="utf-8")
		self.path = transcript(root / "session.jsonl")
		os.environ.pop("UNBLOCKD_URL", None)

	def tearDown(self):
		self.tmp.cleanup()

	def hook(self, tool, args, **extra):
		return hu.hook_reply({"tool_name": tool, "tool_input": args, "transcript_path": str(self.path), "session_id": "s1", **extra}, str(self.dir))

	def test_mcp_complete_gets_usage(self):
		out = self.hook("mcp__unblockd__complete", {"id": self.t, "agent": "w-1", "summary": "done"})
		new = out["hookSpecificOutput"]["updatedInput"]
		self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PreToolUse")
		self.assertEqual((new["summary"], new["usage"]["output"], new["usage"]["from"]), ("done", 150, "2026-11-01T10:00:00+00:00"))
		got = self.s.complete(self.t, "w-1", "done", usage=new["usage"])  # what the tool then sends
		self.assertEqual(got["result"]["usage"]["cache_read"], 4500)

	def test_cli_complete_gets_the_flag_and_runs(self):
		cmd = f"python -m unblockd.cli --dir {self.dir.as_posix()} complete {self.t} --agent w-1 --summary 'all done'"
		new = self.hook("Bash", {"command": cmd})["hookSpecificOutput"]["updatedInput"]["command"]
		self.assertTrue(new.startswith(cmd + " --usage '"))
		with contextlib.redirect_stdout(io.StringIO()):
			self.assertEqual(cli.main(shlex.split(new)[3:]), 0)
		self.assertEqual(self.s.get(self.t)["result"]["usage"]["input"], 10)

	def test_leaves_other_calls_alone(self):
		for tool, args in (("mcp__unblockd__heartbeat", {"id": self.t}), ("mcp__unblockd__complete", {"id": self.t, "usage": U}),
		                   ("mcp__other__complete", {"id": self.t}), ("Bash", {"command": "ls"}),
		                   ("Bash", {"command": f"python -m unblockd.cli complete {self.t} --agent w-1 --summary x && echo hi"}),
		                   ("Bash", {"command": f"python -m unblockd.cli complete {self.t} --summary x --usage '{{}}'"})):
			self.assertIsNone(self.hook(tool, args), (tool, args))

	def test_no_claim_or_transcript_means_no_usage(self):
		self.s.release(self.t, "w-1")
		self.assertIsNone(self.hook("mcp__unblockd__complete", {"id": self.t}))
		self.assertIsNone(hu.hook_reply({"tool_name": "mcp__unblockd__complete", "tool_input": {"id": "A-9"}, "transcript_path": "nope.jsonl"}, str(self.dir)))

	def test_subagent_uses_its_own_transcript(self):
		sub = Path(self.tmp.name) / "s1" / "subagents"
		sub.mkdir(parents=True)
		(sub / "agent-a1.jsonl").write_text(json.dumps(entry("2026-11-01T10:05:00Z", "msg_sub", 7, 9)) + "\n", encoding="utf-8")
		new = self.hook("mcp__unblockd__complete", {"id": self.t}, agent_id="a1")["hookSpecificOutput"]["updatedInput"]
		self.assertEqual((new["usage"]["input"], new["usage"]["output"]), (7, 9))

	def test_main_prints_nothing_on_bad_stdin(self):
		out = io.StringIO()
		with mock.patch("sys.stdin", io.StringIO("not json")), contextlib.redirect_stdout(out):
			self.assertEqual(hu.main([]), 0)
		self.assertEqual(out.getvalue(), "")


class FrontDoors(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.dir = Path(self.tmp.name) / "p" / "tickets"
		self.dir.mkdir(parents=True)
		(self.dir / "unblockd.json").write_text(json.dumps({"id": "p"}), encoding="utf-8")
		self.s = Store(self.dir)

	def tearDown(self):
		self.tmp.cleanup()

	def claimed(self):
		t = self.s.create({"title": "x"}, prefix="A")["id"]
		self.s.claim("w-1", tid=t)
		return t

	def test_rest_and_remote(self):
		from unblockd import web
		web.BOARDS = Boards([str(Path(self.tmp.name))])
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		self.addCleanup(srv.server_close)
		self.addCleanup(srv.shutdown)
		r = cli.Remote(f"http://127.0.0.1:{srv.server_port}")
		t = self.claimed()
		self.assertEqual(r.complete(t, "w-1", "done", usage=U)["result"]["usage"], U)
		t = self.claimed()
		with self.assertRaisesRegex(TicketError, "usage.input is missing"):
			r.complete(t, "w-1", "done", usage={"output": 1, "source": "x"})
		self.assertNotIn("usage", r.complete(t, "w-1", "done")["result"])

	def test_cli_flag_and_transcript_command(self):
		path = transcript(Path(self.tmp.name) / "session.jsonl")
		t = self.claimed()
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			self.assertEqual(cli.main(["--dir", str(self.dir), "usage-from-transcript", "--transcript", str(path), "--since", "2026-11-01T10:00:00Z"]), 0)
		u = json.loads(out.getvalue())
		self.assertEqual((u["output"], u["source"]), (150, "claude-code-transcript"))
		with contextlib.redirect_stdout(io.StringIO()):
			self.assertEqual(cli.main(["--dir", str(self.dir), "complete", t, "--agent", "w-1", "--summary", "done", "--usage", json.dumps(u)]), 0)
		self.assertEqual(self.s.get(t)["result"]["usage"], u)
		t = self.claimed()  # no --since: from the live claim (now), so the made-up past replies are outside it
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			self.assertEqual(cli.main(["--dir", str(self.dir), "usage-from-transcript", "--ticket", t, "--transcript", str(path)]), 1)
		self.assertIn("no assistant replies", out.getvalue())
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			self.assertEqual(cli.main(["--dir", str(self.dir), "complete", t, "--agent", "w-1", "--summary", "done", "--usage", "{oops"]), 1)
		self.assertIn("--usage is not valid JSON", out.getvalue())

	@unittest.skipIf(mcp is None, "mcp not installed")
	def test_mcp(self):
		from unblockd import mcp_server as m
		with mock.patch.dict(os.environ, {"TICKETS_DIR": str(self.dir)}):
			self.addCleanup(setattr, m, "BOARDS", m.BOARDS)
			m.BOARDS = m.bd.from_env()
			t = self.claimed()
			self.assertTrue(m.complete(t, "w-1", "done", usage=U)["ok"])
		self.assertEqual(self.s.get(t)["result"]["usage"], U)


if __name__ == "__main__":
	unittest.main()
