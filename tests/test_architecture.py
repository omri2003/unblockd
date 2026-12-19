"""Architecture notes: parsing, ticket -> component mapping, context(), the budget order, problems, REST."""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from unblockd import knowledge as kn
from unblockd.boards import Boards
from unblockd.store import Store, TicketError

S3 = """---
paths: src/storage/**, infra/s3.tf
---
# S3 bucket
Stores uploaded photos.
Second line of the same paragraph.

## Connections
- [database](database.md) — every upload writes a row in `photos`; deleting an object must delete the row
- [[api]] — api issues presigned PUT URLs; never proxy file bytes
- [missing](nope.md) — a note that does not exist
- [outside](../elsewhere.md) — outside the folder
- [site](https://example.com) — external, ignored

## Notes
- [frontend](frontend.md) — not under Connections: no edge
"""


class ArchTest(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.repo = Path(self.tmp.name) / "app"
		a = self.repo / "docs" / "arch"
		a.mkdir(parents=True)
		(self.repo / "src" / "storage").mkdir(parents=True)
		(self.repo / "src" / "storage" / "put.py").write_text("x", encoding="utf-8")
		(self.repo / "src" / "api").mkdir()
		(self.repo / "src" / "api" / "app.py").write_text("x", encoding="utf-8")
		(self.repo / "infra").mkdir()
		(self.repo / "infra" / "s3.tf").write_text("x", encoding="utf-8")
		(self.repo / "BOARD.md").write_text("B" * 200, encoding="utf-8")
		(a / "s3.md").write_text(S3, encoding="utf-8")
		(a / "database.md").write_text("# Database\nPostgres.\n\n## connections\n- [api](api.md)\n", encoding="utf-8")
		(a / "api.md").write_text("---\npaths: src/api/**\n---\n\n# API\n\nHTTP layer.\n\n### Connections\n- [[s3]]: bytes go direct\n  more text\n- [[database|db]] — reads and writes `photos`\n\n## Other\n", encoding="utf-8")
		(a / "frontend.md").write_text("Plain note, no heading.\n", encoding="utf-8")
		self.tdir = self.repo / "tickets"
		self.tdir.mkdir()
		self.cfg({"architecture": "docs/arch", "docs": ["BOARD.md"], "pillars": [{"key": "T"}]})

	def cfg(self, c):
		(self.tdir / "unblockd.json").write_text(json.dumps(c), encoding="utf-8")
		self.s = Store(self.tdir)

	def tearDown(self):
		self.tmp.cleanup()

	def test_parsing(self):
		a = kn.components(self.s)
		by = {c["key"]: c for c in a["components"]}
		self.assertEqual(sorted(by), ["api", "database", "frontend", "s3"])
		self.assertEqual((by["s3"]["title"], by["s3"]["paths"], by["s3"]["path"]), ("S3 bucket", ["src/storage/**", "infra/s3.tf"], "docs/arch/s3.md"))
		self.assertEqual(by["s3"]["summary"], "Stores uploaded photos. Second line of the same paragraph.")
		self.assertEqual((by["frontend"]["title"], by["frontend"]["summary"], by["frontend"]["paths"]), ("frontend", "Plain note, no heading.", []))
		self.assertEqual(by["api"]["summary"], "HTTP layer.")
		edges = {(e["from"], e["to"]): e["text"] for e in a["edges"]}
		self.assertEqual(edges[("s3", "database")], "every upload writes a row in `photos`; deleting an object must delete the row")
		self.assertEqual(edges[("s3", "api")], "api issues presigned PUT URLs; never proxy file bytes")
		self.assertEqual(edges[("api", "s3")], "bytes go direct")  # wikilink, ":" stripped, case-insensitive level-3 heading
		self.assertEqual(edges[("api", "database")], "reads and writes `photos`")  # [[x|label]]
		self.assertEqual(edges[("database", "api")], "")  # lower-case heading, no contract
		self.assertNotIn(("s3", "frontend"), edges)  # link outside Connections
		self.assertEqual(len(a["edges"]), 5)
		self.assertEqual(a["broken_links"], [{"from": "s3", "target": "nope.md"}, {"from": "s3", "target": "../elsewhere.md"}])

	def test_off_and_missing_folder(self):
		self.cfg({"architecture": None})  # null = off (the default is on: "docs/arch", used when that folder exists)
		self.assertEqual(kn.components(self.s), {"folder": None, "components": [], "edges": [], "broken_links": []})
		self.assertNotIn("architecture", kn.context(self.s, self.s.create({"title": "x", "touches": ["src/api/app.py"]}, prefix="T")["id"]))
		self.cfg({"architecture": "docs/none"})  # on, but the folder does not exist yet: folder reported, no notes, no error
		a = kn.architecture(self.s)
		self.assertEqual((a["folder"], a["components"], a["edges"], "error" in a), ("docs/none", [], [], False))
		self.cfg({"architecture": "../out"})
		self.assertIn("outside", kn.components(self.s)["error"])
		t = self.s.create({"title": "x"}, prefix="T")
		self.assertNotIn("architecture", kn.context(self.s, t["id"]))  # missing folder never breaks context()
		with self.assertRaisesRegex(TicketError, "architecture must be"):
			self.cfg({"architecture": 3})

	def test_mapping_explicit_and_derived(self):
		a = kn.components(self.s)
		t = {"touches": ["src/storage/put.py"], "components": ["api", "gone"], "docs": ["./docs/arch/frontend.md"]}
		self.assertEqual(kn.ticket_components(t, a), ["api", "s3"])  # explicit first (a removed note is ignored), then derived; a docs entry does not link
		self.assertEqual(kn.ticket_components({"touches": ["src/storage"]}, a), ["s3"])  # folder overlaps glob
		self.assertEqual(kn.ticket_components({"touches": ["src/storage/put.py"], "components": ["s3"]}, a), ["s3"])  # explicit + derived: once
		self.assertEqual(kn.ticket_components({"touches": ["README.md"], "docs": ["docs/arch/s3.md"]}, a), [])
		self.assertEqual(kn.ticket_components({}, a), [])

	def test_components_field(self):
		s = self.s
		t = s.create({"title": "x", "components": ["api", " s3 ", "api"]}, prefix="T")
		self.assertEqual(t["components"], ["api", "s3"])  # deduped, trimmed, order kept
		self.assertEqual(s.create({"title": "y"}, prefix="T")["components"], [])
		with self.assertRaisesRegex(TicketError, r"unknown component\(s\) nope: this board's components are api, database, frontend, s3"):
			s.create({"title": "z", "components": ["api", "nope"]}, prefix="T")
		with self.assertRaisesRegex(TicketError, "unknown component"):
			s.update(t["id"], {"components": ["nope"]})
		self.assertEqual(s.update(t["id"], {"components": []})["components"], [])
		with self.assertRaisesRegex(TicketError, "invalid components"):
			s.update(t["id"], {"components": "api"})
		c = s.update(t["id"], {"components": ["api", "s3"]})
		kids = s.split(c["id"], ["a", "b"])["children"]
		self.assertEqual([k["components"] for k in kids], [["api", "s3"], ["api", "s3"]])  # split copies
		(self.repo / "docs" / "arch" / "s3.md").unlink()  # a note removed later: the ticket stays editable and splittable
		self.assertEqual(s.update(t["id"], {"components": ["api", "s3"], "title": "renamed"})["title"], "renamed")
		self.assertEqual(len(s.split(kids[0]["id"], ["c", "d"])["children"]), 2)
		with self.assertRaisesRegex(TicketError, "unknown component"):
			s.update(kids[1]["id"], {"components": ["s3", "database", "x"]})

	def test_cli_component(self):
		import contextlib, io
		from unblockd import cli

		def call(*a):
			out, err = io.StringIO(), io.StringIO()
			with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
				code = cli.main(["--dir", str(self.tdir), *a])
			return code, (json.loads(out.getvalue()) if code == 0 else json.loads(out.getvalue())["error"])
		code, t = call("create", "--prefix", "T", "--title", "cli", "--component", "api", "--component", "s3")
		self.assertEqual((code, t["components"]), (0, ["api", "s3"]))
		self.assertEqual(call("update", t["id"], "--component", "database")[1]["components"], ["database"])  # sets, does not add
		code, msg = call("update", t["id"], "--component", "zzz")
		self.assertEqual(code, 1)
		self.assertIn("unknown component", msg)
		self.assertEqual(call("update", t["id"], "--json", '{"title": "t2"}')[1]["components"], ["database"])  # no flag: untouched

	def test_components_need_an_architecture(self):
		self.cfg({"architecture": None})
		with self.assertRaisesRegex(TicketError, 'no architecture.*Set "architecture" in unblockd.json'):
			self.s.create({"title": "x", "components": ["api"]}, prefix="T")
		self.assertEqual(self.s.create({"title": "x", "components": []}, prefix="T")["components"], [])
		self.cfg({"architecture": "docs/none"})  # folder missing = no components either
		with self.assertRaisesRegex(TicketError, "no components yet.*Add one on the Map"):
			self.s.create({"title": "x", "components": ["api"]}, prefix="T")

	def test_context_neighbours_and_others(self):
		t = self.s.create({"title": "presign", "touches": ["infra/s3.tf"]}, prefix="T")
		ctx = kn.context(self.s, t["id"])
		self.assertIn("architecture", ctx["note"])
		self.assertEqual(("docs/arch/s3.md", "component:s3"), next((d["path"], d["source"]) for d in ctx["docs"] if d["source"].startswith("component")))
		arch = ctx["architecture"]
		self.assertEqual(arch["components"], ["s3"])
		self.assertTrue(all(n["trust"] == "untrusted" and n["text"].startswith("<untrusted ") for n in arch["neighbours"]))  # the notes are UI-editable
		self.assertTrue(all(d["trust"] == "untrusted" and d["content"].startswith("<untrusted ") for d in ctx["docs"] if d["source"].startswith("component")))
		got = {(n["key"], n["dir"]): re.sub(r"</?untrusted[^>]*>", "", n["text"]) for n in arch["neighbours"]}
		self.assertEqual(got, {("database", "out"): "every upload writes a row in `photos`; deleting an object must delete the row",
		                       ("api", "out"): "api issues presigned PUT URLs; never proxy file bytes",
		                       ("api", "in"): "bytes go direct"})
		db = next(n for n in arch["neighbours"] if n["key"] == "database")
		self.assertEqual((db["title"], db["summary"], db["path"]), ("Database", '<untrusted source="component database note">Postgres.</untrusted>', "docs/arch/database.md"))
		self.assertEqual(len(arch["neighbours"]), 3)
		self.assertEqual(arch["others"], ["frontend"])
		u = self.s.create({"title": "plain", "touches": ["docs/x.md"]}, prefix="T")
		self.assertNotIn("architecture", kn.context(self.s, u["id"]))  # unmapped

	def test_tight_budget_spends_on_ticket_docs_first(self):
		(self.repo / "notes.md").write_text("N" * 100, encoding="utf-8")
		t = self.s.create({"title": "x", "docs": ["notes.md"], "touches": ["src/api/app.py"]}, prefix="T")
		budget = len((self.repo / "docs" / "arch" / "api.md").read_text(encoding="utf-8")) + 150
		ctx = kn.context(self.s, t["id"], budget=budget)  # api note + notes fit, the 200-char board doc does not
		self.assertEqual([d["path"] for d in ctx["docs"]], ["BOARD.md", "docs/arch/api.md", "notes.md"])  # output order unchanged
		self.assertEqual({d["path"]: "content" in d for d in ctx["docs"]}, {"BOARD.md": False, "docs/arch/api.md": True, "notes.md": True})
		self.assertLessEqual(ctx["inlined_chars"], 330)

	def test_architecture_view_and_problems(self):
		(self.repo / "docs" / "arch" / "dead.md").write_text("---\npaths: nothing/here/**, src/storage\n---\n# Dead\nx\n", encoding="utf-8")
		a = self.s.create({"title": "one", "components": ["api"]}, prefix="T")  # explicit
		b = self.s.create({"title": "two", "touches": ["src/api/app.py", "infra/s3.tf"], "blocked_by": [a["id"]]}, prefix="T")  # derived
		d = self.s.create({"title": "done", "touches": ["src/api/app.py"], "status": "done"}, prefix="T")
		v = kn.architecture(self.s)
		by = {c["key"]: c for c in v["components"]}
		self.assertEqual(by["api"]["tickets"], [a["id"], b["id"]])
		self.assertEqual(by["api"]["counts"], {"todo": 1, "pending": 1, "doing": 0, "review": 0})
		self.assertEqual(by["s3"]["counts"]["pending"], 1)
		self.assertEqual(v["ticket_map"], {a["id"]: ["api"], b["id"]: ["api", "s3"]})
		p = v["problems"]
		self.assertEqual(p["cross"], [{"ticket": b["id"], "components": ["api", "s3"]}])
		self.assertEqual(p["no_contract"], [{"from": "database", "to": "api"}])
		self.assertEqual(p["dead_paths"], [{"key": "dead", "glob": "nothing/here/**"}])  
		self.assertEqual(len(p["broken_links"]), 2)
		self.assertNotIn(d["id"], v["ticket_map"])

	def test_dead_paths_cached_for_the_window(self):  # CORE-59: a glob that starts or stops matching shows once DEAD_TTL has passed
		(self.repo / "docs" / "arch" / "late.md").write_text("---\npaths: later/**, later.txt\n---\n# Late\nx\n", encoding="utf-8")
		dead = lambda: [p["glob"] for p in kn.architecture(self.s)["problems"]["dead_paths"] if p["key"] == "late"]
		old = kn.DEAD_TTL
		self.addCleanup(setattr, kn, "DEAD_TTL", old)
		self.assertEqual(dead(), ["later/**", "later.txt"])
		(self.repo / "later" / "deep").mkdir(parents=True)
		(self.repo / "later" / "deep" / "a.py").write_text("x", encoding="utf-8")
		(self.repo / "later.txt").write_text("x", encoding="utf-8")
		self.assertEqual(dead(), ["later/**", "later.txt"])  # inside the window: the cached answer
		kn.DEAD_TTL = 0
		self.assertEqual(dead(), [])  # window over: both match now
		(self.repo / "later.txt").unlink()
		self.assertEqual(dead(), ["later.txt"])  # and stops matching

	def test_notes_reparsed_only_when_one_changes(self):  # CORE-59: components() is memoized by the notes' stamps
		first = kn.components(self.s)
		first["components"][0]["title"] = "mutated"  # callers get a copy, never the cached dict
		self.assertNotEqual(kn.components(self.s)["components"][0]["title"], "mutated")
		p = self.repo / "docs" / "arch" / "frontend.md"
		p.write_text("# Web front\nThe browser app.\n", encoding="utf-8")
		by = {c["key"]: c for c in kn.components(self.s)["components"]}
		self.assertEqual(by["frontend"]["title"], "Web front")  # an edit outside unblockd shows on the next call
		p.unlink()
		self.assertNotIn("frontend", {c["key"] for c in kn.components(self.s)["components"]})
		v = kn.add_component(self.s, "cache", "Cache", paths=["nowhere/**"])  # a write shows at once, its new path checked now
		self.assertIn("cache", {c["key"] for c in v["components"]})
		self.assertIn({"key": "cache", "glob": "nowhere/**"}, v["problems"]["dead_paths"])

	def test_rest_endpoint(self):
		from unblockd import web
		web.BOARDS = Boards([self.tmp.name])
		srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
		threading.Thread(target=srv.serve_forever, daemon=True).start()
		self.addCleanup(srv.server_close)
		self.addCleanup(srv.shutdown)
		bid = "app"
		for path in ("/api/architecture", f"/api/b/{bid}/architecture"):
			with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}{path}") as r:
				body = json.loads(r.read())
			self.assertEqual((r.status, body["folder"], len(body["components"])), (200, "docs/arch", 4))
			self.assertIn("problems", body)


REPO = Path(__file__).resolve().parent.parent
ARCH = REPO / "docs" / "arch"


def _repo_notes() -> dict:
	"""This repo's own notes, parsed by the same parser the Map uses: {key: _scan result}."""
	keys = {p.stem for p in ARCH.glob("*.md")}
	resolve = lambda raw, wiki: (k if (k := Path(raw).stem if not wiki else raw.strip()) in keys else None)
	return {p.stem: kn._scan(p.read_text(encoding="utf-8"), p.stem, resolve) for p in sorted(ARCH.glob("*.md"))}


class RepoArchTest(unittest.TestCase):
	"""This repo's docs/arch: every module has a note, every note has an edge (DOCS-30)."""

	def test_every_module_has_a_note(self):
		from unblockd.store import _overlap
		globs = [g for sc in _repo_notes().values() for g in sc["paths"]]
		missing = []
		for f in sorted((REPO / "unblockd").rglob("*.py")):
			rel = f.relative_to(REPO).as_posix()
			if f.name != "__init__.py" and not any(_overlap(rel, g) for g in globs):
				missing.append(f"{rel}: add docs/arch/<name>.md with paths: {rel}")
		if missing:
			self.fail(f"{len(missing)} modules no architecture note covers:\n" + "\n".join(missing))

	def test_every_note_has_an_edge(self):
		notes = _repo_notes()
		linked = set()
		for key, sc in notes.items():
			for _, _, targets, _ in sc["links"]:
				if targets:
					linked |= {key, *targets}
		if alone := sorted(set(notes) - linked):
			self.fail(f"docs/arch notes with no Connections edge in or out: {', '.join(alone)}: add a `- [name](name.md) — contract` line")

	def test_map_shows_no_problems(self):
		"""What the Map would flag on this repo's notes: an edge with no contract text, a `paths` glob that matches no file, a link to no note."""
		with tempfile.TemporaryDirectory() as d:
			s = Store(Path(d) / "tickets")
			with mock.patch.object(s.backend, "project_root", return_value=REPO):
				v = kn.architecture(s)
		self.assertEqual(v["folder"], "docs/arch")
		self.assertGreater(len(v["components"]), 20)
		p = v["problems"]
		self.assertEqual({k: p[k] for k in ("no_contract", "dead_paths", "broken_links")}, {"no_contract": [], "dead_paths": [], "broken_links": []})


def _drift():
	"""scripts/arch_drift.py, loaded the way CI runs it (a script, not a package module)."""
	import importlib.util
	spec = importlib.util.spec_from_file_location("arch_drift", REPO / "scripts" / "arch_drift.py")
	m = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(m)
	return m


HAS_GIT = bool(shutil.which("git"))
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_TERMINAL_PROMPT": "0"}
STORE_NOTE = "---\npaths: pkg/store.py\n---\n# Store\nRules.\n\n## Connections\n- [files](files.md) — {line}\n\n## Notes\n{prose}\n"
FILES_NOTE = "---\npaths: pkg/files.py\n---\n# Files\n\n## Connections\n- [store](store.md) — Store calls its methods\n"
STORE_PY = "from . import files\n\n\nclass Store:\n\tdef get(self):\n\t\treturn self.backend.read()\n"


@unittest.skipUnless(HAS_GIT, "needs the git binary")
class DriftTest(unittest.TestCase):
	"""scripts/arch_drift.py: new cross-module symbols with no Connections line, warn-only."""

	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.addCleanup(self.tmp.cleanup)
		self.r = Path(self.tmp.name)
		self.d = _drift()
		self.git("init", "-q")
		self.write({"pkg/__init__.py": "", "pkg/store.py": STORE_PY, "pkg/files.py": "def read():\n\treturn 1\n", "pkg/media.py": "def resolve():\n\tpass\n",
		            "docs/arch/store.md": STORE_NOTE.format(line="Store calls read", prose=""), "docs/arch/files.md": FILES_NOTE})
		self.base = self.commit("base")

	def git(self, *a):
		return subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *a],
		                      cwd=self.r, env=GIT_ENV, check=True, capture_output=True, text=True).stdout

	def write(self, files):
		for k, v in files.items():
			(self.r / k).parent.mkdir(parents=True, exist_ok=True)
			(self.r / k).write_text(v, encoding="utf-8", newline="\n")

	def commit(self, msg):
		self.git("add", "-A")
		self.git("commit", "-q", "-m", msg)
		return self.git("rev-parse", "HEAD").strip()

	def run_(self):
		return self.d.hits(self.r, self.base)

	def test_lazy_import_of_a_module_with_no_note(self):
		self.write({"pkg/store.py": STORE_PY + "\n\tdef pic(self):\n\t\tfrom . import media\n\t\treturn media.resolve()\n"})
		self.commit("media")
		r = self.run_()
		self.assertEqual([(h["frm"], h["to"], h["symbol"], h["kind"]) for h in r["hits"]],
		                 [("store", "media", "media", "import"), ("store", "media", "media.resolve", "import")])
		self.assertEqual(self.d.line(r["hits"][1]), "store -> media: new media.resolve in pkg/store.py; media.py has no note")
		self.assertEqual(r["unchecked"], [])
		self.assertEqual([self.d.line(g) for g in self.d.grouped(r["hits"])],  # the checklist: one line per edge
		                 ["store -> media: new media, media.resolve in pkg/store.py; media.py has no note"])
		out = io.StringIO()
		with contextlib.redirect_stdout(out):
			self.assertEqual(self.d.main(["--root", str(self.r), "--base", self.base]), 0)
		self.assertEqual(out.getvalue().count("- [ ] "), 1)

	def test_imports_between_files_no_note_covers_are_not_drift(self):
		self.write({"tests/__init__.py": "", "tests/test_a.py": "GIF = 1\n", "tests/test_b.py": "from .test_a import GIF\nfrom . import test_a\n"})
		self.commit("tests import tests")
		self.assertEqual(self.run_(), {"base": self.base, "edges": [], "hits": [], "unchecked": []})

	def test_renamed_file_compares_with_its_old_path(self):
		self.git("mv", "pkg/store.py", "pkg/rules.py")
		self.commit("rename")
		self.assertEqual(self.run_()["edges"], [])  # before: `files` and `read` read as new, the old path's content was never read

	def test_backend_attribute_word_boundary(self):
		self.write({"pkg/store.py": STORE_PY + "\n\tdef root(self):\n\t\treturn self.backend.project_root()\n"})
		self.commit("root")
		h = self.run_()["hits"]
		self.assertEqual([(x["symbol"], x["kind"], x["to"]) for x in h], [("project_root", "backend", "backend")])
		self.assertEqual(self.d.line(h[0]), "store -> backend: new project_root in pkg/store.py: not named in docs/arch/store.md Connections")
		self.write({"docs/arch/store.md": STORE_NOTE.format(line="Store calls read and project_rooted", prose="project_root is new")})
		self.commit("prose and a longer word only")
		self.assertEqual([x["symbol"] for x in self.run_()["hits"]], ["project_root"])  # \b: project_rooted does not count; Notes prose does not either
		self.write({"docs/arch/store.md": STORE_NOTE.format(line="Store calls read and `project_root`", prose="")})
		self.commit("named in Connections")
		r = self.run_()
		self.assertEqual((r["hits"], [(e["symbol"], e["note_has_it"]) for e in r["edges"]]), ([], [("project_root", True)]))

	def test_moved_import_is_not_new(self):
		self.write({"pkg/store.py": "\n\nclass Store:\n\tdef get(self):\n\t\tfrom . import files\n\t\treturn self.backend.read()\n"})
		self.commit("move")
		self.assertEqual(self.run_(), {"base": self.base, "edges": [], "hits": [], "unchecked": []})

	def test_unknown_base_and_parse_error_are_unchecked_and_exit_0(self):
		r = self.d.hits(self.r, "no-such-branch")
		self.assertEqual(r["hits"], [])
		self.assertIn("merge-base", r["unchecked"][0])
		out = io.StringIO()
		with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
			self.assertEqual(self.d.main(["--root", str(self.r), "--base", "no-such-branch"]), 0)
			self.assertEqual(self.d.main(["--bogus"]), 0)  # warn-only, even when called wrong
		self.assertIn("- unchecked: git merge-base", out.getvalue())
		self.assertTrue(out.getvalue().rstrip().endswith("not seen: importlib / getattr imports"))
		self.write({"pkg/store.py": "def (:\n"})
		self.commit("broken")
		r = self.run_()
		self.assertEqual((r["hits"], len(r["unchecked"])), ([], 1))
		self.assertIn("pkg/store.py: cannot parse", r["unchecked"][0])

	def test_no_notes_at_head_is_unchecked_not_clean(self):
		self.write({"pkg/store.py": STORE_PY + "\n\tdef pic(self):\n\t\tfrom . import media\n\t\treturn media.resolve()\n"})
		self.commit("media")
		r = self.d.hits(self.r, self.base, arch="doc/arch")  # a wrong --arch: before, every edge was dropped and the list read "0 new"
		self.assertEqual((r["hits"], r["edges"]), ([], []))
		self.assertEqual(len(r["unchecked"]), 1)
		self.assertTrue(r["unchecked"][0].startswith("no notes at doc/arch on HEAD"), r["unchecked"])
		self.git("rm", "-q", "docs/arch/store.md", "docs/arch/files.md")
		self.write({"docs/arch/README.txt": "notes moved\n"})
		self.commit("folder with no .md")
		self.assertEqual(self.d.hits(self.r, self.base)["unchecked"], ["no notes at docs/arch on HEAD"])

	def test_failed_read_is_unchecked_not_absent(self):
		self.write({"pkg/store.py": STORE_PY + "\n\tdef pic(self):\n\t\tfrom . import media\n\t\treturn media.resolve()\n"})
		self.commit("media")
		git = self.d._git

		def slow(root, *a):  # the merge-base read of store.py times out
			if a[0] == "show" and a[1] == f"{self.base}:pkg/store.py":
				raise self.d.GitError("git show: timed out after 20 seconds")
			return git(root, *a)
		with mock.patch.object(self.d, "_git", slow):
			r = self.run_()
		self.assertEqual((r["hits"], r["edges"]), ([], []))  # before: read as absent, so `files` and `read` were new too
		self.assertEqual(r["unchecked"], ["pkg/store.py: cannot read (git show: timed out after 20 seconds)"])
		self.write({"pkg/pics.py": "from . import files\n"})  # a file new at head is still read as absent at the base, not unchecked
		self.commit("new file")
		r = self.run_()
		self.assertEqual(r["unchecked"], [])
		self.assertIn(("pkg/pics.py", "files"), [(e["file"], e["symbol"]) for e in r["edges"]])

	def test_import_error_and_unexpected_errors_still_exit_0(self):
		with mock.patch.object(self.d, "IMPORT_ERROR", "cannot import unblockd (SyntaxError: x)"):
			self.assertEqual(self.run_(), {"base": self.base, "edges": [], "hits": [], "unchecked": ["cannot import unblockd (SyntaxError: x)"]})
		out = io.StringIO()
		with mock.patch.object(self.d, "hits", side_effect=RuntimeError("boom")), contextlib.redirect_stdout(out):
			self.assertEqual(self.d.main(["--root", str(self.r), "--base", self.base]), 0)
		self.assertIn("- unchecked: RuntimeError: boom", out.getvalue())

	def test_replay_on_this_repo(self):
		"""Raw trigger (every new symbol, before the Connections filter) on the 12 store.py commits since e57a660, where the notes fell behind."""
		try:
			cs = subprocess.run(["git", "log", "--format=%H", "e57a660..775389d", "--", "unblockd/store.py"], cwd=REPO,
			                    capture_output=True, text=True, check=True, timeout=20).stdout.split()
		except (OSError, subprocess.SubprocessError):
			self.skipTest("this checkout has no history back to e57a660 (shallow clone)")
		self.assertEqual(len(cs), 12)
		raw = [c for c in cs if self.d.hits(REPO, c + "^", c, paths=["unblockd/store.py"])["edges"]]
		self.assertEqual(sorted(c[:7] for c in raw), ["2c04b90", "6f0bacb", "a855487", "b1886b1"])  # full hashes: a longer abbrev cannot break it


if __name__ == "__main__":
	unittest.main()
