"""Every write is offered by every front door (API-31): REST (web.py), Remote and the CLI (cli.py), MCP (mcp_server.py).

Read from the source, not from a list kept by hand: a write is a public function of Store, knowledge.py or media.py that
reaches the board lock or a storage write, so a new one is checked the day it is added. A door offers a write when it
calls it ON the board (`store.x`, `s.x`, `kn.x`, `media.x`, `BOARDS.get(...).x`); the bare name is not enough, since
`dict.update` would pass for `Store.update`. This proves the door is there, not that it passes every argument: each
door still needs its own behaviour test (AGENTS.md "Tests that bite", 5)."""
import ast
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "unblockd"
DOORS = ("REST", "Remote", "MCP", "CLI")
STORAGE = {"write", "delete", "write_config", "put_doc", "put_attachment", "delete_attachment"}  # the connector's writes
LOCKS = {"_locked", "_write_locked"}
REMOTE_NAME = {"media.add": "attach_image", "media.remove": "detach_image"}  # Remote is one flat class

# Reading the board drops expired claims under the lock: a function that only reads through these is not a write.
READING = {"_board", "_live_claims"}
PERSON = "a person's settings action in the UI; elsewhere the same keys go through update_board"
# {write: ({doors it does not have}, why)}: a door listed here that exists fails too, so the list can't go stale.
EXEMPT = {
	"Store.set_tools": ({"Remote", "MCP", "CLI"}, PERSON),
	"Store.set_profile": ({"MCP", "CLI"}, PERSON),
	"Store.delete_profile": ({"MCP", "CLI"}, PERSON),
	"Store.restore_profile": ({"MCP", "CLI"}, PERSON + " (the UI's Undo)"),
	"Store.dismiss_notes": ({"MCP"}, "a person marks late notes as read in Needs you; an agent never does"),
	"Store.inbox": ({"Remote"}, "marks notes as seen; over REST the server does it inside heartbeat"),
	"Store.overlaps": ({"MCP"}, "refusal counts a person reads and resets to tune touches"),
	"knowledge.propose_doc": (set(DOORS), "write_doc calls it when the writer is a worker"),
	"knowledge.detach": ({"Remote", "CLI"}, "attachments are removed in the drawer or over MCP"),
	**{f"knowledge.{x}": ({"Remote", "CLI"}, "the Map and MCP edit it; from a shell, edit the note in docs/arch (a folder board)")
	   for x in ("add_component", "update_component", "delete_component", "set_edge", "remove_edge")},
}


def parse(name: str) -> ast.Module:
	return ast.parse((SRC / name).read_text(encoding="utf-8"))


def functions(body) -> dict:
	return {n.name: n for n in body if isinstance(n, ast.FunctionDef)}


def cls(tree: ast.Module, name: str) -> ast.ClassDef:
	return next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == name)


def writes(fns: dict, store: set[str] = frozenset()) -> set[str]:
	"""The public functions that reach the lock or a storage write, themselves, through others of the same group, or (knowledge,
	media) through one of the `store` writes (`store.update(...)`)."""
	calls, direct = {}, set()
	for name, fn in fns.items():
		calls[name] = set()
		for n in ast.walk(fn):
			if not isinstance(n, ast.Call):
				continue
			f = n.func
			attr = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
			on = ast.unparse(f.value) if isinstance(f, ast.Attribute) else ""
			if attr in LOCKS or attr in STORAGE and on.endswith("backend") or on == "store" and attr in store:
				direct.add(name)
			elif on in ("", "self") and attr in fns and attr not in READING:
				calls[name].add(attr)
	reach, grew = set(direct), True
	while grew:
		more = {n for n, c in calls.items() if c & reach} - reach
		reach |= more
		grew = bool(more)
	return {n for n in reach if not n.startswith("_")}


def called(tree: ast.AST, skip: ast.AST | None = None) -> set[str]:
	"""'Store.x' / 'knowledge.x' / 'media.x' for every use of x on a board, kn or media."""
	inside = set(map(id, ast.walk(skip))) if skip else set()
	out = set()
	for n in ast.walk(tree):
		if isinstance(n, ast.Call) and ast.unparse(n.func) == "s.split" and (not n.args or isinstance(n.args[0], ast.Constant)):
			inside.add(id(n.func))  # str.split() / str.split(","): walk() reaches a call before its parts
		if isinstance(n, ast.Attribute) and id(n) not in inside:
			on = ast.unparse(n.value)
			group = {"kn": "knowledge", "media": "media", "store": "Store", "s": "Store"}.get(on) or ("Store" if on.startswith("BOARDS.get(") else None)
			if group:
				out.add(f"{group}.{n.attr}")
	return out


def missing(store: ast.Module, extra_rest: str = "", extra_knowledge: str = "") -> dict[str, set[str]]:
	"""{write: the doors that do not offer it}, writes on every door left out."""
	groups = {"Store": functions(cls(store, "Store").body), "knowledge": functions(parse("knowledge.py").body + ast.parse(extra_knowledge).body), "media": functions(parse("media.py").body)}
	cli = parse("cli.py")
	remote = cls(cli, "Remote")
	doors = {"REST": called(parse("web.py")) | called(ast.parse(extra_rest)), "MCP": called(parse("mcp_server.py")), "CLI": called(cli, skip=remote)}
	names = set(functions(remote.body))
	out, own = {}, writes(groups["Store"])
	for group, fns in groups.items():
		for w in writes(fns, set() if group == "Store" else own):
			key = f"{group}.{w}"
			gone = {d for d, has in doors.items() if key not in has} | (set() if REMOTE_NAME.get(key, w) in names else {"Remote"})
			if gone:
				out[key] = gone
	return out


class FrontDoorsTest(unittest.TestCase):
	maxDiff = None

	def test_every_write_is_on_every_front_door(self):
		self.assertEqual(missing(parse("store.py")), {k: doors for k, (doors, _) in EXEMPT.items()},
		                 "left: doors a write lacks; right: EXEMPT. Add the missing door, or an EXEMPT line with the reason")

	def test_the_writes_are_found(self):
		"""A search that finds nothing would pass the test above: the operations every worker uses must be in it."""
		found = writes(functions(cls(parse("store.py"), "Store").body))
		self.assertLessEqual({"create", "create_many", "update", "update_many", "split", "delete", "claim", "claim_next", "heartbeat", "release", "ask",
		                      "add_note", "answer", "approve", "reject", "accept", "complete", "report", "dismiss_notes", "update_board"}, found)
		self.assertLessEqual({"attach", "detach", "write_doc", "accept_doc_edit", "reject_doc_edit", "set_edge"}, writes(functions(parse("knowledge.py").body)))
		self.assertEqual({"add", "remove"}, writes(functions(parse("media.py").body)))

	def test_a_new_write_without_doors_is_reported(self):
		store = parse("store.py")
		new = ast.parse("class S:\n\tdef shiny(self, tid): return self._shiny(tid)\n\tdef _shiny(self, tid): return self._locked(lambda: tid)")
		cls(store, "Store").body += new.body[0].body
		self.assertEqual(missing(store).get("Store.shiny"), set(DOORS))
		self.assertEqual(missing(store, "x = {}\nx.shiny(1)").get("Store.shiny"), set(DOORS))  # the same name on something else is no door
		self.assertEqual(missing(store, "store.shiny(1)").get("Store.shiny"), set(DOORS) - {"REST"})

	def test_a_new_knowledge_write_through_the_store_is_reported(self):
		got = missing(parse("store.py"), extra_knowledge="def shiny(store, tid): return store.update(tid, {})\ndef dull(store, tid): return store.get(tid)")
		self.assertEqual((got.get("knowledge.shiny"), got.get("knowledge.dull")), (set(DOORS), None))

	def test_splitting_a_string_is_no_door_for_split(self):
		self.assertEqual(called(ast.parse("s.split(',')\ns.split()")), set())
		self.assertEqual(called(ast.parse("s.split(a.id, titles)")), {"Store.split"})

	def test_exemptions_say_why(self):
		for key, (_, why) in EXEMPT.items():
			self.assertGreater(len(why), 15, key)


if __name__ == "__main__":
	unittest.main()
