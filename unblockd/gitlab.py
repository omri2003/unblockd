"""GitLab merge requests for the PR sync in github.py (one syncer, one prs doc for both forges).

On when GITLAB_TOKEN (or UNBLOCKD_GITLAB_TOKEN) is set. UNBLOCKD_GITLAB_URL = the ONE GitLab the token belongs to
(default https://gitlab.com; a self-managed one is its base URL). Only merge requests under that base match, so the
token is never sent to another host. MR: https://<host>/<group>[/<subgroup>...]/<project>/-/merge_requests/<n>.
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

from .github import settled
from .store import _now

STATE = {"opened": "open", "locked": "open"}  # merged / closed stay as they are
PASSED = {"success", "skipped"}
FAILED = {"failed", "canceled"}  # a failed job with allow_failure doesn't fail the pipeline: counted as passed
IGNORED = {"manual"}  # waits for a person; GitLab's pipeline doesn't wait for it either


class GitLab:
	by = "gitlab"

	def __init__(self, token: str, base: str = "https://gitlab.com"):
		self.token, self.base = token, base.rstrip("/")
		self.pat = re.compile("^" + re.escape(self.base) + r"/((?:[\w.-]+/)+[\w.-]+)/-/merge_requests/(\d+)/?$")

	def match(self, ref: str):
		return self.pat.match(ref)

	@staticmethod
	def label(n) -> str:
		return f"MR !{n}"

	def _get(self, path: str):
		req = urllib.request.Request(self.base + "/api/v4" + path, headers={"PRIVATE-TOKEN": self.token, "User-Agent": "unblockd"})
		with urllib.request.urlopen(req, timeout=10) as r:
			return json.load(r)

	def check(self, m, prev: dict) -> dict:
		proj, n = m.groups()
		pid = urllib.parse.quote(proj, safe="")
		mr = self._get(f"/projects/{pid}/merge_requests/{n}")
		pl = mr.get("head_pipeline")
		sha = f"{mr.get('sha')}:{pl['id']}" if pl else mr.get("sha")  # a re-run pipeline on the same commit = new checks
		c = settled(prev, sha)
		if c is None:  # new head or pipeline, or jobs still running (github.settled)
			c = {"passed": 0, "failed": 0, "pending": 0}
			for j in self._get(f"/projects/{pid}/pipelines/{pl['id']}/jobs?per_page=100") if pl else []:
				s = j.get("status")
				if s in IGNORED:
					continue
				c["passed" if s in PASSED or (s == "failed" and j.get("allow_failure")) else "failed" if s in FAILED else "pending"] += 1
		merged = mr.get("state") == "merged"
		return {"url": m.group(0), "forge": "gitlab", "number": int(n), "title": mr.get("title", ""),
		        "state": STATE.get(mr.get("state"), mr.get("state")), "merged": merged, "merged_at": mr.get("merged_at") or "",
		        "sha": sha, "checks": c, "at": _now(), "noted": prev.get("noted", False)}
