"""Worker tool sets: base minus a profile's tools_off plus its tools; saved to unblockd.json from the Agents panel."""
import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd import store as st
from unblockd.boards import Boards
from unblockd.store import Store, TicketError

try:
	import mcp
except ImportError:
	mcp = None


class ToolsTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.d = Path(self.tmp.name) / "p" / "tickets"
		self.d.mkdir(parents=True)
		(self.d / "unblockd.json").write_text(json.dumps({"title": "T", "agents": [{"name": "godot", "tags": ["gd"]}, {"name": "design"}]}), encoding="utf-8")
		self.s = Store(self.d)

	def tearDown(self):
		self.tmp.cleanup()

	def test_off_for_everyone_on_for_one_profile_and_the_reverse(self):
		base = [t for t in st.WORKER_TOOLS if t != "read_doc"]
		v = self.s.set_tools(base, {"godot": {"tools": ["read_doc"]}, "design": {"tools_off": ["get_ticket"]}})
		eff = {p["name"]: p["effective"] for p in v["profiles"]}
		self.assertIn("read_doc", eff["godot"])
		self.assertNotIn("read_doc", eff["design"])
		self.assertNotIn("get_ticket", eff["design"])
		self.assertIn("get_ticket", eff["godot"])
		self.assertEqual(Store(self.d).worker_tools("godot"), eff["godot"])  # read back from the file
		raw = json.loads((self.d / "unblockd.json").read_text(encoding="utf-8"))
		self.assertEqual((raw["title"], raw["agents"][0]["tools"], raw["agents"][1]["tools_off"]), ("T", ["read_doc"], ["get_ticket"]))

	def test_only_differences_are_stored_and_the_default_base_is_not_written(self):
		self.s.set_tools(list(st.WORKER_TOOLS), {"godot": {"tools": ["claim_next", "attach_file"], "tools_off": ["delete_ticket"]}})
		raw = json.loads((self.d / "unblockd.json").read_text(encoding="utf-8"))
		self.assertNotIn("worker_tools", raw)
		self.assertEqual(raw["agents"][0].get("tools"), ["attach_file"])  # claim_next is already in base
		self.assertNotIn("tools_off", raw["agents"][0])  # delete_ticket is not in base: nothing to remove

	def test_refusals(self):
		for args, word in (((["nope"], {}), "unknown tool"), (([], {}), "at least one"), ((["claim_next"], {"ghost": {}}), "unknown profile")):
			with self.assertRaisesRegex(TicketError, word):
				self.s.set_tools(*args)

	def test_rest(self):
		from unblockd import web
		web.BOARDS = Boards([self.tmp.name])
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		try:
			url = f"http://127.0.0.1:{srv.server_port}/api/tools"
			self.assertEqual(json.loads(urllib.request.urlopen(url).read())["base"], list(st.WORKER_TOOLS))
			req = urllib.request.Request(url, method="PUT", data=json.dumps({"base": ["claim_next", "complete"], "profiles": {"godot": {"tools": ["read_doc"]}}}).encode(), headers={"Content-Type": "application/json"})
			v = json.loads(urllib.request.urlopen(req).read())
			self.assertEqual(v["profiles"][0]["effective"], ["claim_next", "complete", "read_doc"])
		finally:
			srv.shutdown()
			srv.server_close()

	def test_badge_colour_in_the_config(self):
		"""UI-123: agents[].color is one of the 6 hue names or null; anything else is refused, naming the 6."""
		cfg = lambda c: json.dumps({"title": "T", "agents": [{"name": "godot", "color": c}]})
		for good in ("teal", None):
			(self.d / "unblockd.json").write_text(cfg(good), encoding="utf-8")
			self.assertEqual(Store(self.d).tools_view()["profiles"][0]["color"], good)
		for bad in ("green", "#00ff00", 3, ""):
			(self.d / "unblockd.json").write_text(cfg(bad), encoding="utf-8")
			with self.assertRaisesRegex(TicketError, "agent godot: color must be one of blue, violet, teal, orange, rose, olive"):
				Store(self.d)

	def test_badge_colour_saved_with_the_tools(self):
		base = list(st.WORKER_TOOLS)
		v = self.s.set_tools(base, {"godot": {"tools": [], "tools_off": [], "color": "rose"}, "design": {"tools": [], "tools_off": []}})
		self.assertEqual(v["colors"], list(st.AGENT_COLORS))
		self.assertEqual({p["name"]: p["color"] for p in v["profiles"]}, {"godot": "rose", "design": None})
		raw = lambda: json.loads((self.d / "unblockd.json").read_text(encoding="utf-8"))
		self.assertEqual(raw()["agents"][0]["color"], "rose")
		self.s.set_tools(base, {"godot": {"tools": ["attach_file"]}})  # no color key: the stored colour stays
		self.assertEqual((raw()["agents"][0]["color"], raw()["agents"][0]["tools"]), ("rose", ["attach_file"]))
		self.s.set_tools(base, {"godot": {"color": None}})  # null = back to the colour from the name
		self.assertNotIn("color", raw()["agents"][0])
		self.assertEqual(Store(self.d).config["agents"][0].get("color"), None)
		with self.assertRaisesRegex(TicketError, "godot: color must be one of blue, violet"):
			self.s.set_tools(base, {"godot": {"color": "green"}})
		with self.assertRaisesRegex(TicketError, "owner's to change"):  # a worker-shaped by (godot-1 = profile godot) cannot pick colours either
			self.s.set_tools(base, {"godot": {"color": "blue"}}, by="godot-1")
		self.assertNotIn("color", raw()["agents"][0])

	def test_ui_colour_names_match_the_store(self):
		"""The UI maps a colour name to --ag<i> by its place in AGC: that list must be AGENT_COLORS in the same order."""
		import re
		html = (Path(st.__file__).parent.parent / "static" / "index.html").read_text(encoding="utf-8")
		m = re.search(r"const AGC=\[([^\]]*)\]", html)
		self.assertIsNotNone(m)
		self.assertEqual(tuple(re.findall(r"'([a-z]+)'", m.group(1))), st.AGENT_COLORS)
		self.assertEqual(len(st.AGENT_COLORS), len(set(re.findall(r"--ag(\d)b:", html))))

	@unittest.skipIf(mcp is None, "mcp not installed")
	def test_catalogue_matches_the_mcp_server(self):
		import asyncio
		from unblockd import mcp_server as m
		self.assertEqual(sorted(t.name for t in asyncio.run(m.mcp.list_tools())), sorted(st.MCP_TOOLS))


class WorkLoopToolsTest(unittest.TestCase):
	"""AI-41: a `--tools worker` worker must have every tool the protocol tells it to call, and the claim carries the board rules."""

	def test_every_tool_work_loop_names_is_a_worker_or_human_tool(self):
		import re
		text = (Path(st.__file__).parent / "WORK_LOOP.md").read_text(encoding="utf-8")
		named = {w for w in re.findall(r"[a-z_]+", text) if w in st.MCP_TOOLS}
		self.assertIn("create_ticket", named)  # the scan sees tool names at all
		missing = named - set(st.WORKER_TOOLS) - set(st.HUMAN_TOOLS)
		self.assertEqual(missing, set(), "WORK_LOOP names tools a worker server does not have: add them to WORKER_TOOLS or HUMAN_TOOLS")
		self.assertNotIn("board_info", named)  # the rules come with the claim (context.rules)

	def test_worker_and_human_tools_are_real_and_apart(self):
		self.assertLessEqual(set(st.WORKER_TOOLS) | set(st.HUMAN_TOOLS), set(st.MCP_TOOLS))
		self.assertEqual(set(st.WORKER_TOOLS) & set(st.HUMAN_TOOLS), set())

	def test_claim_context_carries_the_rules(self):
		from unblockd import knowledge as kn
		with tempfile.TemporaryDirectory() as tmp:
			d = Path(tmp) / "p" / "tickets"
			d.mkdir(parents=True)
			cfg = {"title": "T", "review": True, "agent_tickets": "propose", "owners": [{"name": "Omri", "kind": "human"}, {"name": "Claude", "kind": "agent"}],
			       "schema": {"prefixes": {"BUG": "something broken"}, "required": ["done_when"]}}
			(d / "unblockd.json").write_text(json.dumps(cfg), encoding="utf-8")
			arch = d.parent / "docs" / "arch"
			arch.mkdir(parents=True)
			(arch / "store.md").write_text("# Store\n\nThe core.\n", encoding="utf-8")
			s = Store(d)
			s.create({"title": "x", "done_when": ["y"]}, prefix="BUG")
			r = kn.context(s, "BUG-1")["rules"]
			self.assertEqual(r["schema"]["prefixes"], {"BUG": "something broken"})
			self.assertEqual((r["agent_tickets"], r["review"], r["humans"], r["trust"]), ("propose", True, ["Omri"], "trusted"))
			self.assertEqual(r["components"], [{"key": "store", "title": "Store"}])
			self.assertEqual(r["limits"]["summary_chars"], st.SUMMARY_MAX)
			self.assertEqual(r["limits"]["fields"], st.LIMITS)


class ReferenceDocsTest(unittest.TestCase):
	"""DOCS-31: docs/reference.md ships with the package like static/ does, and `unblockd docs [section]` / unblockd://reference read it."""
	ROOT = Path(__file__).resolve().parent.parent

	def _cli(self, *argv) -> tuple[int, str]:
		import io
		from contextlib import redirect_stdout
		from unblockd import cli
		out = io.StringIO()
		with redirect_stdout(out):
			code = cli.main(["docs", *argv])
		return code, out.getvalue()

	def test_pyproject_and_dockerfile_ship_it_like_static(self):
		py = (self.ROOT / "pyproject.toml").read_text(encoding="utf-8")
		self.assertRegex(py, r'packages = \[[^\]]*"unblockd\.docs"')
		self.assertIn('"unblockd.docs" = "docs"', py)  # package-dir
		self.assertIn('"unblockd.docs" = ["reference.md"]', py)  # package-data
		self.assertIn("COPY docs/reference.md ./docs/reference.md", (self.ROOT / "Dockerfile").read_text(encoding="utf-8"))

	def test_cli_prints_the_reference_or_one_section(self):
		from unblockd import knowledge as kn
		self.assertTrue(kn.REFERENCE.is_file())
		code, whole = self._cli()
		self.assertEqual((code, whole), (0, kn.REFERENCE.read_text(encoding="utf-8")))
		code, part = self._cli("Architecture")  # the start of "## Architecture: one note per component"
		self.assertEqual(code, 0)
		self.assertTrue(part.startswith("## Architecture: one note per component\n"))
		self.assertIn("## Connections\n", part)  # a heading inside a ``` fence is not a section end
		self.assertNotIn("## Skills and MCP servers", part)  # one section: it stops at the next ## heading
		self.assertEqual(self._cli("architecture-one-note-per-component")[1], part)  # the full anchor too
		self.assertTrue(self._cli("Storage connectors")[1].startswith("## Storage connectors\n"))

	def test_output_is_the_file_bytes_and_json_on_request(self):
		import subprocess
		import sys
		from unblockd import cli, knowledge as kn
		want = kn.REFERENCE.read_text(encoding="utf-8").encode("utf-8")
		r = subprocess.run([sys.executable, "-m", "unblockd.cli", "docs"], cwd=self.ROOT, capture_output=True, timeout=60)
		self.assertEqual(r.returncode, 0, r.stderr)
		self.assertNotIn(b"\r", r.stdout)  # Windows' text-mode stdout wrote \r\n for every line
		self.assertEqual(r.stdout, want)
		import io
		from contextlib import redirect_stdout
		out = io.StringIO()
		with redirect_stdout(out):
			self.assertEqual(cli.main(["--json", "docs", "Architecture"]), 0)
		got = json.loads(out.getvalue())
		self.assertEqual((got["path"], got["section"]), (kn.REFERENCE.as_posix(), "Architecture"))
		self.assertTrue(got["text"].startswith("## Architecture: one note per component\n"))
		out = io.StringIO()
		with redirect_stdout(out):
			self.assertEqual(cli.main(["--json", "docs"]), 0)
		self.assertEqual(json.loads(out.getvalue())["section"], None)

	def test_unknown_or_ambiguous_section_lists_the_headings(self):
		code, out = self._cli("no-such-part")
		self.assertEqual(code, 1)
		err = json.loads(out)["error"]  # stdout is not a terminal here: one JSON error
		self.assertIn("no section 'no-such-part'", err)
		for top in ("boards", "architecture-one-note-per-component", "storage-connectors", "cli"):
			self.assertIn(top, err)
		self.assertNotIn("how-a-worker-picks-its-next-ticket", err)  # only the ## headings
		from unblockd import knowledge as kn
		with self.assertRaisesRegex(TicketError, r"'the' matches 2 headings \(the-board, the-system-database\)"):
			kn.reference("the")

	def test_messages_that_name_a_section_say_how_to_read_it_offline(self):
		with tempfile.TemporaryDirectory() as d:
			(Path(d) / "unblockd.json").write_text(json.dumps({"architecture": ""}), encoding="utf-8")
			s = Store(d)
			t = s.create({"title": "x"}, prefix="T")
			with self.assertRaisesRegex(TicketError, r"or run: unblockd docs architecture\)"):
				s.update(t["id"], {"components": ["api"]})

if __name__ == "__main__":
	unittest.main()
