"""Warn-only architecture drift checklist: new cross-module edges that no docs/arch Connections line names.

python scripts/arch_drift.py --base origin/main [--head HEAD] [--arch docs/arch] [--path unblockd/store.py ...]
Exit code is always 0, also when unblockd cannot be imported or something unexpected raises (printed as unchecked):
CI shows the checklist in the step summary and a reviewer decides (the note, or nothing).

Between the merge-base of --base and --head, for every changed .py file, both versions are parsed with ast and these are collected:
- sibling modules it imports (`from . import x`, `from .x import a`, `import pkg.x`, also inside functions): symbol `x`, and `x.a`;
- `x.attr` uses through those aliases: symbol `x.attr`;
- `self.backend.<attr>` calls: symbol `<attr>`, kind backend (the connector API).
New = head minus base, so a moved import is not new. A new symbol is a hit when its target module has no note, or when its
name (the part after the last dot) is not in any Connections line of the changing file's note or the target's note, matched
with word boundaries. Files map to notes with the notes' `paths:` globs, the parser and overlap rule the Map uses
(knowledge._scan, store._overlap). An edge where neither side has a note (tests/ importing tests/) is outside the
architecture and dropped. A renamed file is compared with its old path, so its imports are not new. The checklist has one
line per edge (from, to, kind) listing its symbols. Missing git, an unknown base or a parse error is listed as unchecked,
never as a hit; so is a git read that fails (a timeout), and a --arch folder with no note at head.
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
	sys.path.insert(0, str(ROOT))

try:  # a PR that breaks the package import still gets exit 0 and a reason, not a traceback
	from unblockd import knowledge as kn  # noqa: E402  (the Map's note parser)
	from unblockd.store import _overlap  # noqa: E402  (the Map's path rule)
	IMPORT_ERROR = None
except Exception as e:  # noqa: BLE001
	kn = _overlap = None
	IMPORT_ERROR = f"cannot import unblockd ({type(e).__name__}: {e})"

FOOTER = "not seen: importlib / getattr imports"


class GitError(Exception):
	pass


def _git(root: Path, *args: str) -> str:
	try:
		r = subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=root, capture_output=True, text=True,
		                   encoding="utf-8", errors="replace", timeout=20)
	except (OSError, subprocess.TimeoutExpired) as e:
		raise GitError(f"git {args[0]}: {e}") from None
	if r.returncode:
		msg = (r.stderr or r.stdout).strip().splitlines()
		raise GitError(f"git {args[0]}: {msg[-1][:300] if msg else 'exit ' + str(r.returncode)}")
	return r.stdout


def _show(root: Path, rev: str, path: str, tree: set[str] | None = None) -> str:
	"""The file at rev, or "" when it is absent there (not in `tree`, that rev's ls-tree). Any other git failure (a timeout
	included) raises GitError: read as absent, every symbol of the file would look new, or a real one would hide."""
	if tree is not None and path not in tree:
		return ""
	return _git(root, "show", f"{rev}:{path}")


def _module_path(parts: list[str], tree: set[str]) -> str | None:
	"""Dotted parts -> the repo path of that module (x.py or x/__init__.py), or None when it is not a file in the tree."""
	if not parts:
		return None
	for p in ("/".join(parts) + ".py", "/".join(parts) + "/__init__.py"):
		if p in tree:
			return p
	return None


def symbols(src: str, path: str, tree: set[str]) -> set[tuple[str, str, str]]:
	"""{(target path, symbol, kind)} of one file's source. Raises SyntaxError. Sibling = a module of the same top-level package."""
	mod = path[:-3].split("/")
	pkg, top = mod[:-1], mod[0]  # a package's __init__.py: its package is itself, the same slice
	out: set[tuple[str, str, str]] = set()
	alias: dict[str, tuple[str, str]] = {}  # dotted name in this file -> (target path, short module name)

	def sibling(parts: list[str]) -> tuple[str, str] | None:
		p = _module_path(parts, tree)
		if p and len(parts) > 1 and parts[0] == top and p != path:  # the package itself (`import pkg`) is not an edge
			return p, ".".join(parts[1:])
		return None

	tree_ = ast.parse(src or "", filename=path)
	for n in ast.walk(tree_):
		if isinstance(n, ast.Import):
			for a in n.names:
				parts = a.name.split(".")
				if s := sibling(parts):
					out.add((s[0], s[1], "import"))
					alias[a.asname or a.name] = s
		elif isinstance(n, ast.ImportFrom):
			if n.level and n.level - 1 > len(pkg):
				continue  # beyond the top: not this repo's
			base = (pkg[:len(pkg) - n.level + 1] if n.level else []) + (n.module.split(".") if n.module else [])
			if n.module and (s := sibling(base)):  # from .x import a  /  from pkg.x import a
				out.add((s[0], s[1], "import"))
				for a in n.names:
					if sub := sibling(base + [a.name]):  # from pkg.x import submodule
						out.add((sub[0], sub[1], "import"))
						alias[a.asname or a.name] = sub
					elif a.name != "*":
						out.add((s[0], f"{s[1]}.{a.name}", "import"))
				continue
			for a in n.names:  # from . import x  /  from pkg import x
				if s := sibling(base + [a.name]):
					out.add((s[0], s[1], "import"))
					alias[a.asname or a.name] = s
	for n in ast.walk(tree_):
		if not isinstance(n, ast.Attribute):
			continue
		chain, v = [], n.value
		while isinstance(v, ast.Attribute):
			chain.append(v.attr)
			v = v.value
		if not isinstance(v, ast.Name):
			continue
		dotted = ".".join([v.id, *reversed(chain)])
		if dotted in alias:
			p, short = alias[dotted]
			out.add((p, f"{short}.{n.attr}", "import"))
		elif dotted == "self.backend":
			out.add(("backend", n.attr, "backend"))
	return out


def _notes(root: Path, rev: str, arch: str) -> dict[str, dict]:
	"""{note path: {key, paths, connections (the Connections section's text)}} as committed at rev.
	Raises GitError when the folder cannot be listed or a note cannot be read, and when it has no note: with no notes every
	edge is dropped, and the checklist would read as clean."""
	try:
		names = [n for n in _git(root, "ls-tree", "--name-only", f"{rev}:{arch}").split() if n.endswith(".md")]
	except GitError as e:
		raise GitError(f"no notes at {arch} on {rev} ({e})") from None
	if not names:
		raise GitError(f"no notes at {arch} on {rev}")
	keys = {n[:-3] for n in names}
	resolve = lambda raw, wiki: (k if (k := (raw.strip() if wiki else Path(raw).stem)) in keys else None)
	out = {}
	for n in names:
		sc = kn._scan(_show(root, rev, f"{arch}/{n}"), n[:-3], resolve)
		lo, hi = sc["section"] or (0, 0)
		out[f"{arch}/{n}"] = {"key": n[:-3], "paths": sc["paths"], "connections": "".join(sc["parts"][lo:hi])}
	return out


def _covering(path: str, notes: dict) -> list[str]:
	return [n for n, v in notes.items() if any(_overlap(path, g) for g in v["paths"])]


def hits(root, base: str, head: str = "HEAD", arch: str = "docs/arch", paths: list[str] | None = None) -> dict:
	"""{base, edges: every new symbol, hits: the edges no note names, unchecked: [reason]}.
	Each edge: {file, frm, to, symbol, kind: import | backend, note_has_it}."""
	root = Path(root)
	r = {"base": base, "edges": [], "hits": [], "unchecked": []}
	if IMPORT_ERROR:
		r["unchecked"].append(IMPORT_ERROR)
		return r
	try:
		mb = _git(root, "merge-base", base, head).strip()
		changed = []  # [(path at mb, path at head)]: a rename reads its old content from the old path
		for ln in _git(root, "diff", "--name-status", "-M", f"{mb}...{head}", "--", "*.py").splitlines():
			f = ln.split("\t")
			if len(f) >= 2 and not f[0].startswith("D"):
				changed.append((f[1], f[-1]))
		trees = {rev: set(_git(root, "ls-tree", "-r", "--name-only", rev).splitlines()) for rev in (mb, head)}
	except GitError as e:
		r["unchecked"].append(f"{e} (base {base}, head {head})")
		return r
	if paths:
		changed = [c for c in changed if c[1] in paths]
	tree = trees[mb] | trees[head]
	try:
		notes = _notes(root, head, arch)
	except GitError as e:
		r["unchecked"].append(str(e))
		return r
	name = lambda p, cov: notes[cov[0]]["key"] if cov else Path(p).stem
	for was, p in changed:
		try:
			old = symbols(_show(root, mb, was, trees[mb]), p, tree)  # parsed as p: relative imports resolve from where it lives now
			new = symbols(_show(root, head, p, trees[head]), p, tree)
		except GitError as e:
			r["unchecked"].append(f"{p}: cannot read ({e})")
			continue
		except (SyntaxError, ValueError) as e:
			r["unchecked"].append(f"{p}: cannot parse ({e})")
			continue
		frm = _covering(p, notes)
		for target, sym, kind in sorted(new - old):
			to = _covering(target, notes) if kind == "import" else []
			if not frm and not to:
				continue  # no note on either side (tests importing tests): outside the architecture, not drift
			word = re.compile(rf"\b{re.escape(sym.rsplit('.', 1)[-1])}\b")
			has = any(word.search(notes[n]["connections"]) for n in dict.fromkeys(frm + to))
			if kind == "import" and not to:
				has = False
			e = {"file": p, "frm": name(p, frm), "to": name(target, to) if kind == "import" else "backend", "symbol": sym, "kind": kind,
			     "note_has_it": has, "target": target, "notes": list(dict.fromkeys(frm + to)), "to_notes": to}
			r["edges"].append(e)
			if not has:
				r["hits"].append(e)
	return r


def line(h: dict) -> str:
	"""One checklist line, e.g. `store -> media: new media.resolve in unblockd/store.py; media.py has no note`."""
	head = f"{h['frm']} -> {h['to']}: new {h['symbol']} in {h['file']}"
	if h["kind"] == "import" and not h["to_notes"]:
		return f"{head}; {Path(h['target']).name} has no note"
	return f"{head}: not named in {' or '.join(h['notes']) or 'any note'} Connections"


def grouped(hs: list[dict]) -> list[dict]:
	"""One entry per edge (frm, to, kind), its symbols and files joined: Connections lines name contracts, not each function."""
	out: dict[tuple, dict] = {}
	for h in hs:
		g = out.get(k := (h["frm"], h["to"], h["kind"]))
		if g is None:
			out[k] = g = {**h, "symbols": [], "files": [], "notes": [], "to_notes": list(h["to_notes"])}
		for key, v in (("symbols", [h["symbol"]]), ("files", [h["file"]]), ("notes", h["notes"])):
			g[key] += [x for x in v if x not in g[key]]
	for g in out.values():
		g["symbol"], g["file"] = ", ".join(g["symbols"]), ", ".join(g["files"])
	return list(out.values())


def main(argv: list[str] | None = None) -> int:
	ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
	ap.add_argument("--base", required=True, help="the PR's base, e.g. origin/main")
	ap.add_argument("--head", default="HEAD")
	ap.add_argument("--arch", default="docs/arch", help="the architecture folder (config `architecture`)")
	ap.add_argument("--path", action="append", help="only these changed files (repeatable)")
	ap.add_argument("--root", default=".", help="the repository")
	try:
		a = ap.parse_args(argv)
	except SystemExit:
		return 0  # warn-only: a bad call never fails the job
	try:
		r = hits(a.root, a.base, a.head, a.arch, a.path)
		gs = grouped(r["hits"])
		print(f"Architecture drift checklist (base {a.base}): {len(gs)} new edge(s) with no Connections line\n")
		for g in gs:
			print(f"- [ ] {line(g)}")
		for u in r["unchecked"]:
			print(f"- unchecked: {u}")
	except Exception as e:  # noqa: BLE001  warn-only: never a traceback and exit 1
		print(f"- unchecked: {type(e).__name__}: {e}")
	print(f"\n{FOOTER}")
	return 0


if __name__ == "__main__":
	sys.exit(main())
