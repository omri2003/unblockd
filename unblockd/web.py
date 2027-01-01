"""Board UI + REST API. Stdlib only: `python -m unblockd.web`.

GET    /api/boards                       every board (with sign-in on: yours): id, title, ticket counts, needs (items waiting on a person), role (sign-in on),
                                         state: active | archived | deleting; deleting rows ({id, title, state, purge_after}) only for who may restore them
PATCH  /api/boards/<id>                  {"state": "archived" | "active" | "deleting"} -> {id, state, purge_after?, trash? | unregister?} (board.archive /
                                         board.delete: a board admin or a server admin, never a worker; needs the system database). deleting = hidden
                                         now, restorable (state active) until purge_after (24 h), then moved to <root>/.unblockd-trash (boards.py)
POST   /api/boards                       {"id": "my-game", "title": "My game", "root"?}  (needs UNBLOCKD_ROOT; sign-in on: a server admin, or anyone with
                                         UNBLOCKD_BOARD_CREATORS=everyone; the creator becomes the board's admin)
GET    /api/needs                        every board's tickets that wait on a person (read-only, for the UI's Needs you panel):
                                         [{"id", "title", "items": [{"id", "kind": question|review|proposal|stuck|late_note, "title", "priority", "score", "unblocks",
                                         "since", "waiting_on", "missing_blockers", "stale_days" (only when stale), "done_when", "guidelines", "result", "body" (last 6000 chars), "notes" (newest 10),
                                         "late"? (review / late_note: notes that came after the work was finished, Store.late_notes)}]}], boards with items only,
                                         items: score desc, then oldest first
GET    /api/chat                         {"enabled": bool, "model": ...}
POST   /api/chat                         {"board": id, "messages": [{"role", "content"}]} -> {"reply", "tools", "refs"}
Per board, under /api/b/<board>/ ; the same paths without the prefix use the default (first) board:
GET    tickets?status=&pillar=&owner=&priority=&tag=&agent=&parent=&milestone=&q=   (milestone=- : tickets with none)
GET    next?owner=&pillar=&agent=&tag=&limit=   ready tickets ranked by priority x tickets unblocked
GET    plan?per_agent=                   ready tickets grouped by agent profile (work_plan)
GET    tickets/<id>
POST   tickets                           {"prefix": "BUG", ...fields}  or  {"id": "BUG-13", ...}; "agent"? = the creating worker (strict schema, proposal gate); a human's ticket may come back with "warnings";
                                         reply may add "similar" (ids of open look-alikes), "suggested_touches", "docs_checked" (not stored; PATCH adds the last two),
                                         "suggested_components" (unmapped open ticket on a board with components, CORE-93; PATCH too; never set by itself)
POST   tickets/hints                     {title?, body?, done_when?, docs?, touches?, components?, pillar?, prefix?, id?}  nothing written: what create / update would add -> {"similar"?: [{id, title, status, words, touches}], "suggested_touches"?: [paths], "docs_checked"?: [{path, kind, error?}], "suggested_components"?: [keys]}
POST   tickets/batch                     {"tickets": [{prefix|id, ...fields}, ...], "agent"?}  up to 50, all or nothing; blocked_by / parent may say "#N" (the Nth item) -> {"tickets", "ids": {"#1": id}, "warnings"?}
POST   tickets/<id>/accept               {"by"?}  accept an agent's proposal (400 unless proposed_by is set)
POST   tickets/<id>/approve              {"by"?}  review -> done, recording result.approved_by / approved_at (400 unless status is review; not the completer, not a worker)
PATCH  tickets/<id>                      {...fields to change, "by"?}; If-Match: <rev> (optional) = 409 if the ticket was written since you read it; to done with no result = `warnings` (finish with complete)
PATCH  tickets                           {"tickets": [{"id", "changes", "expected_rev"?}], "agent"?, "by"?}  several tickets, all or nothing (update_many)
POST   tickets/<id>/report               {"by"?, "summary", "files"?, "refs"?}  a person adds the summary a done ticket was closed without (400 unless done with no summary)
DELETE tickets/<id>                      ?agent= (holder rule), ?reason= (a human rejecting a proposal; logged)
GET    meta                              statuses, priorities, fields, config (unblockd.json), version
GET    agents                            who is working what right now + recent activity
GET    activity?ticket=&limit=&since=    the claim / heartbeat / release / expired / complete / created / done log, newest first;
                                         since=<ISO time> keeps only newer events
GET    digest?since=                     "While you were away": one row per ticket since <ISO time> | 24h | 7d | monday (default 24h),
                                         grouped {since, truncated, sections: [{key: review|stuck|finished|in_progress|new, title, rows}], counts}
POST   claim                             {"agent", "profile"?, "note"?, "principal"?: a human owner, "branch"?: your worktree's git branch, "wait_s"?: <= 120}
                                         best claimable ticket, or {ticket: null, reason...} (conflict: held_by + retry_after_s; wait_s = wait for a conflicting claim to free up)
POST   tickets/<id>/claim                {"agent", "note"?, "principal"?, "branch"?, "wait_s"?: wait for an overlapping claim to end}
POST   tickets/<id>/heartbeat            {"agent", "note"?, "principal"?, "until"? (ISO: keep the claim alive until then, capped at lease_max_minutes)}
                                         claim / heartbeat / release / complete / split also take "session"? (or header X-Unblockd-Session):
                                         the worker process's id; another session under the claim's name is warned (CORE-88)
POST   tickets/<id>/release              {"agent", "reason"?, "principal"?, "outcome"?: stuck|failed_check|handoff}
POST   tickets/<id>/ask                  {"agent", "question"}  hand a decision to a human: ends the claim, sets waiting_on
POST   tickets/<id>/notes                {"by"?, "text", "kind"?, "pin"?, "reply_to"?, "supersedes"?}  append a signed note to the ticket's notes (by defaults to "human") -> the ticket
POST   tickets/<id>/answer               {"by"?, "text"}  a human answers an ask: note "Answer to: ...", clears waiting_on (400 unless waiting_on is set)
POST   tickets/<id>/dismiss              {"by"?, "notes": [n, ...], "undo"?}  a person read late notes on a finished ticket: Needs you stops listing them
POST   tickets/<id>/reject               {"by"?, "reason"}  review -> todo with the reason as a note (400 unless status is review)
POST   tickets/<id>/complete             {"agent", "summary", "files"?: [paths], "refs"?: [PR/commit/URL], "handoff"?: text, "principal"?, "followup"?: {title, done_when?, blocked_by?, body?, priority?, touches?}, "closes"?: [ids], "touched"?: [paths], "usage"?: {input, output, cache_read?, cache_write?, model?, source, from?, to?}, "tests"?: ["cmd -> last line"], "images"?: [paths], "not_verified"?: [...], "worked_minutes"?: int, "evidence"?: [{"before"?, "after", "caption"}] (images on the ticket, AI-72)}  also stored as the ticket's `result`; followup = the rest as a new ticket; closes = other tickets this work finished (done under it, all or nothing); touched = paths really edited (warns on ones outside touches, CORE-47)
POST   tickets/<id>/split                {"titles": [...], "sequential"?, "by"?}  too big: make children, the parent waits on them -> {"parent", "children"}
GET    tickets/<id>/context              docs + attached files to read before working it (?content=0: each doc's `sent` without its text; a sent doc over a third of the budget also gets `outline` + `outline_chars`; when a doc did not fit, `fits_budget` = the smallest budget that sends all)
GET    knowledge[?suggest=0|only]        who reads what: tickets, docs, ticket->doc (with the tag / profile it came from) and doc->doc edges, the rules that send docs, plus no_docs / broken / hubs / orphans
GET    files                             project file paths (no .git / node_modules / tickets/, capped at 3000): what the form suggests for docs and touches
GET    tools                             worker tool sets: {all, default, base, colors, profiles: [{name, tools, tools_off, color, effective}]}
PUT    tools                             {"base": [...], "profiles": {name: {"tools", "tools_off", "color"?}}, "by"?}  save them (and badge colours) to unblockd.json -> the same
GET    profiles                          routing as it is: {gets, double: [{id, title, profiles, to}], double_count, unrouted: {count, tickets}} (open tickets not owned by a person)
POST   profiles/preview                  {"profile": {name, pillars, tags, components, ...}, "name"?}  the same if it were saved (replacing profile `name`): gets = what it would take; nothing written
POST   profiles                          {"profile": {name, pillars?, tags?, components?, model?, instructions?, docs?, skills?, mcp?}, "by"?}  new agent profile in unblockd.json -> 201 preview + config (+ warnings)
PUT    profiles/<name>                   {"profile": {...}, "by"?}  edit it (the name stays; tools / tools_off / lease_minutes kept) -> preview + config
DELETE profiles/<name>?by=               400 while an open ticket pins it (agent:<name>) -> {deleted, profile (for Undo), config}
POST   profiles/restore                  {"profile": <the deleted entry>, "by"?}  Undo of a delete -> {restored, config}
PATCH  config                            {"changes": {key: value | null}, "by"?, "expected"?}  change the board's settings (update_board): each key replaced whole, null = back to the default;
                                         every problem in one 400, nothing written; 400 for a worker -> {changed, settings, warnings?}
GET    git                               how the board's checkout compares with origin {source, remote, base, checkout, error, since} (branch evidence)
GET    roadmap                           the milestones in order with progress counts, the next one, and the unscheduled counts
GET    overlaps[?limit=]                 claims refused for overlapping touches: {pairs: [{ticket, holder, agent, files, count, first, last}], pairs_total, refusals, since}
DELETE overlaps                          the same, then empties the counts
GET    architecture                      the architecture folder: components (+ open tickets, counts), edges with their contracts, ticket_map, unmapped {ids, doing} (open tickets on no component, CORE-93), problems
POST   architecture/components           {"key", "title", "summary"?, "paths"?: [globs], "by"?}  new note <folder>/<key>.md (the folder is created) -> the architecture payload
PATCH  architecture/components/<key>     {"title"?, "summary"?, "paths"?, "by"?}  only the managed parts of the note change
DELETE architecture/components/<key>?by= 400 while an open ticket lists it in `components`; else deletes the note and the lines in other notes that link to it
PUT    architecture/edges                {"from", "to", "text"?, "by"?}  create or replace the Connections line `- [<to title>](<to>.md) — text`
DELETE architecture/edges?from=&to=&by=  remove that line     (by defaults to human; each write logs one `arch` activity event)
GET    docs?path=&path=[&budget=]        several docs in ONE reply within context_budget {docs, budget, used, note?}
GET    docs/<path>                       a repo doc to edit: {path, content, sha} (.md / .txt inside the project, not tickets/ or .git)
PUT    docs/<path>                       {"text", "by"?} + If-Match: <sha> (required for an existing doc; none = create, folder must exist) -> {path, sha, size, created}
                                         201 when created; 409 + {content, sha} = it changed since; line endings kept; logs a `doc` event
GET    doc?path=                         one text file from the project repo (+ its links)
GET    tickets/<id>/files/<name>         an attached file  {"name", "content"}
POST   tickets/<id>/files                {"name", "content"}  attach a text file
DELETE tickets/<id>/files/<name>
GET    tickets/<id>/media                the ticket's images {ticket, images: [{name, label, type, bytes, path}], bytes, limit_bytes} (CORE-101)
POST   tickets/<id>/media                an image: JSON {"data": base64, "name"?: original file name, "by"?}, or the raw bytes with
                                         Content-Type image/png|jpeg|webp|gif or application/octet-stream (?name=&by=). Type by magic bytes
                                         (SVG refused), caps image_max_mb / ticket_media_mb -> 201 {name, label, type, bytes, path, sha256, uploaded, converted, deduped?, warnings?}
GET    tickets/<id>/media/<name>         the image bytes (name or its label; its own type, nosniff, CSP sandbox, inline; ETag = the hashed name)
DELETE tickets/<id>/media/<name>?by=
GET    members                           (sign-in on, board admin) the board's people [{user, display, role}]
PUT    members/<user>                    {"role": viewer|member|admin}  add a person or change their role -> {board, user, role}
DELETE members/<user>                    take them off the board

Sign-in (users.py, access.py; off unless UNBLOCKD_USERS=1 or a user exists when the server starts; off, these routes are 404 except GET /api/me):
POST   /api/session                      {"name", "password"} -> {user, must_change} + the session cookie; 401 {error, code: signin}; 429 {error, retry_after_s}
DELETE /api/session                      sign out (the cookie expires)
GET    /api/me                           off: {users_on: false, can_create_boards}; on: {users_on, user, display, server_admin, must_change, boards: {id: {role, can: [action]}}, can_create_boards};
                                         create_boards_off: "no_folder" = allowed, but the server has no UNBLOCKD_ROOT for new boards
PUT    /api/me/password                  {"old", "new"} (at least 10 characters): clears must_change, ends your other sessions
GET    /api/me/keys                      your personal keys [{id, label, kind, created, last_used}]
POST   /api/me/keys                      {"label"} -> 201 {id, label, kind, created, secret} (the secret is shown once)
DELETE /api/me/keys/<id>                 revoke it
GET    /api/users                        (server admin) [{name, display, server_admin, disabled, must_change, created, boards: {id: role}}]
POST   /api/users                        (server admin) {"name", "display"?, "server_admin"?} -> 201 {name, password (one-time), ...}
PATCH  /api/users/<name>                 (server admin) {"display"?, "disabled"?, "server_admin"?, "reset_password"?: true} -> the user (+ password)
With sign-in on, every other /api/* route needs the session cookie or `Authorization: Bearer ubk_...` (a personal key) and the role
access.ACTIONS names for it (ROUTES below): not a member = 404 "no such board", a role too low = 403, no one signed in = 401 {code: signin},
must_change = 403 {code: must_change} (only GET /api/me, PUT /api/me/password, DELETE /api/session work), the system database
unreadable = 503 {code: users_unavailable}. A write with the session cookie needs Origin = this server or Sec-Fetch-Site: same-origin.

Writes (POST/PATCH/PUT) must send Content-Type: application/json (else 415); an Origin header, when present, must be this server (else 403).
Snapshots (the UI only): GET /api/boards, /api/needs and per board knowledge (each ?suggest= apart) and architecture with the
request header X-Unblockd-Snapshot: 1 may be answered with the last strict answer, marked by the same response header, without
reading any file; no such response header = a normal, strict answer (always so with sign-in on). The client follows a snapshot
with a normal request.
GET    /healthz                          (no /api, never needs auth) {"status": "ok", "version"}: container health / k8s probes
Auth: none by default (binds to 127.0.0.1; a non-loopback HOST without a token or sign-in refuses to start unless UNBLOCKD_ALLOW_OPEN=1). With UNBLOCKD_TOKEN set
and sign-in off, /api/* needs `Authorization: Bearer <token>` or the `unblockd_token` cookie, which any page visited with `?token=<token>` sets.
A shared secret, not per-user identity: with sign-in on, UNBLOCKD_TOKEN and ?token= are refused.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta
from datetime import time as dtime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from . import __version__
from . import access
from . import boards as bd
from . import chat
from . import branches
from . import connectors
from . import files
from . import github
from . import knowledge as kn
from . import media
from . import notify
from . import store as st
from . import system as sy
from . import users as us

STATIC = Path(__file__).resolve().parent / "static"  # an installed package (pyproject.toml) carries the UI here
if not (STATIC / "index.html").is_file():
	STATIC = STATIC.parent.parent / "static"  # a checkout (and the image, where compose mounts ./static)
BOARDS = bd.from_env()
MAX_BODY = 1_000_000
DRAIN_MAX = 64 * 2**20  # CORE-116: a refused body up to this size is read and dropped first, so the client gets the message (not a reset)
DRAIN_IDLE_S = 10  # CORE-176: a client that stops sending its refused body gets the reply after this long
RAW_IMAGE = ("image/png", "image/jpeg", "image/webp", "image/gif", "application/octet-stream")  # an image upload's raw body (CORE-101)


def _num(q: dict, key: str, default: int) -> int:
	v = q.get(key) or str(default)
	if not v.isdigit():
		raise st.TicketError(f"{key} must be a number")
	return int(v)


# CORE-65: an unchanged 4 s poll used to json.dumps the whole board (1.2 MB on a 527-ticket board) and md5 it just to answer 304.
# The body and its ETag are kept per board, keyed by Store.board_sig() (what _board() caches under, so a database board works
# too); what an idle poll still costs is the board read (files: the stat pass; databases: the version query).
_BODY: dict[str, tuple] = {}  # board key -> (board signature, body bytes, ETag)
_NEEDS: dict = {}  # (requested board (None = every board), boards the person may see (None = all)) -> (key, body, ETag); entries replaced whole
_ROWS: dict = {}  # (board id, store key) -> (key part, what /api/boards and /api/needs say about that board, see _row)
_BOARDS: dict = {}  # (the person's {board: role} as a tuple (None = sign-in off), plain) -> (key, body, ETag) of GET /api/boards
CACHE_MAX = 256
TICKET_FILTERS = ("status", "pillar", "owner", "priority", "q", "tag", "agent", "parent", "milestone", "ids")  # ids=A-1,B-2 (API-23)
USERS = None  # users.Users when sign-in is on (decided once, in main()); None = off: nothing about users is read on a request

# Every per-board route (the docstring's list, method + path with <placeholders>) -> the access.ACTIONS entry it needs with sign-in
# on. tests/test_access.py fails when a documented route is missing here; a 2xx answered without a check is a 500 (Handler._send).
ROUTES = {
	("GET", "tickets"): "read", ("GET", "tickets/<id>"): "read", ("GET", "next"): "read", ("GET", "plan"): "read",
	("GET", "meta"): "read", ("GET", "agents"): "read", ("GET", "activity"): "read", ("GET", "digest"): "read",
	("GET", "tickets/<id>/context"): "read", ("GET", "knowledge"): "read", ("GET", "files"): "read", ("GET", "tools"): "read",
	("GET", "profiles"): "read", ("GET", "roadmap"): "read", ("GET", "overlaps"): "read", ("GET", "architecture"): "read",
	("GET", "docs"): "read", ("GET", "docs/<path>"): "read", ("GET", "doc"): "read", ("GET", "tickets/<id>/files/<name>"): "read",
	("GET", "tickets/<id>/media"): "read", ("GET", "tickets/<id>/media/<name>"): "read", ("GET", "git"): "read",
	("POST", "tickets/hints"): "preview", ("POST", "profiles/preview"): "preview",
	("POST", "tickets"): "ticket.create", ("POST", "tickets/batch"): "ticket.create",
	("PATCH", "tickets/<id>"): "ticket.edit", ("PATCH", "tickets"): "ticket.edit", ("POST", "tickets/<id>/split"): "ticket.edit",
	("POST", "tickets/<id>/dismiss"): "ticket.edit", ("POST", "tickets/<id>/notes"): "ticket.note",
	("POST", "tickets/<id>/files"): "ticket.files", ("DELETE", "tickets/<id>/files/<name>"): "ticket.files",
	("POST", "tickets/<id>/media"): "ticket.files", ("DELETE", "tickets/<id>/media/<name>"): "ticket.files",
	("POST", "claim"): "ticket.claim", ("POST", "tickets/<id>/claim"): "ticket.claim", ("POST", "tickets/<id>/heartbeat"): "ticket.claim",
	("POST", "tickets/<id>/release"): "ticket.claim", ("POST", "tickets/<id>/complete"): "ticket.claim", ("POST", "tickets/<id>/ask"): "ticket.claim",
	("POST", "tickets/<id>/report"): "ticket.report", ("POST", "tickets/<id>/answer"): "ticket.answer",
	("POST", "tickets/<id>/accept"): "ticket.accept", ("POST", "tickets/<id>/approve"): "ticket.review", ("POST", "tickets/<id>/reject"): "ticket.review",
	("DELETE", "tickets/<id>"): "ticket.delete",  # a proposal with ?reason=: ticket.reject_proposal (Handler._refine)
	("PUT", "docs/<path>"): "doc.write",  # a trusted doc: doc.write_trusted (Handler._refine)
	("POST", "architecture/components"): "arch.write", ("PATCH", "architecture/components/<key>"): "arch.write",
	("PUT", "architecture/edges"): "arch.write", ("DELETE", "architecture/edges"): "arch.write",
	("DELETE", "architecture/components/<key>"): "arch.delete",
	("PATCH", "config"): "board.config", ("PUT", "tools"): "tools.write", ("DELETE", "overlaps"): "overlaps.reset",
	("POST", "profiles"): "profiles.write", ("PUT", "profiles/<name>"): "profiles.write", ("DELETE", "profiles/<name>"): "profiles.write",
	("POST", "profiles/restore"): "profiles.write",
	("GET", "members"): "members", ("PUT", "members/<user>"): "members", ("DELETE", "members/<user>"): "members",
}
OPEN_ROUTES = ("session", "me", "users")  # /api/<these>: no board, their own checks (the 2xx guard skips them)


def _creators_everyone() -> bool:
	"""UNBLOCKD_BOARD_CREATORS=everyone: every signed-in person may create boards (default: server admins only)."""
	return (os.environ.get("UNBLOCKD_BOARD_CREATORS") or "").strip().lower() == "everyone"


def _create_state(allowed: bool) -> dict:
	"""What GET /api/me says about New board: can_create_boards, and create_boards_off = "no_folder" when this person could create
	boards but the server has no UNBLOCKD_ROOT to put them in (the UI then shows how to turn it on, not a form that can only fail)."""
	if not allowed:
		return {"can_create_boards": False}
	if not BOARDS.roots:
		return {"can_create_boards": False, "create_boards_off": "no_folder"}
	return {"can_create_boards": True}


def route_of(rest: list[str]) -> str:
	"""A per-board path as the ROUTES key spells it: tickets/BUG-1/files/a.txt -> tickets/<id>/files/<name>."""
	r = list(rest)
	if r[:1] == ["tickets"] and len(r) >= 2 and r[1] not in ("hints", "batch"):
		r[1] = "<id>"
		if len(r) == 4 and r[2] in ("files", "media"):
			r[3] = "<name>"
	elif r[:1] == ["profiles"] and len(r) == 2 and r[1] not in ("preview", "restore"):
		r[1] = "<name>"
	elif r[:2] == ["architecture", "components"] and len(r) == 3:
		r[2] = "<key>"
	elif r[:1] == ["docs"] and len(r) > 1:
		r = ["docs", "<path>"]
	elif r[:1] == ["members"] and len(r) == 2:
		r[1] = "<user>"
	return "/".join(r)


def _etag(data: bytes) -> str:
	return f'"{hashlib.md5(data).hexdigest()}"'


def _tickets_body(store) -> tuple[bytes, str]:
	"""GET tickets with no filter = store.list(), serialized once per board change: (body, ETag)."""
	sig, board = store.board_sig()
	hit = _BODY.get(store._key)
	if sig is not None and hit and hit[0] == sig:
		return hit[1], hit[2]
	data = json.dumps(list(board.values()), ensure_ascii=False).encode()  # what list() returns, without its copies
	etag = _etag(data)
	if sig is not None:
		_BODY[store._key] = (sig, data, etag)  # the ETag stored WITH the data it describes
	return data, etag


def _keep(cache: dict, k, v) -> None:
	"""cache[k] = v, at most CACHE_MAX entries (one per board asked x set of boards a person may see): the oldest goes first."""
	cache.pop(k, None)
	cache[k] = v
	while len(cache) > CACHE_MAX:
		cache.pop(next(iter(cache)))


def _inputs(bid: str, s) -> tuple:
	"""What a board's Needs-you items are made from: (key part, PR cache, the board). Key part None = unreadable now (no reuse)."""
	sig, board = s.board_sig()
	prs = s.backend.get_doc("prs")
	return (None if sig is None else (bid, sig, s.backend.events_after(None)[1], prs)), prs, board


def _read_boards(items: list, L: dict) -> list[tuple]:
	"""[(id, location)] -> [(key part, _claims_until, _row's dict or the TicketError the board raised, _where)], in the given order; the key
	part of a board that can't be opened is the error. Boards.over() reads folder boards side by side on slow storage."""
	def one(bid, p):
		try:
			s = BOARDS._open(bid, p, L)
			part, prs, board = _inputs(bid, s)
		except st.TicketError as e:
			return e, float("inf"), e, None
		try:
			row = _row(bid, s, part, prs, board, bid in L["archived"])
		except st.TicketError as e:
			row = e
		return part, _claims_until(s, board), row, _where(s)
	at = dict(items)
	return BOARDS.over(lambda bid: one(bid, at[bid]), at)


def _row(bid: str, s, part, prs, board: dict, archived: bool = False) -> dict:
	"""What the two lists say about one board, made again only when that board's own key part changed: {title, tickets, open,
	ready, items, gated}. items / gated as Boards.needs; an archived board is read-only: nothing on it can be answered."""
	k, part = (bid, s._key), part and (*part, archived)
	hit = _ROWS.get(k)
	if part is not None and hit and hit[0] == part:
		return hit[1]
	s._board = lambda raw=None: board  # this Store lives for this request: needs() and gated() use the board just read (the one `part` names)
	row = {"title": s.config["title"], "tickets": len(board), "open": sum(t["status"] != "done" for t in board.values()),
	       "ready": sum(t["effective_status"] == "todo" for t in board.values()),
	       "items": [] if archived else s.needs(prs), "gated": None if archived else s.gated()}  # gated: ready tickets nobody marked go yet (CORE-90)
	if part is not None:
		_keep(_ROWS, k, (part, row))
	return row


def _needs_body(L: dict, board: str | None = None, allowed: frozenset | None = None) -> tuple:
	"""/api/needs, serialized again only when its inputs changed: per board the board signature, the activity log's cursor
	(failing(); files: activity.jsonl's size, databases: the event counter) and the PR cache (github). Any connector. A board
	whose signature can't be read (a racing writer) means no reuse. `board` = that board only (API-18; unknown = NotFound),
	None = every board; each request kind has its own entry, so one board's body never answers another's request.
	allowed = the boards the signed-in person may see (None = every board: sign-in off, or a server admin): part of the cache
	key, so one person's body never answers another's. L = BOARDS.listing(). -> (body, ETag, _claims_until, _where of the
	one board)."""
	if board is not None and board not in L["boards"]:
		L = BOARDS.listing(fresh=True)  # the folder scan may be a few seconds old (DISCOVER_REUSE_S): look again before "no board"
	key, every = [], L["boards"]
	if allowed is not None:
		every = {k: v for k, v in every.items() if k in allowed}
	if board is not None:
		if board not in every:
			raise st.NotFound(access.NO_BOARD if allowed is not None else f"no board {board!r}. Boards: {', '.join(every)}")
		every = {board: every[board]}
	key += [(bid, "archived") for bid in every if bid in L["archived"]]  # read-only: nothing on it can be answered
	live = [(bid, p) for bid, p in every.items() if bid not in L["archived"]]
	read = _read_boards(live, L)
	until, where = min((r[1] for r in read), default=float("inf")), read[0][3] if board and read else None
	key += [(bid, "broken") if isinstance(part, st.TicketError) else part for (bid, _), (part, *_) in zip(live, read)]
	key = None if None in key else tuple(key)
	hit = _NEEDS.get((board, allowed))
	if key is not None and hit and hit[0] == key:
		return hit[1], hit[2], until, where
	out = [(bid, r) for (bid, _), (_, _, r, _) in zip(live, read) if not isinstance(r, st.TicketError)]
	data = json.dumps([_needs_item(bid, r) for bid, r in out if r["items"] or r["gated"]], ensure_ascii=False).encode()
	etag = _etag(data)
	_keep(_NEEDS, (board, allowed), (key, data, etag))  # key None = never matches; the ETag stored WITH its data
	return data, etag, until, where


def _needs_item(bid: str, r: dict) -> dict:
	return {"id": bid, "title": r["title"], "items": r["items"], **({"gated": r["gated"]} if r["gated"] else {})}


def _boards_body(L: dict, actor: access.Actor | None = None) -> tuple:
	"""GET /api/boards: Boards.summary's rows plus `needs` (how many items wait on a person, as /api/needs lists them) and, with
	sign-in on, `role`; only the boards the person may see. Reused while every listed board's Needs-you inputs are unchanged
	(the overview polls it), and one changed board remakes only its own row (_row). Someone who is not a server admin gets no
	folder paths and a generic error for a broken board. L = BOARDS.listing(). -> (body, ETag, _claims_until, None = every board)."""
	every, reg, archived, deleting = L["boards"], L["registered"], L["archived"], L["deleting"]
	plain = actor is not None and not actor.server_admin  # no paths, no error text
	roles = {b: actor.role_on(b) for b in L["order"] if actor.role_on(b)} if actor is not None else None
	# a deleted board: listed only to who may restore it (board.delete: its admins, server admins; sign-in off: everyone)
	ids = [b for b in L["order"] if (roles is None or b in roles) and (b not in deleting or roles is None or roles[b] == "admin")]
	read = iter(_read_boards([(b, every[b]) for b in ids if b not in deleting], L))
	rows_in, key, until = [], [], float("inf")
	for bid in ids:
		if bid in deleting:
			p, row = deleting[bid]
			key.append((bid, "deleting", row["purge_after"], row.get("error") or ""))
			rows_in.append((bid, p, "deleting", row))
			continue
		part, u, r, _ = next(read)
		state = "archived" if bid in archived else "active"
		key.append((bid, "broken", str(part), state) if isinstance(part, st.TicketError) else None if part is None else (*part, state))
		until = min(until, u)
		rows_in.append((bid, every[bid], state, r))
	ck = (tuple(sorted(roles.items())) if roles is not None else None, plain)
	key = None if None in key else tuple(key)
	hit = _BOARDS.get(ck)
	if key is not None and hit and hit[0] == key:
		return hit[1], hit[2], until, None
	rows = []
	for bid, p, state, r in rows_in:
		extra = {"registered": True} if bid in reg else {}
		if roles is not None:
			extra["role"] = roles[bid]
		if state == "deleting":  # r = its state row
			rows.append({"id": bid, "title": BOARDS._title(bid, p, L), "state": state, "purge_after": r["purge_after"], **extra})
			continue
		extra["state"] = state
		if isinstance(r, st.TicketError):
			row = {"id": bid, "title": bid, "path": "" if isinstance(p, sy.Broken) else connectors.describe(str(p)), "error": str(r), **extra}
		else:
			row = {"id": bid, "title": r["title"], "path": connectors.describe(str(p)), "tickets": r["tickets"], "open": r["open"],
			       "ready": r["ready"], **extra, "needs": len(r["items"])}
		if plain:
			row.pop("path", None)
			if "error" in row:
				row["error"] = "can't open this board; ask an admin"
		rows.append(row)
	data = json.dumps(rows, ensure_ascii=False).encode()
	etag = _etag(data)
	_keep(_BOARDS, ck, (key, data, etag))
	return data, etag, until, None


def _board_body(L: dict, route: str, bid: str | None) -> tuple:
	"""One of SNAP_ROUTES for a board: (body, ETag, _claims_until, _where)."""
	store = BOARDS.get(bid, L)
	data = json.dumps(SNAP_ROUTES[route](store), ensure_ascii=False).encode()
	hit = st._DEC.get(store._key)  # the board that call just read: no file call for it
	return data, _etag(data), _claims_until(store, hit[1]) if hit else float("inf"), _where(store)


# ---------- snapshots ----------
# On a Docker Desktop mount a read that only proves "nothing changed" costs 0.1-7 s of file calls. A client that sends SNAP: 1 gets
# the last strict answer at once instead, and asks again without it. The rules, each pinned by tests/test_snapshot.py:
# 1. only with sign-in off, where everyone may see every board: with it on, none is kept, served or warmed.
# 2. never older than this server's own last write to that board (_GEN). 3. not past midnight or a claim's expiry: a strict read is
#    what sweeps those. 4. bounded in bytes and entries.
SNAP = "X-Unblockd-Snapshot"
SNAP_ROUTES = {"knowledge": lambda s: kn.graph(s), "knowledge?suggest=0": lambda s: kn.graph(s, False),
               "knowledge?suggest=only": lambda s: kn.graph(s, "only"), "architecture": lambda s: kn.architecture(s)}  # per board -> its answer
READ_POSTS = ("tickets/hints", "profiles/preview")  # they write nothing: no snapshot goes


class _Bytes:
	"""key -> (bytes, ...), least recently used first out, at most `cap` bytes and 4 * CACHE_MAX entries."""

	def __init__(self, cap: int):
		self.cap, self.size, self.d, self.lock = cap, 0, OrderedDict(), threading.Lock()

	def get(self, k):
		with self.lock:
			if (v := self.d.get(k)) is not None:
				self.d.move_to_end(k)
			return v

	def put(self, k, v: tuple) -> None:
		with self.lock:
			if (old := self.d.pop(k, None)) is not None:
				self.size -= len(old[0])
			if len(v[0]) > self.cap:
				return
			self.d[k] = v
			self.size += len(v[0])
			while self.size > self.cap or len(self.d) > 4 * CACHE_MAX:
				self.size -= len(self.d.popitem(last=False)[1][0])


_SNAP = _Bytes(64 * 2**20)  # (route, board id) -> (body, ETag, valid until, _where, write counters when its read began)
_GZ = _Bytes(16 * 2**20)  # ETag -> (gzip of the body,)
_GEN: dict = {}  # what was written -> how often: "any", "every" (no one board), "docs", a board's _where
_GEN_LOCK = threading.Lock()


def _where(store) -> str:
	"""What a board's writes are counted under: its key; a linked git worktree's folder counts as the main checkout's, whose
	claims it shares (files.FileBackend.rt)."""
	return store._key if store.rt is None or store.rt.parent == store.dir else str(store.rt.parent)


def _bump(where: str | None, docs: bool = False) -> None:
	"""A write to one board (None = not to one). docs = it may change files other boards on the same project folder show."""
	with _GEN_LOCK:
		for k in ("any", where or "every", *(["docs"] if docs else [])):
			_GEN[k] = _GEN.get(k, 0) + 1


def _gens(route: str, where: str | None, gen: dict) -> tuple:
	"""The write counters an answer depends on: its board's, or any write when it is about every board."""
	if where is None:
		return (gen.get("any"),)
	return gen.get("every"), gen.get(where), gen.get("docs") if route in SNAP_ROUTES else None


def _claims_until(store, board: dict) -> float:
	"""When the first claim on the board expires: a read after that sweeps it. An archived board is never swept."""
	return min((st._ts(c["expires_at"]) for t in board.values() if (c := t.get("claim"))), default=float("inf")) if not store.archived else float("inf")


def _snap(key: tuple) -> tuple | None:
	"""The snapshot of key if it may be served now. No file call, no query."""
	hit = _SNAP.get(key) if USERS is None else None
	return hit if hit and hit[4] == _gens(key[0], hit[3], _GEN) and time.time() < hit[2] else None


def _strict(key: tuple, build, seen: tuple | None = None) -> tuple[bytes, str]:
	"""(body, ETag) read now by build(listing), and kept as key's snapshot. The write counters are taken before the read, so a
	write that came in between makes _snap pass it by. seen = (dict(_GEN), listing) when the boards had to be listed for the key."""
	gen, L = seen or (dict(_GEN), BOARDS.listing())
	midnight = datetime.combine(date.today() + timedelta(days=1), dtime()).timestamp()
	data, etag, claims, where = build(L)
	if USERS is None:
		_SNAP.put(key, (data, etag, min(midnight, claims), where, _gens(key[0], where, gen)))
	return data, etag


def _warm() -> None:
	"""Read everything once after a start, one read at a time: the lists, then every board that is not archived, its tickets first (no
	snapshot: the first strict read finds their files parsed), then what the UI asks snapshots of."""
	if USERS is not None:
		return
	jobs = [(("boards", None), _boards_body), (("needs", None), _needs_body)]
	try:
		L = BOARDS.listing()
	except Exception as e:  # noqa: BLE001 - the server works without it
		return print(f"unblockd: warming: {e}", file=sys.stderr, flush=True)
	for bid in L["boards"]:
		if bid not in L["archived"]:
			jobs += [(("tickets", bid), None), (("needs", bid), lambda L, bid=bid: _needs_body(L, bid)),
			         *(((r, bid), lambda L, r=r, bid=bid: _board_body(L, r, bid)) for r in SNAP_ROUTES if r != "knowledge")]  # whole: only scripts ask for it
	bad = set()
	for key, build in jobs:
		if key[1] in bad or _snap(key):  # a request was first
			continue
		try:
			if build:
				_strict(key, build)
			else:
				_tickets_body(BOARDS.get(key[1], L))
		except Exception as e:  # noqa: BLE001 - one broken board must not stop the others
			bad.add(key[1])
			print(f"unblockd: warming {' '.join(k for k in key if k)}: {e}", file=sys.stderr, flush=True)


_INDEX: tuple = (None, b"", "")  # static/index.html: (stamp, bytes, ETag)


def _index() -> tuple[bytes, str]:
	global _INDEX
	f = STATIC / "index.html"
	s = f.stat()
	hit, stamp = _INDEX, (str(f), s.st_ino, s.st_mtime_ns, s.st_size)
	if hit[0] != stamp:
		data = f.read_bytes()
		hit = _INDEX = (stamp, data, _etag(data))
	return hit[1], hit[2]


class Handler(BaseHTTPRequestHandler):
	server_version = "unblockd"
	_unread = 0  # bytes of this request's body nobody has read yet (_route sets it, _read clears it, _drain drops them)

	def _unchecked(self, code: int) -> bool:
		"""Sign-in on, a 2xx on /api/* (other than session / me / users) and no role check ran: a route that forgot its check
		(fail closed, the caller gets a 500, never the data)."""
		if USERS is None or not 200 <= code < 300 or getattr(self, "_checked", False):
			return False
		parts = [p for p in urlparse(self.path).path.split("/") if p]
		return parts[:1] == ["api"] and parts[1:2] != [] and parts[1] not in OPEN_ROUTES

	def _send(self, code: int, payload, ctype="application/json; charset=utf-8", etag: str | None = None, gz: bool = False,
	          snap: bool = False):
		"""etag = already computed with the body (a cached one, see _tickets_body); else md5 of the body for a 200 GET.
		gz = a big reply with no secret in it: may go out compressed (_gzip). snap = it is a snapshot."""
		self._end_write()  # before the reply: whoever saw the write's answer never gets an older snapshot
		if self._unchecked(code):
			code, payload, ctype, etag = 500, {"error": "internal error: this route answered without a role check (refused)"}, "application/json; charset=utf-8", None
		data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
		if etag is None and code == 200 and self.command == "GET":
			etag = _etag(data)
		if etag and etag in [x.strip() for x in (self.headers.get("If-None-Match") or "").split(",")]:
			code, data = 304, b""  # unchanged: the 4 s poll costs headers, not the whole board
		zipped = self._gzip(data, etag) if gz and etag and code == 200 else None
		self.send_response(code)
		self.send_header("Content-Type", ctype)
		if etag:
			self.send_header("ETag", etag)
		if zipped:
			data = zipped
			self.send_header("Content-Encoding", "gzip")
		if snap:
			self.send_header(SNAP, "1")
		self.send_header("Content-Length", str(len(data)))
		vary = ["Cookie", "Authorization"] if USERS is not None else []
		if gz:
			vary.append("Accept-Encoding")
		if vary:
			self.send_header("Vary", ", ".join(vary))
		if USERS is not None:  # replies differ per person: never from a shared cache, never one person's for another
			self.send_header("Cache-Control", "private, no-cache")
		else:
			self.send_header("Cache-Control", "no-store")
		self.send_header("X-Content-Type-Options", "nosniff")
		self.send_header("Content-Security-Policy", "frame-ancestors 'none'")  # no clickjacking; nothing else restricted (the UI is inline)
		if getattr(self, "_close", False):  # a refused body (CORE-116): this connection ends after the reply
			self.send_header("Connection", "close")
			self.close_connection = True
		for v in getattr(self, "_cookies", ()):
			self.send_header("Set-Cookie", v)
		self.end_headers()
		self.wfile.write(data)

	def _gzip(self, data: bytes, etag: str) -> bytes | None:
		"""data compressed, kept by ETag; None = send it plain. Not for a page opened on localhost: there the browser takes longer to
		unpack 600 KB (2.5 ms) than the machine to hand it over; over a network 1.5 MB of tickets become ~90 KB."""
		if len(data) < 1024 or (self.headers.get("Host") or "localhost").lower().startswith(("localhost", "127.0.0.1", "[::1]")):
			return None
		if not re.search(r"\bgzip\b(?!\s*;\s*q=0(\.0*)?\s*(,|$))", self.headers.get("Accept-Encoding") or "", re.I):
			return None
		hit = _GZ.get(etag)
		if hit is None:
			_GZ.put(etag, hit := (gzip.compress(data, 1, mtime=0),))
		return hit[0]

	def _begin_write(self, where: str | None, docs: bool = False) -> None:
		"""A write is about to run: an answer read from here on may miss it, so the board's snapshots go now, and again when it is done."""
		self._wrote = (where, docs)
		_bump(where, docs)

	def _end_write(self) -> None:
		if w := getattr(self, "_wrote", None):
			self._wrote = None
			_bump(*w)

	def _cached(self, key: tuple, build, seen: tuple | None = None) -> None:
		"""key's answer: the snapshot when the client asked for one and there is one, else read now."""
		if hit := self.headers.get(SNAP) == "1" and _snap(key):
			return self._send(200, hit[0], etag=hit[1], gz=True, snap=True)
		data, etag = _strict(key, build, seen)
		self._send(200, data, etag=etag, gz=True)

	def _authed(self, token: str) -> bool:
		bearer = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
		cookie = SimpleCookie(self.headers.get("Cookie") or "").get("unblockd_token")
		return any(c and hmac.compare_digest(c.encode(), token.encode()) for c in (bearer, cookie and cookie.value))

	def _body(self, limit: int = MAX_BODY) -> dict:
		try:
			n = int(self.headers.get("Content-Length") or 0)
		except ValueError:
			n = -1
		if n < 0:
			raise st.TicketError("bad Content-Length")
		if n > limit:
			raise st.TicketError(f"request too large: {n / 2**20:.1f} MB, this route takes up to {limit / 2**20:.1f} MB")
		try:
			return json.loads(self._read(n) or b"{}")
		except json.JSONDecodeError as e:
			raise st.TicketError(f"body is not JSON: {e}")

	def _read(self, n: int) -> bytes:
		self._unread = 0
		return self.rfile.read(n)

	def _drain(self):
		"""Read and drop a body nobody read (up to DRAIN_MAX), then close the connection after the reply: too big for its route
		(CORE-116), or refused before the route looked at it (role, sign-in, CSRF, no such board: CORE-176). Answering with the body
		still unread made the OS reset the socket (Windows: often; Linux: sometimes), so the client got WinError 10053 / ECONNRESET
		instead of the message. Past DRAIN_MAX nothing is read, and a client silent for DRAIN_IDLE_S is answered: the reply may then be lost."""
		left, self._unread = self._unread, 0
		if not left:
			return
		self._close = True
		if left > DRAIN_MAX:
			return
		self.connection.settimeout(DRAIN_IDLE_S)
		try:
			while left > 0 and (chunk := self.rfile.read1(min(left, 65536))):
				left -= len(chunk)
		except OSError:  # silent too long, or gone
			pass
		finally:
			self.connection.settimeout(self.timeout)

	def send_response(self, code, message=None):
		"""Every reply starts here, so this is the one place that drains."""
		self._drain()
		super().send_response(code, message)

	def _session(self, b: dict):
		"""The worker session id of a claim / heartbeat / release / complete (CORE-88): body key `session`, else header X-Unblockd-Session."""
		return b.get("session") or self.headers.get("X-Unblockd-Session") or None

	def _arch(self, store, method: str, rest: list[str], q: dict):
		"""The architecture writes (docs/reference.md): (status, payload). The store's TicketError becomes a 400 in _route."""
		by = self._who(store, q.get("by"))
		if rest[1] == "edges":
			if method == "PUT":
				b = self._body()
				return 200, kn.set_edge(store, b.get("from"), b.get("to"), b.get("text") or "", by=self._who(store, b.get("by")))
			if method == "DELETE":
				return 200, kn.remove_edge(store, q.get("from"), q.get("to"), by=by)
		elif len(rest) == 2 and method == "POST":
			b = self._body()
			return 201, kn.add_component(store, b.get("key"), b.get("title"), b.get("summary") or "", b.get("paths") or (), by=self._who(store, b.get("by")))
		elif len(rest) == 3 and method == "PATCH":
			b = self._body()
			return 200, kn.update_component(store, rest[2], by=self._who(store, b.get("by")), title=b.get("title"), summary=b.get("summary"), paths=b.get("paths"))
		elif len(rest) == 3 and method == "DELETE":
			return 200, kn.delete_component(store, rest[2], by=by)
		return 405, {"error": "method not allowed"}

	def _media(self, store, method: str, tid: str, name: str | None, q: dict):
		if method == "GET" and name is None:
			return self._send(200, media.listing(store, tid))
		if method == "GET":
			ref = unquote(name)
			name = media.resolve(store, store._valid(tid), ref)  # a label works too; the ETag is always the hashed name
			data, ctype = media.read(store, tid, name)
			return self._image(data, ctype, name, fixed=ref == name)
		if method == "DELETE" and name is not None:
			return self._send(200, media.remove(store, tid, unquote(name), by=self._who(store, q.get("by"), None)))
		if method == "POST" and name is None:
			one = media.limits(store)[0]
			if (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
				b = self._body(max(MAX_BODY, one * 4 // 3 + 65536))  # base64 is 4/3 of the bytes; media.add checks the real size
				return self._send(201, media.add(store, tid, media.decode(b.get("data")), by=self._who(store, b.get("by"), None), filename=b.get("name") or None))
			return self._send(201, media.add(store, tid, self._raw(one), by=self._who(store, q.get("by"), None), filename=q.get("name") or None))
		return self._send(405, {"error": "method not allowed"})

	def _raw(self, limit: int) -> bytes:
		try:
			n = int(self.headers.get("Content-Length") or -1)
		except ValueError:
			n = -1
		if n < 0:
			raise st.TicketError("bad Content-Length")
		if n > limit:
			raise st.TicketError(f"the image is {n / 2**20:.1f} MB; this board takes images up to {limit / 2**20:g} MB (board setting image_max_mb)")
		return self._read(n)

	def _image(self, data: bytes, ctype: str, name: str, fixed: bool = True):
		"""An image as itself, never as a page: its own type (from its bytes), nosniff, a CSP that runs nothing and sandboxes it if
		opened directly, inline with its name. fixed = asked by its full (hashed) name, which never means other bytes: cached by the
		browser for a day (private); asked by label (which a new upload may take over): revalidated every time."""
		if self._unchecked(200):
			return self._send(500, {"error": "internal error: this route answered without a role check (refused)"})
		etag = f'"{name}"'
		if etag in [x.strip() for x in (self.headers.get("If-None-Match") or "").split(",")]:
			self.send_response(304)
			self.send_header("ETag", etag)
			self.end_headers()
			return None
		self.send_response(200)
		self.send_header("Content-Type", ctype)
		self.send_header("Content-Length", str(len(data)))
		self.send_header("ETag", etag)
		self.send_header("Cache-Control", "private, max-age=86400, immutable" if fixed else "private, no-cache")
		self.send_header("X-Content-Type-Options", "nosniff")
		self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox; frame-ancestors 'none'")
		self.send_header("Content-Disposition", f'inline; filename="{name}"')
		self.send_header("Cross-Origin-Resource-Policy", "same-origin")
		self.end_headers()
		self.wfile.write(data)
		return None

	def _scheme(self) -> str:
		return "https" if (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip() == "https" else "http"

	def _write_refused(self, method: str, raw_ok: bool = False):
		"""(status, message) when a write could be a cross-site request, else None. A page on another site can POST text/plain
		(or form data) to localhost without a preflight, so writes must be JSON from the same origin. DELETE has no simple form,
		so it needs a preflight anyway and may carry no body. raw_ok: an image upload may send the image's own type (RAW_IMAGE)."""
		if method == "GET":
			return None
		origin = self.headers.get("Origin")
		if origin and origin != f"{self._scheme()}://{self.headers.get('Host')}":
			return 403, f"cross-origin write refused (Origin {origin} is not this server)"
		ctype = (self.headers.get("Content-Type") or "").lower()
		if method == "POST" and raw_ok and ctype.split(";")[0].strip() in RAW_IMAGE:  # not a CORS-simple type: a page elsewhere needs a preflight
			return None
		if method != "DELETE" and not ctype.startswith("application/json"):
			return 415, "writes must send Content-Type: application/json" + (" (or the image's own type: image/png, image/jpeg, image/webp, image/gif)" if raw_ok else "")
		return None

	# ---------- sign-in (users.py; only with USERS set) ----------
	def _who(self, store, given, default: str | None = "human"):
		"""Who a human-side write is by. Sign-in off: what the caller said (as before). On: the signed-in person, except that a
		worker-shaped name (an agent profile's, backend-1) is kept so the worker limits still apply: `by` only narrows."""
		if self.actor is None:
			return str(given) if given else default
		g = str(given or "").strip()
		return g if g and store.profile_of(g) else self.actor.name

	def _check(self, board: str, action: str) -> str:
		"""The role check. The request then runs as a copy of the person bound to `board` (access.bind): never a shared object."""
		role = access.check(self.actor, board, action)
		self.actor = access.bind(self.actor, board, role)
		access.ACTOR.set(self.actor)  # _route resets ACTOR to what it was before the request
		self._checked = True
		return role

	def _same_origin(self) -> bool:
		origin = self.headers.get("Origin")
		if origin:
			return origin == f"{self._scheme()}://{self.headers.get('Host')}"
		return (self.headers.get("Sec-Fetch-Site") or "").strip().lower() == "same-origin"

	def _cookie(self, name: str, value: str, max_age: int) -> str:
		secure = self._scheme() == "https" or os.environ.get("UNBLOCKD_SECURE_COOKIE") == "1"
		return f"{name}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}" + ("; Secure" if secure else "")

	def _session_cookie(self) -> str | None:
		"""The session cookie's value, read by hand: SimpleCookie drops EVERY cookie of a header that holds one it can't parse
		(another app on localhost may set such a cookie), which would sign the person out."""
		for part in (self.headers.get("Cookie") or "").split(";"):
			k, eq, v = part.strip().partition("=")
			if eq and k.strip() == us.COOKIE:
				return v.strip().strip('"') or None
		return None

	def _identify(self, q: dict) -> access.Actor | None:
		"""The person of this request (sign-in on): a personal key (Authorization: Bearer ubk_...), else the session cookie.
		The shared UNBLOCKD_TOKEN and ?token= are refused (SignIn), never taken as anyone."""
		auth = (self.headers.get("Authorization") or "").strip()
		if auth:
			key = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
			if not key.startswith("ubk_"):
				raise access.SignIn("sign in, or use a personal key (unblockd keys add)")
			a = USERS.key_actor(key)
			if a is None:
				raise access.SignIn("that personal key is not valid (revoked, or its user is disabled): make a new one (unblockd keys add)")
			return a
		if "token" in q:
			raise access.SignIn("sign in, or use a personal key (unblockd keys add)")
		return USERS.session_actor(self._session_cookie())

	def _first_board(self, L: dict | None = None) -> str:
		"""The default board for a path without /b/<board>: the first board this person may see."""
		for bid in (L or BOARDS.listing())["boards"]:
			if self.actor.role_on(bid):
				return bid
		raise st.NotFound(access.NO_BOARD)

	def _me(self) -> dict:
		a = self.actor
		every = BOARDS.all()
		boards = {b: {"role": r, "can": access.can(r)} for b in every if (r := a.role_on(b))}
		return {"users_on": True, "user": a.name, "display": a.display, "server_admin": a.server_admin, "must_change": a.must_change,
		        "boards": boards, **_create_state(a.server_admin or _creators_everyone())}

	def _users_api(self, method: str, parts: list[str]):
		"""/api/session, /api/me..., /api/users... with sign-in on (the actor is set, except for POST /api/session)."""
		a = self.actor
		if parts[1] == "me":
			if parts == ["api", "me"] and method == "GET":
				return self._send(200, self._me())
			if parts == ["api", "me", "password"] and method == "PUT":
				b = self._body()
				USERS.change_password(a.name, b.get("old"), b.get("new"), keep=a.session)
				return self._send(200, {})
			if parts == ["api", "me", "keys"] and method == "GET":
				return self._send(200, USERS.keys(a.name))
			if parts == ["api", "me", "keys"] and method == "POST":
				b = self._body()
				return self._send(201, USERS.add_key(a.name, str(b.get("label") or ""), by=a.name))
			if len(parts) == 4 and parts[2] == "keys" and method == "DELETE":
				return self._send(200, USERS.revoke_key(unquote(parts[3]), owner=a.name, by=a.name))
			return self._send(404, {"error": "not found"})
		# /api/users: server admins only
		if not a.server_admin:
			raise access.Denied("managing users needs a server admin; ask one")
		if parts == ["api", "users"] and method == "GET":
			return self._send(200, USERS.list())
		if parts == ["api", "users"] and method == "POST":
			b = self._body()
			return self._send(201, USERS.add(str(b.get("name") or ""), str(b.get("display") or ""), bool(b.get("server_admin")), by=a.name))
		if len(parts) == 3 and method == "PATCH":
			b = self._body()
			bad = set(b) - {"display", "disabled", "server_admin", "reset_password"}
			if bad:
				raise st.TicketError(f"unknown key(s) {', '.join(sorted(bad))}: send display, disabled, server_admin or reset_password")
			return self._send(200, USERS.update(unquote(parts[2]), display=b.get("display"), disabled=None if b.get("disabled") is None else bool(b["disabled"]),
			                                    server_admin=None if b.get("server_admin") is None else bool(b["server_admin"]),
			                                    reset_password=bool(b.get("reset_password")), by=a.name))
		return self._send(404, {"error": "not found"})

	def _session_api(self, method: str):
		if method == "POST":
			if not self._same_origin():
				return self._send(403, {"error": "sign in from the board's own page (Origin or Sec-Fetch-Site must be this server)"})
			b = self._body()
			try:
				u = USERS.verify(b.get("name"), b.get("password"), self.client_address[0] if self.client_address else "")
			except us.Throttled as e:
				return self._send(429, {"error": str(e), "retry_after_s": e.retry_after_s})
			except us.Unavailable:
				raise
			except st.TicketError as e:
				return self._send(401, {"error": str(e), "code": "signin"})
			token = USERS.new_session(u["name"])
			self._cookies = [self._cookie(us.COOKIE, token, us.SESSION_S), self._cookie("unblockd_token", "", 0)]
			return self._send(200, {"user": u["name"], "must_change": u["must_change"]})
		if method == "DELETE":
			USERS.drop_session(self._session_cookie())
			self._cookies = [self._cookie(us.COOKIE, "", 0)]
			return self._send(200, {})
		return self._send(405, {"error": "method not allowed"})

	@staticmethod
	def _floor(method: str, key: str, q: dict) -> str:
		"""The action checked before the board is opened: ROUTES', or for DELETE tickets/<id>?reason= the lowest it may turn out to
		be (rejecting a proposal); _exact raises it once the ticket is read. Unknown routes: read for GET, admin otherwise."""
		if (method, key) == ("DELETE", "tickets/<id>") and (q.get("reason") or "").strip():
			return "ticket.reject_proposal"
		return ROUTES.get((method, key), "read" if method == "GET" else "board.config")

	@staticmethod
	def _exact(store, board: str, method: str, key: str, rest: list[str], floor: str) -> str:
		"""The action made exact where the path decides: a doc agents follow (access.trusted_doc, on this board or any board on
		the same project folder) is an admin's to write. (Rejecting a proposal vs deleting a ticket is decided under the board lock:
		Store.delete(proposal_only=).)"""
		if (method, key) == ("PUT", "docs/<path>"):
			others = []
			try:
				here = kn.root(store)
				for bid in BOARDS.all():
					if bid != board and here is not None and kn.root(o := BOARDS.get(bid)) == here:
						others.append(o)
			except st.TicketError:
				pass
			if access.trusted_doc(store, "/".join(unquote(x) for x in rest[1:]), others):
				return "doc.write_trusted"
		return floor

	def _members(self, board: str, method: str, rest: list[str]):
		a = self.actor
		if method == "GET" and len(rest) == 1:
			return self._send(200, USERS.members(board))
		if len(rest) == 2 and method == "PUT":
			b = self._body()
			return self._send(200, USERS.set_member(board, unquote(rest[1]), str(b.get("role") or ""), by=a.name))
		if len(rest) == 2 and method == "DELETE":
			return self._send(200, USERS.remove_member(board, unquote(rest[1]), by=a.name))
		return self._send(405, {"error": "method not allowed"})

	def _create_board(self, b: dict):
		"""POST /api/boards. Sign-in on: a server admin (or anyone, UNBLOCKD_BOARD_CREATORS=everyone); the creator is the new
		board's admin: the membership row first, the folder second, the row taken back if the folder fails. Someone who is not a
		server admin never sees paths or other boards in an error."""
		bid, title = str(b.get("id", "")), str(b.get("title", ""))
		a = self.actor
		if a is None:
			return self._send(201, BOARDS.create(bid, title, b.get("root") or None))
		if not (a.server_admin or _creators_everyone()):
			raise access.Denied("creating boards needs a server admin; ask one")
		self._checked = True
		plain = not a.server_admin
		# someone who is not a server admin gets ONE reply for a bad id, an id taken (by a board they may not see) and a failed create
		nope = f"can't create board {bid[:60]}: pick another id (lowercase a-z, 0-9, - _, max 40)"
		if not st.NAME_RE.match(bid):
			raise st.TicketError(nope if plain else f"bad board id {bid[:60]!r}: lowercase a-z, 0-9, - _ (max 40)")
		if bid in BOARDS.taken():  # a deleted board's id too: its members are kept for a restore
			raise st.TicketError(nope if plain else f"board {bid} already exists")
		USERS.set_member(bid, a.name, "admin", by=a.name, new=True)  # new: rows left by an earlier board of that id go first
		try:
			out = BOARDS.create(bid, title, None if plain else (b.get("root") or None))
		except st.TicketError as e:
			try:
				USERS.remove_member(bid, a.name, by=a.name)
			except st.TicketError:
				pass
			if plain:
				raise st.TicketError(nope) from None
			raise e
		return self._send(201, {**out, "role": "admin"})

	def _board_state(self, bid: str, b: dict):
		"""PATCH /api/boards/<id> {"state"}: archive / unarchive (board.archive), delete / restore (board.delete). A person's action:
		a worker-shaped `by` (an agent profile's name) is refused. A deleted board is "no such board" to everyone who may not
		restore it."""
		bad = set(b) - {"state", "by"}
		if bad:
			raise st.TicketError(f"unknown key(s) {', '.join(sorted(bad))}: send state (and by)")
		state = b.get("state")
		if state not in bd.STATES:
			raise st.TicketError(f"state must be one of {', '.join(bd.STATES)}")
		L = BOARDS.listing(fresh=True)
		a = self.actor
		if bid in L["deleting"]:
			p, cur = L["deleting"][bid][0], "deleting"
		elif bid in L["boards"]:
			p, cur = L["boards"][bid], "archived" if bid in L["archived"] else "active"
		else:
			raise st.NotFound(access.NO_BOARD if a is not None else f"no board {bid!r}. Boards: {', '.join(L['boards'])}")
		action = "board.archive" if {cur, state} <= {"active", "archived"} else "board.delete"
		if a is not None:
			if cur == "deleting" and a.role_on(bid) != "admin":
				raise st.NotFound(access.NO_BOARD)  # only who may restore it knows it is there
			self._check(bid, action)
		try:
			store = BOARDS.open(p)
		except st.TicketError:
			store = None
		by = self._who(store, b.get("by")) if store is not None else (a.name if a is not None else str(b.get("by") or "human"))
		out = BOARDS.set_state(bid, state, str(by))  # refuses a worker-shaped by
		if a is not None and not a.server_admin:  # no server paths for someone who is not a server admin
			out = {k: v for k, v in out.items() if k not in ("trash", "note")}
		return self._send(200, out)

	def _route(self, method: str):
		"""One request: _dispatch, with the signed-in person (sign-in on) as access.ACTOR while it runs (the Store reads it)."""
		self._checked, self.actor, self._cookies, self._ctx, self._wrote = False, None, [], None, None
		try:
			self._unread = max(0, int(self.headers.get("Content-Length") or 0))
		except ValueError:
			self._unread = 0  # a bad length is the route's 400
		try:
			return self._dispatch(method)
		finally:
			self._end_write()  # a crash with no reply may have written something
			if self._ctx is not None:
				access.ACTOR.reset(self._ctx)
				self._ctx = None

	def _dispatch(self, method: str):
		url = urlparse(self.path)
		parts = [p for p in url.path.split("/") if p]
		q = {k: v[0] for k, v in parse_qs(url.query).items()}
		token = sy.env("UNBLOCKD_TOKEN")
		try:
			if USERS is None and token and hmac.compare_digest(q.get("token", "").encode(), token.encode()):
				rest_q = urlencode({k: v for k, v in q.items() if k != "token"})
				self.send_response(302)
				self.send_header("Set-Cookie", f"unblockd_token={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000" + ("; Secure" if self._scheme() == "https" else ""))
				self.send_header("Location", url.path + ("?" + rest_q if rest_q else ""))
				self.send_header("Content-Length", "0")
				return self.end_headers()
			if method == "GET" and parts in ([], ["index.html"]):
				data, etag = _index()
				return self._send(200, data, "text/html; charset=utf-8", etag=etag, gz=True)
			if method == "GET" and parts == ["healthz"]:  # liveness/readiness probe: no auth, nothing sensitive
				return self._send(200, {"status": "ok", "version": __version__})
			if parts[:1] != ["api"]:
				return self._send(404, {"error": "not found"})
			if bad := self._write_refused(method, raw_ok=len(parts) >= 4 and parts[-1] == "media" and parts[-3] == "tickets"):
				return self._send(bad[0], {"error": bad[1]})
			if parts[1:2] in (["boards"], ["needs"], ["chat"]) and len(parts) > 2 and not (parts[1] == "boards" and len(parts) == 3 and method == "PATCH"):  # /api/needs/x: no such route
				return self._send(404, {"error": "not found"})
			board, rest = (parts[2], parts[3:]) if parts[1:2] == ["b"] and len(parts) > 2 else (None, parts[1:])
			listed = None  # the SNAP_ROUTES entry asked for; an unknown ?suggest= is the whole reply
			if method == "GET" and len(rest) == 1:
				listed = next((r for r in (f"{rest[0]}?suggest={q.get('suggest')}", rest[0]) if r in SNAP_ROUTES), None)
			seen = None  # the boards, when they had to be listed to know the board: one listing per request
			if USERS is None:  # sign-in off: as before; the sign-in routes do not exist
				if parts == ["api", "me"] and method == "GET":
					return self._send(200, {"users_on": False, **_create_state(True)})
				if parts[1:2] in (["session"], ["me"], ["users"]) or rest[:1] == ["members"]:
					return self._send(404, {"error": "not found"})
				if token and not self._authed(token):
					return self._send(401, {"error": "unauthorized: open the board once with ?token=<UNBLOCKD_TOKEN> or send Authorization: Bearer <token>"})
			else:
				if parts[1:2] == ["session"] and len(parts) == 2:
					return self._session_api(method)
				self.actor = self._identify(q)
				if self.actor is None:
					return self._send(401, {"error": "sign in", "code": "signin"})
				if self.actor.must_change and not (parts == ["api", "me"] and method == "GET" or parts == ["api", "me", "password"] and method == "PUT"):
					return self._send(403, {"error": "choose a new password first (PUT /api/me/password)", "code": "must_change"})
				if self.actor.via == "session" and method != "GET" and not self._same_origin():
					return self._send(403, {"error": "a write with the session cookie must come from the board's own page (Origin or Sec-Fetch-Site)"})
				self._ctx = access.ACTOR.set(self.actor)
				if parts[1] in ("me", "users"):
					return self._users_api(method, parts)
				if parts[1] not in ("boards", "needs", "chat"):
					if board is None:
						seen = dict(_GEN), BOARDS.listing(fresh=method != "GET")
						board = self._first_board(seen[1])
					self._check(board, self._floor(method, route_of(rest), q))
					if rest[:1] == ["members"]:
						return self._members(board, method, rest)
			if method != "GET" and parts[1] == "boards":
				self._begin_write(None)
			if parts[1] == "boards" and len(parts) == 3:  # PATCH: archive / delete / restore (CORE-170)
				return self._board_state(unquote(parts[2]), self._body())
			if parts == ["api", "boards"]:
				if method == "GET":
					self._checked = True  # only the person's boards
					return self._cached(("boards", None), lambda L: _boards_body(L, self.actor))
				if method == "POST":
					return self._create_board(self._body())
				return self._send(405, {"error": "method not allowed"})
			if parts == ["api", "needs"]:
				if method != "GET":
					return self._send(405, {"error": "method not allowed"})
				self._checked = True  # only the person's boards
				allowed = None if self.actor is None or self.actor.server_admin else frozenset(self.actor.roles)
				one = q.get("board") or None  # API-18: ?board= = that board; reused while no board, activity log or PR cache changed (CORE-65)
				return self._cached(("needs", one), lambda L: _needs_body(L, one, allowed))
			if parts == ["api", "chat"]:
				if method == "GET":
					self._checked = True
					return self._send(200, chat.enabled())
				if method == "POST":
					b = self._body()
					boards, cb = BOARDS, b.get("board") or None
					if self.actor is not None:  # chat: a member of the board asked about; it reads only the person's boards
						cb = cb if isinstance(cb, str) else None
						cb = cb or self._first_board()
						self._check(cb, "chat")
						boards = access.Scoped(BOARDS, [x for x in BOARDS.all() if self.actor.role_on(x)])
					try:
						return self._send(200, chat.ask(boards, cb, b.get("messages") or []))
					except chat.ChatError as e:
						return self._send(503, {"error": str(e)})
				return self._send(405, {"error": "method not allowed"})
			if seen is None and (board is None or not listed):
				seen = dict(_GEN), BOARDS.listing(fresh=method != "GET")  # a write never goes by a reused folder scan: an id may name another folder by now
			board = board or next(iter(seen[1]["boards"]), None)
			try:
				if listed:
					return self._cached((listed, board), lambda L: _board_body(L, listed, board), seen)
				store = BOARDS.get(board, seen[1])
			except st.NotFound:
				if self.actor is not None:  # signed in: never name the other boards (a deleted board is "no such board" too)
					raise st.NotFound(access.NO_BOARD) from None
				raise
			if self.actor is not None:
				key = route_of(rest)
				floor = self._floor(method, key, q)
				if (exact := self._exact(store, board, method, key, rest, floor)) != floor:
					self._check(board, exact)
			if method != "GET" and not (method == "POST" and route_of(rest) in READ_POSTS):
				self._begin_write(_where(store), docs=rest[:1] in (["docs"], ["architecture"]))
			if method == "GET" and rest == ["meta"]:
				return self._send(200, {"statuses": st.STATUSES, "priorities": st.PRIORITIES, "fields": list(st.FIELDS),
				                        "config": store.config, "board": board, "version": __version__,
				                        "settings_sha": store.settings_sha(store.backend.read_config()[0]),  # for PATCH config's expected
				                        # UI-81: a slow Docker Desktop mount (files boards only; a database board has no folder)
				                        "storage": files.storage(store.backend.dir, store.backend.key) if getattr(store.backend, "kind", "") == "files" else None}, gz=True)
			if method == "GET" and rest == ["git"]:  # how the board's checkout compares with origin (branches.py); {} fields when git evidence is off
				d = branches.load(store.rt) if store.rt else {}
				return self._send(200, {k: d.get(k) for k in ("source", "remote", "base", "checkout", "error", "since")}, gz=True)
			if method == "GET" and rest == ["next"]:
				return self._send(200, store.next_ready(owner=q.get("owner"), pillar=q.get("pillar"), agent=q.get("agent"),
				                                        tag=q.get("tag"), limit=_num(q, "limit", 5)))
			if method == "GET" and rest == ["plan"]:
				return self._send(200, store.work_plan(per_agent=_num(q, "per_agent", 3)))
			if method == "GET" and rest == ["agents"]:
				return self._send(200, store.agents_now())
			if method == "GET" and rest == ["activity"]:
				return self._send(200, store.activity(q.get("ticket"), _num(q, "limit", 50), q.get("since")))
			if method == "GET" and rest == ["digest"]:  # API-7: "While you were away", grouped on the server
				return self._send(200, store.digest(q.get("since")))
			if method == "POST" and rest == ["claim"]:
				b = self._body()
				return self._send(200, store.claim_next(str(b.get("agent", "")), profile=b.get("profile"), note=str(b.get("note", "")), principal=b.get("principal"),
				                                        branch=b.get("branch"), wait_s=b.get("wait_s") or 0, session=self._session(b)))
			if method == "GET" and rest == ["files"]:
				return self._send(200, kn.repo_files(store))
			if method == "GET" and rest == ["tools"]:
				return self._send(200, store.tools_view())
			if method == "PUT" and rest == ["tools"]:
				b = self._body()
				return self._send(200, store.set_tools(b.get("base"), b.get("profiles") or {}, self._who(store, b.get("by"))))
			if rest[:1] == ["profiles"] and len(rest) <= 2:  # AI-51: agent profiles from the Agents panel
				name = unquote(rest[1]) if len(rest) == 2 else None
				if method == "GET" and not name:
					return self._send(200, store.profile_preview())
				if method == "DELETE" and name:
					return self._send(200, store.delete_profile(name, self._who(store, q.get("by"))))
				b = self._body() if method in ("POST", "PUT") else {}
				if method == "POST" and name == "preview":
					return self._send(200, store.profile_preview(b.get("profile"), b.get("name") or None))
				if method == "POST" and name == "restore":
					return self._send(200, store.restore_profile(b.get("profile"), self._who(store, b.get("by"))))
				if method == "POST" and not name:
					return self._send(201, store.set_profile(b.get("profile"), None, self._who(store, b.get("by"))))
				if method == "PUT" and name:
					return self._send(200, store.set_profile(b.get("profile"), name, self._who(store, b.get("by"))))
			if method == "PATCH" and rest == ["config"]:  # update_board (API-16)
				b = self._body()
				return self._send(200, store.update_board(b.get("changes"), self._who(store, b.get("by")),  # expected: body key or If-Match
				                                          expected=b.get("expected") or (self.headers.get("If-Match") or "").strip().strip('"') or None))
			if method == "GET" and rest == ["roadmap"]:
				return self._send(200, store.roadmap())
			if method in ("GET", "DELETE") and rest == ["overlaps"]:  # CORE-91: claims refused for overlapping touches; DELETE = reset
				return self._send(200, store.overlaps(reset=method == "DELETE", limit=int(q["limit"]) if q.get("limit", "").isdigit() else 20))
			if rest[:2] == ["architecture", "components"] and len(rest) <= 3 or rest == ["architecture", "edges"]:
				return self._send(*self._arch(store, method, rest, q))
			if method == "GET" and rest == ["docs"]:  # several docs in one reply (AI-45): docs?path=a&path=b[&budget=]
				return self._send(200, kn.read_docs(store, parse_qs(url.query).get("path", []), budget=int(q["budget"]) if q.get("budget", "").isdigit() else None))
			if rest[:1] == ["docs"] and len(rest) > 1:  # edit a repo doc (API-20): GET = {path, content, sha}; PUT {text, by?} + If-Match: <sha>
				path = "/".join(unquote(x) for x in rest[1:])
				if method == "GET":
					return self._send(200, kn.get_doc(store, path))
				if method == "PUT":
					b = self._body()
					out = kn.write_doc(store, path, b.get("text"), expected=self.headers.get("If-Match"), by=self._who(store, b.get("by")))
					return self._send(201 if out["created"] else 200, out)
				return self._send(405, {"error": "method not allowed"})
			if method == "GET" and rest == ["doc"]:
				return self._send(200, kn.read_doc(store, q.get("path", "")))
			if rest[:1] == ["tickets"] and len(rest) == 3 and rest[2] == "context" and method == "GET":
				seen = kn.reading(store)
				c = kn.context(store, rest[1], inline=q.get("inline") != "0", seen=seen)
				if q.get("content") == "0":  # what would be sent, without the text (the Docs view's preview)
					for d in c["docs"]:
						d.pop("content", None)
					kn.preview_outlines(store, c, seen)  # a sent doc with 2+ headings can be trimmed to sections (UI-72, UI-75)
					if (f := kn.fits_budget(store, rest[1], c, seen)):  # a doc did not fit: the budget at which everything would (UI-64)
						c["fits_budget"] = f
				return self._send(200, c)
			if rest[:1] == ["tickets"] and len(rest) in (3, 4) and rest[2] == "files":
				tid = rest[1]
				if method == "POST" and len(rest) == 3:
					b = self._body(max(MAX_BODY, 6 * kn.attach_limit(store) + 65536))  # JSON may spell a character as \uXXXX; attach checks the bytes
					return self._send(201, kn.attach(store, tid, str(b.get("name", "")), b.get("content")))
				if method == "GET" and len(rest) == 4:
					return self._send(200, {"name": rest[3], "content": kn.read_file(store, tid, rest[3])})
				if method == "DELETE" and len(rest) == 4:
					return self._send(200, kn.detach(store, tid, rest[3]))
				return self._send(405, {"error": "method not allowed"})
			if rest[:1] == ["tickets"] and len(rest) in (3, 4) and rest[2] == "media":  # images (CORE-101, media.py)
				return self._media(store, method, rest[1], rest[3] if len(rest) == 4 else None, q)
			if method == "POST" and len(rest) == 3 and rest[0] == "tickets" and rest[2] in ("claim", "heartbeat", "release", "ask", "complete"):
				b, tid, act = self._body(), rest[1], rest[2]
				agent = str(b.get("agent", ""))
				if act == "claim":
					return self._send(200, store.claim(agent, tid=tid, note=str(b.get("note", "")), principal=b.get("principal"), branch=b.get("branch"),
					                                   wait_s=b.get("wait_s") or 0, session=self._session(b)))
				if act == "heartbeat":
					box = store.inbox(agent, mark=True)
					t = store.heartbeat(tid, agent, str(b.get("note", "")), b.get("principal"), until=b.get("until") or None, session=self._session(b),
					                    step=b.get("step") or None)
					return self._send(200, {**t, **({"inbox": box} if box else {})})
				if act == "release":
					return self._send(200, store.release(tid, agent, str(b.get("reason", "")), b.get("principal"), missing=str(b.get("missing") or ""), why=str(b.get("why") or ""), request_id=b.get("request_id"), session=self._session(b), outcome=b.get("outcome") or None))
				if act == "ask":
					return self._send(200, store.ask(tid, agent, str(b.get("question", "")), request_id=b.get("request_id")))
				return self._send(200, store.complete(tid, agent, str(b.get("summary", "")), files=b.get("files"), refs=b.get("refs"), handoff=b.get("handoff"), principal=b.get("principal"), request_id=b.get("request_id"), followup=b.get("followup"), session=self._session(b), closes=b.get("closes"), touched=b.get("touched"), usage=b.get("usage"), tests=b.get("tests"), images=b.get("images"), not_verified=b.get("not_verified"), worked_minutes=b.get("worked_minutes"), evidence=b.get("evidence")))
			if method == "POST" and len(rest) == 3 and rest[0] == "tickets" and rest[2] == "notes":
				b = self._body()
				return self._send(200, store.add_note(rest[1], self._who(store, b.get("by")), b.get("text"), kind=b.get("kind") or "note", pin=bool(b.get("pin")),
				                                        reply_to=b.get("reply_to"), supersedes=b.get("supersedes"), request_id=b.get("request_id")))
			if method == "POST" and len(rest) == 3 and rest[0] == "tickets" and rest[2] in ("answer", "reject", "accept", "approve"):
				b = self._body()
				by = self._who(store, b.get("by"))
				if rest[2] == "accept":
					return self._send(200, store.accept(rest[1], by))
				if rest[2] == "approve":
					return self._send(200, store.approve(rest[1], by))
				return self._send(200, store.answer(rest[1], by, b.get("text")) if rest[2] == "answer" else store.reject(rest[1], by, b.get("reason")))
			if method == "POST" and len(rest) == 3 and rest[0] == "tickets" and rest[2] == "dismiss":
				b = self._body()
				return self._send(200, store.dismiss_notes(rest[1], self._who(store, b.get("by")), b.get("notes"), undo=bool(b.get("undo"))))
			if method == "POST" and len(rest) == 3 and rest[0] == "tickets" and rest[2] == "report":
				b = self._body()
				return self._send(200, store.report(rest[1], self._who(store, b.get("by")), b.get("summary"), files=b.get("files"), refs=b.get("refs")))
			if method == "POST" and len(rest) == 3 and rest[0] == "tickets" and rest[2] == "split":
				b = self._body()
				return self._send(200, store.split(rest[1], b.get("titles") or [], sequential=bool(b.get("sequential")), by=b.get("by") or b.get("agent"),
				                                    parts=b.get("parts"), claim=b.get("claim"), principal=b.get("principal"), branch=b.get("branch"), session=self._session(b)))
			if method == "POST" and rest == ["tickets", "hints"]:  # the ticket form, while you type: what create / update would add (CORE-77, CORE-78, AI-39)
				b = self._body()
				return self._send(200, store.hints(b, tid=b.get("id") or None))
			if method == "POST" and rest == ["tickets", "batch"]:
				b = self._body()
				return self._send(201, store.create_many(b.get("tickets"), agent=b.get("agent")))
			if rest[:1] != ["tickets"] or len(rest) > 2:
				return self._send(404, {"error": "not found"})
			tid = rest[1] if len(rest) == 2 else None
			if method == "GET" and tid is None:
				if not any(q.get(k) for k in (*TICKET_FILTERS, "touches", "component", "fields", "limit", "stale_days")):  # the UI's poll: cached body + ETag while the board is unchanged (CORE-65)
					data, etag = _tickets_body(store)
					return self._send(200, data, etag=etag, gz=True)
				# fields=a,b: summary rows with those keys (AI-47); touches= / component= add touches + holder (CORE-52); neither = whole tickets
				keep = st.list_fields(q.get("fields"), matched=bool(q.get("touches") or q.get("component")), idle=bool(q.get("stale_days")) and bool(q.get("fields")))
				res = store.list(**{k: q.get(k) for k in (*TICKET_FILTERS, "touches", "component")}, limit=_num(q, "limit", 0) if q.get("limit") else None,
				                 stale_days=_num(q, "stale_days", 0) if q.get("stale_days") else None)  # AI-57: todo tickets idle that long
				return self._send(200, [st.summarize(t, keep) for t in res] if keep else res)
			if method == "GET":
				return self._send(200, store.with_blockers(store.get(tid)))
			if method == "POST" and tid is None:
				b = self._body()
				return self._send(201, store.create(b, tid=b.pop("id", None), prefix=b.pop("prefix", None), agent=b.pop("agent", None), request_id=b.pop("request_id", None)))  # agent: the creating worker (cli.Remote); none = a human
			if method == "PATCH" and tid is None:  # update_many: {"tickets": [{id, changes, expected_rev?}], "agent"?}, all or nothing
				b = self._body()
				return self._send(200, store.update_many(b.get("tickets"), agent=b.get("agent"), by=self._who(store, b.get("by"), None)))
			if method == "PATCH" and tid:
				b = self._body()
				m = (self.headers.get("If-Match") or "").strip().strip('"')  # the rev the client last saw; none = last write wins, as before
				if m and not m.isdigit():
					raise st.TicketError("If-Match must be the ticket's rev (a number)")
				return self._send(200, store.update(tid, b, agent=b.pop("agent", None), expected_rev=int(m) if m else None, by=self._who(store, b.pop("by", None), None)))  # agent: a remote worker's name (cli.Remote); by: who (logged on done)
			if method == "DELETE" and tid:
				# signed in below admin: only a proposal, decided under the board lock (a member rejects proposals; deleting is an admin's)
				only = self.actor is not None and not self.actor.is_admin
				return self._send(200, store.delete(tid, agent=q.get("agent"), reason=q.get("reason", ""), proposal_only=only))
			return self._send(405, {"error": "method not allowed"})
		except access.SignIn as e:
			return self._send(401, {"error": str(e), "code": "signin"})
		except access.Denied as e:
			return self._send(403, {"error": str(e)})
		except us.Unavailable as e:
			return self._send(503, {"error": str(e), "code": "users_unavailable"})
		except us.Throttled as e:  # a password change guessing the current one, or every password slot busy
			return self._send(429, {"error": str(e), "retry_after_s": e.retry_after_s})
		except st.NotFound as e:
			return self._send(404, {"error": str(e)})
		except st.Conflict as e:
			return self._send(409, {"error": str(e), **e.extra})  # write_doc: the current text + sha, to merge into
		except st.TicketError as e:
			return self._send(400, {"error": str(e)})

	def do_GET(self): self._route("GET")
	def do_POST(self): self._route("POST")
	def do_PATCH(self): self._route("PATCH")
	def do_PUT(self): self._route("PUT")
	def do_DELETE(self): self._route("DELETE")

	def log_message(self, fmt, *args):  # quieter: one line per write only
		if self.command != "GET":
			super().log_message(fmt, *args)


def main():
	global USERS
	host, port = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8787"))
	USERS = us.start(BOARDS)  # sign-in on or off, once for this process (fail closed: UNBLOCKD_USERS=1 and no system database = no start)
	st.refuse_open_bind(host, sy.env("UNBLOCKD_TOKEN") if USERS is None else "sign-in")
	files.SCAN_REUSE_S = 1.0  # one page load reads a files board ~4 times: share one stat pass (CORE-60); a write by this server drops it at once
	if BOARDS.system is not None:  # created on first start (CORE-34): a fresh install needs no setup
		try:
			i = BOARDS.system.info()
			print(f"system database: {i['url']} (schema {i['schema']}, {i['boards']} registered boards)", flush=True)
			ks = BOARDS.system.key_status()
			print(f"secret key: {ks['key']} ({ks['passwords']} stored passwords)" + (f": {ks['error']}" if ks.get("error") else ""), flush=True)
		except Exception as e:  # noqa: BLE001 - the scanned boards still work
			print(f"system database: {BOARDS.system.where}: {e} (registered boards are not listed)", flush=True)
	print(f"unblockd on http://{'localhost' if host in ('0.0.0.0', '127.0.0.1') else host}:{port}  boards: "
	      + (", ".join(f"{k} ({connectors.describe(str(v))})" for k, v in BOARDS.all().items()) or "none yet"), flush=True)
	if notify.start(BOARDS):
		print("notifications: webhook on", flush=True)
	if github.start(BOARDS):
		print("github: syncing PRs of tickets in review", flush=True)
	if bd.start_purger(BOARDS):
		print("purge: deleted boards move to the trash 24 h after their delete (checked now and every 5 min)", flush=True)
	if branches.start(BOARDS):
		print("branches: reading unmerged branches from git (UNBLOCKD_GIT=0 turns it off)", flush=True)
	bd.DISCOVER_REUSE_S = 5.0
	srv = ThreadingHTTPServer((host, port), Handler)  # listening from here on
	threading.Thread(target=_warm, name="warm", daemon=True).start()
	srv.serve_forever()


if __name__ == "__main__":
	main()
