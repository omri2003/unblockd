"""A Map link you can trust (CORE-93): create / update / create_many warn about an open ticket on no component (boards with components
only), GET architecture counts `unmapped` {ids, doing}, and `suggested_components` are offered in replies and hints, never written."""
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from unblockd import cli
from unblockd import knowledge as kn
from unblockd.boards import Boards
from unblockd.store import Store


def write(p: Path, text: str = "x\n"):
	p.parent.mkdir(parents=True, exist_ok=True)
	p.write_text(text, encoding="utf-8")


class Base(unittest.TestCase):
	ARCH = True

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.root = Path(self.tmp.name) / "p"
		self.dir = self.root / "tickets"
		write(self.dir / "unblockd.json", json.dumps({"id": "p", "pillars": [{"key": "UI"}, {"key": "CORE"}]}))
		for f in ("src/store.py", "src/ui/index.html", "README.md"):
			write(self.root / f)
		if self.ARCH:
			write(self.root / "docs/arch/store.md", "---\npaths: src/store.py\n---\n# Store\nThe rules.\n")
			write(self.root / "docs/arch/ui.md", "---\npaths: src/ui/**\n---\n# UI\nThe page.\n")
		kn._REPO.clear()
		self.s = Store(self.dir)

	def tearDown(self):
		kn._REPO.clear()
		self.tmp.cleanup()

	def unmapped(self, got):
		return [w for w in got.get("warnings", []) if "on no Map component" in w]


class WarnTest(Base):
	def test_create_warns_and_suggests_but_writes_nothing(self):
		got = self.s.create({"title": "Faster page", "pillar": "UI", "body": "Change src/store.py"}, prefix="UI")
		self.assertEqual(len(self.unmapped(got)), 1)
		self.assertIn("store, ui", self.unmapped(got)[0])
		self.assertEqual(got["suggested_components"], ["store", "ui"])  # the path its text names, then pillar / prefix
		stored = self.s.get(got["id"])
		self.assertEqual(stored["components"], [])  # suggestions are chips, never set on their own
		self.assertNotIn("suggested_components", json.loads((self.dir / f"{got['id']}.json").read_text(encoding="utf-8")))

	def test_mapped_tickets_do_not_warn(self):
		a = self.s.create({"title": "A", "components": ["store"]}, prefix="X")
		b = self.s.create({"title": "B", "touches": ["src/ui/index.html"]}, prefix="X")
		c = self.s.create({"title": "C", "status": "done"}, prefix="X")
		for t in (a, b, c):
			self.assertEqual(self.unmapped(t), [], t["id"])
			self.assertNotIn("suggested_components", t)

	def test_update_warns_until_mapped(self):
		t = self.s.create({"title": "Plain"}, prefix="UI")
		self.assertEqual(self.s.update(t["id"], {"priority": "P2"}).get("suggested_components"), ["ui"])  # the prefix names a component
		self.assertTrue(self.unmapped(self.s.update(t["id"], {"priority": "P1"})))
		got = self.s.update(t["id"], {"components": ["ui"]})
		self.assertEqual(self.unmapped(got), [])
		self.assertNotIn("suggested_components", got)

	def test_create_many_warns_per_item(self):
		got = self.s.create_many([{"title": "one", "prefix": "X"}, {"title": "two", "prefix": "X", "components": ["store"]}])
		self.assertIn("#1", got.get("warnings", {}))
		self.assertNotIn("#2", got.get("warnings", {}))
		self.assertTrue(any("on no Map component" in w for w in got["warnings"]["#1"]))

	def test_hints_offer_components_for_an_unsaved_ticket(self):
		h = self.s.hints({"title": "x", "body": "see src/ui/index.html", "pillar": "CORE", "prefix": "CORE"})
		self.assertEqual(h["suggested_components"], ["ui"])  # no component is called core
		self.assertNotIn("suggested_components", self.s.hints({"title": "x", "body": "see src/ui/index.html", "components": ["ui"]}))
		self.assertNotIn("suggested_components", self.s.hints({"title": "x", "touches": ["src/store.py"]}))  # touches already map it

	def test_architecture_counts_unmapped_and_in_progress(self):
		a = self.s.create({"title": "a"}, prefix="X")
		b = self.s.create({"title": "b"}, prefix="X")
		self.s.create({"title": "c", "components": ["ui"]}, prefix="X")
		self.s.create({"title": "d", "status": "done"}, prefix="X")
		self.s.update(b["id"], {"status": "doing"})
		got = kn.architecture(self.s)["unmapped"]
		self.assertEqual(got, {"ids": [a["id"], b["id"]], "doing": [b["id"]]})


class NoArchTest(Base):
	ARCH = False

	def test_boards_without_architecture_see_no_change(self):
		got = self.s.create({"title": "Faster page", "pillar": "UI", "body": "Change src/store.py"}, prefix="UI")
		self.assertEqual(self.unmapped(got), [])
		self.assertNotIn("suggested_components", got)
		self.assertNotIn("suggested_components", self.s.update(got["id"], {"body": "src/ui/index.html"}))
		self.assertNotIn("suggested_components", self.s.hints({"title": "x", "pillar": "UI"}))
		self.assertNotIn("warnings", self.s.create_many([{"title": "one", "prefix": "UI"}]))
		self.assertEqual(kn.architecture(self.s)["unmapped"], {"ids": [], "doing": []})

	def test_architecture_off_sees_no_change(self):
		write(self.root / "docs/arch/ui.md", "# UI\n")
		write(self.dir / "unblockd.json", json.dumps({"id": "p", "architecture": None}))
		s = Store(self.dir)
		got = s.create({"title": "x"}, prefix="UI")
		self.assertNotIn("warnings", got)
		self.assertNotIn("suggested_components", got)


class FrontDoorsTest(Base):
	def setUp(self):
		super().setUp()
		from unblockd import web
		self.web, self.old = web, web.BOARDS
		web.BOARDS = Boards([str(self.root.parent)])
		self.srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=self.srv.serve_forever, daemon=True).start()
		self.url = f"http://127.0.0.1:{self.srv.server_port}"

	def tearDown(self):
		self.srv.shutdown()
		self.srv.server_close()
		self.web.BOARDS = self.old
		super().tearDown()

	def test_rest_and_remote(self):
		r = cli.Remote(self.url)
		got = r.create({"title": "x", "body": "src/store.py"}, prefix="X")
		self.assertEqual(got["suggested_components"], ["store"])
		self.assertTrue(self.unmapped(got))
		self.assertEqual(r.get(got["id"])["components"], [])
		self.assertEqual(r.hints({"title": "x", "pillar": "UI"})["suggested_components"], ["ui"])

	def test_mcp_ack_passes_them(self):
		try:
			from unblockd import mcp_server
		except ImportError:
			self.skipTest("mcp not installed")
		ack = mcp_server._ack({"id": "A-1", "status": "todo", "suggested_components": ["ui"]})
		self.assertEqual(ack["suggested_components"], ["ui"])


if __name__ == "__main__":
	unittest.main()
