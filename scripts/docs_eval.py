"""Score the docs a claim sends against the docs workers went on to open (a replay, not a live run).

python scripts/docs_eval.py --dir tickets --truth opened.json [--budget N] [--seed N] [--board-repo PATH] [--json]

--truth: {"claims": [{"ticket": "CORE-12", "ts": "<claim time, ISO>", "ended_by": "complete/release" | "next claim" | ...,
"needs": [{"path": "docs/reference.md", "how": "read", "kind": "edit", "sections": ["api"]}]}]}. Repo-relative paths a
worker opened between its claim and its complete; how = read | doc | bash | written | grep (grep = searched only: weak);
kind = edit (the ticket's own commits changed the doc) or consult; sections = heading slugs of a big doc that the worker
edited (the leaf heading over each diff hunk) or read (line ranges, grep hits). The older shape {"read": [...], "doc": [...],
"bash": [...], "grep": [...]} still loads (every need = consult). How the file is made from transcripts is up to the
caller: transcripts are private and stay out of this repo.

For each claim whose ticket still exists, knowledge.context() is run on the board as it is NOW (the code and config being
scored; --board-repo: the board as it was at the claim's `ts`, from that board repo's git history) and compared with what
was opened. A path counts only when git tracks it (scratch files are not docs).
- full: sent with its text (or a section of it), or preloaded: CLAUDE.md and its @imports (4 hops, as Claude Code loads them)
- listed: + named without text (path + outline: one read_doc away), or a file in the folder of a skill the context names
  (descriptors only, UI-77: SKILL.md leads to its own files)
- indexed: + named by a preloaded file (a path, or a `<name>` template such as docs/arch/<component>.md)
Each is reported for consult and edit needs, for every claim and without windows that ended at the next claim (an
orchestrator claiming several tickets: its window holds other tickets' reads).
- sections: needs with section truth; hit = a path#heading entry whose section holds a truth heading (full = with text,
  listed = any); random = the same number of headings drawn at random (seeded), the score a blind pick gets.
- cost: chars = inlined_chars, mean over every claim (zero-need ones included); per_covered_need = all chars / strong needs
  the context itself added in full (sent, not preloaded); resent = chars of inlined docs that were preloaded anyway (budget spent twice).
Read the numbers as a replay: opened is not needed (a worker opens what it guesses may help, and skips what it already
knows), so a gain from inlining more is an upper bound. It reads the board and never writes it, but claims expire on
read: point --dir at a copy."""
import argparse
import contextlib
import io
import json
import posixpath
import random
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STRONG = ("read", "doc", "bash", "written")
LEVELS = ("full", "listed", "indexed")
IMPORT = re.compile(r"(?<![\w`])@([\w.~/-]*\w)")
NAMED = re.compile(r"[\w.<>/-]+\.(?:md|txt)\b")


def preloaded(root: Path, hops: int = 4) -> dict[str, str]:
	"""{path: text} Claude Code loads into every session: CLAUDE.md and its @path imports, followed up to `hops` deep."""
	out, todo = {}, [("CLAUDE.md", 0)]
	while todo:
		rel, depth = todo.pop()
		f = root / rel
		if rel in out or not f.is_file():
			continue
		out[rel] = f.read_text(encoding="utf-8")
		if depth < hops:
			for m in IMPORT.finditer(re.sub(r"`[^`\n]*`", "", out[rel])):
				p = posixpath.normpath(posixpath.join(posixpath.dirname(rel), m.group(1)))
				if not p.startswith("..") and (root / p).is_file():
					todo.append((p, depth + 1))
	return out


def indexed(pre: dict[str, str], known: set[str]) -> set[str]:
	"""Tracked docs a preloaded file names: a repo path (from the root or its own folder), or a <name> template."""
	out = set()
	for rel, text in pre.items():
		for tok in set(NAMED.findall(text)):
			if "<" in tok:
				rx = re.compile("".join("[^/]+" if part.startswith("<") else re.escape(part) for part in re.split(r"(<[^>/]*>)", tok)) + "$")
				out |= {k for k in known if rx.match(k)}
				continue
			for p in (tok.removeprefix("./"), posixpath.normpath(posixpath.join(posixpath.dirname(rel), tok))):
				if p in known:
					out.add(p)
	return out - set(pre)


def tracked(root: Path) -> set[str]:
	r = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, timeout=30, check=True)
	return set(r.stdout.split())


def needs_of(c: dict) -> list[dict]:
	"""The claim's needs; the older {read, doc, bash, grep} shape becomes consult needs, strongest `how` first."""
	if "needs" in c:
		return c["needs"]
	out, seen = [], set()
	for how in ("read", "doc", "bash", "grep"):
		for p in c.get(how, []):
			if p not in seen:
				seen.add(p)
				out.append({"path": p, "how": how, "kind": "consult"})
	return out


class Sections:
	"""Heading spans of the current docs, so a path#heading entry can be scored against truth heading slugs."""

	def __init__(self, root: Path):
		self.root, self.cache = root, {}

	def doc(self, path: str):
		"""(text, [(first line, end line, slug)] of ## and deeper headings, {slug: first line})."""
		if path not in self.cache:
			from unblockd import knowledge as kn
			f = self.root / path
			text = f.read_text(encoding="utf-8") if f.is_file() else ""
			hs, n = kn._headings(text), len(text.splitlines())
			spans = [(i, next((j for j, l2, _ in hs if j > i and l2 <= lv), n), kn._slug(t)) for i, lv, t in hs if lv >= 2]
			first = {}
			for i, _, s in spans:
				first.setdefault(s, i)
			self.cache[path] = (text, spans, first)
		return self.cache[path]

	def lines(self, path: str, slugs) -> set[int]:
		return {self.doc(path)[2][s] for s in slugs if s in self.doc(path)[2]}

	def span(self, path: str, anchor: str):
		from unblockd import knowledge as kn
		from unblockd.errors import TicketError
		try:
			a, b, _ = kn._span(self.doc(path)[0], anchor, path)
			return a, b
		except TicketError:
			return None


def score(store, claims: list[dict], root: Path, budget: int | None = None, seed: int = 0, draws: int = 200, store_for=None) -> dict:
	"""store_for(claim) -> the store to replay that claim on (default: `store`, the board as it is now)."""
	from unblockd import knowledge as kn
	from unblockd.errors import TicketError
	known, pre_text = tracked(root), preloaded(root)
	pre = set(pre_text)
	idx = indexed(pre_text, known)
	sec = Sections(root)
	rnd = random.Random(seed)
	rows, missing = [], 0
	for c in claims:
		try:
			ctx = kn.context(store_for(c) if store_for else store, c["ticket"], budget=budget)
		except TicketError:
			missing += 1
			continue
		full = {d["path"].partition("#")[0] for d in ctx["docs"] if "content" in d}
		listed = {d["path"].partition("#")[0] for d in ctx["docs"]} - full
		skills = [Path(k["path"]).parent.as_posix() + "/" for k in ctx.get("capabilities", {}).get("skills", [])]
		needs = []
		for n in needs_of(c):
			p = n["path"]
			if p not in known:
				continue
			got = ("full" if p in full or p in pre else "listed" if p in listed or any(p.startswith(s) for s in skills)
			       else "indexed" if p in idx else "miss")
			need = {"path": p, "kind": n.get("kind", "consult"), "how": n.get("how", "read"), "got": got, "added": p in full and p not in pre}
			if n.get("sections") and (truth := sec.lines(p, n["sections"])):
				need["section"] = _section_score(ctx, p, truth, sec, rnd, draws)
			needs.append(need)
		resent = sum(len(d["content"]) for d in ctx["docs"] if "content" in d and d["path"].partition("#")[0] in pre)
		rows.append({"ticket": c["ticket"], "ended_by": c.get("ended_by", ""), "chars": ctx["inlined_chars"], "resent": resent, "needs": needs})
	misses = {}
	for r in rows:
		for n in r["needs"]:
			if n["how"] in STRONG and n["got"] in ("indexed", "miss"):
				misses.setdefault(n["path"], {"edit": 0, "consult": 0})[n["kind"]] += 1
	return {
		"claims": len(rows), "tickets_gone": missing,
		"windows": {k: sum(r["ended_by"] == k for r in rows) for k in sorted({r["ended_by"] for r in rows})},
		"preloaded": sorted(pre), "indexed_docs": len(idx),
		"recall": {"all": _recall(rows), "without_next_claim": _recall([r for r in rows if r["ended_by"] != "next claim"])},
		"sections": _sections([n for r in rows for n in r["needs"] if "section" in n], seed, draws),
		"cost": _cost(rows),
		"top_misses": dict(sorted(misses.items(), key=lambda kv: -sum(kv[1].values()))[:15]),
		"rows": rows,
	}


def _section_score(ctx, path, truth: set[int], sec: Sections, rnd: random.Random, draws: int) -> dict:
	"""How the context's path#heading entries for `path` cover the truth heading lines, and what as many random headings get."""
	inside = lambda ab: ab is not None and any(ab[0] <= t < ab[1] for t in truth)
	entries = [d for d in ctx["docs"] if d["path"].partition("#")[0] == path and "#" in d["path"]]
	spans = [(sec.span(path, d["path"].partition("#")[2]), "content" in d) for d in entries]
	out = {"whole": any(d["path"] == path and "content" in d for d in ctx["docs"]), "entries": len(entries),
	       "full": any(inside(ab) and has for ab, has in spans), "listed": any(inside(ab) for ab, _ in spans)}
	whole = next((d for d in ctx["docs"] if d["path"] == path), None)
	if whole and "outline" in whole:  # listed with its outline: the worker can pick the heading itself
		from unblockd import knowledge as kn
		heads = {kn._slug(h.lstrip("#").strip()) for h in whole["outline"]}
		out["outline"] = any(inside((a, b)) for a, b, s in sec.doc(path)[1] if s in heads)
	pool = sec.doc(path)[1]
	if entries and pool:
		k = min(len(entries), len(pool))
		out["random"] = sum(any(inside((a, b)) for a, b, _ in rnd.sample(pool, k)) for _ in range(draws)) / draws
	return out


def _recall(rows) -> dict:
	out = {}
	for cls, keep in (("consult", lambda n: n["how"] in STRONG and n["kind"] == "consult"),
	                  ("edit", lambda n: n["how"] in STRONG and n["kind"] == "edit"),
	                  ("grep_only", lambda n: n["how"] not in STRONG)):
		ns = [n for r in rows for n in r["needs"] if keep(n)]
		got = {lv: sum(n["got"] in LEVELS[:i + 1] for n in ns) for i, lv in enumerate(LEVELS)}
		out[cls] = {"needed": len(ns), **got, "recall": {lv: round(v / len(ns), 3) if ns else None for lv, v in got.items()}}
	return out


def _sections(ns, seed, draws) -> dict:
	out = {"seed": seed, "draws": draws}
	for cls in ("consult", "edit"):
		xs = [n["section"] for n in ns if n["kind"] == cls]
		picked = [x for x in xs if x["entries"]]
		out[cls] = {"needs_with_truth": len(xs), "doc_sent_whole": sum(x["whole"] for x in xs),
		            "outline_holds_it": sum(x.get("outline", False) for x in xs),
		            "with_section_entries": len(picked), "hit_full": sum(x["full"] for x in picked),
		            "hit_listed": sum(x["listed"] for x in picked),
		            "random_hit": round(sum(x.get("random", 0) for x in picked), 2)}
	return out


def _cost(rows) -> dict:
	chars = sum(r["chars"] for r in rows)
	sent = sum(1 for r in rows for n in r["needs"] if n["how"] in STRONG and n["added"])
	return {"chars_mean": round(chars / len(rows)) if rows else 0,
	        "zero_need_claims": sum(not any(n["how"] in STRONG for n in r["needs"]) for r in rows),
	        "chars_per_covered_need": round(chars / sent) if sent else None,
	        "resent_mean": round(sum(r["resent"] for r in rows) / len(rows)) if rows else 0}


def boards_at(board_repo: Path, current, tmp: Path):
	"""store_for(claim): the board at the last commit of `board_repo` before the claim's ts (repo docs still as they are now);
	the current board when the claim has no ts or that board lacks the ticket. Counts in store_for.stats."""
	from unblockd import store as store_mod
	from unblockd.store import Store
	stores, stats = {}, {"at_claim": 0, "fallback_now": 0}

	def store_for(c):
		ts = c.get("ts")
		rev = subprocess.run(["git", "rev-list", "-1", f"--before={ts}", "HEAD"], cwd=board_repo, capture_output=True,
		                     text=True, check=True).stdout.strip() if ts else ""
		if not rev:
			stats["fallback_now"] += 1
			return current
		if rev not in stores:
			d = tmp / rev / "tickets"
			d.mkdir(parents=True)
			tar = subprocess.run(["git", "archive", "--format=tar", rev], cwd=board_repo, capture_output=True, check=True).stdout
			with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
				tf.extractall(d, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
			check = store_mod._check_caps  # the snapshot's skill paths are checked against the repo, not the temp folder
			store_mod._check_caps = lambda cfg, _dir: check(cfg, ROOT / "tickets")
			try:
				with contextlib.redirect_stderr(io.StringIO()):
					s = Store(d)
			finally:
				store_mod._check_caps = check
			s.backend.project_root = lambda: ROOT  # only the board goes back in time
			stores[rev] = s
		s = stores[rev]
		if not (Path(s.backend.dir) / f"{c['ticket']}.json").is_file():
			stats["fallback_now"] += 1
			return current
		stats["at_claim"] += 1
		return s
	store_for.stats = stats
	return store_for


def main(argv=None) -> int:
	ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
	ap.add_argument("--dir", default="tickets")
	ap.add_argument("--truth", required=True)
	ap.add_argument("--budget", type=int)
	ap.add_argument("--seed", type=int, default=0, help="seed of the random-section control")
	ap.add_argument("--board-repo", help="replay each claim on the board as it was at its ts (this git repo's history)")
	ap.add_argument("--json", action="store_true", help="print every row too")
	a = ap.parse_args(argv)
	from unblockd.store import Store
	with contextlib.redirect_stderr(io.StringIO()):
		store = Store(a.dir)
	truth = json.loads(Path(a.truth).read_text(encoding="utf-8"))
	claims = truth["claims"]
	with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
		store_for = boards_at(Path(a.board_repo), store, Path(tmp)) if a.board_repo else None
		with contextlib.redirect_stderr(io.StringIO()):
			out = score(store, claims, ROOT, a.budget, a.seed, store_for=store_for)
		if store_for:
			out["board"] = store_for.stats
	if truth.get("meta"):  # the truth builder's own counts (dropped paths, resolved sections), passed through
		out["truth_meta"] = truth["meta"]
	if not a.json:
		out.pop("rows")
	sys.stdout.reconfigure(encoding="utf-8")
	print(re.sub(r"[{\[][^{}\[\]]*[}\]]", lambda m: re.sub(r"\s*\n\s*", " ", m.group(0)), json.dumps(out, indent=1, ensure_ascii=False)))
	return 0


if __name__ == "__main__":
	sys.exit(main())
