"""Score the docs a claim sends against the docs workers went on to open (a replay, not a live run).

python scripts/docs_eval.py --dir tickets --truth opened.json [--repo PATH] [--budget N] [--seed N] [--board-repo PATH] [--json]

--truth: {"claims": [{"ticket": "CORE-12", "ts": "<claim time, ISO>", "ended_by": "complete/release" | "next claim" | ...,
"needs": [{"path": "docs/reference.md", "how": "read", "kind": "edit", "sections": ["api"]}]}]}. Repo-relative paths a
worker opened between its claim and its complete; how = read | doc | bash | written | grep (grep = searched only: weak);
kind = edit (the ticket's own commits changed the doc) or consult; sections = heading slugs of a big doc that the worker
edited (the leaf heading over each diff hunk) or read (line ranges, grep hits). The older shape {"read": [...], "doc": [...],
"bash": [...], "grep": [...]} still loads (every need = consult). How the file is made from transcripts is up to the
caller: transcripts are private and stay out of this repo.

--dir is copied to a temp folder outside any git checkout and replayed there (claims expire on read, and a board inside a
linked git worktree shares the main checkout's runtime folder: a replay in place could write the real board's claims);
repo docs are read from --repo (default: this repo; a --dir outside it is refused unless --repo names the repo it belongs to).
For each claim whose ticket still exists, knowledge.context() is run on the board
as it is NOW (the code and config being scored; --board-repo: the board as it was at the claim's `ts`, from that board
repo's git history, rows tagged board: at_claim | now; a historic config today's rules refuse is replayed "now" and counted
in board.config_refused) and compared with what was opened. A path counts only when git
tracks it (scratch files are not docs; needs_untracked counts the ones dropped).
- full: sent whole with its text, or a section of it holding a truth section, or preloaded: CLAUDE.md, CLAUDE.local.md,
  .claude/CLAUDE.md and their @imports (4 hops, outside code, as Claude Code loads them)
- partial: + a section of it sent with text, not known to hold what was needed (no section truth, or a miss)
- listed: + named without text (path + outline: one read_doc away), or a file in the folder of a skill the context names
  (descriptors only, UI-77: SKILL.md leads to its own files), or an `update` entry (AI-101; its anchors are section entries) or an `update_hubs` one (AI-106)
- indexed: + named by a preloaded file (a path, or a `<name>` template such as docs/arch/<component>.md)
Each is reported for consult and edit needs (strong: read, doc, bash, written) and grep-only ones, for every claim, without
windows that ended at the next claim (an orchestrator claiming several tickets: its window holds other tickets' reads) and,
with --board-repo, for the claims replayed on the board as it was; ci95 = ticket-clustered bootstrap (seeded).
- sections: needs with section truth, in the same classes; hit = a path#heading entry whose section holds a truth heading
  (full = with text, listed = any); random = as many headings drawn at random (seeded), random_chars = random headings up
  to the same total chars: the score a blind pick gets.
- cost: chars = inlined_chars, mean over every claim (zero-need ones included); update_chars_mean = the JSON of `update` + `update_hubs`
  pointers (no text, so outside inlined_chars); preloaded_chars = what the harness loads
  every session (HTML comments stripped, as Claude Code does), so chars_mean_incl_preloaded shows that moving text into a
  preloaded file is not free; per_covered_need = all chars / strong needs the context itself added in full (not
  preloaded); resent = chars of inlined docs that were preloaded anyway (budget spent twice).
Read the numbers as a replay: opened is not needed (a worker opens what it guesses may help, and skips what it already
knows), so a gain from inlining more is an upper bound."""
import argparse
import contextlib
import io
import json
import posixpath
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STRONG = ("read", "doc", "bash", "written")
LEVELS = ("full", "partial", "listed", "indexed")
CLASSES = {"consult": lambda n: n["how"] in STRONG and n["kind"] == "consult",
           "edit": lambda n: n["how"] in STRONG and n["kind"] == "edit",
           "grep_only": lambda n: n["how"] not in STRONG}
IMPORT = re.compile(r"(?<![\w`])@([\w.~/-]*\w)")
NAMED = re.compile(r"[\w.<>/-]+\.(?:md|txt)\b")
FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^[ ]{0,3}\1[^\n]*$|\Z)", re.M | re.S)
COMMENT = re.compile(r"^[ \t]*<!--.*?-->[ \t]*(?:\n|\Z)", re.M | re.S)
HOPS = 4  # "a maximum depth of four hops" (code.claude.com/docs/en/memory, 2026-12)
BOOT = 1000


def preloaded(root: Path, hops: int = HOPS) -> dict[str, str]:
	"""{path: text} Claude Code loads into every session: CLAUDE.md, .claude/CLAUDE.md, CLAUDE.local.md and their @path
	imports (relative to the importing file, not inside code spans or fenced blocks), breadth first up to `hops` deep.
	Block-level HTML comments are stripped from the text, as Claude Code does before injecting it."""
	out, todo = {}, [(r, 0) for r in ("CLAUDE.md", ".claude/CLAUDE.md", "CLAUDE.local.md")]
	while todo:  # a FIFO: a file reached at two depths is followed from the shallowest
		rel, depth = todo.pop(0)
		f = root / rel
		if rel in out or not f.is_file():
			continue
		out[rel] = COMMENT.sub("", f.read_text(encoding="utf-8"))
		if depth < hops:
			for m in IMPORT.finditer(re.sub(r"`[^`\n]*`", "", FENCE.sub("", out[rel]))):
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
	"""Repo-relative paths git tracks. -z: NUL-separated and unquoted, so a path with a space or a non-ASCII name stays whole."""
	r = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=30, check=True)
	return {p for p in r.stdout.split("\0") if p}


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
		"""(text, [(first line, end line, slug)] of ## and deeper headings, {slug: [first lines]}, char offset of each line)."""
		if path not in self.cache:
			from unblockd import knowledge as kn
			f = self.root / path
			text = f.read_text(encoding="utf-8") if f.is_file() else ""
			hs, lines = kn._headings(text), text.splitlines(keepends=True)
			n = len(lines)
			spans = [(i, next((j for j, l2, _ in hs if j > i and l2 <= lv), n), kn._slug(t)) for i, lv, t in hs if lv >= 2]
			first = {}
			for i, _, s in spans:
				first.setdefault(s, []).append(i)
			off = [0]
			for ln in lines:
				off.append(off[-1] + len(ln))
			self.cache[path] = (text, spans, first, off)
		return self.cache[path]

	def lines(self, path: str, slugs) -> set[int]:
		"""First lines of the truth headings; a slug two headings share counts at both (the truth can't tell them apart)."""
		return {i for s in slugs for i in self.doc(path)[2].get(s, [])}

	def chars(self, path: str, ab) -> int:
		off = self.doc(path)[3]
		return off[ab[1]] - off[ab[0]]

	def span(self, path: str, anchor: str):
		"""(first line, end line) of the section context() would cut for path#anchor; None = no such heading now."""
		from unblockd import knowledge as kn
		from unblockd.errors import TicketError
		try:
			a, b, _ = kn._span(self.doc(path)[0], anchor, path)
			return a, b
		except TicketError:
			return None


def score(store, claims: list[dict], root: Path, budget: int | None = None, seed: int = 0, draws: int = 200, store_for=None) -> dict:
	"""store_for(claim) -> (the store to replay that claim on, its board tag); default (`store`, "now")."""
	from unblockd import knowledge as kn
	from unblockd.errors import TicketError
	known, pre_text = tracked(root), preloaded(root)
	pre = set(pre_text)
	idx = indexed(pre_text, known)
	sec = Sections(root)
	rnd = random.Random(seed)
	rows, missing, untracked = [], 0, {"strong": 0, "grep_only": 0}
	for c in claims:
		st, board = store_for(c) if store_for else (store, "now")
		try:
			ctx = kn.context(st, c["ticket"], budget=budget)
		except TicketError:
			missing += 1
			continue
		whole = {d["path"] for d in ctx["docs"] if "content" in d and "#" not in d["path"]}
		part = {d["path"].partition("#")[0] for d in ctx["docs"] if "content" in d and "#" in d["path"]}
		named = {d["path"].partition("#")[0] for d in ctx["docs"]} | {u["path"] for u in ctx.get("update", []) + ctx.get("update_hubs", [])}  # update (AI-101) and its hubs (AI-106): named, no text
		skills = [Path(k["path"]).parent.as_posix() + "/" for k in ctx.get("capabilities", {}).get("skills", [])]
		needs = []
		for n in needs_of(c):
			p = n["path"]
			if p not in known:
				untracked["strong" if n.get("how", "read") in STRONG else "grep_only"] += 1
				continue
			need = {"path": p, "kind": n.get("kind", "consult"), "how": n.get("how", "read")}
			if n.get("sections") and (truth := sec.lines(p, n["sections"])):
				need["section"] = _section_score(ctx, p, truth, sec, rnd, draws)
			hit = need.get("section", {}).get("full", False)
			need["got"] = ("full" if p in pre or p in whole or hit else "partial" if p in part
			               else "listed" if p in named or any(p.startswith(s) for s in skills) else "indexed" if p in idx else "miss")
			need["added"] = need["got"] == "full" and p not in pre
			needs.append(need)
		resent = sum(len(d["content"]) for d in ctx["docs"] if "content" in d and d["path"].partition("#")[0] in pre)
		rows.append({"ticket": c["ticket"], "ended_by": c.get("ended_by", ""), "board": board, "chars": ctx["inlined_chars"],
		             "update_chars": len(json.dumps(ctx.get("update", []) + ctx.get("update_hubs", []))) if ctx.get("update") or ctx.get("update_hubs") else 0, "resent": resent, "needs": needs})
	misses = {}
	for r in rows:
		for n in r["needs"]:
			if n["how"] in STRONG and n["got"] in ("indexed", "miss"):
				misses.setdefault(n["path"], {"edit": 0, "consult": 0})[n["kind"]] += 1
	recall = {"all": _recall(rows, seed), "without_next_claim": _recall([r for r in rows if r["ended_by"] != "next claim"], seed)}
	if store_for:
		recall["at_claim"] = _recall([r for r in rows if r["board"] == "at_claim"], seed)
	return {
		"claims": len(rows), "tickets_gone": missing, "needs_untracked": untracked,
		"windows": {k: sum(r["ended_by"] == k for r in rows) for k in sorted({r["ended_by"] for r in rows})},
		"preloaded": sorted(pre), "indexed_docs": len(idx),
		"recall": recall,
		"sections": _sections([n for r in rows for n in r["needs"] if "section" in n], seed, draws),
		"cost": _cost(rows, sum(map(len, pre_text.values()))),
		"top_misses": dict(sorted(misses.items(), key=lambda kv: -sum(kv[1].values()))[:15]),
		"rows": rows,
	}


def _section_score(ctx, path, truth: set[int], sec: Sections, rnd: random.Random, draws: int) -> dict:
	"""How the context's path#heading entries for `path` cover the truth heading lines, and what random headings get: as many
	headings (random), and headings up to the same total chars (random_chars, at least one)."""
	inside = lambda ab: ab is not None and any(ab[0] <= t < ab[1] for t in truth)
	entries = [d for d in ctx["docs"] if d["path"].partition("#")[0] == path and "#" in d["path"]]
	entries += [{"path": a} for u in ctx.get("update", []) if u["path"] == path for a in u.get("sections", [])]  # anchors, no text (AI-101)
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
		target = sum(sec.chars(path, ab) for ab, _ in spans if ab is not None)
		if target:
			hits = 0
			for _ in range(draws):
				got, total = [], 0
				for a, b, _ in rnd.sample(pool, len(pool)):
					size = sec.chars(path, (a, b))
					if not got or total + size <= target:
						got.append((a, b))
						total += size
				hits += any(inside(ab) for ab in got)
			out["random_chars"] = hits / draws
	return out


def _recall(rows, seed: int = 0, boot: int = BOOT) -> dict:
	"""Recall per class and level, with a 95% bootstrap interval that resamples tickets (a ticket's claims and needs move
	together: they are not independent draws)."""
	out, rnd = {}, random.Random(seed)
	tickets = sorted({r["ticket"] for r in rows})
	picks = [[rnd.randrange(len(tickets)) for _ in tickets] for _ in range(boot)] if tickets else []
	for cls, keep in CLASSES.items():
		ns = [(r["ticket"], n) for r in rows for n in r["needs"] if keep(n)]
		got = {lv: sum(n["got"] in LEVELS[:i + 1] for _, n in ns) for i, lv in enumerate(LEVELS)}
		per = {t: [0] * (len(LEVELS) + 1) for t in tickets}  # per ticket: needed, then hits per level
		for t, n in ns:
			per[t][0] += 1
			for i in range(len(LEVELS)):
				per[t][i + 1] += n["got"] in LEVELS[:i + 1]
		ci = {lv: [] for lv in LEVELS}
		for pick in picks:
			tot = [sum(per[tickets[j]][i] for j in pick) for i in range(len(LEVELS) + 1)]
			if tot[0]:
				for i, lv in enumerate(LEVELS):
					ci[lv].append(tot[i + 1] / tot[0])
		ci95 = {lv: [round(_q(sorted(v), 0.025), 3), round(_q(sorted(v), 0.975), 3)] if v else None for lv, v in ci.items()}
		out[cls] = {"needed": len(ns), "tickets": len({t for t, _ in ns}), **got,
		            "recall": {lv: round(v / len(ns), 3) if ns else None for lv, v in got.items()}, "ci95": ci95}
	return out


def _q(xs: list[float], q: float) -> float:
	"""Quantile with linear interpolation (numpy's default)."""
	k = (len(xs) - 1) * q
	lo = int(k)
	return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (k - lo)


def _sections(ns, seed, draws) -> dict:
	out = {"seed": seed, "draws": draws}
	for cls, keep in CLASSES.items():
		xs = [n["section"] for n in ns if keep(n)]
		picked = [x for x in xs if x["entries"]]
		out[cls] = {"needs_with_truth": len(xs), "doc_sent_whole": sum(x["whole"] for x in xs),
		            "outline_holds_it": sum(x.get("outline", False) for x in xs),
		            "with_section_entries": len(picked), "hit_full": sum(x["full"] for x in picked),
		            "hit_listed": sum(x["listed"] for x in picked),
		            "random_hit": round(sum(x.get("random", 0) for x in picked), 2),
		            "random_chars_hit": round(sum(x.get("random_chars", 0) for x in picked), 2)}
	return out


def _cost(rows, preloaded_chars: int) -> dict:
	chars = sum(r["chars"] for r in rows)
	sent = sum(1 for r in rows for n in r["needs"] if n["how"] in STRONG and n["added"])
	mean = round(chars / len(rows)) if rows else 0
	return {"chars_mean": mean, "update_chars_mean": round(sum(r.get("update_chars", 0) for r in rows) / len(rows)) if rows else 0,
	        "preloaded_chars": preloaded_chars, "chars_mean_incl_preloaded": mean + preloaded_chars,
	        "zero_need_claims": sum(not any(n["how"] in STRONG for n in r["needs"]) for r in rows),
	        "chars_per_covered_need": round(chars / sent) if sent else None,
	        "resent_mean": round(sum(r["resent"] for r in rows) / len(rows)) if rows else 0}


def open_board(d: Path, root: Path = ROOT, name: str | None = None):
	"""A Store on the board folder `d` (a copy: open_copy, or a snapshot), reading repo docs from `root`; `name` = the board
	folder's path in that repo, POSIX, nested or not (default d's own name), so skill paths are checked against <root>/<name>. Refuses a folder
	whose runtime state lives elsewhere (inside a linked git worktree it is the main checkout's: a replay there would sweep
	and write the real board's claims)."""
	from unblockd import store as store_mod
	from unblockd.files import FileBackend
	from unblockd.store import Store

	class Backend(FileBackend):
		def project_root(self) -> Path:  # the copy's parent is a temp folder: the docs are the repo's
			return root

	b = Backend(d)
	if not Path(b.rt).resolve().is_relative_to(Path(d).resolve()):
		raise SystemExit(f"docs_eval: {d} keeps its runtime state in {b.rt} (a linked git worktree shares the main checkout's): "
		                 "replay a copy outside any git checkout (open_copy)")
	check = store_mod._check_caps  # the board's skill paths are checked against the repo, not the temp folder
	store_mod._check_caps = lambda cfg, _dir: check(cfg, root / (name or Path(d).name))
	try:
		with contextlib.redirect_stderr(io.StringIO()):
			return Store(backend=b)
	finally:
		store_mod._check_caps = check


def open_copy(src: Path, tmp: Path, root: Path = ROOT, name: str | None = None):
	"""Copy the board folder `src` to <tmp>/<name> (its path in `root`, e.g. example/tickets; default its own name; no .git,
	no runtime state) and open it there: open_board."""
	name = name or Path(src).resolve().name
	d = Path(tmp) / name
	shutil.copytree(src, d, ignore=shutil.ignore_patterns(".git", ".unblockd"))
	return open_board(d, root, name)


def boards_at(board_repo: Path, current, tmp: Path, root: Path = ROOT, name: str = "tickets"):
	"""store_for(claim) -> (store, tag): the board at the last commit of `board_repo` before the claim's ts (repo docs still
	as they are now), "at_claim"; the current board, "now", when the claim has no ts or that board lacks the ticket
	(fallback_now), or when today's rules refuse that commit's config (config_refused: an old board may hold a setting a
	later release tightened; one bad commit must not end the whole replay). `name` = the board folder's path in `root`
	(POSIX, e.g. example/tickets). Counts in store_for.stats: at_claim, fallback_now, and config_refused = claims replayed
	"now" because their commit's config is refused (each such claim counts, not each commit)."""
	from unblockd.errors import TicketError
	stores, stats = {}, {"at_claim": 0, "fallback_now": 0, "config_refused": 0}

	def store_for(c):
		ts = c.get("ts")
		rev = subprocess.run(["git", "rev-list", "-1", f"--before={ts}", "HEAD"], cwd=board_repo, capture_output=True,
		                     text=True, check=True).stdout.strip() if ts else ""
		if not rev:
			stats["fallback_now"] += 1
			return current, "now"
		if rev not in stores:
			d = tmp / rev / name
			d.mkdir(parents=True)
			tar = subprocess.run(["git", "archive", "--format=tar", rev], cwd=board_repo, capture_output=True, check=True).stdout
			with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
				tf.extractall(d, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
			try:
				stores[rev] = open_board(d, root, name)  # Store() loads and checks the config
			except TicketError:
				stores[rev] = None
		s = stores[rev]
		if s is None:
			stats["config_refused"] += 1
			return current, "now"
		if not (Path(s.backend.dir) / f"{c['ticket']}.json").is_file():
			stats["fallback_now"] += 1
			return current, "now"
		stats["at_claim"] += 1
		return s, "at_claim"
	store_for.stats = stats
	return store_for


def main(argv=None) -> int:
	ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
	ap.add_argument("--dir", default="tickets", help="the board folder; replayed on a temp copy, never in place")
	ap.add_argument("--truth", required=True)
	ap.add_argument("--repo", help="the repo whose docs the board's tickets name (default: this repo; needed when --dir is not "
	                                "inside this repo)")
	ap.add_argument("--budget", type=int)
	ap.add_argument("--seed", type=int, default=0, help="seed of the random-section control and the bootstrap")
	ap.add_argument("--board-repo", help="replay each claim on the board as it was at its ts (this git repo's history)")
	ap.add_argument("--json", action="store_true", help="print every row too")
	a = ap.parse_args(argv)
	repo = Path(a.repo).resolve() if a.repo else ROOT.resolve()
	d = Path(a.dir).resolve()
	inside = d != repo and d.is_relative_to(repo)
	if not a.repo and not inside:
		raise SystemExit(f"docs_eval: --dir {a.dir} is not inside {ROOT}, whose docs would be scored against it: pass "
		                 "--repo <the repo that board's tickets belong to>")
	name = d.relative_to(repo).as_posix() if inside else d.name  # example/tickets: skill paths, the copy and the snapshots keep it
	truth = json.loads(Path(a.truth).read_text(encoding="utf-8"))
	claims = truth["claims"]
	with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
		store = open_copy(d, Path(tmp) / "now", repo, name)
		store_for = boards_at(Path(a.board_repo), store, Path(tmp) / "at", repo, name) if a.board_repo else None
		with contextlib.redirect_stderr(io.StringIO()):
			out = score(store, claims, repo, a.budget, a.seed, store_for=store_for)
		if store_for:
			out["board"] = store_for.stats
	if truth.get("meta"):  # the truth builder's own counts (dropped paths, resolved sections), passed through
		out["truth_meta"] = truth["meta"]
	if not a.json:
		out.pop("rows")
	if hasattr(sys.stdout, "reconfigure"):
		sys.stdout.reconfigure(encoding="utf-8")
	print(re.sub(r"[{\[][^{}\[\]]*[}\]]", lambda m: re.sub(r"\s*\n\s*", " ", m.group(0)), json.dumps(out, indent=1, ensure_ascii=False)))
	return 0


if __name__ == "__main__":
	sys.exit(main())
