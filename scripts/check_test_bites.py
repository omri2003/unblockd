"""Do the tests a commit added or changed bite? (DOCS-41; AGENTS.md "Tests that bite")

python scripts/check_test_bites.py [COMMIT] [--repo .] [--mutate [--max 40] [--time-limit 600]]

Red/green (default), in a temp git worktree at COMMIT (under the system temp dir, removed when done):
1. green: run each test the commit added or changed (tests/*.py, compared method by method with COMMIT^;
   a changed class helper counts for the tests that use it): must pass.
2. red: put every file the commit changed outside tests/ back as it was in COMMIT^ (files it added go away), run again:
   each test must fail or error. One that still passes never tested the change (DOES NOT BITE).
   An error from a missing name or file only (ImportError, AttributeError, NameError, unexpected keyword, FileNotFoundError)
   is "bites (weak ...)": it proves the name or file is new, not that the asserts check its behaviour (AI-84: 7 of 9 tests bit only that way).
3. green again on the restored commit: must pass, else the test is flaky or stateful and its red result means nothing.
--mutate (opt-in, local; never in CI): on the .py source lines the commit changed, flip one comparison / and-or / `not`
/ condition / int / bool / return value at a time (spliced into the file text, comments kept) and run the green changed
tests. A mutant no test kills = a behaviour they do not pin. Some survivors are equivalent mutants (a cap nobody
reaches), so read them, don't chase 0. At most --max mutants and --time-limit seconds; elapsed time is printed.

Verdicts never claim more than was run: no changed test = "no tests", never "all bite" or "all survived"; a test that is
not green, or a run that crashed, is an ERROR, never "killed".

Exit codes:
0  OK: every changed test bites (weak bites included), or nothing to check ("no source changed", "no tests").
1  at least one changed test DOES NOT BITE (passes without the change).
2  ERROR, could not judge: bad commit or repo, a test not green on the commit (import error included), skipped,
   crashed or timed out, or not green on the second run.
3  --mutate only: red/green OK but a mutant survived.
When several apply, the lowest non-zero code wins (1, then 2, then 3).
Stdlib only.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS = "tests/"
RUN_TIMEOUT = 300  # s per run of the changed tests
WEAK = re.compile(r"ImportError|ModuleNotFoundError|AttributeError|has no attribute|cannot import|unexpected keyword|NameError|FileNotFoundError")

# Runs in the worktree: {test id: [state, last line]}, state = pass | fail | error | skip.
RUNNER = r'''
import importlib, inspect, json, sys, unittest
out = {}
def load(tid):
	mod, cls, meth = tid.rsplit(".", 2)
	c = getattr(importlib.import_module(mod), cls)
	if issubclass(c, unittest.TestCase):
		return unittest.defaultTestLoader.loadTestsFromName(tid)
	m = sys.modules[mod]  # a mixin: run the method on every TestCase in the module that uses it
	return unittest.TestSuite(k(meth) for _, k in inspect.getmembers(m, inspect.isclass) if issubclass(k, c) and issubclass(k, unittest.TestCase))
for tid in sys.argv[1:]:
	try:
		suite = load(tid)
	except BaseException as e:
		out[tid] = ["error", f"{type(e).__name__}: {e}"[:160]]
		continue
	r = unittest.TestResult()
	suite.run(r)
	last = lambda s: (s.strip().splitlines() or [""])[-1][:160]
	if r.errors:
		out[tid] = ["error", last(r.errors[0][1])]
	elif r.failures:
		out[tid] = ["fail", last(r.failures[0][1])]
	elif not r.testsRun:
		out[tid] = ["error", "no test ran"]
	elif len(r.skipped) == r.testsRun:
		out[tid] = ["skip", r.skipped[0][1][:160]]
	else:
		out[tid] = ["pass", ""]
print("@@" + json.dumps(out))
'''


def git(repo, *a, check=True):
	r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, encoding="utf-8", errors="replace")
	if check and r.returncode:
		raise RuntimeError(f"git {' '.join(a)}: {(r.stderr or r.stdout).strip()[:300]}")
	return r.stdout


def show(repo, rev, path):
	"""The file's bytes at rev, or None when it does not exist there."""
	r = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"], capture_output=True)
	return r.stdout if r.returncode == 0 else None


IMPLICIT = {"setUp", "tearDown", "setUpClass", "tearDownClass", "asyncSetUp", "asyncTearDown", "__init__"}


def classes(src):
	"""{class: (bases, {helper: source}, {test: source}, {test: names it uses})} for every top-level class."""
	if src is None:
		return {}
	text = src.decode("utf-8", "replace")
	try:
		tree = ast.parse(text)
	except SyntaxError:
		return {}
	out = {}
	for c in tree.body:
		if not isinstance(c, ast.ClassDef):
			continue
		helpers, tests, uses = {}, {}, {}
		for n in c.body:
			seg = ast.get_source_segment(text, n) or ""
			if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
				tests[n.name] = seg
				uses[n.name] = _names(n)
			else:
				names = [n.name] if hasattr(n, "name") else [t.id for t in ast.walk(n) if isinstance(t, ast.Name) and isinstance(t.ctx, ast.Store)]
				for k in names or ["<body>"]:
					helpers[k] = helpers.get(k, "") + seg + "\n"
		out[c.name] = (", ".join(map(ast.unparse, c.bases)), helpers, tests, uses, {k: _names(n) for n in c.body for k in [getattr(n, "name", "")] if k in helpers})
	return out


def _names(node):
	return {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(node) if isinstance(n, (ast.Attribute, ast.Name))}


def changed_tests(new, old):
	"""Class.test ids whose own source changed, or that use a class helper (method or attribute, directly or through
	another helper) that changed; setUp & co. count as used by every test; changed bases = every test (CORE-171's
	`propose` helper change was the fix's only test change)."""
	ids = []
	for cname, (bases, helpers, tests, uses, huses) in new.items():
		obases, ohelpers, otests, _, _ = old.get(cname, ("", {}, {}, {}, {}))
		hit = {k for k, v in helpers.items() if ohelpers.get(k) != v} | {k for k in ohelpers if k not in helpers}
		while True:  # a helper that uses a changed helper is changed too
			more = {k for k, u in huses.items() if k not in hit and u & hit}
			if not more:
				break
			hit |= more
		every = bases != obases or bool(hit & IMPLICIT) or "<body>" in hit
		ids += [f"{cname}.{t}" for t, src in tests.items() if every or otests.get(t) != src or uses[t] & hit]
	return ids


def run_tests(wt, ids, timeout=RUN_TIMEOUT):
	env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}  # the worktree's code, never another checkout's
	env["PYTHONDONTWRITEBYTECODE"] = "1"
	try:
		r = subprocess.run([sys.executable, "-c", RUNNER, *ids], cwd=wt, capture_output=True, text=True, encoding="utf-8",
		                   errors="replace", timeout=timeout, env=env)
	except subprocess.TimeoutExpired:
		return {i: ("timeout", f"over {timeout:.0f}s") for i in ids}
	m = re.search(r"^@@(\{.*\})$", r.stdout, re.M)
	if not m:
		last = ((r.stderr or r.stdout).strip().splitlines() or [""])[-1][:160]
		return {i: ("crash", last) for i in ids}
	got = {k: tuple(v) for k, v in json.loads(m.group(1)).items()}
	return {i: got.get(i, ("crash", "no result")) for i in ids}


def changed_lines(repo, base, commit, path):
	"""New-side line numbers the commit added or changed in path."""
	lines = set()
	for m in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", git(repo, "diff", "-U0", base, commit, "--", path), re.M):
		start, n = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
		lines.update(range(start, start + n))
	return lines


FLIP = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.GtE, ast.GtE: ast.Lt, ast.Gt: ast.LtE, ast.LtE: ast.Gt,
        ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}


def mutants(src, lines):
	"""Yield (line, description, mutated source) for each mutable node starting on one of lines.
	Each mutant replaces only that node's text, so comments and layout stay (tests that read source text still pass)."""
	tree = ast.parse(src)
	skip = {id(n) for j in ast.walk(tree) if isinstance(j, ast.JoinedStr) for n in ast.walk(j)}  # f-string insides
	rows = re.split(r"(?<=\n)", src)  # not splitlines(): it also splits on \x0c, ast does not
	starts = [0]
	for row in rows:
		starts.append(starts[-1] + len(row))

	def off(line, col):  # ast columns are UTF-8 byte offsets
		return starts[line - 1] + len(rows[line - 1].encode("utf-8")[:col].decode("utf-8", "replace"))

	spots = []
	for n in ast.walk(tree):
		if getattr(n, "lineno", None) not in lines or id(n) in skip:
			continue
		if isinstance(n, ast.Compare) and type(n.ops[0]) in FLIP:
			old = type(n.ops[0]).__name__
			n.ops[0] = FLIP[type(n.ops[0])]()
			spots.append((n, f"{old} -> {type(n.ops[0]).__name__}", f"({ast.unparse(n)})"))
			n.ops[0] = getattr(ast, old)()
		elif isinstance(n, ast.BoolOp):
			old = n.op
			n.op = ast.Or() if isinstance(old, ast.And) else ast.And()
			spots.append((n, f"{type(old).__name__} -> {type(n.op).__name__}", f"({ast.unparse(n)})"))
			n.op = old
		elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
			spots.append((n, "drop `not`", f"({ast.unparse(n.operand)})"))
		elif isinstance(n, (ast.If, ast.While, ast.IfExp)) and not isinstance(n.test, (ast.Compare, ast.BoolOp, ast.UnaryOp)):
			spots.append((n.test, "negate condition", f"(not ({ast.unparse(n.test)}))"))
		elif isinstance(n, ast.Constant) and type(n.value) is int:
			spots.append((n, f"{n.value} -> {n.value + 1}", str(n.value + 1)))
		elif isinstance(n, ast.Constant) and type(n.value) is bool:
			spots.append((n, f"{n.value} -> {not n.value}", str(not n.value)))
		elif isinstance(n, ast.Return) and n.value is not None:
			spots.append((n, "return None", "return None"))
	spots.sort(key=lambda s: (s[0].lineno, s[0].col_offset))
	for node, desc, text in spots:
		a, b = off(node.lineno, node.col_offset), off(node.end_lineno, node.end_col_offset)
		out = src[:a] + text + src[b:]
		try:
			compile(out, "<mutant>", "exec")
		except SyntaxError:
			continue
		if out != src:
			yield node.lineno, desc, out


def check(repo, commit="HEAD", mutate=False, max_mutants=40, time_limit=600.0, say=print):
	"""Print the report through say; return the exit code (module docstring)."""
	repo = Path(repo)
	try:
		c = git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
		base = git(repo, "rev-parse", "--verify", f"{c}^").strip()
	except RuntimeError as e:
		say(f"ERROR: {e}")
		return 2
	say(f"commit {c[:7]} {git(repo, 'log', '-1', '--format=%s', c).strip()}")
	files = git(repo, "diff", "--name-only", "--no-renames", base, c).split("\n")
	files = [f for f in files if f]
	tfiles = [f for f in files if f.startswith(TESTS) and f.endswith(".py")]
	sfiles = [f for f in files if not f.startswith(TESTS)]
	ids = []
	for f in tfiles:
		ids += [f"{f[:-3].replace('/', '.')}.{k}" for k in changed_tests(classes(show(repo, c, f)), classes(show(repo, base, f)))]
	say(f"  source changed: {', '.join(sfiles) or '-'}")
	say(f"  tests added/changed: {len(ids)}")
	if not sfiles:
		say("result: OK, no source changed (nothing to check)")
		return 0
	if not ids:
		say("result: OK, no tests: the commit added or changed no test, so nothing was checked")
		return 0
	tmp = Path(tempfile.mkdtemp(prefix="bites-"))  # system temp dir, never inside the repo
	wt = tmp / "wt"
	try:
		git(repo, "worktree", "add", "-q", "--detach", str(wt), c)
		t0 = time.monotonic()
		green = run_tests(wt, ids)
		for f in sfiles:  # the source as it was before the commit
			prev, p = show(repo, base, f), wt / f
			if prev is None:
				p.unlink(missing_ok=True)
			else:
				p.parent.mkdir(parents=True, exist_ok=True)
				p.write_bytes(prev)
		red = run_tests(wt, ids)
		git(wt, "reset", "-q", "--hard", c)
		git(wt, "clean", "-qfdx")
		again = run_tests(wt, ids)
		say(f"  red/green ({time.monotonic() - t0:.1f}s):")
		bad = err = 0
		for i in ids:
			g, r, g2 = green[i], red[i], again[i]
			if g[0] != "pass":
				v, err = f"ERROR: not green on the commit ({g[0]}: {g[1]})", err + 1
			elif g2[0] != "pass":
				v, err = f"ERROR: green once, not on the second run ({g2[0]}: {g2[1]}): flaky or stateful, red means nothing", err + 1
			elif r[0] == "pass":
				v, bad = "DOES NOT BITE: passes without the source change", bad + 1
			elif r[0] == "skip":
				v, err = f"ERROR: skipped without the change ({r[1]})", err + 1
			elif r[0] in ("crash", "timeout"):
				v, err = f"ERROR: {r[0]} without the change ({r[1]})", err + 1
			elif r[0] == "error" and WEAK.search(r[1]):
				v = f"bites (weak: only a missing name: {r[1][:100]})"
			else:
				v = f"bites ({r[0]}: {r[1][:100]})"
			say(f"    {i.split('.', 1)[1]}: {v}")
		code = 1 if bad else 2 if err else 0
		n = len(ids)
		if bad or err:
			say(f"result: {'DOES NOT BITE' if bad else 'ERROR'}: {n - bad - err} of {n} bite, {bad} do not, {err} could not be judged")
		else:
			say(f"result: OK, {n} of {n} changed tests bite")
		if mutate:
			m = _mutate(repo, wt, base, c, sfiles, [i for i in ids if green[i][0] == again[i][0] == "pass"], max_mutants, time_limit, say)
			code = code or m  # red/green's 1 or 2 wins over the mutants' 2 or 3
		return code
	except RuntimeError as e:
		say(f"ERROR: {e}")
		return 2
	finally:
		git(repo, "worktree", "remove", "--force", str(wt), check=False)  # its own entry only: no prune of other checkouts' entries
		shutil.rmtree(tmp, ignore_errors=True)


def _mutate(repo, wt, base, c, sfiles, live, max_mutants, time_limit, say):
	"""Return 0 (every mutant run was killed, or none on the changed lines), 2 (none run: no green test, or the cap hit
	first) or 3 (a mutant survived)."""
	t0 = time.monotonic()
	if not live:
		say("mutants: not run, no green changed test to run them against")
		return 2
	ran = surv = 0
	stopped = ""
	say(f"  mutants on changed lines (max {max_mutants}, {time_limit:.0f}s), against {len(live)} green changed tests:")
	for f in [f for f in sfiles if f.endswith(".py") and (wt / f).exists()]:
		p = wt / f
		raw = p.read_bytes()
		try:
			src = raw.decode("utf-8")
			muts = list(mutants(src, changed_lines(repo, base, c, f)))
		except (UnicodeDecodeError, SyntaxError):
			continue
		for ln, desc, msrc in muts:
			left = time_limit - (time.monotonic() - t0)
			if ran >= max_mutants:
				stopped = f"stopped at --max {max_mutants}"
			elif left <= 0:
				stopped = f"stopped at --time-limit {time_limit:.0f}s"
			if stopped:
				break
			p.write_bytes(msrc.encode("utf-8"))
			try:
				res = run_tests(wt, live, timeout=min(RUN_TIMEOUT, max(left, 1)))
			finally:
				p.write_bytes(raw)
			ran += 1
			if all(v[0] == "pass" for v in res.values()):
				surv += 1
				say(f"    SURVIVED {f}:{ln} {desc} | {src.splitlines()[ln - 1].strip()[:90]}")
		if stopped:
			break
	took = f"{time.monotonic() - t0:.1f}s"
	if not ran and not stopped:
		say(f"mutants: none on the changed lines ({took})")
		return 0
	if not ran:  # never "0 survived": nothing was tried
		say(f"mutants: 0 run, {stopped} ({took})")
		return 2
	say(f"mutants: {ran} run, {surv} survived, {ran - surv} killed{', ' + stopped if stopped else ''} ({took})")
	return 3 if surv else 0


def main(argv=None):
	if hasattr(sys.stdout, "reconfigure"):
		sys.stdout.reconfigure(encoding="utf-8", errors="replace")
	ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
	ap.add_argument("commit", nargs="?", default="HEAD")
	ap.add_argument("--repo", default=".")
	ap.add_argument("--mutate", action="store_true", help="also run mutants on the changed source lines (slow; local only)")
	ap.add_argument("--max", type=int, default=40, help="most mutants to run (default 40)")
	ap.add_argument("--time-limit", type=float, default=600, help="seconds for all mutants (default 600)")
	a = ap.parse_args(argv)
	if not shutil.which("git"):
		print("ERROR: needs the git binary")
		return 2
	return check(a.repo, a.commit, a.mutate, a.max, a.time_limit, lambda s: print(s, flush=True))


if __name__ == "__main__":
	sys.exit(main())
