"""Docs a change usually updates, mined from the project's git history (AI-101).

For each file F: P(big doc D changes | F changes) over the commits that touched F. A ticket's files (its touches, matched
against the files git tracks, and its result's files) then name the docs it will probably have to update, each with the
sections most likely affected. context() lists them as `update`: pointers, never text.

The model is built once per HEAD (one `git log` and one `git ls-tree`) and kept in memory; HEAD itself is asked at most once
per HEAD_TTL seconds per project folder. No git, no commits, or a database board (its docs live in the database) = no model and
no entries, never an error.
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from pathlib import Path

MIN_DOC = 20_000         # bytes: a doc this big is not read whole by habit (a third of the default context budget, knowledge.BIG_SHARE), so it needs the pointer + sections; smaller docs are cheap to open whole
RATE = 0.3               # P(D changes | F changes) at least this...
MIN_CO = 3               # ...over at least this many commits that changed both (fewer = noise)
MAX_COMMIT_FILES = 30    # bigger commits (mass renames, reformat, merges of branches) are left out: they tie every file to every doc (Zimmermann et al. 2005 drop such transactions too)
MAX_COMMITS = 5000       # newest commits read; older history is about code that has moved on
HEAD_TTL = 30.0          # seconds one `git rev-parse HEAD` answer is reused per folder (the hint may lag a commit by that much)
UPDATE_MAX = 5           # docs listed per ticket
SECTIONS = 3             # section anchors per doc
GIT_TIMEOUT = 30

_HEAD: dict[str, tuple[float, str | None]] = {}   # folder -> (when asked, HEAD sha or None = not a repo / no commits)
_MODEL: dict[str, tuple[str, dict]] = {}          # folder -> (HEAD sha, model)
_SEC: dict[str, tuple[tuple, dict]] = {}          # doc file -> ((mtime_ns, size), section index)
_BUILD = threading.Lock()                          # one build per process at a time (web threads asking at once)
WORD = re.compile(r"[a-z][a-z0-9_]{2,}")
STOP = frozenset("""the and for with that this from are was were not but its it's has have had can cannot into onto than then
them they their there these those what when where which who why how all any each every one two its our out use used uses
using via per too also only just more most less least much many some such own same other others new now get gets got set
sets one's should would could will shall may might must does did done doing make makes made see seen shows show still
yet very about above below over under after before again here once both few nor off up down""".split())


def _git(cwd: Path, *args: str) -> str:
	from .branches import _git as run  # noqa: PLC0415  one git runner (safe.directory, no prompts, timeouts, GitError)
	return run(cwd, "-c", "core.quotepath=off", *args, timeout=GIT_TIMEOUT)


def head(root: Path) -> str | None:
	"""HEAD's sha of the repo holding `root`, or None (not a repo, no commits, no git binary). Reused for HEAD_TTL seconds."""
	from .branches import GitError  # noqa: PLC0415
	k, now = str(root), time.monotonic()
	got = _HEAD.get(k)
	if got and now - got[0] < HEAD_TTL:
		return got[1]
	try:
		sha = _git(root, "rev-parse", "--verify", "-q", "HEAD").strip() or None
	except GitError:
		sha = None
	_HEAD[k] = (now, sha)
	return sha


def build(root: Path, rev: str = "HEAD") -> dict:
	"""The co-change model of `rev`'s history, paths relative to `root` (a sub-folder of the repo reads only its own files):
	{tracked: [files at rev], big: {doc: bytes}, n: {file: commits}, pairs: {file: [(doc, together, commits of file)]}}
	with only the pairs that pass RATE and MIN_CO, best rate first."""
	tracked, big = [], {}
	for line in _git(root, "ls-tree", "-r", "-l", "-z", rev).split("\0"):
		meta, _, path = line.partition("\t")
		parts = meta.split()
		if len(parts) != 4 or parts[1] != "blob":
			continue
		tracked.append(path)
		if path.lower().endswith(".md") and parts[3].isdigit() and int(parts[3]) >= MIN_DOC:
			big[path] = int(parts[3])
	n, co = {}, {}
	log = _git(root, "log", "--no-merges", "--relative", "--name-only", "--format=%x01", f"-n{MAX_COMMITS}", rev)
	for chunk in log.split("\x01"):
		files = {f for f in chunk.splitlines() if f}
		if not files or len(files) > MAX_COMMIT_FILES:
			continue
		docs = files & big.keys()
		for f in files:
			n[f] = n.get(f, 0) + 1
			for d in docs:
				if d != f:
					row = co.setdefault(f, {})
					row[d] = row.get(d, 0) + 1
	pairs = {}
	for f, row in co.items():
		keep = sorted(((d, k, n[f]) for d, k in row.items() if k >= MIN_CO and k / n[f] >= RATE), key=lambda x: (-x[1] / x[2], -x[1], x[0]))
		if keep:
			pairs[f] = keep
	return {"tracked": tracked, "big": big, "n": n, "pairs": pairs}


def model(root: Path) -> dict | None:
	"""build() of HEAD, rebuilt only when HEAD moved; None = no git history here."""
	from .branches import GitError  # noqa: PLC0415
	sha = head(root)
	if sha is None:
		return None
	k = str(root)
	got = _MODEL.get(k)
	if got and got[0] == sha:
		return got[1]
	with _BUILD:
		got = _MODEL.get(k)
		if got and got[0] == sha:
			return got[1]
		try:
			m = build(root, sha)
		except GitError:
			return None
		_MODEL[k] = (sha, m)
		return m


def files_of(t: dict, tracked: list[str]) -> tuple[list[str], list[str]]:
	"""(the ticket's repo files: touches matched against `tracked` (a path, a folder or a glob), the result's files)."""
	from .store import _overlap  # noqa: PLC0415
	have, out = set(tracked), []
	for touch in t.get("touches") or []:
		p = str(touch).replace("\\", "/").strip().strip("/").removeprefix("./")
		hits = [p] if p in have else [f for f in tracked if _overlap(p, f)]
		out += [f for f in hits if f not in out]
	res = [str(f).replace("\\", "/").strip().removeprefix("./") for f in ((t.get("result") or {}).get("files") or [])]
	return out, [f for f in dict.fromkeys(res) if f in have]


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


def update(root: Path | None, t: dict) -> list[dict]:
	"""context()'s `update`: the docs this ticket's change usually updates, at most UPDATE_MAX: docs in its touches, then docs in
	its result's files, then big docs that changed in at least RATE of the commits that changed one of its files (best rate
	first). Each {path, why, sections: [path#slug]}. [] without git history."""
	if root is None or not (m := model(root)):
		return []
	mine, res = files_of(t, m["tracked"])
	out, seen = [], set()

	def add(path, why):
		if path not in seen and len(out) < UPDATE_MAX:
			seen.add(path)
			out.append({"path": path, "why": why})
	for f in mine:
		if f.lower().endswith(".md"):
			add(f, "in touches")
	for f in res:
		if f.lower().endswith(".md"):
			add(f, "in the result's files")
	best = {}
	for f in dict.fromkeys(mine + res):
		for d, k, n in m["pairs"].get(f, []):
			if d not in best or (k / n, k) > (best[d][1] / best[d][2], best[d][1]):
				best[d] = (f, k, n)
	for d, (f, k, n) in sorted(best.items(), key=lambda kv: (-kv[1][1] / kv[1][2], -kv[1][1], kv[0])):
		add(d, f"usually changes with {f} ({k} of {n} commits)")
	words = query_words(t)
	for e in out:
		e["sections"] = [f"{e['path']}#{s}" for s in sections(root / e["path"], words)] if e["path"].lower().endswith(".md") else []
	return out
