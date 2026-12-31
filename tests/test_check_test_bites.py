"""DOCS-41: scripts/check_test_bites.py on tiny throwaway git repos: each fixture commit gets its exact verdict.

The tool exists so tests can't lie; these tests pin that the tool can't either: no "bites" for a test that passes
without the change, no "killed" when nothing ran green, no "survived" when no test ran, temp worktrees always removed.
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_test_bites.py"
HAS_GIT = bool(shutil.which("git"))
ENV = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "T",
       "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_TERMINAL_PROMPT": "0"}

BASE_TEST = '''import unittest
from pkg import mod


class ModTest(unittest.TestCase):
	def test_name(self):
		self.assertEqual(mod.NAME, "x")
'''


def git(cwd, *args):
	return subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
	                      cwd=cwd, env=ENV, check=True, capture_output=True, text=True).stdout


def _load():
	spec = importlib.util.spec_from_file_location("check_test_bites", SCRIPT)
	mod = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(mod)
	return mod


@unittest.skipUnless(HAS_GIT, "needs git")
class BitesTest(unittest.TestCase):
	def setUp(self):
		self.cb = _load()
		self.tmp = Path(tempfile.mkdtemp())
		self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
		self.repo = self.tmp / "repo"
		self.repo.mkdir()
		git(self.repo, "init", "-q")
		self.commit("base", {"pkg/__init__.py": "", "pkg/mod.py": 'NAME = "x"\nLIMIT = 1\n', "tests/__init__.py": "",
		                     "tests/test_mod.py": BASE_TEST})

	def commit(self, msg, files):
		for path, text in files.items():
			p = self.repo / path
			p.parent.mkdir(parents=True, exist_ok=True)
			p.write_text(text, encoding="utf-8", newline="\n")
		git(self.repo, "add", "-A")
		git(self.repo, "commit", "-qm", msg)

	def run_check(self, **kw):
		lines = []
		code = self.cb.check(self.repo, "HEAD", say=lines.append, **kw)
		return code, lines

	def test_a_real_bite(self):
		self.commit("limit 3", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n',
		                        "tests/test_mod.py": BASE_TEST + "\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 3)\n"})
		code, lines = self.run_check()
		self.assertIn("  tests added/changed: 1", lines)
		self.assertIn("    test_mod.ModTest.test_limit: bites (fail: AssertionError: 1 != 3)", lines)
		self.assertEqual((code, lines[-1]), (0, "result: OK, 1 of 1 changed tests bite"))

	def test_a_missing_file_or_name_is_only_a_weak_bite(self):
		# It proves the file is new, not that the asserts check it (this PR's own tests bit that way: the script is new).
		self.commit("a new module, read as a file", {"pkg/data.py": "3", "tests/test_mod.py": BASE_TEST + "\n\tdef test_data(self):\n"
		                                             "\t\tfrom pathlib import Path\n\t\tself.assertEqual(Path('pkg/data.py').read_text(), '3')\n"})
		code, lines = self.run_check()
		got = [ln for ln in lines if ln.startswith("    test_mod.ModTest.test_data: ")]
		self.assertEqual(len(got), 1, lines)
		self.assertRegex(got[0], r"^    test_mod\.ModTest\.test_data: bites \(weak: only a missing name: FileNotFoundError: ")
		self.assertEqual(code, 0)

	def test_a_test_that_passes_on_the_parent_does_not_bite(self):
		self.commit("limit 3, test checks the name", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n',
		                                              "tests/test_mod.py": BASE_TEST + '\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.NAME, "x")\n'})
		code, lines = self.run_check()
		self.assertIn("    test_mod.ModTest.test_limit: DOES NOT BITE: passes without the source change", lines)
		self.assertEqual((code, lines[-1]), (1, "result: DOES NOT BITE: 0 of 1 bite, 1 do not, 0 could not be judged"))

	def test_no_tests_says_so_and_runs_no_mutant(self):
		self.commit("limit 3, no test", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n'})
		for mutate in (False, True):
			code, lines = self.run_check(mutate=mutate)
			self.assertIn("  tests added/changed: 0", lines)
			self.assertEqual((code, lines[-1]), (0, "result: OK, no tests: the commit added or changed no test, so nothing was checked"))
			self.assertFalse([ln for ln in lines if "mutant" in ln or "survived" in ln or "killed" in ln], lines)

	def test_an_import_error_is_an_error_never_killed(self):
		self.commit("limit 3, test imports a name that does not exist", {
			"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n',
			"tests/test_new.py": "import unittest\nfrom pkg.mod import missing\n\n\nclass NewTest(unittest.TestCase):\n\tdef test_it(self):\n\t\tself.assertEqual(missing, 3)\n"})
		for mutate in (False, True):
			code, lines = self.run_check(mutate=mutate)
			verdict = [ln for ln in lines if ln.startswith("    test_new.NewTest.test_it: ")]
			self.assertEqual(len(verdict), 1, lines)
			self.assertRegex(verdict[0], r"^    test_new\.NewTest\.test_it: ERROR: not green on the commit \(error: ImportError: cannot import name 'missing'")
			self.assertEqual(code, 2)
			self.assertFalse([ln for ln in lines if "killed" in ln or "survived" in ln], lines)
		self.assertEqual(lines[-1], "mutants: not run, no green changed test to run them against")

	def test_a_commit_with_no_source_change(self):
		self.commit("only a test", {"tests/test_mod.py": BASE_TEST + "\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 1)\n"})
		code, lines = self.run_check()
		self.assertEqual(lines[1:], ["  source changed: -", "  tests added/changed: 1", "    not checked (no source change): test_mod.ModTest.test_limit",
		                             "result: OK, no source changed (nothing checked)"])
		self.assertEqual(code, 0)

	def test_a_stateful_test_is_an_error_not_a_bite(self):
		# The second-run guard: this test passes only once per worktree, so it "fails" without the change for the wrong reason.
		once = ("\n\tdef test_once(self):\n\t\tfrom pathlib import Path\n\t\tmark = Path(__file__).resolve().parents[2] / 'ran'\n"
		        "\t\tself.assertEqual(mark.exists(), False)\n\t\tmark.write_text('x')\n\t\tself.assertEqual(mod.LIMIT, 3)\n")
		self.commit("limit 3, stateful test", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/test_mod.py": BASE_TEST + once})
		code, lines = self.run_check()
		self.assertIn("    test_mod.ModTest.test_once: ERROR: green once, not on the second run (fail: AssertionError: True != False): "
		              "flaky or stateful, red means nothing", lines)
		self.assertEqual((code, lines[-1]), (2, "result: ERROR: 0 of 1 bite, 0 do not, 1 could not be judged"))

	def test_a_changed_helper_counts_only_for_the_tests_that_use_it(self):
		# CORE-171's shape: the fix's only test change was in a helper; the test method's own text never changed.
		helper = BASE_TEST + "\n\tdef limit(self):\n\t\treturn {}\n\n\tdef test_limit(self):\n\t\tself.assertEqual(self.limit(), 3)\n"
		self.commit("helper", {"tests/test_mod.py": helper.format("3")})
		self.commit("limit 3, the helper reads it", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/test_mod.py": helper.format("mod.LIMIT")})
		code, lines = self.run_check()
		self.assertIn("  tests added/changed: 1", lines)  # test_limit through its helper; never test_name
		self.assertIn("    test_mod.ModTest.test_limit: bites (fail: AssertionError: 1 != 3)", lines)
		self.assertEqual(code, 0)

	def test_mutation_one_killed_one_survived(self):
		self.commit("a and b", {"pkg/mod.py": 'NAME = "x"\nA = 3\nB = 5\n',
		                        "tests/test_mod.py": BASE_TEST + "\n\tdef test_a(self):\n\t\tself.assertEqual(mod.A, 3)\n"})
		code, lines = self.run_check(mutate=True)
		self.assertIn("    test_mod.ModTest.test_a: bites (weak: only a missing name: AttributeError: module 'pkg.mod' has no attribute 'A')", lines)
		self.assertIn("    SURVIVED pkg/mod.py:3 5 -> 6 | B = 5", lines)
		self.assertRegex(lines[-1], r"^mutants: 2 run, 1 survived, 1 killed \(\d+\.\ds\)$")
		self.assertEqual(code, 3)
		code, lines = self.run_check(mutate=True, max_mutants=1)
		self.assertRegex(lines[-1], r"^mutants: 1 run, 0 survived, 1 killed, stopped at --max 1 \(\d+\.\ds\)$")
		self.assertEqual(code, 0)
		code, lines = self.run_check(mutate=True, time_limit=0)
		self.assertRegex(lines[-1], r"^mutants: 0 run, stopped at --time-limit 0s \(\d+\.\ds\)$")
		self.assertEqual(code, 2)

	def test_the_temp_worktree_is_removed_and_never_inside_the_repo(self):
		self.commit("limit 3", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n',
		                        "tests/test_mod.py": BASE_TEST + "\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 3)\n"})
		before = sorted(p.name for p in self.repo.iterdir())
		seen = []
		real = self.cb.run_tests
		self.cb.run_tests = lambda wt, ids, **kw: (seen.append(Path(wt)), real(wt, ids, **kw))[1]
		self.addCleanup(setattr, self.cb, "run_tests", real)
		code, _ = self.run_check()
		self.assertEqual(code, 0)
		self.assertEqual(len(seen), 5)  # green, red 3 times (it failed: RED_RUNS), green again
		self.assertEqual(seen[0].parent.parent, Path(tempfile.gettempdir()))
		self.assertEqual((seen[0].exists(), seen[0].parent.exists()), (False, False))  # the worktree and its temp dir
		self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)
		self.assertEqual(sorted(p.name for p in self.repo.iterdir()), before)

	def test_a_test_that_fails_every_other_run_is_flaky_not_a_bite(self):
		# Review of #150: a 60%-random test got "bites" 3 times in 8. Deterministic here: a counter in the run's temp dir.
		flip = ("\n\tdef test_flip(self):\n\t\tfrom pathlib import Path\n\t\tc = Path(__file__).resolve().parents[2] / 'count'\n"
		        "\t\tn = int(c.read_text()) if c.exists() else 0\n\t\tc.write_text(str(n + 1))\n\t\tself.assertEqual(n % 2, 0)\n")
		self.commit("limit 3, a test that fails every other run", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/test_mod.py": BASE_TEST + flip})
		code, lines = self.run_check()  # runs: green 0 pass, red 1 fail, red 2 pass, red 3 fail, green again 4 pass
		self.assertIn("    test_mod.ModTest.test_flip: ERROR: flaky without the change: passed 1 of 3 runs, so no bite", lines)
		self.assertEqual((code, lines[-1]), (2, "result: ERROR: 0 of 1 bite, 0 do not, 1 could not be judged"))

	def test_a_test_skipped_without_the_change_is_never_a_bite(self):
		skip = "\n\tdef test_limit(self):\n\t\tif mod.LIMIT != 3:\n\t\t\tself.skipTest('old limit')\n\t\tself.assertEqual(mod.LIMIT, 3)\n"
		self.commit("limit 3, a test that skips on the old code", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/test_mod.py": BASE_TEST + skip})
		code, lines = self.run_check()
		self.assertIn("    test_mod.ModTest.test_limit: ERROR: skipped without the change (old limit)", lines)
		self.assertEqual(code, 2)

	def test_no_test_ran_never_passes(self):
		orphan = "from pkg import mod\n\n\nclass OrphanMixin:\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 3)\n"
		self.commit("limit 3, a mixin no TestCase uses", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/mixins.py": orphan})
		code, lines = self.run_check()
		self.assertIn("    mixins.OrphanMixin.test_limit: ERROR: not green on the commit (error: no test ran)", lines)
		self.assertEqual(code, 2)

	def test_a_mixin_used_from_another_module_runs_there(self):
		# tests/contract.py's BoardContract shape: the mixin's module has no TestCase; test_contract.py has them.
		self.commit("limit 3, a mixin used elsewhere", {
			"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/mixins.py": "from pkg import mod\n\n\nclass LimitMixin:\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 3)\n",
			"tests/test_use.py": "import unittest\nfrom tests.mixins import LimitMixin\n\n\nclass UseTest(LimitMixin, unittest.TestCase):\n\tpass\n"})
		code, lines = self.run_check()
		self.assertIn("    mixins.LimitMixin.test_limit: bites (fail: AssertionError: 1 != 3)", lines)
		self.assertEqual(code, 0)

	def test_a_renamed_test_file_brings_no_new_tests(self):
		git(self.repo, "mv", "tests/test_mod.py", "tests/test_moved.py")
		self.commit("limit 3, test file renamed as is", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n'})
		code, lines = self.run_check()
		self.assertIn("  tests added/changed: 0", lines)
		self.assertEqual(code, 0)

	def test_a_changed_module_helper_counts_for_the_tests_that_use_it(self):
		helper = BASE_TEST.replace("class ModTest", "def limit():\n\treturn {}\n\n\nclass ModTest") + "\n\tdef test_limit(self):\n\t\tself.assertEqual(limit(), 3)\n"
		self.commit("module helper", {"tests/test_mod.py": helper.format("3")})
		self.commit("limit 3, the helper reads it", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/test_mod.py": helper.format("mod.LIMIT")})
		code, lines = self.run_check()
		self.assertIn("  tests added/changed: 1", lines)  # test_limit through limit(); never test_name
		self.assertIn("    test_mod.ModTest.test_limit: bites (fail: AssertionError: 1 != 3)", lines)
		self.assertEqual(code, 0)

	def test_a_test_file_that_does_not_parse_is_an_error(self):
		self.commit("limit 3, broken test file", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/test_mod.py": BASE_TEST + "\n\tdef test_limit(self:\n\t\tpass\n"})
		code, lines = self.run_check()
		self.assertRegex(lines[-1], r"^result: ERROR: tests/test_mod\.py does not parse at the commit \(line 9: ")
		self.assertEqual(code, 2)

	def test_any_failure_is_an_error_never_does_not_bite(self):
		def boom(*a, **k):
			raise ValueError("boom")
		self.commit("limit 3", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/test_mod.py": BASE_TEST + "\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 3)\n"})
		real = self.cb.run_tests
		self.cb.run_tests = boom
		self.addCleanup(setattr, self.cb, "run_tests", real)
		code, lines = self.run_check()
		self.assertEqual((code, lines[-1]), (2, "ERROR: ValueError: boom"))

	def test_a_file_that_becomes_a_folder_is_put_back(self):
		self.commit("x is a file", {"pkg/x.py": "OLD = 1\n"})
		(self.repo / "pkg" / "x.py").unlink()  # source (.py) at both ends: put back must handle the swap
		self.commit("x is a folder, limit 3", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "pkg/x.py/a.py": "NEW = 1\n",
		                                        "tests/test_mod.py": BASE_TEST + "\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 3)\n"})
		code, lines = self.run_check()
		self.assertIn("    test_mod.ModTest.test_limit: bites (fail: AssertionError: 1 != 3)", lines)
		self.assertEqual(code, 0)

	def test_the_users_git_hooks_never_run(self):
		mark = self.tmp / "hooked"
		hook = self.repo / ".git" / "hooks" / "post-checkout"
		hook.write_text(f"#!/bin/sh\necho x > '{mark.as_posix()}'\n", newline="\n")
		hook.chmod(0o755)
		git(self.repo, "worktree", "add", "-q", "--detach", str(self.tmp / "control"))  # the control: here the hook runs
		self.assertEqual(mark.exists(), True)
		git(self.repo, "worktree", "remove", "--force", str(self.tmp / "control"))
		mark.unlink()
		self.commit("limit 3", {"pkg/mod.py": 'NAME = "x"\nLIMIT = 3\n', "tests/test_mod.py": BASE_TEST + "\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 3)\n"})
		code, _ = self.run_check()
		self.assertEqual((code, mark.exists()), (0, False))

	def trailer_commit(self, tests, *trailers):
		(self.repo / "pkg" / "mod.py").write_text('NAME = "x"\nLIMIT = 3\n', encoding="utf-8", newline="\n")
		(self.repo / "tests" / "test_mod.py").write_text(BASE_TEST + tests, encoding="utf-8", newline="\n")
		git(self.repo, "add", "-A")
		git(self.repo, "commit", "-qm", "limit 3; tests", "-m", "\n".join(trailers))
		return self.run_check()

	LIMIT_T = "\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 3)\n"
	NAME_T = "\n\tdef test_name_again(self):\n\t\tself.assertEqual(mod.NAME, 'x')\n"

	def test_a_named_hardening_test_passes_the_run(self):
		code, lines = self.trailer_commit(self.LIMIT_T + self.NAME_T, "Bites: hardening test_name_again")
		self.assertIn("  trailer: Bites: hardening test_name_again", lines)
		self.assertIn("    test_mod.ModTest.test_limit: bites (fail: AssertionError: 1 != 3)", lines)
		self.assertIn("    test_mod.ModTest.test_name_again: HARDENING, not checked here: passes without the change; show mutation evidence in the PR", lines)
		self.assertEqual((code, lines[-1]), (0, "result: OK, 1 of 2 changed tests bite, 1 HARDENING (passes without the change: show mutation evidence in the PR)"))

	def test_a_fix_test_that_is_not_named_still_fails_the_run(self):
		# The mixing hole: a whole-commit trailer let a source fix's non-biting test through.
		fix = "\n\tdef test_limit_fix(self):\n\t\tself.assertEqual(mod.NAME, 'x')\n"
		code, lines = self.trailer_commit(fix + self.NAME_T, "Bites: hardening test_name_again")
		self.assertIn("    test_mod.ModTest.test_limit_fix: DOES NOT BITE: passes without the source change", lines)
		self.assertIn("    test_mod.ModTest.test_name_again: HARDENING, not checked here: passes without the change; show mutation evidence in the PR", lines)
		self.assertEqual((code, lines[-1]), (1, "result: DOES NOT BITE: 0 of 2 bite, 1 do not, 0 could not be judged, 1 HARDENING (passes without the change: show mutation evidence in the PR)"))

	def test_a_named_test_that_bites_counts_as_a_bite(self):
		code, lines = self.trailer_commit(self.LIMIT_T, "Bites: hardening ModTest.test_limit")
		self.assertIn("    test_mod.ModTest.test_limit: bites (fail: AssertionError: 1 != 3); named as hardening but bites: drop it from the trailer", lines)
		self.assertEqual((code, lines[-1]), (0, "result: OK, 1 of 1 changed tests bite"))

	def test_only_the_exact_trailer_form_counts(self):
		code, lines = self.trailer_commit(self.NAME_T, "Bites: not hardening", "Bites: hardening", "Bites: hardening test_name_again; rm -rf")
		for v in ("not hardening", "hardening", "hardening test_name_again; rm -rf"):
			self.assertIn(f"  WARNING: trailer 'Bites: {v}' ignored: write 'Bites: hardening test_x, Class.test_y' (each test named)", lines)
		self.assertIn("    test_mod.ModTest.test_name_again: DOES NOT BITE: passes without the source change", lines)
		self.assertEqual(code, 1)
		self.assertEqual(self.cb.hardening_names(["hardening a, B.b,c"], print), {"a", "B.b", "c"})
		self.assertEqual(self.cb.hardening_names(["Hardening a", "hardening"], lambda s: None), set())

	def test_a_name_that_is_no_changed_test_is_warned(self):
		code, lines = self.trailer_commit(self.LIMIT_T, "Bites: hardening test_nope")
		self.assertIn("  WARNING: trailer names test_nope, which is no changed test", lines)
		self.assertEqual(code, 0)

	def test_docs_and_config_are_not_source(self):
		self.commit("docs only + a test", {"README.md": "x", "conf.yml": "a: 1", "notes.txt": "n",
		                                   "tests/test_mod.py": BASE_TEST + self.LIMIT_T.replace("3", "1")})
		code, lines = self.run_check()
		self.assertEqual(lines[1:3], ["  source changed: -", "  tests added/changed: 1"])
		self.assertEqual((code, lines[-1]), (0, "result: OK, no source changed (nothing checked)"))

	def test_show_reads_files_never_folders(self):
		self.assertEqual(self.cb.show(self.repo, "HEAD", "pkg/mod.py"), b'NAME = "x"\nLIMIT = 1\n')
		self.assertEqual((self.cb.show(self.repo, "HEAD", "pkg"), self.cb.show(self.repo, "HEAD", "nope.py")), (None, None))

	def test_cli_exit_code_and_a_bad_commit(self):
		self.commit("only a test", {"tests/test_mod.py": BASE_TEST + "\n\tdef test_limit(self):\n\t\tself.assertEqual(mod.LIMIT, 1)\n"})
		r = subprocess.run([sys.executable, str(SCRIPT), "HEAD", "--repo", str(self.repo)], capture_output=True, text=True, encoding="utf-8")
		self.assertEqual((r.returncode, r.stdout.splitlines()[-1]), (0, "result: OK, no source changed (nothing checked)"))
		r = subprocess.run([sys.executable, str(SCRIPT), "nosuchref", "--repo", str(self.repo)], capture_output=True, text=True, encoding="utf-8")
		self.assertEqual(r.returncode, 2)
		self.assertRegex(r.stdout, r"^ERROR: git rev-parse")


if __name__ == "__main__":
	unittest.main()
