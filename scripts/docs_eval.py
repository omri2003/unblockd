"""Score the docs a claim sends against the docs workers went on to open (a replay, not a live run).

python scripts/docs_eval.py --dir tickets --truth opened.json [--budget N] [--json]

--truth: {"claims": [{"ticket": "CORE-12", "read": [...], "doc": [...], "bash": [...], "grep": [...]}]}, repo-relative
paths a worker opened between its claim and its complete (Read / read_doc / printed by a shell command / grep only).
How that file is made from transcripts is up to the caller: transcripts are private and stay out of this repo.

For each claim whose ticket still exists, knowledge.context() is run on the board as it is NOW (the code and config being
scored) and compared with what was opened. A path counts only when git tracks it (scratch files are not docs).
- needed: the opened docs, strong = read + doc + bash; weak = grep only (a lookup, maybe of text the worker already had)
- full: sent with its text (or a section of it); listed: named without text (path + outline: one read_doc away), or a file
  in the folder of a skill the context names (descriptors only, UI-77: SKILL.md leads to its own files)
- preloaded: docs the harness already loads for every session (CLAUDE.md's @imports), so a claim needs not resend them
- recall_full = needed covered by full or preloaded; recall_listed adds listed
- chars = inlined_chars; resent = chars of inlined docs that were preloaded anyway (budget spent twice)
It reads the board and never writes it, but claims expire on read: point --dir at a copy."""
import argparse
import contextlib
import io
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def preloaded(root: Path) -> set[str]:
	"""Paths CLAUDE.md pulls into every Claude Code session with @path (one level, as Claude Code reads them)."""
	f = root / "CLAUDE.md"
	if not f.is_file():
		return set()
	out = {"CLAUDE.md"}
	for m in re.finditer(r"(?m)^\s*@(\S+)", f.read_text(encoding="utf-8")):
		if (root / m.group(1)).is_file():
			out.add(Path(m.group(1)).as_posix())
	return out


def tracked(root: Path) -> set[str]:
	r = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, timeout=30, check=True)
	return set(r.stdout.split())


def score(store, claims: list[dict], root: Path, budget: int | None = None) -> dict:
	from unblockd import knowledge as kn
	from unblockd.errors import TicketError
	known, pre = tracked(root), preloaded(root)
	rows, missing = [], 0
	for c in claims:
		try:
			ctx = kn.context(store, c["ticket"], budget=budget)
		except TicketError:
			missing += 1
			continue
		strong = {p for k in ("read", "doc", "bash") for p in c.get(k, []) if p in known}
		weak = {p for p in c.get("grep", []) if p in known} - strong
		full = {d["path"].partition("#")[0] for d in ctx["docs"] if "content" in d}
		listed = {d["path"].partition("#")[0] for d in ctx["docs"]} - full
		skills = [Path(k["path"]).parent.as_posix() + "/" for k in ctx.get("capabilities", {}).get("skills", [])]
		listed |= {p for p in strong | weak if any(p.startswith(s) for s in skills)}  # a skill = its descriptor; SKILL.md names its own files
		resent = sum(len(d["content"]) for d in ctx["docs"] if "content" in d and d["path"].partition("#")[0] in pre)
		rows.append({"ticket": c["ticket"], "strong": sorted(strong), "weak": sorted(weak), "full": sorted(full), "listed": sorted(listed),
		             "chars": ctx["inlined_chars"], "resent": resent,
		             "miss": sorted(strong - full - listed - pre)})
	def recall(kind, have):
		need = sum(len(r[kind]) for r in rows)
		got = sum(len(set(r[kind]) & have(r)) for r in rows)
		return {"needed": need, "covered": got, "recall": round(got / need, 3) if need else None}
	misses = {}
	for r in rows:
		for p in r["miss"]:
			misses[p] = misses.get(p, 0) + 1
	return {
		"claims": len(rows), "tickets_gone": missing, "preloaded": sorted(pre),
		"strong_full": recall("strong", lambda r: set(r["full"]) | pre),
		"strong_listed": recall("strong", lambda r: set(r["full"]) | set(r["listed"]) | pre),
		"weak_full": recall("weak", lambda r: set(r["full"]) | pre),
		"chars_mean": round(sum(r["chars"] for r in rows) / len(rows)) if rows else 0,
		"resent_mean": round(sum(r["resent"] for r in rows) / len(rows)) if rows else 0,
		"top_misses": sorted(misses.items(), key=lambda kv: -kv[1])[:15],
		"rows": rows,
	}


def main(argv=None) -> int:
	ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
	ap.add_argument("--dir", default="tickets")
	ap.add_argument("--truth", required=True)
	ap.add_argument("--budget", type=int)
	ap.add_argument("--json", action="store_true", help="print every row too")
	a = ap.parse_args(argv)
	from unblockd.store import Store
	with contextlib.redirect_stderr(io.StringIO()):
		store = Store(a.dir)
	claims = json.loads(Path(a.truth).read_text(encoding="utf-8"))["claims"]
	out = score(store, claims, ROOT, a.budget)
	if not a.json:
		out.pop("rows")
	sys.stdout.reconfigure(encoding="utf-8")
	print(json.dumps(out, indent=1, ensure_ascii=False))
	return 0


if __name__ == "__main__":
	sys.exit(main())
