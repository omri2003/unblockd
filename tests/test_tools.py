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


if __name__ == "__main__":
	unittest.main()
