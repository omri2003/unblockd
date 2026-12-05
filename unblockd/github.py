"""PR evidence from GitHub and GitLab (gitlab.py). Off unless GITHUB_TOKEN / UNBLOCKD_GITHUB_TOKEN or
GITLAB_TOKEN / UNBLOCKD_GITLAB_TOKEN is set.

One daemon thread in the web server (agents run in their own processes, so the store can't do this). Every INTERVAL s,
for each ticket in `review` whose result.refs hold a PR URL of a forge that has a token (github.com PR, or a merge
request on UNBLOCKD_GITLAB_URL's host): read it + its CI, cache the summary in tickets/.unblockd/prs.json (runtime
state, never the ticket JSON), and move the ticket to done when it is merged. ONE syncer for every forge: each
poll rewrites the whole prs doc, so two syncers would drop each other's entries.
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.request
from datetime import datetime

from .store import _now
from . import system as sy

INTERVAL = 60
PR_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)/?$")
FAILED = {"failure", "cancelled", "timed_out", "action_required", "startup_failure", "error"}


def load(rt) -> dict:
	"""prs.json from a files board's runtime folder (Store.rt); boards read theirs with store.backend.get_doc("prs")."""
	try:
		return json.loads((rt / "prs.json").read_text(encoding="utf-8"))
	except (OSError, ValueError):
		return {}


class GitHub:
	"""github.com pull requests. A forge = `by` (who signs notes), `match(ref)`, `label(n)`, `check(m, prev)`."""
	by = "github"

	def __init__(self, token: str, api: str = "https://api.github.com"):
		self.token, self.api = token, api.rstrip("/")

	def match(self, ref: str):
		return PR_URL.match(ref)

	@staticmethod
	def label(n) -> str:
		return f"PR #{n}"

	def _get(self, path: str):
		req = urllib.request.Request(self.api + path, headers={
			"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json", "User-Agent": "unblockd"})
		with urllib.request.urlopen(req, timeout=10) as r:
			return json.load(r)

	def check(self, m, prev: dict) -> dict:
		o, r, n = m.groups()
		pr = self._get(f"/repos/{o}/{r}/pulls/{n}")
		sha = pr["head"]["sha"]
		merged = bool(pr.get("merged"))
		c = settled(prev, sha)
		if c is None:  # new head, or checks still running: 2 more calls (rate limit: 5,000 / h per token)
			runs = self._get(f"/repos/{o}/{r}/commits/{sha}/check-runs")["check_runs"]
			sts = self._get(f"/repos/{o}/{r}/commits/{sha}/status")["statuses"]
			c = {"passed": 0, "failed": 0, "pending": 0}
			for x in runs:
				c["pending" if x["status"] != "completed" else "failed" if x["conclusion"] in FAILED else "passed"] += 1
			for x in sts:
				c["passed" if x["state"] == "success" else "failed" if x["state"] in FAILED else "pending"] += 1
		return {"url": m.group(0), "forge": "github", "number": int(n), "title": pr.get("title", ""),
		        "state": "merged" if merged else pr["state"], "merged": merged, "merged_at": pr.get("merged_at") or "", "sha": sha,
		        "checks": c, "at": _now(), "noted": prev.get("noted", False)}


def settled(prev: dict, sha) -> dict | None:
	"""The previous poll's checks when the head is the same commit and none was still pending: they can't have changed, so the
	check / status calls are skipped (CORE-81: 3 calls per review ticket per minute ran past GitHub's 5,000 / h). None = ask again."""
	c = prev.get("checks")
	return dict(c) if sha and prev.get("sha") == sha and isinstance(c, dict) and not c.get("pending") else None


def _same(a: dict, b: dict) -> bool:
	"""Two prs docs alike but for `at` (the poll time): an unchanged poll writes nothing, so /api/needs' cache and ETag stay put."""
	strip = lambda d: {k: {x: y for x, y in v.items() if x != "at"} if isinstance(v, dict) else v for k, v in d.items()}
	return strip(a) == strip(b)


def _ts(s) -> float | None:
	try:
		return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
	except ValueError:
		return None


class Syncer:
	def __init__(self, boards, token: str | None = None, api: str = "https://api.github.com", forges=()):
		self.boards = boards
		self.forges = ([GitHub(token, api)] if token else []) + list(forges)
		self.failing = self.failed = False  # failing = last poll had errors; printed once per streak

	def _match(self, refs):
		"""(forge, match) of the first ref some forge reads. A ref on a host with no token matches no forge, so a
		token never goes to another host."""
		for r in refs or []:
			for f in self.forges:
				if isinstance(r, str) and (m := f.match(r.strip())):
					return f, m
		return None, None

	def poll(self) -> None:
		self.failed = False
		for bid, tdir in self.boards.all().items():
			try:
				self._board(bid, tdir)
			except Exception as e:  # one broken board must not stop the others
				print(f"github: {bid}: {e}", flush=True)
		self.failing = self.failed

	def _board(self, bid: str, tdir) -> None:
		store = self.boards.get(bid)
		old, new = store.backend.get_doc("prs"), {}
		for t in store.list(status="review"):  # filtered before list() copies: only review tickets are copied (CORE-65)
			f, m = self._match((t.get("result") or {}).get("refs"))
			if not m:
				continue
			try:
				e = f.check(m, old.get(t["id"]) or {})
			except Exception as ex:
				if not self.failing:  # once per failure streak; the old cache entry stays
					print(f"{f.by}: {t['id']}: {ex}", flush=True)
				self.failed = True  # ponytail: no retry queue, the next tick tries again
				if t["id"] in old:
					new[t["id"]] = old[t["id"]]
				continue
			res = t.get("result") or {}
			since, at = _ts(res.get("claimed_at")), _ts(e.get("merged_at"))
			if e["merged"] and since is not None and at is not None and at < since:  # CORE-81: an old merge never closes new work
				if not e["noted"]:
					store.add_note(t["id"], f.by, f"{f.label(e['number'])} was merged {e['merged_at']}, before {t['id']} was claimed "
					                              f"({res['claimed_at']}): not this work, so it stays in review. Approve it, or reject it")
					e["noted"] = True
				new[t["id"]] = e
				continue
			if e["merged"]:
				store.update(t["id"], {"status": "done"}, by=f.by)  # the done event names who moved it (CORE-68)
				store.add_note(t["id"], f.by, f"{f.label(e['number'])} merged — moved to done")
				continue  # done now: no cache entry
			if e["state"] != "closed":
				e["noted"] = False  # open again: the next close gets its own note
			elif not e["noted"]:
				store.add_note(t["id"], f.by, f"{f.label(e['number'])} was closed without merging; still in review")
				e["noted"] = True
			new[t["id"]] = e
		if not _same(new, old):  # `at` alone changed = nothing to tell anyone
			store.backend.put_doc("prs", new)


def start(boards) -> Syncer | None:
	from . import gitlab
	gl = sy.env("GITLAB_TOKEN") or sy.env("UNBLOCKD_GITLAB_TOKEN")
	s = Syncer(boards, sy.env("GITHUB_TOKEN") or sy.env("UNBLOCKD_GITHUB_TOKEN"),
	           os.environ.get("UNBLOCKD_GITHUB_API", "https://api.github.com"),
	           [gitlab.GitLab(gl, os.environ.get("UNBLOCKD_GITLAB_URL", "https://gitlab.com"))] if gl else [])
	if not s.forges:
		return None

	def loop():
		s.poll()
		while not threading.Event().wait(INTERVAL):
			s.poll()
	threading.Thread(target=loop, daemon=True, name="github").start()
	return s
