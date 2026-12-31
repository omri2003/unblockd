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


def tool(ts, cid, name, args, mid=None):
	e = entry(ts, mid or f"m-{cid}", 1, 1)
	e["message"]["content"] = [{"type": "tool_use", "id": cid, "name": name, "input": args}]
	return e


class Opened(unittest.TestCase):
	"""AI-107: the docs the worker read during the claim, from the transcript's tool calls."""

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.root = Path(self.tmp.name).resolve()
		abs_ref = str(self.root / "docs" / "reference.md")
		lines = [
			tool("2026-11-01T09:59:00Z", "c0", "Read", {"file_path": str(self.root / "before.md")}),  # before the claim
			tool("2026-11-01T10:01:00Z", "c1", "Read", {"file_path": abs_ref}),
			tool("2026-11-01T10:01:01Z", "c1", "Read", {"file_path": abs_ref}),  # the same call again: once
			tool("2026-11-01T10:01:30Z", "c2", "Read", {"file_path": str(self.root / "unblockd" / "web.py")}),  # not a doc
			tool("2026-11-01T10:02:00Z", "c3", "mcp__unblockd__read_doc", {"path": "docs/arch/web.md#Connections"}),
			tool("2026-11-01T10:02:10Z", "c4", "Grep", {"pattern": "x", "path": "AGENTS.md"}),
			tool("2026-11-01T10:02:20Z", "c5", "Read", {"file_path": "C:/elsewhere/notes.md"}),  # outside the project
			tool("2026-11-01T10:02:30Z", "c6", "Read", {"file_path": str(self.root / "docs" / "internals.md")}),
			tool("2026-11-01T10:02:40Z", "c7", "Edit", {"file_path": str(self.root / "docs" / "internals.md")}),  # edited: the work
			tool("2026-11-01T10:02:50Z", "c8", "Read", {"file_path": str(self.root / "docs" / "touched" / "a.md")}),  # under a touch
			tool("2026-11-01T10:03:00Z", "c9", "Bash", {"command": "sed -n 1,40p README.md && cat docs/reference.md"}),
			tool("2026-11-01T10:03:10Z", "c10", "Read", {"file_path": "../up.md"}),
			tool("2026-11-01T10:03:15Z", "c13", "Bash", {"command": "cd x && git -c user.name=a add AGENTS.md docs/internals.md && git diff README.md"}),
			tool("2026-11-01T10:03:20Z", "c12", "Bash", {"command": "python - <<EOF\nfixture = {'hub.md': 'x'}\nEOF"}),  # a name, not a file
			tool("2026-11-01T10:03:25Z", "c14", "Bash", {"command": "python - <<'EOF'\nedit('AGENTS.md')\nEOF\ncat docs/arch/web.md"}),  # script text: not a read
			tool("2026-11-01T10:03:26Z", "c15", "PowerShell", {"command": "git commit -m @'\nfix AGENTS.md\n'@"}),
			tool("2026-11-01T11:00:00Z", "c11", "Read", {"file_path": str(self.root / "after.md")}),  # after the complete
		]
		self.path = self.root / "s.jsonl"
		self.path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
		for rel in ("docs/reference.md", "docs/arch/web.md", "AGENTS.md", "docs/internals.md", "docs/touched/a.md", "README.md", "before.md", "after.md"):
			(self.root / rel).parent.mkdir(parents=True, exist_ok=True)
			(self.root / rel).write_text("# x\n", encoding="utf-8")

	def tearDown(self):
		self.tmp.cleanup()

	def test_reads_in_the_window_minus_the_work(self):
		got = hu.opened(self.path, "2026-11-01T10:00:00Z", "2026-11-01T10:30:00Z", self.root, ["docs/touched/"])
		self.assertEqual(got, {"opened": ["docs/reference.md", "docs/arch/web.md", "AGENTS.md"], "opened_bash": ["README.md"]})

	def test_caps(self):
		with mock.patch("unblockd.store.OPENED_MAX", 1):
			got = hu.opened(self.path, "2026-11-01T10:00:00Z", None, self.root, ["docs/touched/"])
		self.assertEqual(got, {"opened": ["docs/reference.md"], "opened_bash": ["README.md"], "opened_cut": True})
		self.assertEqual(hu.opened(self.path, "2026-11-02T00:00:00Z", None, self.root), {})

	def test_shell_counts_only_reading_segments(self):
		def cmd(c):
			return [x for x, _ in hu._cmd_docs(c)]
		self.assertEqual(cmd('grep -n "a\\|b" docs/x.md | head'), ["docs/x.md"])  # a quoted \| does not split the grep
		self.assertEqual(cmd("sed -i s/a/b/ docs/x.md && sed -n 1,5p docs/y.md"), ["docs/y.md"])  # an edit is no read
		for none in ("git -C d add docs/x.md", "git --no-pager commit -m x docs/x.md", "GIT_PAGER= git add docs/x.md",
		             "echo 'see docs/x.md'", "wc -c docs/x.md", "cat <<-EOF\n\tdocs/x.md\n\tEOF", "cat docs/x.md.bak"):
			self.assertEqual(cmd(none), [], none)
		self.assertEqual(cmd(r"Get-Content .\docs\x.MD"), [r".\docs\x.MD"])
		self.assertEqual(cmd("cat docs/x.md " + "a" * hu.CMD_MAX), [])  # too long: not scanned
		import time
		t = time.perf_counter()
		hu._cmd_docs("cat <<EOF\n" + "\n" * 19_000)
		hu.DOC_IN_CMD.findall("a" * 19_000)
		self.assertLess(time.perf_counter() - t, 2)

	def test_reads_in_another_checkout_after_cd_or_bash_paths_count(self):
		"""AI-109: a linked worktree, the entry's cwd, a cd before the read, a Git Bash /c/ path."""
		other = tempfile.TemporaryDirectory()
		self.addCleanup(other.cleanup)
		wt = Path(other.name).resolve()  # another checkout of the same repo, outside this one
		for d in (self.root, wt):
			(d / "docs" / "sub").mkdir(parents=True, exist_ok=True)
		(wt / "docs" / "branch-only.md").write_text("x", encoding="utf-8")
		(self.root / "docs" / "sub" / "deep.md").write_text("x", encoding="utf-8")
		roots = sorted([self.root, wt], key=lambda d: -len(d.parts))
		self.assertEqual(hu._rel(str(wt / "docs" / "branch-only.md"), roots), "docs/branch-only.md")
		self.assertEqual(hu._rel("deep.md", roots, str(self.root / "docs" / "sub")), "docs/sub/deep.md")
		self.assertIsNone(hu._rel("docs/branch-only.md", roots, str(self.root.parent)))  # cwd outside every checkout
		got = hu._cmd_docs("cd docs && cd sub && cat deep.md; cd /tmp && cat x.md", str(self.root))
		self.assertEqual(hu._rel(*got[0][:1], roots, got[0][1]), "docs/sub/deep.md")
		self.assertEqual(got[1], ("x.md", "/tmp"))
		if os.name == "nt":
			drive, rest = str(self.root.as_posix()).split(":", 1)
			self.assertEqual(hu._rel(f"/{drive.lower()}{rest}/docs/sub/deep.md", roots), "docs/sub/deep.md")
		line = tool("2026-11-01T10:05:00Z", "w1", "Bash", {"command": "cat docs/branch-only.md"})
		line["cwd"] = str(wt)
		self.path.write_text(json.dumps(line) + "\n", encoding="utf-8")
		self.assertEqual(hu.opened(self.path, None, None, self.root, roots=roots), {"opened_bash": ["docs/branch-only.md"]})
		with mock.patch("unblockd.store.OPENED_MAX", 0):  # the caps cut: said, so a short list is not read as "needed few"
			self.assertEqual(hu.opened(self.path, None, None, self.root, roots=roots), {"opened_cut": True})
		self.assertEqual(hu.opened(self.path, None, None, self.root, roots=[self.root]), {})  # one root only: not seen

	def test_worktrees_from_git(self):
		import subprocess
		r = self.root / "repo"
		r.mkdir()
		if subprocess.run(["git", "init", "-q", str(r)], capture_output=True).returncode:
			self.skipTest("no git")
		subprocess.run(["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
		subprocess.run(["git", "-C", str(r), "worktree", "add", "-q", str(r / ".claude" / "worktrees" / "w")], check=True, capture_output=True)
		got = hu._worktrees(r.resolve())
		self.assertEqual(got[0], (r / ".claude" / "worktrees" / "w").resolve())  # the deeper one first
		self.assertIn(r.resolve(), got)
		self.assertEqual(hu._worktrees(self.root / "nowhere"), [self.root / "nowhere"])

	def test_never_a_path_the_store_refuses(self):
		for bad in ("C:docs/a.md", "HEAD:docs/a.md", "docs/it's.md", "//server/share/a.md", "../a.md"):
			self.assertIsNone(hu._rel(bad, self.root), bad)
		(self.root / "docs" / "c.md").write_text("x", encoding="utf-8")
		self.assertEqual(hu._rel("././docs/c.md", self.root), "docs/c.md")

	def test_chars_cap_holds_across_both_lists(self):
		with mock.patch("unblockd.store.OPENED_CHARS", len("docs/reference.md") + len("README.md")):
			got = hu.opened(self.path, "2026-11-01T10:00:00Z", None, self.root, ["docs/touched/"])
		self.assertEqual(got, {"opened": ["docs/reference.md", "AGENTS.md"], "opened_cut": True})  # docs/arch/web.md is too long; the shorter one after it fits

	def test_root_falls_back_to_cwd(self):
		self.assertEqual(hu._root(str(self.root / "docs")), self.root / "docs")  # no .git anywhere up to the temp root
		self.assertIsNone(hu._root(5))

	def test_store_keeps_it_and_graph_counts_it(self):
		from unblockd import knowledge as kn
		s = Store(self.root / "tickets")
		ids = [s.create({"title": f"t{i}"}, prefix="A")["id"] for i in range(3)]
		for i, tid in enumerate(ids):
			s.claim("w-1", tid=tid)
			u = {**U, **({"opened": ["docs/a.md", "docs/b.md"] if i == 0 else ["docs/a.md"]} if i < 2 else {})}
			s.complete(tid, "w-1", "done", usage=u)
		self.assertEqual(s.get(ids[0])["result"]["usage"]["opened"], ["docs/a.md", "docs/b.md"])
		self.assertEqual(kn.graph(s)["opened"], {"tickets": 2, "docs": {"docs/a.md": 2, "docs/b.md": 1}})  # the third measured nothing
		raw = json.loads((s.dir / f"{ids[2]}.json").read_text(encoding="utf-8"))  # hand-edited: not a list of strings
		raw["result"]["usage"]["opened"] = [["x"], {"y": 1}, "docs/a.md"]
		(s.dir / f"{ids[2]}.json").write_text(json.dumps(raw), encoding="utf-8")
		self.assertEqual(kn.graph(s)["opened"], {"tickets": 3, "docs": {"docs/a.md": 3, "docs/b.md": 1}})

	def test_store_refuses_bad_paths(self):
		s = Store(self.root / "tickets")
		tid = s.create({"title": "x"}, prefix="A")["id"]
		s.claim("w-1", tid=tid)
		with self.assertRaisesRegex(TicketError, "opened_cut must be true or false"):
			s.complete(tid, "w-1", "done", usage={**U, "opened_cut": "yes"})
		for bad, msg in ((["/etc/x.md"], "repo-relative"), (["C:/x.md"], "repo-relative"), (["a/../b.md"], "repo-relative"),
		                 ("a.md", "list of up to"), ([1], "list of up to"), (["a.md"] * 31, "list of up to"),
		                 ({"opened": ["x" * 2000 + ".md"], "opened_bash": ["y" * 1500 + ".md"]}, "3000")):
			u = {**U, **bad} if isinstance(bad, dict) else {**U, "opened": bad}
			with self.assertRaisesRegex(TicketError, msg):
				s.complete(tid, "w-1", "done", usage=u)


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

	def hook(self, tool, args, docs=False, **extra):
		return hu.hook_reply({"tool_name": tool, "tool_input": args, "transcript_path": str(self.path), "session_id": "s1", **extra}, str(self.dir), docs)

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

	def test_hook_adds_opened_without_the_files_it_completes(self):
		root = Path(self.tmp.name).resolve()
		(root / ".git").mkdir()
		with self.path.open("a", encoding="utf-8") as f:  # the fixture ends on a half-written line
			for rel in ("docs/a.md", "docs/b.md"):
				(root / rel).parent.mkdir(parents=True, exist_ok=True)
				(root / rel).write_text("# x\n", encoding="utf-8")
			f.write("\n" + json.dumps(tool("2026-11-01T10:01:05Z", "r1", "Read", {"file_path": str(root / "docs" / "a.md")})) + "\n")
			f.write(json.dumps(tool("2026-11-01T10:01:06Z", "r2", "Read", {"file_path": str(root / "docs" / "b.md")})) + "\n")
		out = self.hook("mcp__unblockd__complete", {"id": self.t, "agent": "w-1", "summary": "done", "files": ["docs/b.md"]}, docs=True, cwd=str(root / "tickets"))
		self.assertEqual(out["hookSpecificOutput"]["updatedInput"]["usage"]["opened"], ["docs/a.md"])
		cmd = f"python -m unblockd.cli --dir {self.dir.as_posix()} complete {self.t} --agent w-1 --summary done --file docs/a.md"
		with mock.patch.object(hu, "_cli_takes_docs", return_value=True):  # a CLI that accepts it: no flag needed
			new = self.hook("Bash", {"command": cmd}, cwd=str(root))["hookSpecificOutput"]["updatedInput"]["command"]
		self.assertIn('"opened":["docs/b.md"]', new)
		with mock.patch.object(hu, "_cli_takes_docs", return_value=False):  # AI-110: an older CLI gets token counts only
			new = self.hook("Bash", {"command": cmd}, cwd=str(root))["hookSpecificOutput"]["updatedInput"]["command"]
		self.assertNotIn("opened", new)
		self.assertIn('"output":', new)
		out = self.hook("mcp__unblockd__complete", {"id": self.t, "agent": "w-1", "summary": "done"}, cwd=str(root))  # MCP without --opened
		self.assertNotIn("opened", out["hookSpecificOutput"]["updatedInput"]["usage"])

	def test_cli_probe_asks_the_unblockd_the_command_runs(self):
		"""AI-110, found live: main's CLI refused the keys a newer hook added, and the complete failed."""
		import sys
		for keys, want in (("{'input'}", False), ("{'input', 'opened'}", True)):
			with tempfile.TemporaryDirectory() as d:  # a fake unblockd in the folder the command runs in: python -c imports it first
				(Path(d) / "unblockd").mkdir()
				(Path(d) / "unblockd" / "__init__.py").write_text("", encoding="utf-8")
				(Path(d) / "unblockd" / "store.py").write_text(f"USAGE_KEYS = {keys}\n", encoding="utf-8")
				cmd = f'"{Path(sys.executable).as_posix()}" -m unblockd.cli --dir x complete A-1 --agent w --summary s'
				self.assertIs(hu._cli_takes_docs(cmd, d), want, keys)
			with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as elsewhere:  # PYTHONPATH= before the command
				(Path(d) / "unblockd").mkdir()
				(Path(d) / "unblockd" / "__init__.py").write_text("", encoding="utf-8")
				(Path(d) / "unblockd" / "store.py").write_text(f"USAGE_KEYS = {keys}\n", encoding="utf-8")
				self.assertIs(hu._cli_takes_docs(f'PYTHONPATH="{Path(d).as_posix()}" ' + cmd, elsewhere), want, keys)
		self.assertFalse(hu._cli_takes_docs("unblockd complete A-1", None))  # no python -m: cannot ask
		with mock.patch.dict(os.environ, {"UNBLOCKD_URL": "http://x"}):
			self.assertFalse(hu._cli_takes_docs(cmd, None))  # the server decides: unknown

	def test_no_board_and_broken_input_never_raise(self):
		os.environ.pop("TICKETS_DIR", None)
		self.assertIsNone(hu.hook_reply({"tool_name": "mcp__unblockd__complete", "tool_input": {"id": self.t}, "transcript_path": str(self.path)}))
		with self.path.open("a", encoding="utf-8") as f:  # odd tool calls: an unhashable id, read_doc paths that is no list
			f.write("\n" + json.dumps(tool("2026-11-01T10:01:07Z", ["x"], "mcp__unblockd__read_doc", {"paths": 5})) + "\n")
		out = self.hook("mcp__unblockd__complete", {"id": self.t, "agent": "w-1", "summary": "done", "files": 5}, docs=True, cwd=5)
		self.assertEqual(out["hookSpecificOutput"]["updatedInput"]["usage"]["output"], 151)  # the token counts still go (+1: the odd entry's reply)
		with mock.patch.object(hu, "opened", side_effect=RuntimeError("boom")):
			out = self.hook("mcp__unblockd__complete", {"id": self.t, "agent": "w-1", "summary": "done"}, docs=True, cwd=self.tmp.name)
		self.assertNotIn("opened", out["hookSpecificOutput"]["updatedInput"]["usage"])
		with mock.patch.object(hu, "hook_reply", side_effect=RuntimeError("boom")), mock.patch("sys.stdin", io.StringIO("{}")):
			self.assertEqual(hu.main([]), 0)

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
