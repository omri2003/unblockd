"""Doc health (AI-33): costly, stale and marked docs in the knowledge graph, found with no AI; marks (AI-68); Worth improving and Improve these (AI-69); the rewrite gate (AI-71)."""
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from unblockd import knowledge as kn
from unblockd.store import Store, TicketError

HAS_GIT = bool(shutil.which("git"))
ENV = {**os.environ, "GIT_AUTHOR_NAME": "W", "GIT_AUTHOR_EMAIL": "w@example.com", "GIT_COMMITTER_NAME": "W",
       "GIT_COMMITTER_EMAIL": "w@example.com", "GIT_TERMINAL_PROMPT": "0"}


def git(cwd, *args):
	return subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
	                      cwd=cwd, env=ENV, check=True, capture_output=True, text=True).stdout


class Base(unittest.TestCase):
	def setUp(self):
		self.tmp = tempfile.TemporaryDirectory()
		self.repo = Path(self.tmp.name) / "proj"
		(self.repo / "docs" / "arch").mkdir(parents=True)
		(self.repo / "src").mkdir()
		(self.repo / "AGENTS.md").write_text("Rules. " * 400, encoding="utf-8")  # 2800 chars = 700 tokens
		(self.repo / "docs" / "guide.md").write_text("How `src/app.py` works.\n", encoding="utf-8")
		(self.repo / "docs" / "arch" / "store.md").write_text("---\npaths: src/store.py\n---\n# Store\n\nKeeps tickets.\n", encoding="utf-8")
		(self.repo / "src" / "app.py").write_text("a = 1\n", encoding="utf-8")
		(self.repo / "src" / "store.py").write_text("s = 1\n", encoding="utf-8")
		t = self.repo / "tickets"
		t.mkdir()
		(t / "unblockd.json").write_text(json.dumps({"docs": ["AGENTS.md"]}), encoding="utf-8")
		self.s = Store(t)
		for i in range(3):
			self.s.create({"title": f"t{i}", "docs": ["docs/guide.md"]}, prefix="T")
		self.s.create({"title": "store work", "components": ["store"]}, prefix="T")
		kn._GIT.clear()

	def tearDown(self):
		kn._GIT.clear()
		self.tmp.cleanup()

	def docs(self):
		return {d["path"]: d for d in kn.graph(self.s)["docs"]}


class CostTest(Base):
	def test_tokens_and_cost_per_doc(self):
		d = self.docs()
		self.assertEqual((d["AGENTS.md"]["tokens"], d["AGENTS.md"]["readers"], d["AGENTS.md"]["cost"]), (700, 4, 2800))
		self.assertEqual(d["docs/guide.md"]["cost"], d["docs/guide.md"]["tokens"] * 3)
		self.assertNotIn("cost", d.get("docs/missing.md", {}))

	def test_costly_lists_the_top_docs_over_the_bar(self):
		self.assertEqual(kn.graph(self.s)["costly"], [])  # 2800 < COSTLY_MIN
		with mock.patch.object(kn, "COSTLY_MIN", 20):
			got = kn.graph(self.s)["costly"]
		self.assertEqual([c["cost"] for c in got], sorted((c["cost"] for c in got), reverse=True))
		self.assertEqual(got[0], {"path": "AGENTS.md", "tokens": 700, "readers": 4, "cost": 2800})
		self.assertNotIn(kn.PROTOCOL, [c["path"] for c in got])  # built into unblockd: nothing the board can rewrite

	def test_no_git_no_stale(self):
		g = kn.graph(self.s)
		self.assertEqual(g["stale"], [])
		self.assertFalse(any("stale" in d for d in g["docs"]))


@unittest.skipUnless(HAS_GIT, "needs the git binary")
class StaleTest(Base):
	def setUp(self):
		super().setUp()
		git(self.repo, "init", "-q")
		(self.repo / ".gitignore").write_text("tickets/\n", encoding="utf-8")
		git(self.repo, "add", "-A")
		git(self.repo, "commit", "-qm", "start")

	def commit(self, path, text):
		(self.repo / path).write_text(text, encoding="utf-8")
		git(self.repo, "add", "-A")
		git(self.repo, "commit", "-qm", f"change {path}")
		kn._GIT.clear()  # HEAD is trusted for STALE_TTL: a test does not wait a minute

	def test_component_note_goes_stale_when_its_paths_change(self):
		for i in range(kn.STALE_COMMITS - 1):
			self.commit("src/store.py", f"s = {i + 2}\n")
		self.assertNotIn("stale", self.docs()["docs/arch/store.md"])
		self.commit("src/store.py", "s = 99\n")
		g = kn.graph(self.s)
		st = {d["path"]: d for d in g["docs"]}["docs/arch/store.md"]["stale"]
		self.assertEqual((st["commits"], st["paths"], st["more"]), (kn.STALE_COMMITS, ["src/store.py"], 0))
		self.assertIn("docs/arch/store.md", g["stale"])
		self.assertNotIn("stale", {d["path"]: d for d in g["docs"]}["docs/guide.md"])  # it names src/app.py, which did not change
		self.commit("docs/arch/store.md", "---\npaths: src/store.py\n---\n# Store\n\nKeeps tickets, now in rows.\n")
		self.assertNotIn("stale", self.docs()["docs/arch/store.md"])  # the note caught up

	def test_doc_goes_stale_when_files_it_names_change(self):
		for i in range(kn.STALE_COMMITS):
			self.commit("src/app.py", f"a = {i + 2}\n")
		st = self.docs()["docs/guide.md"]["stale"]
		self.assertEqual(st["paths"], ["src/app.py"])
		self.assertGreaterEqual(st["commits"], kn.STALE_COMMITS)

	def test_a_doc_naming_another_doc_is_not_stale_when_that_one_changes(self):
		self.commit("docs/guide.md", "See `AGENTS.md` and `src/app.py`.\n")
		for i in range(kn.STALE_COMMITS + 1):
			self.commit("AGENTS.md", "Rules. " * (401 + i))
		self.assertNotIn("stale", self.docs()["docs/guide.md"])

	def test_head_is_asked_again_only_after_the_ttl(self):
		kn.graph(self.s)
		with mock.patch.object(kn, "_git", side_effect=AssertionError("git asked within the TTL")):
			kn.graph(self.s)


class MarkTest(Base):
	def test_mark_shows_on_the_doc_and_in_marked(self):
		got = kn.mark_doc(self.s, "docs/guide.md", "omri", "the setup steps are out of order")
		self.assertEqual(got["mark"]["reason"], "the setup steps are out of order")
		g = kn.graph(self.s)
		self.assertEqual([m["path"] for m in g["marked"]], ["docs/guide.md"])
		d = {d["path"]: d for d in g["docs"]}["docs/guide.md"]["mark"]
		self.assertEqual((d["by"], d["reason"]), ("omri", "the setup steps are out of order"))
		self.assertEqual(self.s.activity(limit=1)[0]["event"], "doc_marked")
		kn.mark_doc(self.s, "./docs/guide.md", "omri", "")  # marked again: the reason is replaced, still one mark
		self.assertEqual([(m["path"], m["reason"]) for m in kn.doc_marks(self.s).values()], [("docs/guide.md", "")])
		kn.mark_doc(self.s, "docs/guide.md", "omri", clear=True)
		self.assertEqual(kn.graph(self.s)["marked"], [])
		self.assertEqual(self.s.activity(limit=1)[0]["event"], "doc_unmarked")

	def test_refusals(self):
		for args, msg in [(("docs/guide.md", ""), "who marks"), (("nope.md", "omri"), "no file nope.md"), ((kn.PROTOCOL, "omri"), "built into unblockd"),
		                  (("../x.md", "omri"), "outside"), (("", "omri"), "give the doc's path")]:
			with self.subTest(args=args), self.assertRaisesRegex(TicketError, msg):
				kn.mark_doc(self.s, *args)
		with self.assertRaisesRegex(TicketError, "one line of at most 300"):
			kn.mark_doc(self.s, "docs/guide.md", "omri", "x" * 301)
		with self.assertRaisesRegex(TicketError, "one line"):
			kn.mark_doc(self.s, "docs/guide.md", "omri", "a\nb")
		with self.assertRaisesRegex(TicketError, "is not marked"):
			kn.mark_doc(self.s, "docs/guide.md", "omri", clear=True)
		self.assertEqual(kn.doc_marks(self.s), {})

	def test_cleared_when_its_improve_ticket_is_done(self):
		kn.mark_doc(self.s, "docs/guide.md", "omri", "too long")
		kn.mark_doc(self.s, "AGENTS.md", "omri", "")
		doc = self.s.backend.get_doc(kn.MARKS)
		doc["docs/guide.md"]["ticket"] = "T-1"  # what Improve these (part 2) records
		doc["AGENTS.md"]["ticket"] = "T-9"  # a ticket that is gone: the mark stays
		self.s.backend.put_doc(kn.MARKS, doc)
		self.assertEqual(sorted(kn.doc_marks(self.s)), ["AGENTS.md", "docs/guide.md"])
		kn.mark_doc(self.s, "docs/guide.md", "omri", "still too long")  # re-marking keeps the link to its open ticket
		self.assertEqual(kn.doc_marks(self.s)["docs/guide.md"]["ticket"], "T-1")
		self.s.update("T-1", {"status": "done"})
		self.assertEqual(sorted(kn.doc_marks(self.s)), ["AGENTS.md"])
		self.assertEqual([m["path"] for m in kn.graph(self.s)["marked"]], ["AGENTS.md"])
		kn.mark_doc(self.s, "AGENTS.md", "omri", "x")  # the next write drops the cleared mark from the runtime doc
		self.assertNotIn("docs/guide.md", self.s.backend.get_doc(kn.MARKS))

	def test_front_doors(self):
		import urllib.request
		from http.server import ThreadingHTTPServer
		from unblockd import boards as bd, cli, web
		boards = bd.Boards(dirs=[str(self.s.dir)])
		with mock.patch.object(web, "BOARDS", boards):
			srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
			threading.Thread(target=srv.serve_forever, daemon=True).start()
			try:
				base = f"http://127.0.0.1:{srv.server_port}"
				req = urllib.request.Request(base + "/api/knowledge/marks", json.dumps({"path": "docs/guide.md", "reason": "rest"}).encode(),
				                             {"Content-Type": "application/json"}, method="POST")
				with urllib.request.urlopen(req) as r:
					self.assertEqual(json.loads(r.read())["mark"]["by"], "human")
				self.assertEqual(cli.Remote(base).mark_doc("AGENTS.md", "omri", "remote")["mark"]["reason"], "remote")
				with urllib.request.urlopen(base + "/api/knowledge") as r:
					self.assertEqual([m["path"] for m in json.loads(r.read())["marked"]], ["AGENTS.md", "docs/guide.md"])
				self.assertEqual(cli.Remote(base).mark_doc("AGENTS.md", "omri", clear=True)["marks"][0]["path"], "docs/guide.md")
			finally:
				srv.shutdown()
				srv.server_close()
		out = io.StringIO()
		with redirect_stdout(out):
			cli.main(["--dir", str(self.s.dir), "doc-mark", "docs/guide.md", "--clear"])
		self.assertEqual(json.loads(out.getvalue())["marks"], [])
		with redirect_stdout(io.StringIO()):
			cli.main(["--dir", str(self.s.dir), "doc-mark", "docs/guide.md", "--reason", "cli", "--by", "omri"])
		self.assertEqual(kn.doc_marks(self.s)["docs/guide.md"]["by"], "omri")
		try:
			from unblockd import mcp_server as m
		except ImportError:
			return
		with mock.patch.object(m, "BOARDS", boards):
			self.assertEqual(m.mark_doc("docs/guide.md", "confusing", agent="claude")["mark"]["by"], "claude")
			with self.assertRaisesRegex(Exception, "say who is acting"):
				m.mark_doc("docs/guide.md")


class WorthTest(Base):
	def setUp(self):
		super().setUp()
		cfg = json.loads((self.s.dir / "unblockd.json").read_text(encoding="utf-8"))
		cfg["context_budget"] = 2000  # AGENTS.md (2800 chars) is too big
		(self.s.dir / "unblockd.json").write_text(json.dumps(cfg), encoding="utf-8")
		self.s = Store(self.s.dir)

	def worth(self):
		return {i["path"]: i for i in kn.graph(self.s)["worth_improving"]}

	def test_list_by_problem_then_cost_with_reasons_and_saving(self):
		kn.mark_doc(self.s, "docs/guide.md", "omri", "steps out of order")
		with mock.patch.object(kn, "COSTLY_MIN", 1000):
			g = kn.graph(self.s)
		got = g["worth_improving"]
		self.assertEqual([i["path"] for i in got], ["docs/guide.md", "AGENTS.md"])  # marked first, then size
		guide, agents = got
		self.assertEqual((guide["type"], guide["problems"], guide["reasons"]), ("reference", ["marked"], ["Marked by omri: steps out of order"]))
		self.assertEqual((agents["type"], agents["problems"]), ("policy", ["too_big", "costly"]))
		self.assertIn("Bigger than the context budget", agents["reasons"][0])
		self.assertIn("Split it into sections first", agents["reasons"][0])  # owner 2026-12-06: compress alone cannot get it under
		self.assertTrue(agents["split"])
		self.assertNotIn("split", guide)
		self.assertIn("700 tokens x 4 open tickets", agents["reasons"][1])
		self.assertEqual(agents["saving"], round(2800 * kn.SAVE_SHARE["policy"]))
		self.assertNotIn(kn.PROTOCOL, [i["path"] for i in got])

	def test_doc_types(self):
		arch = {"docs/arch/store.md"}
		self.assertEqual(kn.doc_type("docs/arch/store.md", "component", arch), "architecture")
		self.assertEqual(kn.doc_type("docs/x.md", "profile", arch), "policy")
		self.assertEqual(kn.doc_type("sub/CLAUDE.md", "ticket", arch), "policy")
		self.assertEqual(kn.doc_type("docs/x.md#part", "ticket", arch), "reference")

	def test_improve_these_makes_one_ticket(self):
		kn.mark_doc(self.s, "docs/guide.md", "omri", "steps out of order")
		got = kn.improve_docs(self.s, ["docs/guide.md", "AGENTS.md", "docs/arch/store.md"], "omri", prefix="DOC")
		t = got["ticket"]
		self.assertEqual(t["id"], "DOC-1")
		self.assertEqual(t["title"], "Improve 3 docs: guide.md, AGENTS.md, store.md")
		self.assertEqual(t["docs"], ["docs/guide.md", "AGENTS.md", "docs/arch/store.md"])
		self.assertIn("- `docs/guide.md` (reference; ≈", t["body"])
		self.assertIn("Marked by omri: steps out of order", t["body"])
		self.assertIn("- `docs/arch/store.md` (architecture;", t["body"])
		self.assertIn("picked by hand", t["body"])  # store.md has no problem: listed anyway, said so
		for rule in kn.RULES.values():
			self.assertIn(rule, t["body"])
		self.assertEqual(len(t["done_when"]), 5)  # split first (AGENTS.md is too big) + one per type + sizes before / after
		self.assertIn("first split into sections", t["done_when"][0])
		self.assertIn("doc-check", t["done_when"][2])
		how = t["body"].split("How, per doc type:")[1]
		self.assertLess(how.index(kn.RULES["split"]), how.index(kn.RULES["policy"]))  # sections before shortening
		w = self.worth()
		self.assertEqual((w["docs/guide.md"]["ticket"], w["docs/guide.md"]["mark"]["ticket"]), ("DOC-1", "DOC-1"))
		with self.assertRaisesRegex(TicketError, r"already being improved: AGENTS.md \(DOC-1\)"):
			kn.improve_docs(self.s, ["AGENTS.md"], "omri", prefix="DOC")
		self.s.update("DOC-1", {"status": "done"})  # done: marks cleared, docs free again
		self.assertEqual(kn.doc_marks(self.s), {})
		self.assertNotIn("ticket", self.worth().get("AGENTS.md", {}))
		self.assertEqual(kn.improve_docs(self.s, ["AGENTS.md"], "omri", prefix="DOC")["ticket"]["title"], "Improve 1 doc: AGENTS.md")

	def test_code_listed_as_a_doc_is_never_listed(self):
		big = "x = 1\n" * 500  # 3000 chars: over the 2000 budget, like store.py on a real board
		(self.repo / "src" / "store.py").write_text(big, encoding="utf-8")
		(self.repo / "docs" / "big.json").write_text('{"a": "' + "y" * 3000 + '"}', encoding="utf-8")
		self.s.create({"title": "reads code", "docs": ["src/store.py", "docs/big.json"]}, prefix="T")
		with mock.patch.object(kn, "COSTLY_MIN", 1):
			g = kn.graph(self.s)
		self.assertEqual(next(d for d in g["docs"] if d["path"] == "src/store.py")["readers"], 1)  # still read like a doc
		worth = [i["path"] for i in g["worth_improving"]]
		self.assertNotIn("src/store.py", worth)
		self.assertNotIn("src/store.py", [c["path"] for c in g["costly"]])
		self.assertNotIn("src/store.py", g["stale"])
		self.assertIn("docs/big.json", worth)  # config / data files stay
		self.assertTrue(kn._is_code("a/b.py#x") and kn._is_code("web/app.js") and not kn._is_code("README.md") and not kn._is_code("c.yaml"))

	def test_no_split_rule_when_nothing_is_too_big(self):
		t = kn.improve_docs(self.s, ["docs/guide.md"], "omri", prefix="DOC")["ticket"]
		self.assertNotIn(kn.RULES["split"], t["body"])
		self.assertFalse(any("first split" in x for x in t["done_when"]))

	def test_refusals(self):
		for args, msg in [(([],), "give the docs"), (([f"d{i}.md" for i in range(21)],), "at most 20"), ((["nope.md"],), "no file nope.md"),
		                  ((["AGENTS.md"], ""), "who asks")]:
			with self.subTest(args=args), self.assertRaisesRegex(TicketError, msg):
				kn.improve_docs(self.s, *args)
		self.assertEqual(len(self.s.list()), 4)

	def test_front_doors(self):
		import urllib.request
		from http.server import ThreadingHTTPServer
		from unblockd import boards as bd, cli, web
		boards = bd.Boards(dirs=[str(self.s.dir)])
		with mock.patch.object(web, "BOARDS", boards):
			srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
			threading.Thread(target=srv.serve_forever, daemon=True).start()
			try:
				base = f"http://127.0.0.1:{srv.server_port}"
				req = urllib.request.Request(base + "/api/knowledge/improve", json.dumps({"paths": ["AGENTS.md"], "prefix": "DOC"}).encode(),
				                             {"Content-Type": "application/json"}, method="POST")
				with urllib.request.urlopen(req) as r:
					self.assertEqual((r.status, json.loads(r.read())["ticket"]["id"]), (201, "DOC-1"))
				self.assertEqual(cli.Remote(base).improve_docs(["docs/guide.md"], "omri", "DOC")["ticket"]["id"], "DOC-2")
			finally:
				srv.shutdown()
				srv.server_close()
		out = io.StringIO()
		with redirect_stdout(out):
			cli.main(["--dir", str(self.s.dir), "doc-health"])
		self.assertEqual([i["ticket"] for i in json.loads(out.getvalue())["worth_improving"] if i["path"] == "AGENTS.md"], ["DOC-1"])
		out = io.StringIO()
		with redirect_stdout(out):
			cli.main(["--dir", str(self.s.dir), "doc-improve", "docs/arch/store.md", "--prefix", "DOC"])
		self.assertEqual(json.loads(out.getvalue())["ticket"]["id"], "DOC-3")
		try:
			from unblockd import mcp_server as m
		except ImportError:
			return
		with mock.patch.object(m, "BOARDS", boards):
			(self.repo / "docs" / "more.md").write_text("more", encoding="utf-8")
			self.assertEqual(m.improve_docs(["docs/more.md"], prefix="DOC", by="omri")["ticket"]["id"], "DOC-4")

class GateTest(Base):
	"""AI-71: an improve ticket's policy docs must pass the checker before complete; the result carries tokens before / after."""
	OLD = "# Rules\nYou must not push to `main`. Run tests 3 times.\n"
	GOOD = "# Rules\nYou must not push to `main`. Run tests 3 times.\n"
	BAD = "# Rules\nPush to `main` rarely. Run tests 3 times.\n"

	def setUp(self):
		super().setUp()
		self.t = kn.improve_docs(self.s, ["AGENTS.md", "docs/guide.md"], "omri", prefix="DOC")["ticket"]["id"]
		self.s.claim("w1", tid=self.t)

	def test_complete_refused_until_the_policy_doc_passes(self):
		with self.assertRaisesRegex(TicketError, "policy docs must pass the checker before complete: AGENTS.md: not checked.*doc-check PATH --base"):
			self.s.complete(self.t, "w1", "shorter")
		got = kn.doc_check(self.s, self.t, "AGENTS.md", self.OLD, self.BAD, "w1")
		self.assertEqual(got["verdict"], "FAIL")
		with self.assertRaisesRegex(TicketError, "last check FAILED \\(negation words"):
			self.s.complete(self.t, "w1", "shorter")
		self.assertEqual(self.s.get(self.t)["status"], "doing")  # refused before anything changed
		self.assertEqual(kn.doc_check(self.s, self.t, "AGENTS.md", self.OLD, self.GOOD, "w1")["verdict"], "PASS")
		kn.doc_check(self.s, self.t, "docs/guide.md", "a b c d e f g h", "a b c d", "w1")  # a reference doc: recorded, no verdict needed
		r = self.s.complete(self.t, "w1", "shorter")["result"]["doc_checks"]
		self.assertEqual([(c["path"], c["type"], c["verdict"]) for c in r], [("AGENTS.md", "policy", "PASS"), ("docs/guide.md", "reference", "PASS")])
		self.assertEqual((r[1]["before"], r[1]["after"]), (4, 2))

	def test_reference_only_ticket_needs_no_check(self):
		t = kn.improve_docs(self.s, ["docs/arch/store.md"], "omri", prefix="DOC")["ticket"]["id"]
		self.s.claim("w2", tid=t)
		self.assertEqual(self.s.complete(t, "w2", "checked")["result"]["doc_checks"], [{"path": "docs/arch/store.md", "type": "architecture"}])
		self.s.create({"title": "plain"}, tid="P-1")
		self.s.claim("w3", tid="P-1")
		self.assertNotIn("doc_checks", self.s.complete("P-1", "w3", "done")["result"])

	def test_a_deleted_improve_ticket_leaves_nothing_for_its_reused_id(self):
		kn.mark_doc(self.s, "docs/arch/store.md", "omri", "x")
		t = kn.improve_docs(self.s, ["docs/arch/store.md"], "omri", prefix="DOC")["ticket"]["id"]
		kn.doc_check(self.s, t, "docs/arch/store.md", "a", "a", "omri")
		self.assertEqual(kn.doc_marks(self.s)["docs/arch/store.md"]["ticket"], t)
		self.s.delete(t)
		self.assertNotIn("ticket", kn.doc_marks(self.s)["docs/arch/store.md"])  # the mark stays, unlinked
		self.assertEqual(sorted(kn.improving(self.s)), ["AGENTS.md", "docs/guide.md"])  # only the setUp ticket's docs
		self.assertNotIn(t, self.s.backend.get_doc(kn.CHECKS))
		self.s.create({"title": "unrelated"}, tid=t)  # the id comes back for other work: no gate, no doc sizes
		self.s.claim("w9", tid=t)
		self.assertNotIn("doc_checks", self.s.complete(t, "w9", "done")["result"])
		self.s.delete(self.t)  # the setUp ticket held AGENTS.md too: it can be picked again
		self.assertEqual(kn.improve_docs(self.s, ["AGENTS.md"], "omri", prefix="DOC")["ticket"]["docs"], ["AGENTS.md"])

	def test_doc_check_refusals_and_plain_check(self):
		self.assertEqual(kn.doc_check(None, None, "x.md", "a", "a", "")["verdict"], "PASS")  # no ticket: just the verdict
		with self.assertRaisesRegex(TicketError, "not one of DOC-1's docs"):
			kn.doc_check(self.s, self.t, "README.md", "a", "a", "w1")
		with self.assertRaisesRegex(TicketError, "T-1 is not an improve ticket"):
			kn.doc_check(self.s, "T-1", "AGENTS.md", "a", "a", "w1")
		with self.assertRaisesRegex(TicketError, "new must be the doc's text"):
			kn.doc_check(self.s, self.t, "AGENTS.md", "a", None, "w1")

	def test_front_doors(self):
		import urllib.request
		from http.server import ThreadingHTTPServer
		from unblockd import boards as bd, cli, web
		boards = bd.Boards(dirs=[str(self.s.dir)])
		with mock.patch.object(web, "BOARDS", boards):
			srv = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
			threading.Thread(target=srv.serve_forever, daemon=True).start()
			try:
				base = f"http://127.0.0.1:{srv.server_port}"
				self.assertEqual(cli.Remote(base).doc_check(self.t, "AGENTS.md", self.OLD, self.BAD, "w1")["verdict"], "FAIL")
			finally:
				srv.shutdown()
				srv.server_close()
		old, new = Path(self.tmp.name) / "old.md", Path(self.tmp.name) / "new.md"
		old.write_text(self.OLD, encoding="utf-8")
		new.write_text(self.BAD, encoding="utf-8")
		out = io.StringIO()
		with redirect_stdout(out), self.assertRaises(SystemExit) as e:
			cli.main(["--dir", str(self.s.dir), "doc-check", str(old), str(new)])
		self.assertEqual((e.exception.code, json.loads(out.getvalue())["verdict"]), (1, "FAIL"))
		new.write_text(self.GOOD, encoding="utf-8")
		out = io.StringIO()
		with redirect_stdout(out):
			self.assertEqual(cli.main(["--dir", str(self.s.dir), "doc-check", str(old), str(new)]), 0)
		self.assertEqual(json.loads(out.getvalue())["verdict"], "PASS")
		if HAS_GIT:  # PATH --base REV --id: the old text from git, recorded on the board
			git(self.repo, "init", "-q")
			(self.repo / "AGENTS.md").write_text(self.OLD, encoding="utf-8")
			git(self.repo, "add", "AGENTS.md")
			git(self.repo, "commit", "-qm", "old")
			(self.repo / "AGENTS.md").write_text(self.GOOD, encoding="utf-8")
			cwd = os.getcwd()
			os.chdir(self.repo)
			try:
				with redirect_stdout(io.StringIO()):
					cli.main(["--dir", str(self.s.dir), "doc-check", "AGENTS.md", "--base", "HEAD", "--id", self.t, "--agent", "w1"])
			finally:
				os.chdir(cwd)
			self.assertEqual(self.s.backend.get_doc(kn.CHECKS)[self.t]["AGENTS.md"]["verdict"], "PASS")
		try:
			from unblockd import mcp_server as m
		except ImportError:
			return
		with mock.patch.object(m, "BOARDS", boards):
			self.assertEqual(m.doc_check(self.t, "AGENTS.md", self.OLD, self.GOOD, agent="w1")["verdict"], "PASS")

	def test_skill_checker_is_the_package_one(self):
		import importlib.util
		p = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "unblockd-compress" / "check.py"
		if not p.exists():
			self.skipTest("skill not in this checkout")
		spec = importlib.util.spec_from_file_location("skill_check", p)
		mod = importlib.util.module_from_spec(spec)
		spec.loader.exec_module(mod)
		from unblockd import doccheck
		self.assertIs(mod.check, doccheck.check)


if __name__ == "__main__":
	unittest.main()
