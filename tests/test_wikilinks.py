"""AI-116: a doc's links read the way Obsidian (and GitHub) write them: [[note]], [[note#heading|alias]], ![[embed]], %20 and <path>.
Resolution: an exact path first, else the one project file with that name; a name two files share gives no link (never a guess)."""
import json
import tempfile
import unittest
from pathlib import Path

from unblockd import knowledge as kn
from unblockd.store import Store


class WikiLinkTest(unittest.TestCase):
	def setUp(self):
		kn._REPO.clear()  # repo_index() is kept REPO_TTL seconds per project root: start every test from a fresh walk
		self.tmp = tempfile.TemporaryDirectory()
		self.repo = Path(self.tmp.name) / "vault"
		for d in ("docs", "notes", "img", "a", "b"):
			(self.repo / d).mkdir(parents=True)
		(self.repo / "notes" / "Rate limits.md").write_text("100 a minute", encoding="utf-8")
		(self.repo / "notes" / "Session tokens.md").write_text("# Tokens\n\n## Expiry\n\n24 h\n", encoding="utf-8")
		(self.repo / "img" / "diagram.png").write_bytes(b"\x89PNG")
		(self.repo / "a" / "store.md").write_text("store a", encoding="utf-8")
		(self.repo / "b" / "store.md").write_text("store b", encoding="utf-8")
		self.tdir = self.repo / "tickets"
		self.tdir.mkdir()
		(self.tdir / "unblockd.json").write_text(json.dumps({"pillars": [{"key": "T"}]}), encoding="utf-8")
		self.s = Store(self.tdir)

	def tearDown(self):
		kn._REPO.clear()
		self.tmp.cleanup()

	def links(self, body: str, at: str = "docs/hub.md") -> list[str]:
		(self.repo / at).write_text(body, encoding="utf-8")
		return kn.read_doc(self.s, at)["links"]

	def test_wikilink_by_name_from_another_folder(self):
		self.assertEqual(self.links("See [[Rate limits]]."), ["notes/Rate limits.md"])

	def test_wikilink_with_heading_and_alias(self):
		self.assertEqual(self.links("[[Session tokens#Expiry|how long]] and [[Rate limits|limits]]"),
		                 ["notes/Session tokens.md", "notes/Rate limits.md"])

	def test_embed(self):
		self.assertEqual(self.links("![[diagram.png]]\n![[Rate limits]]"), ["img/diagram.png", "notes/Rate limits.md"])

	def test_markdown_links_with_a_space(self):
		self.assertEqual(self.links("[r](../notes/Rate%20limits.md) [s](<../notes/Session tokens.md#Expiry> \"title\")"),
		                 ["notes/Rate limits.md", "notes/Session tokens.md"])

	def test_markdown_links_and_imports_never_look_up_by_name(self):  # owner: never guess; GitHub shows these as broken
		(self.repo / "src").mkdir()
		(self.repo / "src" / "store.py").write_text("x", encoding="utf-8")
		(self.repo / "notes" / "only.md").write_text("o", encoding="utf-8")
		self.assertEqual(self.links("[x](store.py) [r](Rate%20limits.md) [n](notes/only.md)\n@only.md\n[[Rate limits]]"), ["notes/Rate limits.md"])

	def test_relative_wikilinks_never_look_up_by_name(self):  # ./ and ../ name a place: the file elsewhere is not it
		self.assertEqual(self.links("[[./Rate limits]] [[../Rate limits]] [x](./Rate%20limits.md) [[Session tokens]]"), ["notes/Session tokens.md"])

	def test_links_in_code_are_not_links(self):
		body = ("```md\n[[Rate limits]]\n```\n"
		        "~~~\n[r](../notes/Rate%20limits.md)\n~~~\n"
		        "Write `[[Rate limits]]` or ``[s](<../notes/Rate limits.md>)``; see [[Session tokens]].\n")
		self.assertEqual(self.links(body), ["notes/Session tokens.md"])
		(self.repo / "docs" / "crlf.md").write_bytes(body.replace("\n", "\r\n").encode())  # a Windows checkout: the fence still closes
		self.assertEqual(kn.read_doc(self.s, "docs/crlf.md")["links"], ["notes/Session tokens.md"])

	def test_a_wikilink_to_a_folder_is_no_link(self):
		self.assertEqual(self.links("[[docs]] [[notes]] ![[img]] [[Rate limits]]"), ["notes/Rate limits.md"])

	def test_ambiguous_name_gives_no_link(self):
		self.assertEqual(self.links("[[store]] and ![[store]] and [s](store.md) but [[Rate limits]]"), ["notes/Rate limits.md"])

	def test_a_path_settles_an_ambiguous_name(self):
		(self.repo / "xa").mkdir()
		(self.repo / "xa" / "store.md").write_text("store xa", encoding="utf-8")  # a/store.md must not match xa/store.md
		for d in ("docs/arch", "docs/xarch"):
			(self.repo / d).mkdir()
			(self.repo / d / "store.md").write_text(d, encoding="utf-8")
		self.assertEqual(self.links("[[b/store]] then [[a/store.md|A]] then [[arch/store]]", at="notes/hub.md"),
		                 ["b/store.md", "a/store.md", "docs/arch/store.md"])  # arch/store: neither a root path nor next to notes/hub.md

	def test_exact_path_from_the_root_wins_over_a_name_match(self):
		(self.repo / "store.md").write_text("root store", encoding="utf-8")  # now four files are called store.md
		(self.repo / "docs" / "store.md").write_text("next to the doc", encoding="utf-8")  # Obsidian: a [[name]] is a vault path first
		self.assertEqual(self.links("[[store]] [s](store.md)"), ["store.md", "docs/store.md"])  # a markdown link: the doc's folder first

	def test_missing_note_gives_no_link(self):
		self.assertEqual(self.links("[[No such note]] ![[gone.png]] [x](<Not here.md>) [[#Only a heading]] [[Rate limits]]"), ["notes/Rate limits.md"])

	def test_name_match_ignores_case(self):
		self.assertEqual(self.links("[[rate LIMITS]]"), ["notes/Rate limits.md"])

	def test_front_matter_is_not_a_link_source(self):  # AI-67: an Obsidian property's [[link]] adds nothing
		self.assertEqual(self.links("---\nrelated: \"[[Rate limits]]\"\n---\n\nBody with [[Session tokens]].\n"), ["notes/Session tokens.md"])

	def test_a_capped_file_list_resolves_no_name(self):  # past LIST_MAX the second file with a name may be unlisted: no guess then
		old = kn.LIST_MAX
		(self.repo / "a" / "alpha.md").write_text("only one alpha", encoding="utf-8")
		kn.LIST_MAX = 2  # lists a/alpha.md and a/store.md, then stops
		try:
			self.assertEqual(self.links("[[alpha]] [[notes/Rate limits]]"), ["notes/Rate limits.md"])
		finally:
			kn.LIST_MAX = old

	def test_the_viewer_gets_each_wikilinks_file(self):  # UI-132: the server resolves, so the viewer never guesses
		(self.repo / "docs" / "hub.md").write_text(
			"---\nup: '[[b/store]]'\n---\n[[Rate limits]] [[rate limits|x]] ![[Session tokens#Expiry]] [[a/store]] [t](../b/store.md)\n"
			"| [[Session tokens\\|tok]] |\n[[store]] [[gone]] [[diagram.png]] [[#here]] `[[b/store.md]]`\n", encoding="utf-8")
		d = kn.read_doc(self.s, "docs/hub.md", wiki=True)
		self.assertEqual(d["wiki"], {"Rate limits": "notes/Rate limits.md", "rate limits": "notes/Rate limits.md",  # keys as written, heading and label off
		                             "Session tokens": "notes/Session tokens.md", "a/store": "a/store.md"})  # not: a shared name, a missing note, an image, code, front matter
		self.assertNotIn("wiki", kn.read_doc(self.s, "docs/hub.md"))  # an agent's reply doesn't pay for it

	def test_a_section_resolves_its_own_wikilinks(self):  # UI-132
		(self.repo / "docs" / "hub.md").write_text("# A\n\n[[a/store]]\n\n# B\n\n[[Rate limits]]\n", encoding="utf-8")
		self.assertEqual(kn.read_doc(self.s, "docs/hub.md#B", wiki=True)["wiki"], {"Rate limits": "notes/Rate limits.md"})

	def test_escaped_pipe_in_a_table_cell(self):
		self.assertEqual(self.links("| x | [[Rate limits\\|limits]] |\n"), ["notes/Rate limits.md"])

	def test_graph_links_and_context_links_read_wikilinks(self):
		(self.repo / "docs" / "hub.md").write_text("[[Rate limits]] [[store]] [[Session tokens#Expiry]]", encoding="utf-8")
		self.s.create({"title": "x", "pillar": "T", "docs": ["docs/hub.md"]}, tid="T-1")
		want = [{"from": "docs/hub.md", "to": "notes/Rate limits.md"}, {"from": "docs/hub.md", "to": "notes/Session tokens.md"}]
		self.assertEqual([l for l in kn.graph(self.s)["links"] if l["from"] == "docs/hub.md"], want)
		ctx = kn.context(self.s, "T-1")
		self.assertEqual([d["links"] for d in ctx["docs"] if d["path"] == "docs/hub.md"], [["notes/Rate limits.md", "notes/Session tokens.md"]])


class MapAgreesWithDocsTest(unittest.TestCase):
	"""The Map's Connections links and the Docs view's links read the same link forms (link_ref)."""

	def setUp(self):
		kn._REPO.clear()
		self.tmp = tempfile.TemporaryDirectory()
		self.repo = Path(self.tmp.name) / "app"
		a = self.repo / "docs" / "arch"
		a.mkdir(parents=True)
		(a / "api.md").write_text("# API\n\n## Connections\n- [[database.md|DB]]: reads rows\n- [s3](<s3.md> \"bucket\"): bytes\n- [q](queue%2Emd): jobs\n", encoding="utf-8")
		(a / "database.md").write_text("# Database\n", encoding="utf-8")
		(a / "s3.md").write_text("# S3\n", encoding="utf-8")
		(a / "queue.md").write_text("# Queue\n", encoding="utf-8")
		t = self.repo / "tickets"
		t.mkdir()
		(t / "unblockd.json").write_text(json.dumps({"architecture": "docs/arch", "pillars": [{"key": "T"}]}), encoding="utf-8")
		self.s = Store(t)

	def tearDown(self):
		kn._REPO.clear()
		self.tmp.cleanup()

	def test_map_edges_and_docs_links_agree(self):
		edges = {(e["from"], e["to"]): e["text"] for e in kn.components(self.s)["edges"]}
		self.assertEqual(edges, {("api", "database"): "reads rows", ("api", "s3"): "bytes", ("api", "queue"): "jobs"})
		self.assertEqual(kn.read_doc(self.s, "docs/arch/api.md")["links"], ["docs/arch/database.md", "docs/arch/s3.md", "docs/arch/queue.md"])


if __name__ == "__main__":
	unittest.main()
