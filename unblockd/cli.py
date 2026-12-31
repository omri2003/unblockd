"""Command line over the same Store (for agents without the MCP server).

    python -m unblockd.cli [--dir TICKETS] list [--status S | --all] [--pillar P] [--owner O] [--priority P] [--tag T] [--agent A] [--parent ID] [-q WORDS] [--ids A,B] [--touches PATH] [--component KEY] [--fields touches,done_when] [--limit N] [--stale-days N]
    python -m unblockd.cli next [--owner O] [--pillar P] [--agent A] [--tag T] [--limit N]   # ready, best first
    python -m unblockd.cli plan [--per-agent N]   # ready tickets grouped by agent profile
    python -m unblockd.cli claim --agent backend-1 [--id ID] [--profile P] [--principal HUMAN] [--branch B] [--wait S]   # take the next (or one) ticket; --principal (env UNBLOCKD_PRINCIPAL) = the human owner you work for; --wait (<= 120) = on a conflict, wait for it to free up
    python -m unblockd.cli heartbeat ID --agent A [--note "now: writing tests"] [--until 2026-11-21T18:30:00+00:00]   # --until: a long run ends then (capped at lease_max_minutes)
    python -m unblockd.cli release ID --agent A [--reason "..."] [--next]
    python -m unblockd.cli ask ID --agent A --question "what only a human can decide" [--next]   # releases the claim, waits on a human
    python -m unblockd.cli complete ID --agent A --summary "cause -> fix -> tests; not verified: ..." [--file PATH]... [--ref PR_OR_URL]... [--handoff "what dependents must know"] [--followup '{"title": "rest", "blocked_by": ["CORE-68"]}'] [--closes ID]... [--touched PATH]... [--usage JSON] [--test "CMD -> LAST LINE"]... [--image PATH]... [--pair BEFORE AFTER CAPTION]... [--not-verified TEXT]... [--next]
    python -m unblockd.cli usage-from-transcript --ticket ID --transcript SESSION.jsonl [--since ISO] [--until ISO]   # token counters for complete --usage, summed from a Claude Code transcript since the claim
        # --next (complete / release / ask): also claim the next ticket (with --principal / --branch): prints {"done": ..., "next": <what claim prints>}
        # env UNBLOCKD_SESSION (claim / heartbeat / release / complete): an id of this worker's session; another session under the same name is warned (CORE-88)
    python -m unblockd.cli answer ID "text" [--by NAME]   # a human answers an ask: note + clears waiting_on
    python -m unblockd.cli reject ID "reason" [--by NAME] # a ticket in review goes back to todo with the reason as a note
    python -m unblockd.cli agents-md [--board ID] [--write CLAUDE.md]   # the short block for CLAUDE.md / AGENTS.md: claim, heartbeat, complete
    python -m unblockd.cli agents                  # who is working what right now
    python -m unblockd.cli context ID [ID ...] [--brief]  # docs, attached files, body + notes to read before working ID
    python -m unblockd.cli knowledge               # open tickets with no doc of their own (+ suggested docs) and broken doc refs
    python -m unblockd.cli doc PATH                # one file from the project repo
    python -m unblockd.cli docs [SECTION]          # this reference, or one section of it (docs architecture)
    python -m unblockd.cli put-doc PATH --file F|- [--sha SHA] [--by NAME --ticket ID --reason R]   # write a doc (a database board: stored in its database); a worker's edit is a proposal
    python -m unblockd.cli doc-edits [--accept ID | --reject ID [--reason R]] [--by NAME]   # workers' doc edits waiting for a person
    python -m unblockd.cli attach ID FILE [--name N]   # attach a local text file to a ticket
    python -m unblockd.cli attach-image ID FILE [--by NAME]   # an image (PNG / JPEG / WebP / GIF) on a ticket, out of git by default (CORE-101); FILE's name = its label: what it shows (drawer-light-1400.png)
    python -m unblockd.cli images ID | image ID NAME --out FILE | detach-image ID NAME [--by NAME]   # list / save / delete a ticket's images
    python -m unblockd.cli get ID
    python -m unblockd.cli create --prefix BUG --title "..." [--component KEY]... [--guideline TEXT]... [--skill NAME]... [--mcp NAME]... [--json '{"priority": "P1", ...}'] [--agent A]   # --agent: strict schema, may park as a proposal
    python -m unblockd.cli create-many --file plan.json|- [--agent A]   # a JSON array, all or nothing; blocked_by / parent may say "#N" = the Nth item
    python -m unblockd.cli accept ID [--by NAME]   # a human accepts an agent's proposal
    python -m unblockd.cli approve ID [--by NAME]  # a human approves work in review: done, with the approver recorded
    python -m unblockd.cli report ID "summary" [--by NAME] [--file PATH]... [--ref URL]...   # a person adds the summary a done ticket was closed without
    python -m unblockd.cli update ID [--rev N] [--json '{"status": "done"}'] [--component KEY]... [--guideline TEXT]... [--skill NAME]... [--mcp NAME]... [--agent A]   # --component SETS the ticket's components (the board's architecture notes)
    python -m unblockd.cli update-many --file changes.json|- [--agent A]   # [{"id": "UI-12", "changes": {...}}, ...], all or nothing
    python -m unblockd.cli delete ID [--agent A]
    python -m unblockd.cli split ID --title "part one" --title "part two" [--sequential] [--by AGENT]   # too big: make children
    python -m unblockd.cli split ID --parts parts.json|- [--by AGENT --claim K]   # parts with their own done_when / touches / body; "#N" refs; claim part K
    python -m unblockd.cli system info|boards|connectors   # the system database: unblockd's own data (registered boards, connectors)
    python -m unblockd.cli system add-board ID --location FOLDER_OR_URL#BOARD | --connector NAME [--title T]   # listed next to scanned boards
    python -m unblockd.cli system add-connector NAME URL [--password-stdin] | set-password NAME --password-stdin|--clear | remove-board ID | remove-connector NAME   # passwords stored encrypted (UNBLOCKD_SECRET_KEY)
    python -m unblockd.cli system add-connector NAME "s3://ACCESS_KEY_ID@host/bucket" --password-stdin | check-bucket NAME   # a bucket for a database board's attachments
    python -m unblockd.cli db status|upgrade [--url URL]...   # schema versions of the system database + every database boards live in; upgrade applies missing steps
    python -m unblockd.cli note ID "text" [--by NAME]   # appends a signed, timestamped note to the ticket's notes (by defaults to "human")
    python -m unblockd.cli users add NAME [--admin] [--display X] | list | reset NAME | disable NAME | enable NAME | admin NAME --on|--off | remove NAME [--all] | unlock NAME | status | audit
    python -m unblockd.cli members list BOARD | add BOARD USER viewer|member|admin | remove BOARD USER   # who may use a board when sign-in is on
    python -m unblockd.cli keys add USER [--label X] | list [USER] | revoke ID   # personal keys (the key is printed once); a remote CLI sends one as UNBLOCKD_TOKEN
        # users / members / keys work on the system database directly: whoever runs them on the server is trusted (no sign-in)

--dir defaults to $TICKETS_DIR, then ./tickets; it may be a database location instead (`sqlite:///x.db#board`, see docs/reference.md, or run: unblockd docs storage-connectors). With $UNBLOCKD_URL set (plus $UNBLOCKD_TOKEN, and $UNBLOCKD_BOARD for a non-default board) every
command goes to that server's REST API instead of a local folder, so agents on other machines share one board and one lock. Settings come from
<dir>/unblockd.json (see README); extra legacy numbering files from $UNBLOCKD_LEGACY.
Prints JSON (`docs` prints the reference as markdown; JSON with --json). Exit code 1 + message on bad input. With --json before the command (`cli --json claim ...`), or whenever stdout is
not a terminal (an agent or a script reading it), an error is ONE JSON object on stdout too:
{"error": "...", "code": "refused|not_found|conflict|down|usage"}, exit 1. In a terminal: `error: ...` on stderr, as before.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__
from . import boards as bd
from . import connectors
from . import knowledge as kn
from . import media
from . import store as st
from . import system as sy


class Down(st.TicketError):
	"""The server did not answer (Remote): code "down" in --json mode."""


class _Usage(st.TicketError):
	"""A command line argparse refused: code "usage" in --json mode."""


class _Parser(argparse.ArgumentParser):
	JSON = False  # set by main before parsing: argparse's own errors become a JSON object too (API-24)

	def error(self, message):
		if not _Parser.JSON:
			super().error(message)
		raise _Usage(f"{message} (usage: {self.format_usage().strip().removeprefix('usage: ')})")


def _fail(e: Exception, as_json: bool) -> int:
	"""API-24: every error the same shape for a reader that parses stdout; a person in a terminal keeps the plain line."""
	if as_json:
		code = ("not_found" if isinstance(e, st.NotFound) else "conflict" if isinstance(e, st.Conflict) else
		        "down" if isinstance(e, Down) else "usage" if isinstance(e, _Usage) else "refused")
		print(json.dumps({"error": str(e), "code": code}, ensure_ascii=False))
	else:
		print(f"error: {e}", file=sys.stderr)
	return 1


def _print_usage(a, since, as_json: bool) -> int:
	"""usage-from-transcript: the summed counters as one JSON object (what complete --usage takes), or an error when none."""
	from .hooks import usage as hu
	try:
		u = hu.summarize(a.transcript, since=since, until=a.until)
	except (OSError, ValueError) as e:
		return _fail(st.TicketError(f"can't read {a.transcript}: {e}"), as_json)
	if not u:
		return _fail(st.TicketError(f"no assistant replies with usage in {a.transcript}" + (f" since {since}" if since else "") + ": nothing to report, leave --usage out"), as_json)
	print(json.dumps(u, ensure_ascii=False))
	return 0


def _json_arg(flag: str, text: str):
	try:
		return json.loads(text)
	except ValueError as e:
		raise st.TicketError(f"{flag} is not valid JSON ({e}): pass one object in single quotes, e.g. {flag} '{{\"input\": 1200, \"output\": 300, \"source\": \"orchestrator\"}}'")


def _json_flag(argv: list[str]) -> bool:
	"""--json among the options before the command (not create's / update's own --json data)."""
	i = 0
	while i < len(argv) and argv[i].startswith("-"):
		if argv[i] == "--json":
			return True
		i += 2 if argv[i] == "--dir" else 1
	return False


def _json_mode(argv: list[str]) -> bool:
	"""Errors as JSON: the --json flag (_json_flag), or stdout is not a terminal."""
	if _json_flag(argv):
		return True
	try:
		return not sys.stdout.isatty()
	except (AttributeError, ValueError):
		return True


def _ses(session) -> dict:
	"""The session key of a Remote write body: only when there is one (CORE-88), so an old server never sees it."""
	return {"session": session} if session else {}


class Remote:
	"""The Store calls this CLI makes, sent to a running unblockd.web instead (UNBLOCKD_URL)."""
	def __init__(self, url: str, token: str | None = None, board: str | None = None):
		self.origin = url.rstrip("/")
		self.base = self.origin + "/api" + (f"/b/{urllib.parse.quote(board)}" if board else "")
		self.token = token

	def down(self, why) -> Down:
		"""The one "server down" message: say it plainly and what to do, so an agent stops and tells its human instead of retrying blind."""
		return Down(f"unblockd server down: nothing answers at {self.origin} ({why}). The host may be asleep or the server stopped: "
		                      "ask your human to start it (docker compose up -d). Nothing you sent was saved; run `health` until it says ok, then retry")

	def health(self) -> dict:
		"""GET /healthz (no auth): {"status": "ok", "url"} or the server-down error."""
		try:
			with urllib.request.urlopen(self.origin + "/healthz", timeout=10) as r:
				return {**json.loads(r.read()), "url": self.origin}
		except urllib.error.HTTPError as e:
			raise st.TicketError(f"{self.origin}/healthz answered HTTP {e.code}: is UNBLOCKD_URL the unblockd web server (not the MCP port)?")
		except urllib.error.URLError as e:
			raise self.down(e.reason)
		except (TimeoutError, OSError) as e:
			raise self.down(e)

	def _call(self, method: str, path: str, body=None, headers=None, timeout: float = 30, raw: bool = False, **q):
		q = {k: v for k, v in q.items() if v is not None}
		req = urllib.request.Request(self.base + path + ("?" + urllib.parse.urlencode(q) if q else ""), method=method,
		                             data=None if body is None else json.dumps(body).encode(),
		                             headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {self.token}"} if self.token else {}), **(headers or {})})
		try:
			with urllib.request.urlopen(req, timeout=timeout) as r:
				return r.read() if raw else json.loads(r.read())
		except urllib.error.HTTPError as e:
			try:
				body = json.loads(e.read())
				msg = body.get("error")
			except (ValueError, AttributeError):
				body, msg = None, None
			err = {404: st.NotFound, 409: st.Conflict}.get(e.code, st.TicketError)(msg or f"{self.base}: HTTP {e.code}")
			if isinstance(err, st.Conflict):
				err.extra = {k: v for k, v in (body if isinstance(body, dict) else {}).items() if k != "error"}  # write_doc: the current text + sha
			raise err
		except urllib.error.URLError as e:
			raise self.down(e.reason)
		except (TimeoutError, ConnectionError) as e:  # the server went away mid-reply, or hangs
			raise self.down(e)

	def board_state(self, bid, state, by=None):  # PATCH /api/boards/<id> (never under /b/<board>)
		return Remote(self.origin, self.token)._call("PATCH", "/boards/" + urllib.parse.quote(bid, safe=""), {"state": state, **({"by": by} if by else {})})
	def list(self, **f): return self._call("GET", "/tickets", **{**f, **({"ids": ",".join(f["ids"])} if isinstance(f.get("ids"), (list, tuple)) else {})})
	def next_ready(self, **f): return self._call("GET", "/next", **f)
	def roadmap(self): return self._call("GET", "/roadmap")
	def overlaps(self, reset=False, limit=20): return self._call("DELETE" if reset else "GET", "/overlaps", limit=limit)
	def update_board(self, changes, by="human", expected=None): return self._call("PATCH", "/config", {"changes": changes, "by": by, **({"expected": expected} if expected else {})})
	def profile_preview(self, profile=None, name=None): return self._call("POST", "/profiles/preview", {"profile": profile, "name": name}) if profile is not None else self._call("GET", "/profiles")
	def set_profile(self, profile, name=None, by="human"):
		return self._call("PUT", "/profiles/" + urllib.parse.quote(name, safe=""), {"profile": profile, "by": by}) if name else self._call("POST", "/profiles", {"profile": profile, "by": by})
	def delete_profile(self, name, by="human"): return self._call("DELETE", "/profiles/" + urllib.parse.quote(name, safe=""), by=by)
	def restore_profile(self, profile, by="human"): return self._call("POST", "/profiles/restore", {"profile": profile, "by": by})
	def work_plan(self, per_agent=3): return self._call("GET", "/plan", per_agent=per_agent)
	def agents_now(self): return self._call("GET", "/agents")
	def digest(self, since=None): return self._call("GET", "/digest", since=since)
	def get(self, tid): return self._call("GET", f"/tickets/{tid}")
	def create(self, data, tid=None, prefix=None, agent=None, request_id=None): return self._call("POST", "/tickets", {**data, **({"id": tid} if tid else {}), **({"prefix": prefix} if prefix else {}), **({"agent": agent} if agent else {}), **({"request_id": request_id} if request_id else {})})
	def create_many(self, items, agent=None): return self._call("POST", "/tickets/batch", {"tickets": items, **({"agent": agent} if agent else {})})
	def hints(self, data, tid=None): return self._call("POST", "/tickets/hints", {**data, **({"id": tid} if tid else {})})
	def accept(self, tid, by): return self._call("POST", f"/tickets/{tid}/accept", {"by": by})
	def approve(self, tid, by): return self._call("POST", f"/tickets/{tid}/approve", {"by": by})
	def update(self, tid, changes, agent=None, by=None, expected_rev=None):
		return self._call("PATCH", f"/tickets/{tid}", {**changes, **({"agent": agent} if agent else {}), **({"by": by} if by else {})},
		                  headers={"If-Match": str(expected_rev)} if expected_rev is not None else None)
	def update_many(self, items, agent=None, by=None):
		return self._call("PATCH", "/tickets", {"tickets": items, **({"agent": agent} if agent else {}), **({"by": by} if by else {})})
	def report(self, tid, by, summary, files=None, refs=None): return self._call("POST", f"/tickets/{tid}/report", {"by": by, "summary": summary, "files": files, "refs": refs})
	def split(self, tid, titles=None, sequential=False, by=None, parts=None, claim=None, principal=None, branch=None, session=None):
		return self._call("POST", f"/tickets/{tid}/split", {"titles": titles or [], "sequential": sequential, "by": by, "parts": parts, "claim": claim, "principal": principal, **({"branch": branch} if branch else {}), **_ses(session)})
	def delete(self, tid, agent=None): return self._call("DELETE", f"/tickets/{tid}", agent=agent)
	def claim(self, agent, tid=None, profile=None, note="", principal=None, branch=None, wait_s=0, session=None):
		return self._call("POST", f"/tickets/{tid}/claim" if tid else "/claim", {"agent": agent, "profile": profile, "note": note, "principal": principal,
		                  **({"branch": branch} if branch else {}), **({"wait_s": wait_s} if wait_s else {}), **_ses(session)}, timeout=30 + min(float(wait_s or 0), st.WAIT_MAX))
	def claim_next(self, agent, profile=None, note="", principal=None, branch=None, wait_s=0, session=None):  # the server answers with the reason when empty
		return self.claim(agent, profile=profile, note=note, principal=principal, branch=branch, wait_s=wait_s, session=session)
	def heartbeat(self, tid, agent, note="", principal=None, until=None, session=None, step=None): return self._call("POST", f"/tickets/{tid}/heartbeat", {"agent": agent, "note": note, "principal": principal, "until": until, **({"step": step} if step else {}), **_ses(session)})
	def release(self, tid, agent, reason="", principal=None, missing="", why="", request_id=None, session=None, outcome=None):
		return self._call("POST", f"/tickets/{tid}/release", {"agent": agent, "reason": reason, "principal": principal, "missing": missing, "why": why, "request_id": request_id, **_ses(session),
		                                                      **({"outcome": outcome} if outcome else {})})
	def ask(self, tid, agent, question, request_id=None): return self._call("POST", f"/tickets/{tid}/ask", {"agent": agent, "question": question, "request_id": request_id})
	def answer(self, tid, by, text): return self._call("POST", f"/tickets/{tid}/answer", {"by": by, "text": text})
	def reject(self, tid, by, reason): return self._call("POST", f"/tickets/{tid}/reject", {"by": by, "reason": reason})
	def dismiss_notes(self, tid, by, ns, undo=False): return self._call("POST", f"/tickets/{tid}/dismiss", {"by": by, "notes": ns, "undo": undo})
	def add_note(self, tid, by, text, kind="note", pin=False, reply_to=None, supersedes=None, request_id=None):
		return self._call("POST", f"/tickets/{tid}/notes", {"by": by, "text": text, "kind": kind, "pin": pin, "reply_to": reply_to, "supersedes": supersedes, "request_id": request_id})
	def complete(self, tid, agent, summary, files=None, refs=None, handoff=None, principal=None, request_id=None, followup=None, session=None, closes=None, touched=None, usage=None,
	             tests=None, images=None, not_verified=None, worked_minutes=None, evidence=None):
		return self._call("POST", f"/tickets/{tid}/complete", {"agent": agent, "summary": summary, "files": files, "refs": refs, "handoff": handoff, "principal": principal, "request_id": request_id,
		                                                       **({"followup": followup} if followup is not None else {}), **_ses(session), **({"closes": closes} if closes else {}), **({"touched": touched} if touched is not None else {}),
		                                                       **({"usage": usage} if usage is not None else {}),
		                                                       **{k: v for k, v in (("tests", tests), ("images", images), ("not_verified", not_verified), ("worked_minutes", worked_minutes), ("evidence", evidence)) if v is not None}})
	def context(self, tid, brief=False, ticket=True):  # ticket=False = what a claim gets (its reply already holds body and notes)
		return self._call("GET", f"/tickets/{tid}/context", ticket="1" if ticket else None, brief="1" if brief else None)
	def knowledge(self): return self._call("GET", "/knowledge")
	def read_doc(self, path): return self._call("GET", "/doc?" + urllib.parse.urlencode({"path": path}))  # not path=: _call's own 2nd argument is named path
	def get_doc(self, path): return self._call("GET", "/docs/" + urllib.parse.quote(path))
	def write_doc(self, path, text, expected=None, by="human", ticket=None, reason=""):
		return self._call("PUT", "/docs/" + urllib.parse.quote(path), {"text": text, "by": by, "ticket": ticket, "reason": reason}, headers={"If-Match": expected} if expected else None)
	def doc_edits(self): return self._call("GET", "/doc-edits")
	def accept_doc_edit(self, eid, by): return self._call("POST", f"/doc-edits/{eid}/accept", {"by": by})
	def reject_doc_edit(self, eid, by, reason=""): return self._call("POST", f"/doc-edits/{eid}/reject", {"by": by, "reason": reason})
	def read_docs(self, paths): return self._call("GET", "/docs?" + urllib.parse.urlencode([("path", p) for p in paths]))
	def attach(self, tid, name, content): return self._call("POST", f"/tickets/{tid}/files", {"name": name, "content": content})
	def attach_image(self, tid, data, by=None, filename=None):
		return self._call("POST", f"/tickets/{tid}/media", {"data": base64.b64encode(data).decode(), "by": by, "name": filename}, timeout=120)
	def images(self, tid): return self._call("GET", f"/tickets/{tid}/media")
	def image(self, tid, name): return self._call("GET", f"/tickets/{tid}/media/{urllib.parse.quote(name)}", raw=True)
	def detach_image(self, tid, name, by=None): return self._call("DELETE", f"/tickets/{tid}/media/{urllib.parse.quote(name)}", by=by)


def _pairs(s, url, tid, agent, pairs) -> list[dict]:
	"""complete --pair BEFORE AFTER CAPTION: a local file is uploaded first (attach-image; its file name is its label) and the pair
	names the stored image; anything else is passed as an image name or label already on the ticket. BEFORE "-" = none."""
	def ref(x):
		f = Path(x)
		if x != "-" and f.is_file():
			return (s.attach_image(tid, f.read_bytes(), agent, f.name) if url else media.add(s, tid, f.read_bytes(), by=agent, filename=f.name))["name"]
		return x
	return [{**({"before": ref(b)} if b != "-" else {}), "after": ref(af), "caption": cap} for b, af, cap in pairs]


def blind(g: dict) -> dict:
	"""The lint part of GET knowledge (API-22): open tickets with no doc of their own (`no_docs`, each with the docs suggest() offers:
	add one with `update ID --json '{"docs": [...]}'`) and broken doc references, without the graph."""
	title = {t["id"]: t["title"] for t in g["tickets"]}
	sug = g.get("suggest") or {}
	return {"no_docs": [{"id": i, "title": title.get(i), "suggested": [x["path"] for x in sug.get(i, []) if not x.get("weak")]} for i in g["no_docs"]],
	        "broken": g["broken"]}


def _utf8_out() -> None:
	# Piped output on Windows defaults to the ANSI code page (cp1252), which cannot encode "→" and friends:
	# the command had already run (a claim was taken) and then printing it crashed. JSON readers expect UTF-8 anyway.
	for f in (sys.stdout, sys.stderr):
		if (getattr(f, "encoding", None) or "").lower().replace("-", "") != "utf8" and hasattr(f, "reconfigure"):
			f.reconfigure(encoding="utf-8")


def _stdin_password() -> str:
	pw = sys.stdin.readline().rstrip(chr(13) + chr(10))
	if not pw:
		raise st.TicketError("no password on stdin")
	return pw


def _db(a) -> list[dict]:
	"""db status / db upgrade: one row per database; one that fails says why in its row, the others still run."""
	from . import mongo, sql  # noqa: PLC0415
	mode = "status" if a.dcmd == "status" else "upgrade"
	b = bd.from_env()
	rows, todo = [], a.url or None
	if todo is None:
		try:
			rows.append(b.system.schema(mode))
		except st.TicketError as e:
			rows.append({"database": f"the system database {b.system.where}", "error": str(e)})
		todo = b.databases()
	for u in todo:
		if isinstance(u, tuple):
			rows.append({"database": f"connector {u[0]}", "error": u[1]})
			continue
		try:
			rows.append((mongo if u.startswith("mongodb") else sql).schema(u, mode))
		except st.TicketError as e:
			rows.append({"database": connectors.describe(u), "error": str(e)})
	return rows


def _system(a) -> dict | list:
	b = bd.from_env()
	sysdb = b.system
	if a.scmd == "info":
		return sysdb.info()
	if a.scmd == "key":
		return sysdb.key_status()
	if a.scmd == "boards":
		return sysdb.boards()
	if a.scmd == "add-board":
		return b.register(a.id, a.location, a.connector, a.title)
	if a.scmd == "remove-board":
		return b.unregister(a.id)
	if a.scmd == "connectors":
		return sysdb.connectors()
	if a.scmd == "add-connector":
		return sysdb.add_connector(a.name, a.url, _stdin_password() if a.password_stdin else None)
	if a.scmd == "set-password":
		if a.clear == a.password_stdin:
			raise st.TicketError("pass --password-stdin (and the password on stdin) or --clear")
		return sysdb.set_password(a.name, None if a.clear else _stdin_password())
	if a.scmd == "purge":
		if a.now and not a.yes:
			raise st.TicketError(f"--now moves {a.now} to the trash at once, with no undo in unblockd: add --yes if you mean it")
		return b.purge_due(a.now, force=bool(a.now))
	if a.scmd == "check-bucket":
		from . import s3  # noqa: PLC0415
		bk = s3.bucket(a.name)
		bk.check()
		return {"connector": a.name, "bucket": bk.bucket, "host": bk.host, "ok": True}
	return sysdb.remove_connector(a.name)


BOARD_STATES = {"archive": "archived", "unarchive": "active", "delete": "deleting", "restore": "active"}


def _boards(a) -> dict:
	"""boards archive | unarchive | delete | restore ID: on the server named by UNBLOCKD_URL (as the key's person), else here,
	straight on the system database (trusted, like `users`)."""
	state = BOARD_STATES[a.bcmd]
	by = a.agent or a.by  # a worker-shaped name (an agent profile's) is refused: a person's action
	url = os.environ.get("UNBLOCKD_URL")
	if url:
		return Remote(url, sy.env("UNBLOCKD_TOKEN")).board_state(a.id, state, by)
	return bd.from_env().set_state(a.id, state, by=by or "cli")


def _users(a) -> dict | list:
	"""users / members / keys: the local, trusted side of sign-in (users.py), straight on the system database."""
	from . import users as us  # noqa: PLC0415
	b = bd.from_env()
	u = us.Users(b.system, lambda: us.profile_names(b))
	reading = (a.cmd, getattr(a, "ucmd", None) or getattr(a, "mcmd", None) or getattr(a, "kcmd", None)) in (
		("users", "status"), ("users", "list"), ("users", "audit"), ("members", "list"), ("keys", "list"))
	if reading:  # a read never creates or upgrades the system database
		if not b.system.exists():
			if a.cmd == "users" and a.ucmd == "status":
				return {"system_database": b.system.where, "users": 0, "UNBLOCKD_USERS": os.environ.get(us.ENV) or None,
				        "sign_in_at_next_start": us.wanted() == "on", "note": "no system database yet: the first start or `users add` creates it"}
			return []
		have = b.system.schema("status")
		if have.get("error") or int(have.get("schema") or 0) < int(have.get("latest") or 0):
			raise st.TicketError(f"{b.system.where} is at schema {have.get('schema')}, this version needs {have.get('latest')}: "
			                     "run python -m unblockd.cli db upgrade first (or start the server, which upgrades it)")
	if a.cmd == "members":
		if a.mcmd == "list":
			return u.members(a.board)
		if a.mcmd == "add":
			if a.board not in b.all():
				raise st.NotFound(f"no board {a.board!r} on this server: {', '.join(b.all()) or 'none yet'}")
			return u.set_member(a.board, a.user, a.role, by="cli")
		return u.remove_member(a.board, a.user, by="cli")
	if a.cmd == "keys":
		if a.kcmd == "add":
			out = u.add_key(a.user, a.label or "", by="cli")
			return {**out, "note": "the key is shown once: put it where the client reads it (UNBLOCKD_TOKEN for a remote CLI, the MCP client's Authorization header)"}
		if a.kcmd == "list":
			return u.keys(a.user)
		return u.revoke_key(a.id, by="cli")
	c = a.ucmd
	if c == "add":
		first = u.count() == 0
		out = u.add(a.name, a.display or "", a.admin, by="cli")
		out["note"] = "a one-time password: they choose their own at the first sign-in"
		if first and us.wanted() != "on":
			out["note"] += ". This is the first user: restart the server to turn sign-in on"
		return out
	if c == "list":
		return u.list()
	if c == "reset":
		return {**u.update(a.name, reset_password=True, by="cli"), "note": "a one-time password: they choose their own at the next sign-in"}
	if c in ("disable", "enable"):
		return u.update(a.name, disabled=c == "disable", by="cli")
	if c == "admin":
		if a.on == a.off:
			raise st.TicketError("say --on (make a server admin) or --off")
		return u.update(a.name, server_admin=a.on, by="cli")
	if c == "remove":
		return u.remove(a.name, by="cli", every=a.all)
	if c == "audit":
		return u.audit(a.limit)
	if c == "unlock":
		return u.unlock(a.name, by="cli")
	n = u.count()
	want = us.wanted()
	return {"system_database": b.system.where, "users": n, "UNBLOCKD_USERS": os.environ.get(us.ENV) or None,
	        "sign_in_at_next_start": want == "on" or (want is None and n > 0)}


def main(argv: list[str] | None = None) -> int:
	_utf8_out()
	argv = sys.argv[1:] if argv is None else list(argv)
	as_json = _Parser.JSON = _json_mode(argv)
	ap = _Parser(prog="unblockd.cli")
	ap.add_argument("--version", action="version", version=f"unblockd {__version__}")
	ap.add_argument("--dir", default=sy.env("TICKETS_DIR", "tickets"))
	ap.add_argument("--json", dest="json_out", action="store_true", help="errors as one JSON object on stdout (default when stdout is not a terminal)")
	sub = ap.add_subparsers(dest="cmd", required=True)
	ls = sub.add_parser("list", help="open tickets (not done) unless --status or --all")
	which = ls.add_mutually_exclusive_group()
	which.add_argument("--status", help="todo|doing|pending|review|done, or open (the default: every one but done)")
	which.add_argument("--all", action="store_true", help="done tickets too")
	for f in ("pillar", "owner", "priority", "tag", "agent", "parent", "milestone"):
		ls.add_argument(f"--{f}")
	ls.add_argument("-q", help="words that must ALL appear in one ticket")
	ls.add_argument("--ids", help="exactly these tickets, comma or space separated (API-23)")
	ls.add_argument("--touches", help="a path or glob: tickets whose touches overlap it (the claim rule); rows add touches + holder")
	ls.add_argument("--component", help="an architecture component key: tickets that name it or touch its paths")
	ls.add_argument("--fields", help="extra keys per row, comma list (e.g. touches,parent,done_when); body and notes only when named")
	ls.add_argument("--limit", type=int, help="at most N rows")
	ls.add_argument("--stale-days", type=int, help="only todo tickets with no event and no edit for N days (rows add idle_days): work that may have landed under another ticket")
	nx = sub.add_parser("next")
	nx.add_argument("--owner")
	nx.add_argument("--pillar")
	nx.add_argument("--agent")
	nx.add_argument("--tag")
	nx.add_argument("--limit", type=int, default=5)
	sub.add_parser("plan").add_argument("--per-agent", type=int, default=3)
	sub.add_parser("roadmap")
	ov = sub.add_parser("overlaps", help="claims refused because touches overlapped a live claim, top (ticket, holder) pairs by count (CORE-91)")
	ov.add_argument("--reset", action="store_true", help="empty the counts (shows what they held)")
	ov.add_argument("--limit", type=int, default=20)
	ut = sub.add_parser("usage-from-transcript", help="sum a Claude Code transcript's token usage since the ticket's claim: prints the JSON complete --usage takes (AI-65)")
	ut.add_argument("--ticket", help="the claimed ticket: its live claim's claimed_at is where the sum starts (not needed with --since)")
	ut.add_argument("--transcript", required=True, help="the session's .jsonl (a Claude Code hook gets it as transcript_path)")
	ut.add_argument("--since", help="UTC ISO start instead of the claim's")
	ut.add_argument("--until", help="UTC ISO end (default: the newest reply)")
	sub.add_parser("digest", help="While you were away: what happened since --since, one row per ticket, grouped").add_argument(
		"--since", help="ISO time, 24h, 7d or monday (default 24h)")
	sub.add_parser("health", help="is the board reachable? local: the folder exists; remote (UNBLOCKD_URL): GET /healthz. Exit 1 when down")
	mm = sub.add_parser("migrate-milestones", help="move tickets from a version epic (parent) to a milestone: REL-1=v0.1 REL-2=v0.2 ...")
	mm.add_argument("pairs", nargs="+", metavar="PARENT=KEY")
	sub.add_parser("get").add_argument("id")
	cr = sub.add_parser("create")
	cr.add_argument("--prefix")
	cr.add_argument("--id")
	cr.add_argument("--title", required=True)
	cr.add_argument("--json", default="{}")
	cr.add_argument("--agent", help="the worker creating it: the board's schema is strict for agents, and its ticket may park as a proposal until a human accepts it")
	cr.add_argument("--component", action="append", help="a component key of the board's architecture (repeatable)")
	cr.add_argument("--guideline", action="append", help="a limit on how to work it, e.g. 'work in branch feat/x' (repeatable, max 10)")
	cr.add_argument("--milestone", help="the roadmap milestone key (milestones in unblockd.json)")
	cr.add_argument("--skill", action="append", help="a skill name from the board's registry (repeatable)")
	cr.add_argument("--mcp", action="append", help="an MCP server name from the board's registry (repeatable)")
	cr.add_argument("--request-id", help="a fresh id for this create: a retry with the same id returns the ticket it made (already: true)")
	cm = sub.add_parser("create-many", help='several tickets in one all-or-nothing step: a JSON array of ticket objects (prefix or id + fields); blocked_by / parent may say "#N" = the Nth item')
	cm.add_argument("--file", required=True, help="path to the JSON array, or - for stdin")
	cm.add_argument("--agent", help="the worker creating them (strict schema, proposal gate), as for create")
	up = sub.add_parser("update")
	up.add_argument("id")
	up.add_argument("--json", default="{}")
	up.add_argument("--component", action="append", help="set the ticket's components to these keys (repeatable)")
	up.add_argument("--guideline", action="append", help="set the ticket's guidelines to these lines (repeatable)")
	up.add_argument("--milestone", help="set the roadmap milestone key; - clears it")
	up.add_argument("--skill", action="append", help="set the ticket's skills to these registry names (repeatable)")
	up.add_argument("--mcp", action="append", help="set the ticket's MCP servers to these registry names (repeatable)")
	up.add_argument("--agent", help="the worker making the change: it can't change, split or delete a ticket another agent holds")
	up.add_argument("--by", help="who a human change is by (recorded when it moves the ticket to done)")
	up.add_argument("--rev", type=int, help="the rev you last read: refused (code conflict) if the ticket was written since")
	ub = sub.add_parser("update-board", help='change the board settings (unblockd.json): a JSON object {key: value | null}; each key replaced whole, null = back to the default')
	ub.add_argument("changes", nargs="?", help="the JSON object (or use --file)")
	ub.add_argument("--file", help="path to the JSON object, or - for stdin")
	ub.add_argument("--by", default="human", help="who changes it (a worker name like backend-1 is refused)")
	ub.add_argument("--expected", help="the settings sha you read (board meta settings_sha / an earlier reply's sha): refused (code conflict) if they changed since")
	rp = sub.add_parser("report", help="a person adds the summary a done ticket was closed without (moved to done by hand, not with complete)")
	rp.add_argument("id")
	rp.add_argument("summary")
	rp.add_argument("--by", default="human")
	rp.add_argument("--file", action="append", help="a path that changed (repeatable)")
	rp.add_argument("--ref", action="append", help="a PR / commit / URL (repeatable)")
	um = sub.add_parser("update-many", help='several tickets in one all-or-nothing step: a JSON array of {"id", "changes", "expected_rev"?}')
	um.add_argument("--file", required=True, help="path to the JSON array, or - for stdin")
	um.add_argument("--agent", help="the worker making the changes (holder rule and worker limits, as for update)")
	um.add_argument("--by", help="who a human change is by (as update)")
	cl = sub.add_parser("claim")
	cl.add_argument("--agent", required=True)
	cl.add_argument("--id")
	cl.add_argument("--profile")
	cl.add_argument("--note", default="")
	cl.add_argument("--wait", type=float, default=0, help=f"seconds (<= {st.WAIT_MAX}): on a conflict, wait for a claim in the way to free up instead of returning at once")
	pr = os.environ.get("UNBLOCKD_PRINCIPAL")
	cl.add_argument("--principal", default=pr, help="the human owner you work for (default: env UNBLOCKD_PRINCIPAL)")
	cl.add_argument("--branch", default=os.environ.get("UNBLOCKD_BRANCH"), help="the git branch you work on in your own worktree (default: env UNBLOCKD_BRANCH): "
	                "an overlap with a claim on another branch is then a warning, not a refusal")
	for name, extra in (("heartbeat", "--note"), ("release", "--reason"), ("ask", "--question"), ("complete", "--summary")):
		x = sub.add_parser(name)
		x.add_argument("id")
		x.add_argument("--agent", required=True)
		x.add_argument(extra, required=name in ("ask", "complete"), default="")
		if name == "heartbeat":
			x.add_argument("--until", help="UTC ISO time a long run ends: the claim stays alive until then (capped at lease_max_minutes)")
			x.add_argument("--step", help="short label of the step that starts now (\"unit tests\"): the board times it and, once it knows it, suggests an until (step_hint)")
		if name == "release":
			x.add_argument("--missing", default="", help="a tool you need and do not have")
			x.add_argument("--why", default="", help="with --missing: one line on what you needed it for")
			x.add_argument("--outcome", choices=("stuck", "failed_check", "handoff"), help="stuck = could not do it, failed_check = a test or gate failed, handoff = given on on purpose")
		x.add_argument("--principal", default=pr, help="same as claim (default: env UNBLOCKD_PRINCIPAL)" + ("; only used by --next" if name == "ask" else ""))
		if name != "heartbeat":
			x.add_argument("--request-id", help="a fresh id for this write: a retry with the same id changes nothing and answers already: true")
			x.add_argument("--next", action="store_true", help="then claim the next ticket in the same run: prints {done, next}")
			x.add_argument("--branch", default=os.environ.get("UNBLOCKD_BRANCH"), help="with --next: same as claim")
	cp = sub.choices["complete"]
	cp.add_argument("--file", action="append", help="a path you changed (repeatable)")
	cp.add_argument("--ref", action="append", help="a PR / commit / URL (repeatable)")
	cp.add_argument("--handoff", help="what tickets waiting on this one must know")
	cp.add_argument("--touched", action="append", help="a path you really edited (repeatable): ones outside the ticket's touches, or in another doing ticket's, are warned about")
	cp.add_argument("--closes", action="append", help="another open ticket this work also finished: it goes to done under this one (repeatable; all or nothing)")
	cp.add_argument("--usage", help="JSON {input, output, cache_read?, cache_write?, model?, source, from?, to?, opened?, opened_bash?}: token counters MEASURED by a hook, orchestrator or person (usage-from-transcript prints one); never estimate")
	cp.add_argument("--worked-minutes", type=int, help="how long the work took, when the claim also covered waiting (default: from your first heartbeat)")
	cp.add_argument("--test", action="append", help="evidence: a command and its last line, e.g. 'python -m unittest -> OK' (repeatable)")
	cp.add_argument("--image", action="append", help="evidence: a screenshot path (repeatable)")
	cp.add_argument("--pair", nargs=3, action="append", metavar=("BEFORE", "AFTER", "CAPTION"),
	                help="a before / after pair of images (repeatable, AI-72): each an image on the ticket (name or label) or a local file, "
	                     "uploaded first (its file name = its label: what it shows, e.g. drawer-light-1400.png); BEFORE - = nothing before"),
	cp.add_argument("--not-verified", action="append", help="what you did not check (repeatable; \"\" = nothing left unverified)")
	cp.add_argument("--followup", help="JSON {title, done_when?, blocked_by?, body?, priority?, touches?}: the part left to do becomes its own ticket, ready once blocked_by is done")
	sub.add_parser("agents")
	cx = sub.add_parser("context", help="what to read before working a ticket: its docs, body and notes; several ids = each shared board doc sent once")
	cx.add_argument("id", nargs="+")
	cx.add_argument("--brief", action="store_true", help="no doc text: fields, doc paths, what would be sent (`sent`) and outlines; read_doc what you need")
	sub.add_parser("knowledge", help="tickets that would start blind (no doc of their own) and broken doc references")
	sub.add_parser("doc", help="print a repo doc; several paths = one reply {docs} within the board's context_budget").add_argument("path", nargs="+")
	pd = sub.add_parser("put-doc", help="write a doc (.md / .txt): into the repo on a folder board, into the database on a database board")
	pd.add_argument("path")
	pd.add_argument("--file", required=True, help="the doc's whole new text: a local file, or - for stdin")
	pd.add_argument("--sha", help="the sha you last read (`doc PATH` prints it): needed to change an existing doc; none = create")
	pd.add_argument("--by", default="human", help="a worker's name (a profile's) proposes the edit instead: a person accepts it in Needs you")
	pd.add_argument("--ticket", help="the ticket the edit is for (a worker: one it holds); named in the doc event")
	pd.add_argument("--reason", default="", help="one line for the person reviewing a worker's edit")
	dx = sub.add_parser("doc-edits", help="workers' doc edits waiting for a person; --accept ID / --reject ID to decide one")
	dx.add_argument("--accept")
	dx.add_argument("--reject")
	dx.add_argument("--reason", default="")
	dx.add_argument("--by", default="human")
	at = sub.add_parser("attach")
	at.add_argument("id")
	at.add_argument("file")
	at.add_argument("--name")
	ai = sub.add_parser("attach-image", help="put an image (PNG / JPEG / WebP / GIF) on a ticket; PNG / JPEG become WebP when Pillow is installed")
	ai.add_argument("id")
	ai.add_argument("file")
	ai.add_argument("--by", default=os.environ.get("UNBLOCKD_AGENT"))
	sub.add_parser("images", help="a ticket's images").add_argument("id")
	gi = sub.add_parser("image", help="save one of a ticket's images to a file")
	gi.add_argument("id")
	gi.add_argument("name")
	gi.add_argument("--out", required=True, help="the file to write")
	di2 = sub.add_parser("detach-image", help="delete one of a ticket's images")
	di2.add_argument("id")
	di2.add_argument("name")
	di2.add_argument("--by", default=os.environ.get("UNBLOCKD_AGENT"))
	sp = sub.add_parser("split")
	sp.add_argument("id")
	sp.add_argument("--title", action="append", default=[])
	sp.add_argument("--sequential", action="store_true")
	sp.add_argument("--by")
	sp.add_argument("--parts", help='instead of --title: a JSON array file (or - for stdin) of parts [{"title", "done_when", "touches", "body", "blocked_by": ["#1"]}]')
	sp.add_argument("--claim", type=int, help="with --by: claim part K (1-based) in the same step")
	sp.add_argument("--principal", default=pr, help="with --claim: the human owner you work for (default: env UNBLOCKD_PRINCIPAL)")
	sp.add_argument("--branch", default=os.environ.get("UNBLOCKD_BRANCH"), help="with --claim: same as claim")
	de = sub.add_parser("delete")
	de.add_argument("id")
	de.add_argument("--agent", help="the worker deleting: it can't delete a ticket another agent holds")
	no = sub.add_parser("note")
	no.add_argument("id")
	no.add_argument("text")
	no.add_argument("--by", default="human")
	no.add_argument("--kind", default="note", help="note | decision (a choice and why) | finding (cause, error, fact) | warning (don't do X); the last three are pinned")
	no.add_argument("--pin", action="store_true", help="pin it: always sent to the next worker")
	no.add_argument("--reply-to", type=int, help="the note number this answers")
	no.add_argument("--supersedes", type=int, help="the pinned note number this one replaces")
	no.add_argument("--request-id", help="a fresh id for this note: a retry with the same id adds nothing (already: true)")
	dm = sub.add_parser("dismiss", help="a person read late notes on a finished ticket (Needs you lists a person's note on a done ticket): stop listing them")
	dm.add_argument("id")
	dm.add_argument("notes", nargs="+", type=int, metavar="N")
	dm.add_argument("--by", default="human")
	dm.add_argument("--undo", action="store_true")
	for name in ("answer", "reject", "accept", "approve"):
		x = sub.add_parser(name)
		x.add_argument("id")
		if name not in ("accept", "approve"):
			x.add_argument("text")
		x.add_argument("--by", default="human")
	sub.add_parser("docs", help="print the reference (docs/reference.md, installed with unblockd) or one section: docs architecture").add_argument(
		"section", nargs="?", default="", help="a heading or the start of one; unknown = the list of sections")
	am = sub.add_parser("agents-md", help="print the short block for a project's CLAUDE.md / AGENTS.md that tells every agent session to claim, heartbeat and complete")
	am.add_argument("--board", help="board id to name (default: the board's own id)")
	am.add_argument("--write", metavar="FILE", help="append the block to FILE between markers (refused when they are already there; the rest of FILE is untouched)")
	mg = sub.add_parser("migrate", help="copy a board to another place: a folder, sqlite:///x.db#board, postgres://...#board, mongodb://...#board")
	mg.add_argument("--from", dest="src", required=True, help="where the board is now (a folder or a database URL + #board)")
	mg.add_argument("--to", dest="dst", required=True, help="where it goes; must be empty unless --force")
	mg.add_argument("--force", action="store_true", help="REPLACE whatever board is at --to")
	sysp = sub.add_parser("system", help="the system database (UNBLOCKD_SYSTEM_DB, default ~/.unblockd/system.db): registered boards and connectors")
	ss = sysp.add_subparsers(dest="scmd", required=True)
	ss.add_parser("info", help="where it is, its schema version, how many boards and connectors")
	ss.add_parser("key", help="where the secret key comes from, its fingerprint (never the key) and whether it reads the stored passwords")
	ss.add_parser("boards", help="the registered boards")
	ab = ss.add_parser("add-board", help="register a board: it appears in the board list next to the scanned ones")
	ab.add_argument("id")
	ab.add_argument("--location", default="", help="a folder, or a database URL + #board (no password: use a connector)")
	ab.add_argument("--connector", help="a registered connector; --location is then the board's key in it (default: the id)")
	ab.add_argument("--title", default="")
	ss.add_parser("remove-board", help="unregister a board (its tickets stay where they are)").add_argument("id")
	ss.add_parser("connectors", help="the registered database addresses")
	ac = ss.add_parser("add-connector", help="register a database address boards can live in, or a bucket database boards keep attachments in")
	ac.add_argument("name")
	ac.add_argument("url", help="sqlite:///path.db, postgres://user@host/db or mongodb://host/db (no #board), or s3://ACCESS_KEY_ID@host/bucket[/prefix]?region=R "
	                "(s3+http:// = plain HTTP; the secret access key is the password); a password in it is taken out and stored encrypted")
	ac.add_argument("--password-stdin", action="store_true", help="read the password from stdin (keeps it out of shell history); stored encrypted, never shown again")
	sp_ = ss.add_parser("set-password", help="store (encrypted) or clear a connector's password: after a lost secret key, or a new database password")
	sp_.add_argument("name")
	sp_.add_argument("--password-stdin", action="store_true", help="read it from stdin")
	sp_.add_argument("--clear", action="store_true", help="remove the stored password")
	ss.add_parser("remove-connector", help="refused while a registered board uses it").add_argument("name")
	ss.add_parser("check-bucket", help="an s3 connector: does the bucket answer with its keys (HEAD bucket)").add_argument("name")
	x = ss.add_parser("purge", help="move every deleted board past its 24 h to the trash now (the web and HTTP MCP servers do it every 5 min; for cron)")
	x.add_argument("--now", metavar="ID", help="this deleted board, without waiting for its 24 h (on the server only; needs --yes)")
	x.add_argument("--yes", action="store_true", help="confirm --now: no undo in unblockd after it")
	bp = sub.add_parser("boards", help="archive a board (read-only), delete it (hidden, restorable for 24 h, then moved to the trash) or restore it")
	bs = bp.add_subparsers(dest="bcmd", required=True)
	for name, what in (("archive", "read-only: every write refused until unarchived"), ("unarchive", "writable again"),
	                   ("delete", "hidden now; restore it within 24 h, after that its tickets folder moves to <root>/.unblockd-trash"),
	                   ("restore", "undo delete (members kept)")):
		x = bs.add_parser(name, help=what)
		x.add_argument("id")
		x.add_argument("--by", help="who does it (recorded in the audit list); a worker's name is refused")
		x.add_argument("--agent", help="the same as --by")
	usp = sub.add_parser("users", help="local users who sign in to the web board (the system database; trusted: no sign-in here)")
	uss = usp.add_subparsers(dest="ucmd", required=True)
	x = uss.add_parser("add", help="a new user with a one-time password (printed once)")
	x.add_argument("name")
	x.add_argument("--admin", action="store_true", help="a server admin: admin on every board, manages users")
	x.add_argument("--display", default="", help="the name the board shows")
	uss.add_parser("list", help="every user with their boards and roles")
	for name, what in (("reset", "a new one-time password (their sessions end)"), ("disable", "they can't sign in; their keys stop"), ("enable", "undo disable")):
		uss.add_parser(name, help=what).add_argument("name")
	x = uss.add_parser("admin", help="make (--on) or unmake (--off) a server admin")
	x.add_argument("name")
	x.add_argument("--on", action="store_true")
	x.add_argument("--off", action="store_true")
	x = uss.add_parser("remove", help="delete a user (memberships, keys, sessions too); the last one only with --all, which turns sign-in off at the next restart")
	x.add_argument("name")
	x.add_argument("--all", action="store_true")
	uss.add_parser("unlock", help="forget NAME's failed sign-ins (running servers too, within seconds)").add_argument("name")
	uss.add_parser("status", help="how many users, and whether the next server start has sign-in on")
	uss.add_parser("audit", help="the log of user, member, key and password changes, newest first").add_argument("--limit", type=int, default=100)
	mp = sub.add_parser("members", help="who may use a board when sign-in is on, with which role (viewer < member < admin)")
	ms = mp.add_subparsers(dest="mcmd", required=True)
	ms.add_parser("list").add_argument("board")
	x = ms.add_parser("add", help="add a person to a board, or change their role")
	x.add_argument("board")
	x.add_argument("user")
	x.add_argument("role", choices=("viewer", "member", "admin"))
	x = ms.add_parser("remove")
	x.add_argument("board")
	x.add_argument("user")
	kp = sub.add_parser("keys", help="personal keys: what a person's CLI, scripts and agents send instead of a password")
	ks = kp.add_subparsers(dest="kcmd", required=True)
	x = ks.add_parser("add", help="a new key for USER, printed once")
	x.add_argument("user")
	x.add_argument("--label", default="", help="what it is for (\"laptop CLI\", \"CI\")")
	ks.add_parser("list", help="keys (not revoked), of one user or everyone").add_argument("user", nargs="?")
	ks.add_parser("revoke").add_argument("id")
	dbp = sub.add_parser("db", help="database schema versions: the system database and every database boards live in (built-in upgrades)")
	dbs = dbp.add_subparsers(dest="dcmd", required=True)
	for name, what in (("status", "each database's schema version and the one this unblockd needs; changes nothing"),
	                   ("upgrade", "apply the missing upgrade steps (what a start does, unless UNBLOCKD_AUTO_UPGRADE=0)")):
		x = dbs.add_parser(name, help=what)
		x.add_argument("--url", action="append", default=[], help="only this database (sqlite:///..., postgres://..., mongodb://...); repeatable")
	try:
		a = ap.parse_args(argv)
	except _Usage as e:
		return _fail(e, True)
	if a.cmd == "db":
		try:
			out = _db(a)
		except st.TicketError as e:
			return _fail(e, as_json)
		print(json.dumps(out, indent=2, ensure_ascii=False))
		return 1 if any(r.get("error") for r in out) else 0

	if a.cmd in ("users", "members", "keys"):  # sign-in's data in the system database (--dir is not used)
		try:
			out = _users(a)
		except st.TicketError as e:
			return _fail(e, as_json)
		print(json.dumps(out, indent=2, ensure_ascii=False))
		return 0

	if a.cmd == "boards":  # a board's state in the system database (--dir is not used)
		try:
			out = _boards(a)
		except st.TicketError as e:
			return _fail(e, as_json)
		print(json.dumps(out, indent=2, ensure_ascii=False))
		return 0

	if a.cmd == "system":  # unblockd's own data, not a board (--dir is not used)
		try:
			out = _system(a)
		except st.TicketError as e:
			return _fail(e, as_json)
		print(json.dumps(out, indent=2, ensure_ascii=False))
		return 0

	if a.cmd == "docs":  # needs no board: the reference this install carries (DOCS-31)
		try:
			text = kn.reference(a.section)
		except st.TicketError as e:
			return _fail(e, as_json)
		if _json_flag(argv):  # asked for JSON: one object. Piped without --json the text stays markdown, so `docs > ref.md` is the file
			print(json.dumps({"path": kn.REFERENCE.as_posix(), "section": a.section or None, "text": text}, ensure_ascii=False))
			return 0
		raw = getattr(sys.stdout, "buffer", None)
		if raw is None:  # a StringIO (tests): text as is
			sys.stdout.write(text)
		else:  # bytes, so Windows' text mode does not turn every \n into \r\n: the output is the file's own bytes
			sys.stdout.flush()
			raw.write(text.encode("utf-8"))
			raw.flush()
		return 0
	if a.cmd == "usage-from-transcript" and (a.since or not a.ticket):  # needs no board
		return _print_usage(a, a.since, as_json)
	if a.cmd == "migrate":  # needs no board of its own (--dir is not used)
		try:
			if (row := bd.state_for(a.dst)) is not None:
				raise st.TicketError(f"{connectors.describe(a.dst)} is board {row['board']}, which is {row['state']}: "
				                     f"{'unarchive' if row['state'] == 'archived' else 'restore'} it first (python -m unblockd.cli boards "
				                     f"{'unarchive' if row['state'] == 'archived' else 'restore'} {row['board']})")
			out = connectors.migrate(a.src, a.dst, force=a.force)
		except st.TicketError as e:
			return _fail(e, as_json)
		print(json.dumps(out, indent=2, ensure_ascii=False))
		return 0
	try:
		url = os.environ.get("UNBLOCKD_URL")
		if not url and not connectors.is_db(a.dir) and not Path(a.dir).is_dir():  # creating it would hand a worker an empty board (e.g. in a git worktree where tickets/ is not committed)
			raise st.TicketError(f"no board at {Path(a.dir).resolve()}: run from the project root, or pass --dir / set TICKETS_DIR to the tickets folder "
			                     "(in a git worktree, the main checkout's). To start a new board, create the folder first.")
		s = Remote(url, sy.env("UNBLOCKD_TOKEN"), os.environ.get("UNBLOCKD_BOARD")) if url else \
			st.Store(a.dir, [p for p in os.environ.get("UNBLOCKD_LEGACY", "").split(os.pathsep) if p])
		if not url:  # archived: read-only; deleted: no board; states unreadable: read-only (CORE-170)
			try:
				row = bd.state_for(a.dir)
			except st.TicketError as e:
				row, s.archived = None, f"{e}: writes are refused until it can be read"
			if row is not None and row["state"] != "archived":
				raise st.TicketError(bd.deleted_msg(row["board"], row["purge_after"]))
			if row is not None:
				s.archived = bd.archived_msg(row["board"])
		ctx = (lambda tid: kn.lean(s.context(tid, ticket=False))) if url else lambda tid: kn.lean(kn.context(s, tid))  # a claim's: its reply holds body, notes, done_when
		ses = os.environ.get("UNBLOCKD_SESSION") or None  # CORE-88: the worker session's id; unset = no session check (one command per process)
		with_ctx = lambda got: {**got, "context": ctx(got["id"])} if "id" in got else got  # no id = {ticket: null, reason, counts}
		if a.cmd == "list":
			keep = st.list_fields(a.fields, matched=bool(a.touches or a.component), idle=a.stale_days is not None)
			res = s.list(status=None if (a.all or (a.ids and not a.status)) else (a.status or "open"), pillar=a.pillar, owner=a.owner, priority=a.priority, q=a.q, tag=a.tag, agent=a.agent, parent=a.parent, milestone=a.milestone,
			             limit=a.limit, touches=a.touches, component=a.component, ids=a.ids, **({"stale_days": a.stale_days} if a.stale_days is not None else {}))  # --ids: exactly those, done ones too
			if a.q and not res:
				others = any(x not in (None, "") for x in (a.status, a.pillar, a.owner, a.priority, a.tag, a.agent, a.parent, a.milestone, a.touches, a.component, a.ids))
				print(f"hint: {st.q_hint(a.q, others)}", file=sys.stderr)  # stdout stays the JSON list
			out = [st.summarize(t, keep) for t in res]
		elif a.cmd == "next":
			out = [{**{k: t.get(k) for k in ("id", "title", "priority", "owner", "pillar", "agent")}, "score": t["score"], "unblocks": t["unblocks"]}
			       for t in s.next_ready(owner=a.owner, pillar=a.pillar, agent=a.agent, tag=a.tag, limit=a.limit)]
		elif a.cmd == "roadmap":
			out = s.roadmap()
		elif a.cmd == "overlaps":
			out = s.overlaps(reset=a.reset, limit=a.limit)
		elif a.cmd == "usage-from-transcript":
			since = ((s.get(a.ticket) or {}).get("claim") or {}).get("claimed_at")
			if not since:
				raise st.TicketError(f"{a.ticket} has no live claim to start from: pass --since (UTC ISO), or run this before complete")
			return _print_usage(a, since, as_json)
		elif a.cmd == "digest":
			out = s.digest(a.since)
		elif a.cmd == "health":
			out = s.health() if url else {"status": "ok", "version": __version__, "dir": connectors.describe(a.dir) if connectors.is_db(a.dir) else Path(a.dir).resolve().as_posix(), "tickets": len(s.list())}
		elif a.cmd == "migrate-milestones":
			pairs = [p.split("=", 1) for p in a.pairs]
			if not all(len(p) == 2 and p[0] and p[1] for p in pairs):
				raise st.TicketError("give pairs like REL-1=v0.1 (the version epic's id = the milestone key in unblockd.json)")
			out, items = {}, []
			for parent, key in pairs:  # every ticket under that epic: milestone set, parent cleared (it was the version, not a feature epic)
				out[parent] = [t["id"] for t in s.list(parent=parent)]
				items += [{"id": x, "changes": {"milestone": key, "parent": None}} for x in out[parent]]
			for i in range(0, len(items), st.UPDATE_MAX):  # update_many: all or nothing per call (one call up to UPDATE_MAX tickets)
				s.update_many(items[i:i + st.UPDATE_MAX])
		elif a.cmd == "plan":
			out = s.work_plan(per_agent=a.per_agent)
			short = lambda t: {k: t.get(k) for k in ("id", "title", "priority", "score", "idle_days") if k in t}
			for g in out["agents"]:
				g["tickets"] = [short(t) for t in g["tickets"]]
			out["unrouted"] = [short(t) for t in out["unrouted"]]
		elif a.cmd == "claim":
			got = s.claim(a.agent, tid=a.id, profile=a.profile, note=a.note, principal=a.principal, branch=a.branch, wait_s=a.wait, session=ses) if a.id else \
				s.claim_next(a.agent, profile=a.profile, note=a.note, principal=a.principal, branch=a.branch, wait_s=a.wait, session=ses)
			out = with_ctx(got)
		elif a.cmd == "heartbeat":
			box = None if url else s.inbox(a.agent, mark=True)  # remote: the server adds it
			out = s.heartbeat(a.id, a.agent, a.note, a.principal, until=a.until, session=ses, **({"step": a.step} if a.step else {}))
			if box:
				out = {**out, "inbox": box}
		elif a.cmd == "release":
			out = s.release(a.id, a.agent, a.reason, a.principal, missing=a.missing, why=a.why, request_id=a.request_id, session=ses, outcome=a.outcome)
		elif a.cmd == "ask":
			out = s.ask(a.id, a.agent, a.question, request_id=a.request_id)
		elif a.cmd == "complete":
			out = s.complete(a.id, a.agent, a.summary, files=a.file, refs=a.ref, handoff=a.handoff, principal=a.principal, request_id=a.request_id, session=ses,
			                 tests=a.test, images=a.image, not_verified=a.not_verified, worked_minutes=a.worked_minutes,
			                 **({"evidence": _pairs(s, url, a.id, a.agent, a.pair)} if a.pair else {}),
			                 **({"closes": a.closes} if a.closes else {}), **({"touched": a.touched} if a.touched else {}), **({"followup": json.loads(a.followup)} if a.followup else {}),
			                 **({"usage": _json_arg("--usage", a.usage)} if a.usage else {}))
		elif a.cmd == "agents-md":
			board = a.board or (os.environ.get("UNBLOCKD_BOARD") or "default" if url else s.config["id"])
			text = bd.agents_md(board, a.dir)
			if not a.write:
				print(text, end="")
				return 0
			out = bd.write_agents_md(a.write, text)
		elif a.cmd == "agents":
			out = s.agents_now()
		elif a.cmd == "context":
			def one(tid):
				if url:
					return s.context(tid, brief=a.brief)
				c = kn.context(s, tid, with_ticket=True)
				return kn.brief(s, c) if a.brief else c
			got = kn.dedupe_contexts([one(tid) for tid in a.id])  # FB-7: a shared board doc is sent once, later ids say sent "above"
			out = got[0] if len(got) == 1 else {"contexts": got}
		elif a.cmd == "knowledge":
			out = blind(s.knowledge() if url else kn.graph(s))
		elif a.cmd == "doc":
			if len(a.path) > 1:
				out = s.read_docs(a.path) if url else kn.read_docs(s, a.path)
			else:
				out = s.read_doc(a.path[0]) if url else kn.read_doc(s, a.path[0])
		elif a.cmd == "put-doc":
			text = sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8")
			out = (s.write_doc if url else lambda *x, **k: kn.write_doc(s, *x, **k))(a.path, text, expected=a.sha, by=a.by, ticket=a.ticket, reason=a.reason)
		elif a.cmd == "doc-edits":
			if a.accept:
				out = s.accept_doc_edit(a.accept, a.by) if url else kn.accept_doc_edit(s, a.accept, a.by)
			elif a.reject:
				out = s.reject_doc_edit(a.reject, a.by, a.reason) if url else kn.reject_doc_edit(s, a.reject, a.by, a.reason)
			else:
				out = s.doc_edits() if url else {"edits": kn.edit_items(s)}
		elif a.cmd == "attach":
			f = Path(a.file)
			out = (s.attach if url else lambda *x: kn.attach(s, *x))(a.id, a.name or f.name, f.read_text(encoding="utf-8"))
		elif a.cmd == "attach-image":
			f = Path(a.file)
			out = s.attach_image(a.id, f.read_bytes(), a.by, f.name) if url else media.add(s, a.id, f.read_bytes(), by=a.by, filename=f.name)
		elif a.cmd == "images":
			out = s.images(a.id) if url else media.listing(s, a.id)
		elif a.cmd == "image":
			data = s.image(a.id, a.name) if url else media.read(s, a.id, a.name)[0]
			Path(a.out).write_bytes(data)
			out = {"name": a.name, "bytes": len(data), "saved": a.out}
		elif a.cmd == "detach-image":
			out = s.detach_image(a.id, a.name, a.by) if url else media.remove(s, a.id, a.name, by=a.by)
		elif a.cmd == "split":
			parts = json.loads(sys.stdin.read() if a.parts == "-" else Path(a.parts).read_text(encoding="utf-8")) if a.parts else None
			out = s.split(a.id, a.title, sequential=a.sequential, by=a.by, parts=parts, claim=a.claim, principal=a.principal if a.claim else None, branch=a.branch if a.claim else None,
			              session=ses if a.claim else None)
			if out.get("claimed"):  # like claim: the part comes with what to read
				out["claimed"] = {**out["claimed"], "context": ctx(out["claimed"]["id"])}
		elif a.cmd == "answer":
			out = s.answer(a.id, a.by, a.text)
		elif a.cmd == "reject":
			out = s.reject(a.id, a.by, a.text)
		elif a.cmd == "accept":
			out = s.accept(a.id, a.by)
		elif a.cmd == "approve":
			out = s.approve(a.id, a.by)
		elif a.cmd == "dismiss":
			out = s.dismiss_notes(a.id, a.by, a.notes, undo=a.undo)
		elif a.cmd == "delete":
			out = s.delete(a.id, agent=a.agent)
		elif a.cmd == "get":
			out = s.get(a.id) if url else s.with_blockers(s.get(a.id))  # remote: GET tickets/<id> already adds them
		elif a.cmd == "create":
			out = s.create({**json.loads(a.json), "title": a.title, **{k: v for k, v in (("components", a.component), ("guidelines", a.guideline), ("skills", a.skill), ("mcp", a.mcp), ("milestone", a.milestone)) if v}}, tid=a.id, prefix=a.prefix, agent=a.agent, request_id=a.request_id)
		elif a.cmd == "create-many":
			out = s.create_many(json.loads(sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8")), agent=a.agent)
		elif a.cmd == "update-many":
			out = s.update_many(json.loads(sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8")), agent=a.agent, by=a.by)
		elif a.cmd == "update":
			out = s.update(a.id, {**json.loads(a.json), **{k: v for k, v in (("components", a.component), ("guidelines", a.guideline), ("skills", a.skill), ("mcp", a.mcp)) if v},
			                     **({"milestone": None if a.milestone == "-" else a.milestone} if a.milestone else {})}, agent=a.agent, by=a.by,
			               **({"expected_rev": a.rev} if a.rev is not None else {}))
		elif a.cmd == "update-board":
			if (a.changes is None) == (a.file is None):
				raise st.TicketError("update-board takes the JSON object as an argument or --file PATH|-, one of the two")
			out = s.update_board(json.loads(a.changes if a.file is None else sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8")), by=a.by, expected=a.expected)
		elif a.cmd == "report":
			out = s.report(a.id, a.by, a.summary, files=a.file, refs=a.ref)
		else:
			out = s.add_note(a.id, a.by, a.text, kind=a.kind, pin=a.pin, reply_to=a.reply_to, supersedes=a.supersedes, request_id=a.request_id)
		if a.cmd in ("release", "ask", "complete") and a.next:  # AI-42: one run finishes this ticket and takes the next
			try:
				out = {"done": out, "next": with_ctx(s.claim_next(a.agent, principal=a.principal, branch=a.branch, session=ses))}
			except st.TicketError as e:  # the write above landed: say so, with why no next ticket came
				out = {"done": out, "next": {"ticket": None, "error": str(e)}}
	except (st.TicketError, json.JSONDecodeError, OSError) as e:  # OSError: a --file / attach path that can't be read
		return _fail(e, as_json)
	print(json.dumps(out, indent=2, ensure_ascii=False))
	return 0


if __name__ == "__main__":
	sys.exit(main())
