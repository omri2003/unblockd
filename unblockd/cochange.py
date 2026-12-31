"""Docs a change usually updates, mined from the project's git history (AI-101).

For each file F: P(doc D changes | F changes) over the commits that touched F. A ticket's files (its touches, matched
against the files git tracks, and its result's files) then name the doc it will probably have to update, with the sections
most likely affected. context() lists it as `update`: pointers, never text. Hub docs (changed in HUB_SHARE of all
commits) change with nearly every file, so they are said once, as `update_hubs`, and never take the per-ticket slot
(AI-106). A ticket with no touches uses the files its own text names instead (text_files: tracked files only, never
folders, at most TEXT_MAX).

The model is built once per HEAD (one `git log` and one `git ls-tree`) and kept in memory, a failed build too (retried only
when HEAD moves); HEAD itself is asked at most once per HEAD_TTL seconds per project folder. No git, no commits, or a database
board (its docs live in the database) = no model and no entries, never an error.
"""
from __future__ import annotations

import bisect
import fnmatch
import math
import os
import re
import threading
import time
from pathlib import Path

MIN_DOC = 20_000         # bytes: a "big" doc, not read whole by habit (a third of the default context budget, knowledge.BIG_SHARE): only a big one takes a named slot from a folder touch or the ticket's text
MIN_MD = 1_000           # bytes: a .md this size or more is a doc co-change can name. The 20 KB floor left out the per-component notes, the only docs where co-change beat "the most edited docs" (AI-106)
VENDOR = ("vendor", "node_modules", "third_party", "site-packages")  # folders whose docs are someone else's: never named
HUB_SHARE = 0.2          # a doc changed in at least this share of the counted commits is a hub: said once (hub_docs), not per ticket
HUB_MAX = 2
HUB_MIN_COMMITS = 20     # fewer counted commits: no hubs (a share of a handful is noise)
RATE = 0.3               # P(D changes | F changes) at least this...
MIN_CO = 3               # ...over at least this many commits that changed both (fewer = noise)
MAX_COMMIT_FILES = 30    # bigger commits (mass renames, reformat, merges of branches) are left out: they tie every file to every doc (Zimmermann et al. 2005 drop such transactions too)
MAX_COMMITS = 5000       # newest commits read; older history is about code that has moved on
HEAD_TTL = 30.0          # seconds one `git rev-parse HEAD` answer is reused per folder (the hint may lag a commit by that much)
UPDATE_MAX = 1           # docs listed per ticket, hubs apart: a second one was right 4 times in 14 in the replay (AI-106)
SECTIONS = 3             # section anchors per doc
TEXT_MAX = 3             # files a ticket with no touches names in its text (title, done_when, body), used as its files here
GIT_TIMEOUT = 30
RETRY_S = 600.0          # a failed build (git log timed out on a cold disk) is tried again after this long, even if HEAD stands still

_HEAD: dict[str, tuple[float, str | None, str]] = {}  # folder -> (when asked, HEAD sha or None = not a repo / no commits, folder's path in the repo)
_MODEL: dict[str, tuple[str, dict | None, float]] = {}   # folder -> (HEAD sha, model or None = that build failed, when built): a failure is retried when HEAD moves or after RETRY_S
HITS_MAX = 4096                                    # touches remembered per model (files_of)
GLOB = re.compile(r"[*?\[]")
VENDOR_RE = re.compile("/(" + "|".join(VENDOR) + ")/", re.I)  # Vendor/, Third_Party/ too
_SEC: dict[str, tuple[tuple, dict]] = {}          # doc file -> ((mtime_ns, size), section index)
_BUILD = threading.Lock()                          # one build per process at a time (web threads asking at once)
WORD = re.compile(r"[a-z][a-z0-9_]{2,}")
STOP = frozenset("""the and for with that this from are was were not but its it's has have had can cannot into onto than then
them they their there these those what when where which who why how all any each every one two its our out use used uses
using via per too also only just more most less least much many some such own same other others new now get gets got set
sets one's should would could will shall may might must does did done doing make makes made see seen shows show still
yet very about above below over under after before again here once both few nor off up down""".split())


def _git(cwd: Path, *args: str) -> str:
	"""Every path-listing call here uses -z, so paths come back verbatim (no core.quotepath needed)."""
	from .branches import _git as run  # noqa: PLC0415  one git runner (safe.directory, no prompts, timeouts, GitError)
	return run(cwd, *args, timeout=GIT_TIMEOUT)


def _head(root: Path) -> tuple[str | None, str]:
	"""(HEAD's sha of the repo holding `root` or None (not a repo, no commits, no git binary), `root`'s path in that repo
	("" = the top, else ending in /)). One `git rev-parse`, reused for HEAD_TTL seconds."""
	from .branches import GitError  # noqa: PLC0415
	k, now = str(root), time.monotonic()
	got = _HEAD.get(k)
	if got and now - got[0] < HEAD_TTL:
		return got[1], got[2]
	try:
		pre, _, sha = _git(root, "rev-parse", "--show-prefix", "--verify", "-q", "HEAD").partition("\n")
		sha = sha.strip() or None
	except GitError:
		pre, sha = "", None
	_HEAD[k] = (now, sha, pre)
	return sha, pre


def head(root: Path) -> str | None:
	"""HEAD's sha of the repo holding `root`, or None (not a repo, no commits, no git binary). Reused for HEAD_TTL seconds."""
	return _head(root)[0]


def build(root: Path, rev: str = "HEAD", prefix: str | None = None) -> dict:
	"""The co-change model of `rev`'s history, paths relative to `root` (a sub-folder of the repo reads only its own files;
	`prefix` = its path in the repo, asked of git when None):
	{tracked: [files at rev], docs: {.md >= MIN_MD outside VENDOR: bytes}, big: {the docs >= MIN_DOC: bytes}, n: {file: commits},
	commits: commits counted (a hub's share is over these, the same ones n counts), pairs: {file: [(doc, together, commits of file)]}}
	with only the pairs that pass RATE and MIN_CO, best rate first. A commit's size (MAX_COMMIT_FILES) counts every file it
	changed, in or out of `root`. Symlinks are not tracked files here (their target may be anywhere)."""
	if prefix is None:
		prefix = _git(root, "rev-parse", "--show-prefix").strip("\n")
	tracked, docs = [], {}
	for line in _git(root, "ls-tree", "-r", "-l", "-z", rev).split("\0"):
		meta, _, path = line.partition("\t")
		parts = meta.split()
		if len(parts) != 4 or parts[1] != "blob" or parts[0] == "120000":
			continue
		tracked.append(path)
		if path.lower().endswith(".md") and parts[3].isdigit() and int(parts[3]) >= MIN_MD and not VENDOR_RE.search("/" + path):
			docs[path] = int(parts[3])
	n, co, counted = {}, {}, 0
	# --no-renames: rename detection reads file contents; in a partial (blobless) clone that fetched blobs over the network and a
	# 65k-file repo's log took over GIT_TIMEOUT (0.7 s without it, AI-114). A rename then counts both paths, which only makes it bigger.
	log = _git(root, "log", "-z", "--no-merges", "--no-renames", "--name-only", "--format=%x01", f"-n{MAX_COMMITS}", rev)
	for chunk in log.split("\x01"):
		every = [f for f in chunk.removeprefix("\0").removeprefix("\n").split("\0") if f]  # full paths, verbatim (-z)
		if not every or len(every) > MAX_COMMIT_FILES:
			continue
		files = {f[len(prefix):] for f in every if f.startswith(prefix)}
		if not files:
			continue
		counted += 1
		hit = files & docs.keys()
		for f in files:
			n[f] = n.get(f, 0) + 1
			for d in hit:
				if d != f:
					row = co.setdefault(f, {})
					row[d] = row.get(d, 0) + 1
	pairs = {}
	for f, row in co.items():
		keep = sorted(((d, k, n[f]) for d, k in row.items() if k >= MIN_CO and k / n[f] >= RATE), key=lambda x: (-x[1] / x[2], -x[1], x[0]))
		if keep:
			pairs[f] = keep
	big = {d: b for d, b in docs.items() if b >= MIN_DOC}
	return {"tracked": tracked, "sorted": sorted(tracked), "have": set(tracked), "docs": docs, "big": big, "n": n, "commits": counted,
	        "pairs": pairs, "hits": {}}


def hubs(m: dict) -> list[tuple[str, float]]:
	"""[(doc, share of the counted commits that changed it)] for docs changed in at least HUB_SHARE of them, most first, at most
	HUB_MAX; none under HUB_MIN_COMMITS. A hub changes with nearly every file, so per ticket it is the same hint every time: on this
	repo "always name the 2 most edited docs" tied the per-ticket hints (AI-106). It is said once (hub_docs) and update() names the rest."""
	if (got := m.get("hub_list")) is not None:  # once per model: update() and hub_docs() both ask on every context
		return got
	c = m.get("commits") or 0
	ranked = sorted(((d, m["n"].get(d, 0) / c) for d in m["docs"]), key=lambda x: (-x[1], x[0])) if c >= HUB_MIN_COMMITS else []
	got = m["hub_list"] = [(d, s) for d, s in ranked if s >= HUB_SHARE][:HUB_MAX]
	return got


def hub_docs(root: Path | None) -> list[dict]:
	"""context()'s `update_hubs`: [{path, share}] (share = of the counted commits, 2 decimals); [] without git history."""
	if root is None or not (m := model(root)):
		return []
	return [{"path": d, "share": round(s, 2)} for d, s in hubs(m)]


def model(root: Path) -> dict | None:
	"""build() of HEAD, rebuilt only when HEAD moved; None = no git history here."""
	from .branches import GitError  # noqa: PLC0415
	sha, pre = _head(root)
	if sha is None:
		return None
	k = str(root)
	def fresh(got):
		return got and got[0] == sha and (got[1] is not None or time.monotonic() - got[2] < RETRY_S)
	got = _MODEL.get(k)
	if fresh(got):
		return got[1]
	with _BUILD:
		got = _MODEL.get(k)
		if fresh(got):
			return got[1]
		try:
			m = build(root, sha, pre)
		except GitError:
			m = None  # remembered for RETRY_S: a git log that timed out must not hold _BUILD again on every context
		_MODEL[k] = (sha, m, time.monotonic())
		return m


def _norm(p) -> str:
	return str(p).replace("\\", "/").strip().strip("/").removeprefix("./")


def _hits(p: str, m: dict) -> tuple[str, ...]:
	"""Tracked files one touch names: itself, the files under it (a folder), or the files its glob matches. Case-sensitive like
	git; a tracked name is never used as a pattern; a folder is a range of the sorted list (bisect), a glob compiled once."""
	if p in m["have"]:
		return (p,)
	if not p:
		return ()
	if GLOB.search(p):
		match = re.compile(fnmatch.translate(p)).match
		return tuple(f for f in m["tracked"] if match(f))
	srt, pre = m["sorted"], p + "/"
	out, i = [], bisect.bisect_left(srt, pre)
	while i < len(srt) and srt[i].startswith(pre):
		out.append(srt[i])
		i += 1
	return tuple(out)


def files_of(t: dict, m: dict) -> tuple[list[str], list[str]]:
	"""(the ticket's repo files: touches matched against model `m`'s tracked files (a path, a folder or a glob), the result's
	files that git tracks). Each touch's files are remembered in the model (per HEAD), at most HITS_MAX touches."""
	memo, out = m.setdefault("hits", {}), {}
	for touch in t.get("touches") or []:
		p = _norm(touch)
		if (got := memo.get(p)) is None:
			if len(memo) >= HITS_MAX:
				memo.clear()
			got = memo[p] = _hits(p, m)
		out.update(dict.fromkeys(got))
	res = (_norm(f) for f in ((t.get("result") or {}).get("files") or []))
	return list(out), [f for f in dict.fromkeys(res) if f in m["have"]]


def text_files(t: dict, m: dict) -> list[str]:
	"""Files a ticket's text names, for a ticket with no touches: tokens of its title, done_when and body (in that order, so the
	short fields lead), each a tracked file (`unblockd/store.py`) or a bare file name only one tracked file has (`store.py`), as
	knowledge.touch_suggestions reads them; folders and globs are left out (a folder would tie in every file under it). Matched
	against model `m` (git's tracked files at HEAD), so no repo walk; at most TEXT_MAX, in order of first mention."""
	from .knowledge import PATH_TOKEN  # noqa: PLC0415  one token rule with suggested_touches (CORE-78)
	if (names := m.get("names")) is None:  # file name -> its one tracked path, None when two share it; built whole, then published
		names = {}  # (web threads share the model: a half-filled map would call a shared name unique)
		for f in m["tracked"]:
			n = f.rsplit("/", 1)[-1]
			names[n] = None if n in names else f
		m["names"] = names
	out = []
	for text in [t.get("title") or "", *map(str, t.get("done_when") or []), t.get("body") or ""]:
		for tok in PATH_TOKEN.findall(text if isinstance(text, str) else ""):
			tok = tok.rstrip(".,:;-").removeprefix("./")
			if tok in m["have"]:
				p = tok
			elif "/" not in tok and "." in tok[1:] and names.get(tok):
				p = names[tok]
			else:
				continue
			if p not in out:
				out.append(p)
				if len(out) >= TEXT_MAX:
					return out
	return out


def query_words(t: dict) -> set[str]:
	"""What the ticket is about: words of its title, body, done_when and tags."""
	text = " ".join([t.get("title") or "", t.get("body") or "", *map(str, t.get("done_when") or []), *map(str, t.get("tags") or [])])
	return {w for w in WORD.findall(text.lower()) if w not in STOP}


def _index(text: str) -> dict:
	"""A doc's leaf sections (a heading with no deeper heading under it) that read_doc can find by slug:
	[(slug, heading words, body words)] in doc order, and idf per word over those sections."""
	from .knowledge import _headings, _slug  # noqa: PLC0415
	hs, lines = _headings(text), text.splitlines()
	first, secs = {}, []
	for i, _, title in hs:
		first.setdefault(_slug(title), i)
	for k, (i, lv, title) in enumerate(hs):
		nxt = hs[k + 1] if k + 1 < len(hs) else None
		if nxt and nxt[1] > lv:
			continue  # has a sub-heading: not a leaf
		slug = _slug(title)
		if not slug or first[slug] != i:
			continue  # an earlier heading has the same slug: path#slug would open that one
		body = "\n".join(lines[i + 1:nxt[0] if nxt else len(lines)]).lower()
		hw = {w for w in WORD.findall(title.lower()) if w not in STOP}
		secs.append((slug, hw, hw | {w for w in WORD.findall(body) if w not in STOP}))
	df = {}
	for _, _, ws in secs:
		for w in ws:
			df[w] = df.get(w, 0) + 1
	return {"secs": secs, "idf": {w: math.log((len(secs) + 1) / c) for w, c in df.items()}}


def sections(path: Path, words: set[str], k: int = SECTIONS) -> list[str]:
	"""The k leaf-heading slugs of the doc at `path` that share the most idf-weighted words with `words` (heading words count
	twice), best first; none that share nothing. The doc is re-read only when its stamp changed."""
	try:
		st = os.stat(path)
	except OSError:
		return []
	stamp, key = (st.st_mtime_ns, st.st_size), str(path)
	got = _SEC.get(key)
	if not got or got[0] != stamp:
		from .knowledge import _decode  # noqa: PLC0415
		got = (stamp, _index(_decode(path)[0]))
		_SEC[key] = got
	ix = got[1]
	scored = []
	for pos, (slug, hw, ws) in enumerate(ix["secs"]):
		s = sum(ix["idf"][w] * (2 if w in hw else 1) for w in words & ws)
		if s > 0:
			scored.append((-s, pos, slug))
	return [slug for _, _, slug in sorted(scored)[:k]]


def _named(root: Path, path: str, m: dict, named: set) -> bool:
	"""A doc the ticket itself names worth listing: a doc (MIN_MD, outside VENDOR) that is big (MIN_DOC) or named exactly (not
	just one of a folder's files), and inside `root` once symlinks are resolved."""
	from .errors import TicketError  # noqa: PLC0415
	from .knowledge import _inside  # noqa: PLC0415
	if path not in m["docs"] or (path not in m["big"] and path not in named):
		return False
	try:
		_inside(root.resolve(), path)
	except TicketError:
		return False
	return True


def update(root: Path | None, t: dict) -> list[dict]:
	"""context()'s `update`: the docs this ticket's change often updates, hubs left out (update_hubs says them once), at most
	UPDATE_MAX: docs in its touches or its result's files (named exactly first, then big ones under a folder or glob touch), then
	docs that changed in at least RATE of the commits that changed one of its files (best rate first). A ticket with no touches uses the files its text names (text_files) instead, labelled
	"named in the ticket", never "in touches": only a big doc among them takes a named slot (a small one named in passing is
	cheap to open, and no claim to edit it). Each {path, why, sections: [path#slug], trust:
	"trusted"}: tracked file names, git counts and doc headings only; ticket text picks which files, but none of it is copied in.
	[] without git history."""
	if root is None or not (m := model(root)):
		return []
	mine, res = files_of(t, m)
	named = {_norm(x) for x in t.get("touches") or []} | set(res)
	out, seen = [], {d for d, _ in hubs(m)}  # hubs are said once, in update_hubs

	def add(path, why):
		if path not in seen and len(out) < UPDATE_MAX:
			seen.add(path)
			out.append({"path": path, "why": why})
	said = [] if t.get("touches") else [f for f in text_files(t, m) if f not in mine and f not in res]
	cands = [(f, "in touches") for f in mine] + [(f, "in the result's files") for f in res] + [(f, "named in the ticket") for f in said]
	for exact in (True, False):  # docs the ticket names by their exact path first, then big docs found under a folder or glob touch
		for f, why in cands:
			if (f in named) == exact and f not in seen and _named(root, f, m, named):
				add(f, why)
	best = {}
	for f in dict.fromkeys(mine + res + said):
		for d, k, n in m["pairs"].get(f, []):
			if d not in best or (k / n, k) > (best[d][1] / best[d][2], best[d][1]):
				best[d] = (f, k, n)
	for d, (f, k, n) in sorted(best.items(), key=lambda kv: (-kv[1][1] / kv[1][2], -kv[1][1], kv[0])):
		add(d, f"often changes with {f}{' (named in the ticket)' if f in said else ''} ({k} of {n} commits)")
	words = query_words(t)
	for e in out:
		e["sections"] = [f"{e['path']}#{s}" for s in sections(root / e["path"], words)]
		e["trust"] = "trusted"
	return out
