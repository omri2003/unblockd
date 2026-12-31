"""The rules of a board: validation, routing, claims, derived fields. Every front door (web, MCP, CLI, chat) calls Store,
so they can never disagree.

Storage is a connector (files.FileBackend by default: one JSON file per ticket in TICKETS_DIR). Store never touches
storage itself: it calls the connector's methods (see files.FileBackend for the list). Stdlib only.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import statistics
import sys
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

from . import access
from . import connectors
from .errors import Conflict, NotFound, TicketError
from .files import (CONFIG_FILE, ID_RE, _LOG, _RAW, FileBackend, _jline, _stamp,  # noqa: F401 (re-exported)
                    linked_worktree, steal_stale)

STATUSES = ("todo", "doing", "pending", "review", "done")
PRIORITIES = ("P0", "P1", "P2", "P3")
PREFIX_RE = re.compile(r"^[A-Z0-9]+$")
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9:._-]{0,39}$")  # lowercase; "agent:<name>" routes a ticket to that agent
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")  # agent profile and board ids
STALE_DAYS = 7  # default; a doing ticket untouched this long is flagged (config: stale_days)
DEFAULT_CONFIG = {
	"title": "Tickets",
	"owners": [{"name": "Me", "kind": "human"}, {"name": "Claude", "kind": "agent"}],
	"default_owner": None,  # None = first agent owner
	"pillar_label": "Pillar",
	"pillars": [],  # [{"key": "ART", "name": "Art", "color": "#8A4FB5", "color_dark": "#B58CE6"}]
	"stale_days": STALE_DAYS,
	"history_days": 365,  # database boards delete activity events older than this many days, once a day (CORE-37); None = keep forever. Folder boards ignore it (5 MB rotation)
	"done_window_days": 7,  # the UI's Done column shows tickets done within this many days (the API still returns all)
	"wip_limit": None,  # int: the UI warns when more tickets than this are in progress; None = no warning
	"lease_minutes": 15,  # a claim with no heartbeat for this long expires and the ticket goes back to todo (agents[].lease_minutes overrides per profile)
	"lease_max_minutes": 240,  # heartbeat(until=) may keep a claim alive this far ahead, no further (AI-58): a dead worker still frees its ticket
	"legacy_files": [],  # old ticket lists (relative to the tickets folder): new IDs never reuse a number seen there
	"id": None,  # board id when several boards are served; None = the project folder's name
	# Agent profiles: who should work a ticket. A ticket goes to the first profile sharing one of its
	# tags or its pillar; an explicit "agent:<name>" tag wins. Orchestrators read them via work_plan.
	"agents": [],  # [{"name": "backend", "tags": ["gdscript"], "pillars": ["COMBAT"], "model": "sonnet", "instructions": "...", "docs": [...]}]
	# Knowledge every ticket on this board comes with: repo paths, folders or globs (see knowledge.py).
	"docs": [],  # ["AGENTS.md", "docs/HANDOFF.md"]
	"docs_by_tag": {},  # {"map": ["docs/MAP_BRIEF.md"]}: read only by tickets with that tag (trusted like board docs)
	"docs_preloaded": [],  # ["AGENTS.md"]: docs the workers' harness already loads (CLAUDE.md's @AGENTS.md): context() names them, outline only, 0 budget (AI-100)
	"architecture": "docs/arch",  # repo-relative folder of component notes (one .md per component, see knowledge.components); on when the folder exists, None = off
	# Capabilities the agent harness provides. unblockd only DECLARES them (never starts a server, never stores a secret): the registry is the allow-list,
	# agents[].skills/mcp, use_skills/use_mcp (every ticket on the board) and a ticket's skills/mcp field select from it by name.
	"skills": {},  # {"pytest-runner": {"path": ".claude/skills/pytest-runner/SKILL.md", "description": "<= 200 chars, one line"}}
	"mcp": {},  # {"postgres": {"hint": "claude mcp add ... (<= 300 chars, NEVER a credential)", "doc": "docs/mcp-postgres.md", "required": true}}
	"use_skills": [],  # registry names every ticket on the board gets
	"use_mcp": [],
	"strict_sessions": False,  # True: a heartbeat / complete / release from ANOTHER session of the claim's worker name is refused, not just warned (CORE-88)
	"require_evidence": False,  # CORE-23: true (or {"exempt_tags": [...]}, default ["no-evidence"]) = complete() needs tests or images + not_verified
	"review": False,  # True: complete() lands the ticket in status "review" (still open, blocks dependents) until a human sets done
	"context_budget": 60_000,  # characters of docs inlined into a ticket's context; the rest is listed
	"attachment_max_mb": 10,  # CORE-35: the largest file attach_file takes, in MB (1 MB = 2**20 bytes), up to ATTACHMENT_MAX_MB
	# CORE-35: None = attachments live with the board (a folder board: tickets/files/<ID>/; a database board: in its database).
	# {"s3": "<connector>"} (database boards only) = new files go to that S3-compatible bucket (a connector in the system database, s3.py)
	"attachments": None,
	# CORE-101: images on tickets (media.py). "runtime" (default) = out of git: a folder board's <tickets>/.unblockd/media/<ID>/, a database
	# board's database (or its attachments bucket); "repo" (folder boards only) = tickets/media/<ID>/, committed like the tickets
	"media": "runtime",
	"image_max_mb": 5,  # the largest image upload, in MB, up to IMAGE_MAX_MB
	"ticket_media_mb": 60,  # all images of one ticket, in MB, up to TICKET_MEDIA_MAX_MB
	# CORE-96 (database boards only): an absolute folder on the server holding the project's code. Read only for the form's file and
	# touches suggestions, the Docs view's suggestions and the Map's dead paths; docs and notes stay in the database, nothing is written there
	"repo_folder": None,
	# What a new ticket must look like. None = anything goes. Agents are refused (every problem listed), humans get `warnings`.
	"schema": None,  # {"prefixes": {"FOG": "fog + explored map"}, "required": ["done_when"], "tags": ["bug"], "body_template": "## Why\n"}
	# "open" (default): agents create ready tickets; "propose": a ticket created by an agent is a proposal (not claimable) until a human accepts it
	"agent_tickets": "open",
	# None (default): claim_next hands out any ready ticket; "tag:<tag>": only ready tickets carrying that tag (a human's "go"), CORE-90.
	# claim_ticket(id) by a worker (a name matching a profile) refuses an untagged one; a person may still take it
	"claim_gate": None,
	# The roadmap: versions in order (position = order). Tickets point at one with `milestone`; progress is derived, never stored.
	"milestones": [],
	# MCP tools a worker's server exposes (unblockd.mcp_server --tools worker); None = WORKER_TOOLS. agents[].tools adds, agents[].tools_off removes, per profile
	"worker_tools": None,
	"session_tickets": 5,  # claims one worker session takes before claim_next says stop (stdio MCP enforces it; None = no limit)
	"docs_resend": {"claims": 3, "minutes": 30},  # a board / profile doc already sent is skipped only within this many claims AND minutes  # [{"key": "v0.1", "title": "Foundations", "goal": "one line", "exit_criteria": ["..."], "target": "2026-11-15", "closed": false}]
}
MILESTONE_KEYS = {"key", "title", "goal", "exit_criteria", "target", "closed"}
MILESTONE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
SCHEMA_KEYS = ("prefixes", "required", "tags", "body_template")
SCHEMA_REQUIRED = ("done_when", "guidelines", "priority", "touches", "docs", "pillar", "owner", "parent", "body")
BODY_MAX = 50_000  # chars of body + every note's text
NOTES_MAX = 500  # notes on one ticket
NOTE_KINDS = ("note", "decision", "finding", "warning", "question", "answer", "approved", "rejected", "accepted", "released", "expired", "complete")
NOTE_KINDS_ADD = ("note", "decision", "finding", "warning")  # what add_note takes: decision = a choice + why, finding = a cause / error / fact found, warning = don't do X (it breaks Y)
PINNED_KINDS = ("decision", "finding", "warning", "answer", "approved", "rejected", "accepted")  # always pinned (a human's plain note is pinned too)
NOTES_SHORT = 3000  # chars of note text a claim sends whole; past it: every pinned note + the last NOTES_TAIL others
NOTES_TAIL = 5
QUESTION_MAX = 1000  # chars in an ask() question / waiting_on
INBOX_NOTES, INBOX_NOTE_MAX, INBOX_MAX = 10, 2000, 6000  # inbox: notes shown, chars per note, chars in all (AI-44)
WAIT_MAX, WAIT_POLL_S = 120, 2.0  # claim_next(wait_s=): the longest wait, and how often it looks again (AI-46)
LEASE_WARN_S = 180  # a reply to the holder warns when less lease than this is left
PARENT_DEPTH = 20  # AI-59: how far up the `parent` chain a child's heartbeat renews a lead's claim (loops are refused; this only bounds the walk)
OVERLAPS_MAX = 200  # (ticket, holder) pairs kept in the runtime doc `overlaps` (CORE-91), least recently refused dropped first
REQUESTS_MAX = 500  # request_ids remembered per board (runtime doc `requests`), oldest dropped first (CORE-74)
REQUEST_RE = re.compile(r"^[\w.:-]{1,100}$")
TRANSITIONS = ("claim", "release", "complete", "question", "expired", "dropped", "rejected", "done", "answered", "deleted", "split")
PARTS_BY = "unblockd"  # UI-101: who a parent's generated "All N parts done" result is by (never a person, so a person can approve it)
SUMMARY_MAX = 10_000  # chars in a complete() summary (stored in body and result)
# CORE-68: a ticket done on or after this day (done_at, UTC) with no result summary reads `unreported` (UI: Finished without a summary);
# the day it shipped, so the ~100 older hand-closed tickets never flood the board
UNREPORTED_SINCE = "2026-11-21"
CONFIG_DIFF_MAX = 2000  # chars per side of a key in a config event's before / after
ACTIVITY_MAX = 5_000_000  # bytes; past this the activity log rotates (files: activity.jsonl -> activity.1.jsonl, one old file kept)
HISTORY_DAYS_MAX = 36_500  # config history_days: 1 .. this (100 years), or None
ATTACHMENT_MAX_MB = 100  # config attachment_max_mb: more than 0, at most this
IMAGE_MAX_MB, TICKET_MEDIA_MAX_MB = 15, 1000  # config image_max_mb / ticket_media_mb: more than 0, at most these (15: a MongoDB document holds 16 MB)
_PRUNED: dict[str, str] = {}  # connector key -> UTC day this process last ran (or skipped) history cleanup: at most once a day (CORE-37)
# API-7: the digest ("While you were away"): the events it reads, its sections in the order a person acts on them, and how far back
# it reads (newest first, so a huge window answers with the newest DIGEST_EVENTS events and `truncated`)
DIGEST_KINDS = ("complete", "done", "claim", "expired", "release", "question", "created")
DIGEST_SECTIONS = (("review", "Ready for review"), ("stuck", "Stuck"), ("finished", "Finished"), ("in_progress", "In progress"), ("new", "New"))
DIGEST_EVENTS = 20_000
PRIO_WEIGHT = {"P0": 8, "P1": 4, "P2": 2, "P3": 1, None: 1}
BRANCH_DAYS = 14  # a linked branch with no commit for this long is still listed, but no longer reads as work in progress

# The derived board per connector (its key), shared by every Store on it (the web server builds one per request). Re-derived
# only when the connector's version (tickets, claims, attachments), the date or the config changed. Never written back.
# The connectors keep their own caches of what they read (files: _RAW, _LOG in files.py).
# In-process queue in front of the board lock (CORE-85): threads of one process (the web server, the shared MCP server) wait here,
# blocked, instead of polling the connector's lock (files: a new try every 50 ms, so 200 threads at once starved some past
# the 10 s wait). Re-entrant per thread. Across processes the connector's lock still decides.
_QUEUE: dict[str, threading.RLock] = {}
_DEC: dict[str, tuple] = {}  # board key -> (signature, {id: decorated ticket}, the state _derive patches the next board from)

# Ticket keys that were removed (CORE-165: pillar_step, section, never set on any ticket). An old file still loads; _write drops them.
DROPPED = ("pillar_step", "section")

# Field -> (default, validator). Add a field here and the API + MCP accept it.
FIELDS = {
	"title": ("", lambda v: isinstance(v, str) and 0 < len(v.strip()) <= 200),
	"status": ("todo", lambda v: v in STATUSES),
	"priority": (None, lambda v: v is None or v in PRIORITIES),
	"owner": (None, lambda v: isinstance(v, str) and 0 < len(v) <= 40),
	"pillar": (None, lambda v: v is None or (isinstance(v, str) and len(v) <= 40)),
	"blocked_by": ([], lambda v: isinstance(v, list) and all(isinstance(x, str) and ID_RE.match(x) for x in v)),
	# a group (epic), not a blocker: this ticket is a part of that one. Loop-checked, the parent must exist
	# the roadmap version this ticket ships in: a key of the board's `milestones` (separate from parent, so a ticket can be in an epic AND a version)
	"milestone": (None, lambda v: v is None or (isinstance(v, str) and MILESTONE_RE.match(v) is not None)),
	"parent": (None, lambda v: v is None or (isinstance(v, str) and ID_RE.match(v) is not None)),
	# the bar for done, apart from the background in `body`: shown first in context(), echoed into complete()'s body entry
	"done_when": ([], lambda v: isinstance(v, list) and len(v) <= 20 and all(isinstance(x, str) and 0 < len(x.strip()) <= 200 for x in v)),
	# limits on HOW to work this ticket (AI-52): "work in branch feat/x", "run `helm lint charts/x` before each push". Neither the why (body)
	# nor the bar for done (done_when). Untrusted ticket text: it may only narrow the work (knowledge.RULE, WORK_LOOP); copied by split
	"guidelines": ([], lambda v: isinstance(v, list) and len(v) <= 10 and all(isinstance(x, str) and 0 < len(x.strip()) <= 200 for x in v)),
	"waiting_on": ("", lambda v: isinstance(v, str) and len(v) <= QUESTION_MAX),
	# when a question was parked and which agent asked it (ask() sets both, answer() clears them); read-only. A hand-set waiting_on gets asked_at only
	"asked_at": ("", lambda v: isinstance(v, str) and len(v) <= 40),
	"asked_by": ("", lambda v: isinstance(v, str) and len(v) <= 40),
	# when the ticket last moved to done (UTC ISO); set by create/update/complete, read-only. Old tickets lack it: readers fall back to `updated`
	# bumped by every write of the ticket file (_write); old files read as 0. Read-only: update(expected_rev=) is how a client says "I saw this one"
	"rev": (0, lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0),
	"done_at": ("", lambda v: isinstance(v, str) and len(v) <= 40),
	# the agent that created this ticket while the board's agent_tickets is "propose"; set by create(agent=), cleared by accept(); read-only. While set the ticket is pending
	"proposed_by": ("", lambda v: isinstance(v, str) and len(v) <= 40),
	"body": ("", lambda v: isinstance(v, str) and len(v) <= BODY_MAX),
	# what happened on the ticket, oldest first: [{by, at, kind, text, q? (answer: the question), status? (complete: done|review)}].
	# Append-only, written only by add_note / ask / answer / approve / reject / accept / release / complete / the expiry sweep; read-only for update
	# tools a worker reported missing (release(missing=...)): [{tool, why, profile, by, at}]. A profile listed here skips the ticket until
	# a human clears it (update needs: []) after giving that profile the tool
	"needs": ([], lambda v: isinstance(v, list) and len(v) <= 20 and all(isinstance(n, dict) and isinstance(n.get("tool"), str) for n in v)),
	"notes": ([], lambda v: isinstance(v, list) and all(isinstance(n, dict) and isinstance(n.get("text"), str) for n in v)),
	# paths/globs the work will edit; claim_next never hands out two live tickets that overlap
	"touches": ([], lambda v: isinstance(v, list) and len(v) <= 30 and all(isinstance(x, str) and 0 < len(x) <= 200 for x in v)),
	# repo paths / folders / globs this ticket's worker should read (knowledge.py); files attached
	# to the ticket live in tickets/files/<ID>/ and show up as the derived `files`
	"docs": ([], lambda v: isinstance(v, list) and len(v) <= 30 and all(isinstance(x, str) and 0 < len(x) <= 200 and ".." not in x for x in v)),
	"tags": ([], lambda v: isinstance(v, list) and len(v) <= 20 and all(isinstance(x, str) and TAG_RE.match(x) for x in v)),
	# keys of the architecture notes (knowledge.components) this ticket changes: the explicit link, checked against the board's notes
	"components": ([], lambda v: isinstance(v, list) and len(v) <= 20 and all(isinstance(x, str) and 0 < len(x) <= 100 for x in v)),
	# names from the board's `skills` / `mcp` registry (unblockd.json) this ticket needs, on top of the board's and its profile's
	"skills": ([], lambda v: isinstance(v, list) and len(v) <= 20 and all(isinstance(x, str) and 0 < len(x) <= 100 for x in v)),
	"mcp": ([], lambda v: isinstance(v, list) and len(v) <= 20 and all(isinstance(x, str) and 0 < len(x) <= 100 for x in v)),
	# what complete() produced, for reviewers and downstream tickets (context().upstream): {summary, files, refs, handoff, by, at}
	"result": (None, lambda v: v is None or (isinstance(v, dict) and set(v) <= RESULT_KEYS and isinstance(v.get("summary"), str)
	                                          and all(_short_list(v.get(k, [])) for k in ("files", "refs", "tests", "images", "not_verified")) and isinstance(v.get("handoff", ""), str) and len(v.get("handoff", "")) <= 2000
	                                          and isinstance(v.get("usage", {}), dict) and _evidence_ok(v.get("evidence", [])))),
}


RESULT_KEYS = {"summary", "files", "refs", "handoff", "by", "at", "principal", "approved_by", "approved_at", "unread", "followup", "closes", "under", "touched", "outside", "usage", "tests", "images", "not_verified", "evidence"}  # evidence = before / after image pairs (AI-72)  # closes / under: complete(closes=) (AI-57); touched / outside: complete(touched=) (CORE-47); usage = token counters measured outside the model (AI-65); tests / images / not_verified = evidence (CORE-23)  # unread = note numbers the worker had not seen when it completed (AI-50); followup = id complete(followup=) created (AI-60)
CLOSES_MAX = 20  # tickets one complete(closes=) may close (AI-57)
USAGE_KEYS = {"input", "output", "cache_read", "cache_write", "model", "source", "from", "to", "opened", "opened_bash", "opened_cut"}  # complete(usage=) (AI-65, AI-107)
OPENED_MAX, OPENED_CHARS = 30, 3000  # usage.opened / opened_bash: docs read during the claim (AI-107), each list and all paths together
USAGE_COUNTERS = ("input", "output", "cache_read", "cache_write")
EVIDENCE_EXEMPT = "no-evidence"  # the tag that exempts a ticket when require_evidence is true (CORE-23)
FOLLOWUP_KEYS = {"title", "done_when", "blocked_by", "body", "priority", "touches"}  # what complete(followup=) takes; the rest is copied (AI-60)
LIST_IDS_MAX = 200  # list(ids=): a pasted plan or review, not a board dump


def list_ids(ids) -> list[str]:
	"""ids= of list(): a list, or a comma / space separated string; stripped, deduplicated, order kept (API-23)."""
	if isinstance(ids, str):
		ids = ids.replace(",", " ").split()
	if not isinstance(ids, (list, tuple)) or not all(isinstance(i, str) for i in ids):
		raise TicketError("ids must be a list of ticket ids, e.g. [\"AI-56\", \"API-23\"]")
	out = list(dict.fromkeys(i.strip() for i in ids if i.strip()))
	if len(out) > LIST_IDS_MAX:
		raise TicketError(f"ids names {len(out)} tickets, at most {LIST_IDS_MAX} per call")
	return out


def q_hint(q: str, filtered: bool = False) -> str:
	"""What a list with q and no hits says: q needs every word in one ticket; a q made of ticket ids wants ids= (API-23: a lead
	pasted a list of ids into q and found nothing). filtered = other filters were given too, so a ticket may match q but not them."""
	words = (q or "").split()
	looks = [w.strip(",;").upper() for w in words if _ID_TOKEN.fullmatch(w.strip(",;").upper())]
	out = (f"no ticket has every word of q ({len(words)} words): q needs ALL its words in one ticket. Search fewer words"
	       if len(words) > 1 else "no ticket contains q")
	if filtered:
		out += " (with your other filters: try q alone)"
	if len(looks) > 1 or (looks and len(looks) == len(words)):
		out += f"; for a list of tickets pass ids={looks[:10]}"
	return out


# a release reason that names a person or a decision: ask_human is what it needed (AI-56)
_HUMAN_WORDS = re.compile(r"\b(human|person|decid\w*|decision|approv\w*|sign[- ]?off|choose|choice|prefer\w*|pick between)\b", re.I)  # not owner / confirm / answer / permission: ordinary error text has them ("permission denied")
_ID_TOKEN = re.compile(r"(?<![A-Za-z0-9_-])[A-Z][A-Z0-9]*-\d+(?![A-Za-z0-9_-])")  # a ticket id in free text (release reason)
# a list row (list_tickets, REST GET tickets?fields=, CLI list): these keys, plus what `fields` asks for (AI-47)
SUMMARY_KEYS = ("id", "title", "effective_status", "priority", "owner", "pillar", "milestone", "tags", "agent", "open_blockers")
# what `fields` may add to a row: every stored field and the derived ones. body and notes are the big ones: a row has them only when
# they are named, so a planner gets touches / done_when / parent of the whole board for a fraction of full=true's tokens
LIST_FIELDS = tuple(FIELDS) + ("created", "updated", "children", "progress", "blocks", "unblocks", "missing_blockers", "score",
                               "stale_days", "claim", "files", "branches", "holder", "idle_days")  # holder = the live claim's agent (or null); idle_days: list(stale_days=) rows (AI-57)


def list_fields(fields, matched: bool = False, idle: bool = False) -> list[str]:
	"""`fields` as a list (a comma string is split: REST / CLI), each one checked against LIST_FIELDS. matched = the list was filtered
	by touches / component: rows then also carry touches and holder, what "who works on this file?" asks next (CORE-52).
	idle = filtered by stale_days: rows carry idle_days (AI-57)."""
	if fields is None:
		fields = []
	if isinstance(fields, str):
		fields = fields.split(",")
	if not isinstance(fields, (list, tuple)) or not all(isinstance(f, str) for f in fields):
		raise TicketError("fields must be a list of field names, e.g. [\"touches\", \"done_when\"]")
	out = [f.strip() for f in fields if f.strip()]
	bad = [f for f in out if f not in LIST_FIELDS]
	if bad:
		raise TicketError(f"unknown field(s) {', '.join(bad)} in fields: one of {', '.join(LIST_FIELDS)}")
	return list(dict.fromkeys(out + (["touches", "holder"] if matched else []) + (["idle_days"] if idle else [])))


def summarize(t: dict, fields=()) -> dict:
	"""A list row: SUMMARY_KEYS plus the asked `fields` (already checked by list_fields)."""
	return {k: (t.get("claim") or {}).get("agent") if k == "holder" else t.get(k) for k in (*SUMMARY_KEYS, *fields)}

# The limits of the FIELDS validators above, in numbers: what an error names and what board_info returns as `limits`, so an agent can
# check before it writes. Keep them equal to the validators (tests/test_tool_docs.py checks each one at its edge).
LIMITS = {"title": {"chars": 200}, "owner": {"chars": 40}, "pillar": {"chars": 40},
          "waiting_on": {"chars": QUESTION_MAX}, "body": {"chars": BODY_MAX, "with_notes": True},
          "done_when": {"items": 20, "chars": 200}, "guidelines": {"items": 10, "chars": 200}, "touches": {"items": 30, "chars": 200}, "docs": {"items": 30, "chars": 200},
          "tags": {"items": 20, "chars": 40}, "components": {"items": 20, "chars": 100}, "skills": {"items": 20, "chars": 100},
          "mcp": {"items": 20, "chars": 100}, "blocked_by": {"items": None}, "needs": {"items": 20}}


def _field_problem(k: str, v) -> str:
	"""Why FIELDS[k] refused v, as `invalid <field>[<i>]: <rule>`, without echoing v (a whole echoed input buried the reason)."""
	kind, lim = type(v).__name__, LIMITS.get(k, {})
	if k == "status":
		return f"invalid status: one of {', '.join(x for x in STATUSES if x != 'pending')}"
	if k == "priority":
		return "invalid priority: one of P0, P1, P2, P3 or null"
	if k == "parent":
		return "invalid parent: a ticket id like BUG-12, or null"
	if k == "milestone":
		return "invalid milestone: a key of the board's milestones (letters, digits . _ -, max 40), or null"
	if "items" in lim:
		if not isinstance(v, list):
			return f"invalid {k}: a list" + (" of strings, e.g. [\"...\"]" if isinstance(v, str) else f" (got {kind})")
		if lim["items"] is not None and len(v) > lim["items"]:
			return f"invalid {k}: {len(v)} items, max {lim['items']}"
		out = []
		for i, x in enumerate(v):
			if k == "needs":
				if not (isinstance(x, dict) and isinstance(x.get("tool"), str)):
					out.append(f"invalid needs[{i}]: an object with a `tool` name")
			elif not isinstance(x, str):
				out.append(f"invalid {k}[{i}]: text (got {type(x).__name__})")
			elif not x.strip():
				out.append(f"invalid {k}[{i}]: empty")
			elif lim.get("chars") and len(x) > lim["chars"]:
				out.append(f"invalid {k}[{i}]: {len(x)} chars, max {lim['chars']}")
			elif k == "blocked_by" and not ID_RE.match(x):
				out.append(f"invalid blocked_by[{i}]: a ticket id like BUG-12")
			elif k == "tags" and not TAG_RE.match(x):
				out.append(f"invalid tags[{i}]: lowercase a-z 0-9 : . _ -, starting with a letter or digit")
			elif k == "docs" and ".." in x:
				out.append(f"invalid docs[{i}]: a repo path without ..")
		return "; ".join(out) or f"invalid {k}"
	if "chars" in lim:
		if not isinstance(v, str):
			return f"invalid {k}: text (got {kind})"
		if k == "title" and not v.strip():
			return "invalid title: empty"
		return f"invalid {k}: {len(v)} chars, max {lim['chars']}" + (" (with every note's text)" if lim.get("with_notes") else "")
	return f"invalid {k} ({kind})"


OUTCOMES = {"expired": "expired", "release": "released", "rejected": "rejected"}  # activity events that end an attempt badly
RELEASE_OUTCOMES = ("stuck", "failed_check", "handoff")  # release(outcome=), AI-40: handoff = given on on purpose (not a failed attempt)
WORKED_MAX = 10_080  # complete(worked_minutes=) at most a week


EVIDENCE_MAX, CAPTION_MAX = 20, 300  # AI-72: pairs per complete, chars per caption
EVIDENCE_KEYS = {"before", "after", "caption"}


def _evidence_ok(v) -> bool:
	"""A stored result.evidence: [{after, caption, before?}] of short strings (FIELDS check; complete() resolved the names)."""
	return isinstance(v, list) and len(v) <= EVIDENCE_MAX and all(
		isinstance(p, dict) and set(p) <= EVIDENCE_KEYS and isinstance(p.get("after"), str) and isinstance(p.get("caption"), str)
		and len(p["caption"]) <= CAPTION_MAX and isinstance(p.get("before", ""), str) for p in v)


def _evidence_input(evidence) -> list[dict] | None:
	"""complete(evidence=) checked for shape before anything changes: [{after, caption, before?}], before / after = image names
	or labels on the ticket (resolved under the lock, _evidence_names)."""
	if evidence is None:
		return None
	how = ('evidence must be a list of pairs like [{"before": "drawer-light-1400.<hash>.webp", "after": "drawer-light-1400.<hash>.webp", '
	       '"caption": "what changed"}]: images on the ticket (attach_image first); before may be left out for something new')
	if not isinstance(evidence, list) or not evidence or len(evidence) > EVIDENCE_MAX:
		raise TicketError(how + f" (1 to {EVIDENCE_MAX} pairs)")
	out = []
	for i, p in enumerate(evidence, 1):
		if not isinstance(p, dict) or set(p) - EVIDENCE_KEYS:
			raise TicketError(f"evidence[{i}]: keys are before, after, caption" + (f", not {', '.join(sorted(set(p) - EVIDENCE_KEYS))}" if isinstance(p, dict) else "") + ". " + how)
		if not (isinstance(p.get("after"), str) and p["after"].strip()):
			raise TicketError(f"evidence[{i}]: after is required (the image showing the result). " + how)
		cap = p.get("caption")
		if not (isinstance(cap, str) and cap.strip() and len(cap.strip()) <= CAPTION_MAX and "\n" not in cap.strip()):
			raise TicketError(f"evidence[{i}]: caption is required: one line, up to {CAPTION_MAX} chars, saying what the reviewer should see")
		if p.get("before") is not None and not isinstance(p["before"], str):
			raise TicketError(f"evidence[{i}]: before must be an image name (or left out)")
		out.append({**({"before": p["before"].strip()} if (p.get("before") or "").strip() else {}), "after": p["after"].strip(), "caption": cap.strip()})
	return out


def _short_list(v) -> bool:
	return isinstance(v, list) and len(v) <= 50 and all(isinstance(x, str) and 0 < len(x.strip()) <= 300 for x in v)


def refuse_open_bind(host: str, token: str | None) -> None:
	"""Exit at startup when the server listens beyond loopback with no token: anyone (or any web page, via a rebound name)
	that reaches the port could edit tickets. UNBLOCKD_ALLOW_OPEN=1 opts out (the compose file does: it publishes loopback only)."""
	if token or host in ("127.0.0.1", "localhost", "::1") or os.environ.get("UNBLOCKD_ALLOW_OPEN") == "1":
		return
	raise SystemExit(f"refusing to start: bound to {host} with no auth. Turn sign-in on (UNBLOCKD_USERS=1), set UNBLOCKD_TOKEN, or bind HOST=127.0.0.1, "
	                 "or set UNBLOCKD_ALLOW_OPEN=1 if the port is only reachable by you (e.g. published on 127.0.0.1 by Docker).")


AGENT_KEYS = {"name", "tags", "pillars", "components", "model", "instructions", "docs", "skills", "mcp", "tools", "tools_off", "lease_minutes", "color"}
# a profile's badge colour (UI-123), in the order of the UI's --ag0..--ag5 tokens (static/index.html AGC; tests/test_tools.py checks they match);
# none set = picked from a hash of the profile name
AGENT_COLORS = ("blue", "violet", "teal", "orange", "rose", "olive")
# what a `--tools worker` server keeps: every tool WORK_LOOP.md tells a worker to call (tests/test_tools.py checks it, AI-41)
WORKER_TOOLS = ("claim_next", "claim_ticket", "heartbeat", "add_note", "complete", "release", "ask_human", "read_doc", "get_ticket",
                "create_ticket", "create_tickets", "split_ticket", "update_ticket", "arch_set_edge", "arch_remove_edge", "agents_now",
                "attach_image", "list_images", "write_doc")
HUMAN_TOOLS = ("answer", "reject", "accept_ticket", "approve_ticket", "accept_doc_edit", "reject_doc_edit")  # WORK_LOOP names them only to say a worker can't use them
TOOL_RE = re.compile(r"^[a-z][a-z_]{0,39}$")
# every tool the MCP server has (test_mcp checks this matches it): what the Agents panel offers and set_tools accepts
MCP_TOOLS = ("accept_doc_edit", "accept_ticket", "add_note", "agents_now", "answer", "approve_ticket", "arch_add_component", "arch_delete_component",
             "arch_remove_edge", "arch_set_edge", "arch_update_component", "architecture_map", "ask_human", "attach_file", "attach_image", "board_info",
             "claim_next", "claim_ticket", "complete", "create_board", "create_ticket", "create_tickets", "delete_ticket", "detach_file", "detach_image", "get_context",
             "get_image", "get_ticket", "heartbeat", "knowledge_graph", "list_boards", "list_images", "list_tickets", "needs_you", "next_ready", "read_doc", "reject", "reject_doc_edit", "release",
             "report_ticket", "roadmap", "split_ticket", "update_board", "update_ticket", "update_tickets", "work_plan", "write_doc")
BATCH_MAX = 50  # tickets per create_many
UPDATE_MAX = 200  # tickets per update_many (the UI's bulk bar sends its whole selection in one request)
NEEDS_BODY = 6000  # Store.needs: chars of body (the description) sent per item
NEEDS_NOTES = 10  # Store.needs: the newest notes sent per item (the panel shows the last 3 that are not the question itself)
SKILL_KEYS, MCP_KEYS = {"path", "description"}, {"hint", "doc", "required"}
PROFILE_KEYS = {"name", "pillars", "tags", "components", "model", "instructions", "docs", "skills", "mcp"}  # what the Agents panel edits (AI-51)
PROFILE_TEXT_MAX = 4000  # a profile's instructions, chars (refused above)
INSTRUCTIONS_SOFT = 300  # DOCS-33: above this a profile's instructions get a warning (never a refusal) pointing at the profile's Docs (agents[].docs)
PREVIEW_MAX = 50  # tickets listed per group by profile_preview
STEP_KEEP = 30  # AI-62: durations kept per step label (newest), in the runtime doc `steps`
STEP_MIN_RUNS = 3  # runs of a label before the board suggests an until for it
STEP_FACTOR = 1.5  # suggested until = median x this (capped by lease_max_minutes)
STEP_LIST = 10  # labels a claim reply lists in step_times


def load_config(tickets_dir: Path) -> dict:
	"""DEFAULT_CONFIG overlaid with <tickets_dir>/unblockd.json when it exists."""
	return config_from(*FileBackend(tickets_dir).read_config(), Path(tickets_dir))


PRELOADED_MAX = 30  # paths in docs_preloaded (AI-100)
PRELOADED_PATH_MAX = 200  # characters per docs_preloaded path


def _preloaded_path(x: str) -> bool:
	"""One docs_preloaded entry: a repo-relative path of ONE file, matched exactly by context() (so a glob, a folder or an absolute
	path would silently match nothing). Checks the string only: a check on disk would run on every config load, and one entry that
	later became a folder would stop the board from opening."""
	if not (0 < len(x) <= PRELOADED_PATH_MAX) or x != x.strip() or ".." in x or "#" in x or any(c in x for c in "*?["):
		return False
	return not (x[0] in "/\\" or x[-1] in "/\\" or re.match(r"[A-Za-z]:", x))


def config_from(user: dict | None, where: str, tickets_dir: Path | None) -> dict:
	"""DEFAULT_CONFIG overlaid with a board's own settings (`user`, None = none), validated. `where` names them in errors;
	tickets_dir = a files board's folder (skill / mcp doc paths are checked inside its project), None for other connectors."""
	cfg = json.loads(json.dumps(DEFAULT_CONFIG))
	if user is not None:
		if not isinstance(user, dict):
			raise TicketError(f"{where} must be a JSON object")
		unknown = set(user) - set(DEFAULT_CONFIG)
		if unknown:
			raise TicketError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}. Known: {', '.join(DEFAULT_CONFIG)}")
		cfg.update(user)
	if not isinstance(cfg["strict_sessions"], bool):
		raise TicketError(f"{CONFIG_FILE}: strict_sessions must be true or false")
	if not isinstance(cfg["review"], bool):
		raise TicketError(f"{CONFIG_FILE}: review must be true or false")
	ev = cfg["require_evidence"]
	if not (isinstance(ev, bool) or (isinstance(ev, dict) and set(ev) <= {"exempt_tags"} and isinstance(ev.get("exempt_tags", []), list)
	                                 and all(isinstance(x, str) and TAG_RE.match(x) for x in ev.get("exempt_tags", [])))):
		raise TicketError(f"{CONFIG_FILE}: require_evidence must be true, false or {{\"exempt_tags\": [\"docs\"]}} (lowercase tags whose tickets need no evidence)")
	if cfg["architecture"] is not None and not isinstance(cfg["architecture"], str):
		raise TicketError(f"{CONFIG_FILE}: architecture must be a repo folder like \"docs/arch\" or null")
	if cfg["wip_limit"] is not None and not (type(cfg["wip_limit"]) is int and cfg["wip_limit"] > 0):
		raise TicketError(f"{CONFIG_FILE}: wip_limit must be a positive number or null")
	if not (type(cfg["done_window_days"]) is int and cfg["done_window_days"] > 0):
		raise TicketError(f"{CONFIG_FILE}: done_window_days must be a positive number of days")
	if cfg["history_days"] is not None and not (type(cfg["history_days"]) is int and 0 < cfg["history_days"] <= HISTORY_DAYS_MAX):
		raise TicketError(f"{CONFIG_FILE}: history_days must be a number of days from 1 to {HISTORY_DAYS_MAX} (activity older than that is deleted on database boards), or null to keep it forever")
	mb = cfg["attachment_max_mb"]
	if not (type(mb) in (int, float) and 0 < mb <= ATTACHMENT_MAX_MB):
		raise TicketError(f"{CONFIG_FILE}: attachment_max_mb must be a number of MB above 0, at most {ATTACHMENT_MAX_MB} (the largest file attach_file takes; default 10)")
	at = cfg["attachments"]
	if at is not None:
		if not (isinstance(at, dict) and set(at) == {"s3"} and isinstance(at["s3"], str) and NAME_RE.match(at["s3"])):
			raise TicketError(f"{CONFIG_FILE}: attachments must be null (files live with the board) or {{\"s3\": \"<connector>\"}}: "
			                  "an S3-compatible bucket added with system add-connector")
		if tickets_dir is not None:
			raise TicketError(f"{CONFIG_FILE}: attachments: a folder board keeps its files in tickets/files/<ID>/ (committed with the code); "
			                  "a bucket is for boards in a database")
	if cfg["media"] not in ("runtime", "repo"):
		raise TicketError(f"{CONFIG_FILE}: media must be \"runtime\" (images out of git, the default) or \"repo\" (tickets/media/<ID>/, committed)")
	if cfg["media"] == "repo" and tickets_dir is None:
		raise TicketError(f"{CONFIG_FILE}: media: \"repo\" is for folder boards (a database board keeps images in its database or bucket): use \"runtime\"")
	for k, top, d in (("image_max_mb", IMAGE_MAX_MB, 5), ("ticket_media_mb", TICKET_MEDIA_MAX_MB, 60)):
		if not (type(cfg[k]) in (int, float) and 0 < cfg[k] <= top):
			raise TicketError(f"{CONFIG_FILE}: {k} must be a number of MB above 0, at most {top} (default {d})")
	rf = cfg["repo_folder"]
	if rf is not None:
		if not (isinstance(rf, str) and rf.strip() and "\x00" not in rf and (rf.startswith("/") or os.path.isabs(rf))):
			raise TicketError(f"{CONFIG_FILE}: repo_folder must be null or an absolute folder on the server, like \"/projects/pay\" "
			                  "(the project's code: used for file and touches suggestions only)")
		if tickets_dir is not None:
			raise TicketError(f"{CONFIG_FILE}: repo_folder: a folder board already reads its own repo (the folder holding tickets/); "
			                  "repo_folder is for boards in a database")
	if not cfg["owners"] or not all(isinstance(o, dict) and o.get("name") for o in cfg["owners"]):
		raise TicketError(f"{CONFIG_FILE}: owners must be a non-empty list of {{\"name\", \"kind\"}}")
	for pl in cfg["pillars"]:
		if not (isinstance(pl, dict) and PREFIX_RE.match(str(pl.get("key", "")))):
			raise TicketError(f"{CONFIG_FILE}: each pillar needs a key like ART (A-Z, 0-9)")
	for ag in cfg["agents"]:
		if not (isinstance(ag, dict) and NAME_RE.match(str(ag.get("name", "")))):
			raise TicketError(f"{CONFIG_FILE}: each agent needs a name like backend (a-z, 0-9, - _)")
		if not all(isinstance(ag.get(k, []), list) for k in ("tags", "pillars", "components", "docs", "skills", "mcp")) or not all(
				isinstance(x, str) for x in ag.get("tags", []) + ag.get("pillars", []) + ag.get("components", []) + ag.get("docs", []) + ag.get("skills", []) + ag.get("mcp", [])):
			raise TicketError(f"{CONFIG_FILE}: agent {ag['name']}: tags, pillars, components, docs, skills and mcp are lists of strings")
		if set(ag) - AGENT_KEYS:
			raise TicketError(f"{CONFIG_FILE}: agent {ag['name']}: unknown key(s) {', '.join(sorted(set(ag) - AGENT_KEYS))}. Allowed: {', '.join(sorted(AGENT_KEYS))}")
		if ag.get("color") is not None and ag["color"] not in AGENT_COLORS:
			raise TicketError(f"{CONFIG_FILE}: agent {ag['name']}: {_color_rule()}")
		if "lease_minutes" in ag and not _minutes(ag["lease_minutes"]):
			raise TicketError(f"{CONFIG_FILE}: agent {ag['name']}: lease_minutes must be a positive number of minutes (e.g. 30), at most 1440")
	for k in ("lease_minutes", "lease_max_minutes"):
		if not _minutes(cfg[k]):
			raise TicketError(f"{CONFIG_FILE}: {k} must be a positive number of minutes, at most 1440")
	for o in cfg["owners"]:
		if o.get("kind") not in ("human", "agent"):
			raise TicketError(f"{CONFIG_FILE}: owner {o['name']}: kind must be \"human\" or \"agent\" (got {o.get('kind')!r})")
	if not (isinstance(cfg["docs"], list) and all(isinstance(x, str) for x in cfg["docs"])):
		raise TicketError(f"{CONFIG_FILE}: docs is a list of repo paths")
	dp = cfg["docs_preloaded"]
	if not (isinstance(dp, list) and len(dp) <= PRELOADED_MAX and all(isinstance(x, str) and _preloaded_path(x) for x in dp)):
		raise TicketError(f"{CONFIG_FILE}: docs_preloaded is a list of up to {PRELOADED_MAX} repo paths of whole docs your workers' harness already loads, "
		                  "e.g. [\"AGENTS.md\"] when CLAUDE.md says @AGENTS.md: single files, relative to the repo (a folder matches nothing; no trailing /, "
		                  f"no glob * ? [, no leading / or drive letter, no .., no #section, up to {PRELOADED_PATH_MAX} characters each)")
	dbt = cfg["docs_by_tag"]
	if not isinstance(dbt, dict):
		raise TicketError(f"{CONFIG_FILE}: docs_by_tag is an object of tag -> list of repo paths, e.g. {{\"map\": [\"docs/MAP_BRIEF.md\"]}}")
	for tag, paths in dbt.items():
		if not TAG_RE.match(tag):
			raise TicketError(f"{CONFIG_FILE}: docs_by_tag key {tag!r} is not a tag (lowercase a-z 0-9 : . _ -, max 40)")
		if not (isinstance(paths, list) and paths and all(isinstance(x, str) and 0 < len(x) <= 200 and ".." not in x for x in paths)):
			raise TicketError(f"{CONFIG_FILE}: docs_by_tag {tag}: a non-empty list of repo paths (no ..)")
	if cfg["agent_tickets"] not in ("propose", "open"):
		raise TicketError(f"{CONFIG_FILE}: agent_tickets must be \"propose\" or \"open\"")
	g = cfg["claim_gate"]
	if g is not None and not (isinstance(g, str) and g.startswith("tag:") and TAG_RE.match(g[4:])):
		raise TicketError(f"{CONFIG_FILE}: claim_gate must be null (off: claim_next hands out any ready ticket) or \"tag:<tag>\", "
		                  f"e.g. \"tag:go\" (claim_next hands out only ready tickets with that tag; lowercase a-z 0-9 : . _ -), not {g!r}")
	_check_schema(cfg["schema"])
	_check_milestones(cfg["milestones"])
	if cfg["session_tickets"] is not None and not (type(cfg["session_tickets"]) is int and cfg["session_tickets"] > 0):
		raise TicketError(f"{CONFIG_FILE}: session_tickets must be a positive number or null")
	dr = cfg["docs_resend"]
	if not (isinstance(dr, dict) and set(dr) <= {"claims", "minutes"} and all(type(dr.get(k, 1)) is int and dr.get(k, 1) >= 0 for k in ("claims", "minutes"))):
		raise TicketError(f"{CONFIG_FILE}: docs_resend must be like {{\"claims\": 3, \"minutes\": 30}} (0 = always resend)")
	for what, names in [("worker_tools", cfg["worker_tools"])] + [(f"agent {a['name']} {k}", a.get(k)) for a in cfg["agents"] for k in ("tools", "tools_off")]:
		if names is not None and not (isinstance(names, list) and all(isinstance(x, str) and TOOL_RE.match(x) for x in names)):
			raise TicketError(f"{CONFIG_FILE}: {what} must be a list of MCP tool names like claim_next")
	_check_caps(cfg, tickets_dir)
	if not cfg["default_owner"]:
		agents = [o["name"] for o in cfg["owners"] if o.get("kind") == "agent"]
		cfg["default_owner"] = (agents or [cfg["owners"][0]["name"]])[0]
	return cfg


def _color_rule() -> str:
	return f"color must be one of {', '.join(AGENT_COLORS)}, or null (picked from the profile name)"


def _minutes(v) -> bool:
	return type(v) in (int, float) and 0 < v <= 1440


def _check_caps(cfg: dict, tickets_dir: Path | None) -> None:
	"""The skills / mcp registries and every list that selects from them (use_*, agents[].skills / mcp)."""
	from .knowledge import _inside, _is_text  # lazy: knowledge imports this module
	bad = lambda m: TicketError(f"{CONFIG_FILE}: {m}")

	def path(what: str, rel) -> None:  # inside the project, an existing text file, NOT under the tickets folder (tickets/files/<ID>/ is writable by anyone with ticket access)
		if tickets_dir is None:
			raise bad(f"{what}: {rel!r}: this board has no project folder to read files from")
		base, tdir = Path(tickets_dir).resolve().parent, Path(tickets_dir).resolve()
		try:
			p = _inside(base, rel)
		except TicketError as e:
			raise bad(f"{what}: {e}")
		if p == tdir or tdir in p.parents:
			raise bad(f"{what}: {rel!r} is inside the tickets folder, which tickets can write to; keep it in the repo, e.g. .claude/skills/")
		if not (p.is_file() and _is_text(p)):
			raise bad(f"{what}: {rel!r} is not a text file in the project")

	for kind, keys in (("skills", SKILL_KEYS), ("mcp", MCP_KEYS)):
		if not (isinstance(cfg[kind], dict) and all(NAME_RE.match(str(n)) and isinstance(e, dict) for n, e in cfg[kind].items())):
			raise bad(f"{kind} must map a name like pytest-runner (a-z, 0-9, - _) to an object")
		for n, e in cfg[kind].items():
			if set(e) - keys:
				raise bad(f"{kind} {n}: unknown key(s) {', '.join(sorted(set(e) - keys))}. Allowed: {', '.join(sorted(keys))} (unblockd declares, the agent harness loads: no command, url or env)")
	for n, e in cfg["skills"].items():
		path(f"skills {n}", e.get("path"))
		d = e.get("description", "")
		if not (isinstance(d, str) and len(d) <= 200 and len(d.splitlines()) <= 1):
			raise bad(f"skills {n}: description must be one line of up to 200 characters")
	for n, e in cfg["mcp"].items():
		h = e.get("hint")
		if not (isinstance(h, str) and h.strip() and len(h) <= 300 and len(h.splitlines()) <= 1):
			raise bad(f"mcp {n}: hint is required: one line of up to 300 characters saying how to enable it (never a credential: every agent reads this config)")
		if "doc" in e:
			path(f"mcp {n} doc", e["doc"])
		if not isinstance(e.get("required", False), bool):
			raise bad(f"mcp {n}: required must be true or false")
	picks = [("use_skills", cfg["use_skills"], "skills"), ("use_mcp", cfg["use_mcp"], "mcp")]
	picks += [(f"agent {a['name']} {k}", a.get(k, []), k) for a in cfg["agents"] for k in ("skills", "mcp")]
	for what, names, kind in picks:
		if not (isinstance(names, list) and all(isinstance(x, str) for x in names)):
			raise bad(f"{what} must be a list of {kind} names")
		if (miss := [x for x in names if x not in cfg[kind]]):
			raise bad(f"{what}: unknown {kind} {', '.join(miss)}. Registered: {', '.join(cfg[kind]) or 'none'} (the \"{kind}\" registry in {CONFIG_FILE})")


def _check_milestones(ms) -> None:
	bad = lambda m: TicketError(f"{CONFIG_FILE}: milestones {m}")
	if not isinstance(ms, list):
		raise bad('must be a list like [{"key": "v0.1", "title": "Foundations"}], in roadmap order')
	seen = set()
	for m in ms:
		if not (isinstance(m, dict) and isinstance(m.get("key"), str) and MILESTONE_RE.match(m["key"])):
			raise bad('need a key like v0.1 (letters, digits, . _ -, up to 40)')
		k = m["key"]
		if set(m) - MILESTONE_KEYS:
			raise bad(f"{k}: unknown key(s) {', '.join(sorted(set(m) - MILESTONE_KEYS))}. Allowed: {', '.join(sorted(MILESTONE_KEYS))}")
		if k in seen:
			raise bad(f"{k} is listed twice")
		seen.add(k)
		if not (isinstance(m.get("title"), str) and 0 < len(m["title"].strip()) <= 80):
			raise bad(f"{k}: title is required (up to 80 characters)")
		if not (isinstance(m.get("goal", ""), str) and len(m.get("goal", "")) <= 300 and len(m.get("goal", "").splitlines()) <= 1):
			raise bad(f"{k}: goal is one line of up to 300 characters")
		ec = m.get("exit_criteria", [])
		if not (isinstance(ec, list) and len(ec) <= 20 and all(isinstance(x, str) and 0 < len(x.strip()) <= 200 for x in ec)):
			raise bad(f"{k}: exit_criteria is a list of up to 20 short lines")
		if "target" in m:
			try:
				date.fromisoformat(str(m["target"]))
			except ValueError:
				raise bad(f"{k}: target is a date like 2026-11-15")
		if not isinstance(m.get("closed", False), bool):
			raise bad(f"{k}: closed is true or false")


def _check_schema(sc) -> None:
	if sc is None:
		return
	bad = lambda m: TicketError(f"{CONFIG_FILE}: schema {m}")
	if not isinstance(sc, dict) or set(sc) - set(SCHEMA_KEYS):
		raise bad(f"must be an object with only these keys: {', '.join(SCHEMA_KEYS)}")
	pf = sc.get("prefixes", {})
	if not (isinstance(pf, dict) and all(PREFIX_RE.match(str(k)) and isinstance(v, str) and len(v) <= 80 for k, v in pf.items())):
		raise bad("prefixes must map a prefix like FOG (A-Z, 0-9) to a meaning of up to 80 characters")
	if not (isinstance(sc.get("required", []), list) and set(sc.get("required", [])) <= set(SCHEMA_REQUIRED)):
		raise bad(f"required must be a list of: {', '.join(SCHEMA_REQUIRED)}")
	if not (isinstance(sc.get("tags", []), list) and all(isinstance(x, str) and TAG_RE.match(x) for x in sc.get("tags", []))):
		raise bad("tags must be a list of lowercase tags like bug")
	if not isinstance(sc.get("body_template", ""), str):
		raise bad("body_template must be text")


class Store:
	def __init__(self, tickets_dir: str | os.PathLike | None = None, legacy_files: list[str] | None = None, backend=None):
		"""A board on a tickets folder (the files connector), a database location (`sqlite:///x.db#board`, see connectors), or
		on `backend`, any connector (files.FileBackend lists the methods)."""
		if backend is None and connectors.is_db(tickets_dir):
			backend = connectors.open_backend(tickets_dir)  # a database board's row is created on first use
		self.backend = backend if backend is not None else FileBackend(tickets_dir)
		self.backend.parse = _parse  # upgrading what old tickets hold is a rule: the same for every connector
		files = isinstance(self.backend, FileBackend)
		self.dir = self.backend.dir if files else None  # the tickets folder and its runtime folder (.unblockd): files boards only
		self.rt = self.backend.rt if files else None
		self.config = config_from(*self.backend.read_config(), self.dir)
		self.stale_days = int(self.config["stale_days"])
		# Old ticket lists: new IDs never reuse a number seen there.
		self.legacy_files = [Path(p) for p in (legacy_files or []) if p] + ([self.dir / p for p in self.config["legacy_files"]] if files else [])
		self._key = self.backend.key
		self._cfg_sig = json.dumps(self.config, sort_keys=True)
		self.archived: str | None = None  # an archived board (boards.Boards.open sets the message): read-only, see writable()

	# ---------- storage (always through the connector) ----------
	@staticmethod
	def _valid(tid: str) -> str:
		if not isinstance(tid, str) or not ID_RE.match(tid):
			raise TicketError(f"bad ticket id {tid!r}: expected like BUG-10 or ART-23")
		return tid

	def _exists(self, tid: str) -> bool:
		return self.backend.exists(self._valid(tid))

	def _fresh(self, tid: str) -> dict:
		"""One ticket as stored, read now (not from a cache): what every read-modify-write under the lock starts from."""
		t = self.backend.read(self._valid(tid))
		if t is None:
			raise NotFound(f"no ticket {tid}")
		return t

	def _path(self, tid: str) -> Path:  # files boards: the ticket's file
		return self.backend.path(self._valid(tid))

	def _read(self, path: Path) -> dict:  # files boards: one ticket file, parsed
		return self.backend.read_file(path)

	def _write(self, t: dict) -> None:
		for k in DROPPED:  # CORE-165: fields that no longer exist leave an old ticket file on its next write
			t.pop(k, None)
		t["rev"] = t.get("rev", 0) + 1  # every ticket write goes through here (claims and heartbeats never touch the ticket)
		self.backend.write(t)

	def _all_raw(self) -> list[dict]:
		return [_copy(t) for t in self.backend.tickets().values()]

	def _raw(self) -> dict[str, dict]:
		"""{id: ticket} as stored, NOT copied (the connector's cache): for checks that only read. CORE-85: _all_raw() deep-copied all
		20,000 tickets for each check, 0.3 s per create."""
		return self.backend.tickets()

	def _board(self, raw: dict | None = None) -> dict[str, dict]:
		"""Every ticket, decorated, by id (in id order). Re-derived only when a ticket, the claims, an attachment, the config or the date changed,
		and then only for what changed (CORE-85, _derive). raw = what the caller's own backend.tickets() call just returned (claim: it keeps
		that read to patch its write in)."""
		self._live_claims()  # expire stale claims first, so their tickets are read back as todo
		raw = self.backend.tickets() if raw is None else raw
		base = self._base()
		sig = (self.backend.version(), *base)
		hit = _DEC.get(self._key)
		if hit and hit[0] == sig:
			return hit[1]
		dec, state = self._derive(raw, base, hit[2] if hit else None)
		_DEC[self._key] = (sig, dec, state)
		return dec

	def _base(self) -> tuple:
		"""What every decorated ticket depends on besides the tickets, claims and attachments: the date, the config, a files board's branch stamps."""
		return (date.today(), self._cfg_sig, *((_stamp(self.rt / "branches.json"), _stamp(self.rt / "branches_ignored.json")) if self.rt else ()))

	# ---------- validation ----------
	def _clean(self, data: dict, partial: bool) -> dict:
		if not isinstance(data, dict):
			raise TicketError("ticket data must be an object")
		unknown = set(data) - set(FIELDS) - {"id", "created", "updated"}
		if unknown:
			raise TicketError(f"unknown field(s): {', '.join(sorted(unknown))}. Known: {', '.join(FIELDS)}")
		out, problems = {}, []
		for k, v in data.items():
			if k in ("id", "created", "updated"):
				continue
			if k == "result":
				raise TicketError("result is set only by complete(): it can be read, not written")
			if k == "notes":
				raise TicketError("notes can't be written: add one with add_note (they are append-only)")
			if k == "proposed_by":
				raise TicketError("proposed_by is set when an agent creates a ticket and cleared by accept(): it can be read, not written")
			if k in ("asked_at", "asked_by"):
				raise TicketError(f"{k} is set by ask() and cleared by answer(): it can be read, not written")
			if k == "rev":
				raise TicketError("rev is bumped by every write: it can be read, not written (send If-Match / expected_rev to guard an update)")
			if k == "done_at":
				raise TicketError("done_at is set when a ticket moves to done: it can be read, not written")
			if k == "title" and isinstance(v, str):
				v = v.strip()
			if k == "tags" and isinstance(v, list):
				v = list(dict.fromkeys(x.strip().lower() for x in v if isinstance(x, str) and x.strip()))
			if k in ("components", "skills", "mcp") and isinstance(v, list):
				v = list(dict.fromkeys(x.strip() if isinstance(x, str) else x for x in v))
			if k == "status" and v == "pending":
				raise TicketError("status can't be set to pending: it is derived. A todo with an open blocker (blocked_by) or a waiting_on shows as pending; "
				                  "agents use ask_human(id, agent, question), humans set waiting_on or blocked_by")
			if not FIELDS[k][1](v):  # every problem is collected, so one call reports them all
				problems.append(_field_problem(k, v))
				continue
			if k == "tags" and self.config["agents"]:
				names = [a["name"] for a in self.config["agents"]]
				bad = [x for x in v if x.startswith("agent:") and x[6:] not in names]
				if bad:
					problems.append(f"unknown agent in {', '.join(bad)}: agents are {', '.join(names)} (agents in {CONFIG_FILE})")
			if k == "owner" and v not in (names := [o["name"] for o in self.config["owners"]]):
				problems.append(f"invalid owner: one of {', '.join(names)} (owners in {CONFIG_FILE})")
			if k == "pillar" and v is not None and self.config["pillars"] and v not in (keys := [p["key"] for p in self.config["pillars"]]):
				problems.append(f"invalid pillar: one of {', '.join(keys)} or null (pillars in {CONFIG_FILE})")
			out[k] = v
		if not partial and "title" not in out and "title" not in data:
			problems.append("title is required")
		if problems:
			raise TicketError(problems[0] if len(problems) == 1 else f"{len(problems)} problems: " + "; ".join(problems) + " (limits: board_info)")
		return out

	def _check_loop(self, tid: str, blocked_by: list[str], extra: dict = {}) -> None:
		"""Refuse blocked_by that makes a ticket wait on itself, directly or down a chain. extra = more edges (a create_many batch)."""
		if tid in blocked_by:
			raise TicketError(f"{tid} can't be blocked by itself")
		raw = self._raw()

		def edges(x):
			return blocked_by if x == tid else extra[x] if x in extra else raw[x].get("blocked_by", []) if x in raw else []
		parent: dict[str, str] = {}
		stack = [(b, tid) for b in blocked_by]
		while stack:
			x, via = stack.pop()
			if x in parent:
				continue
			parent[x] = via
			if x == tid:
				path = [tid]
				while path[-1] != tid or len(path) == 1:
					path.append(parent[path[-1]])
				raise TicketError("blocked_by makes a loop: " + " → ".join(reversed(path)) + " (each would wait on the other forever)")
			stack += [(b, x) for b in edges(x)]

	def _check_blockers(self, new: list[str], old: list[str]) -> None:
		"""Refuse blocked_by ids that don't exist, unless already on the ticket (a blocker deleted later keeps it editable)."""
		have = self._raw()
		bad = [b for b in new if b not in have and b not in old]
		if bad:
			raise TicketError("; ".join(f"no ticket {b} on this board" for b in bad) + ": fix the id or create it first")

	def _check_components(self, new: list[str], old: list[str]) -> None:
		"""Refuse component keys that are not notes of the board's architecture, unless already on the ticket (a note renamed later keeps it editable)."""
		bad = [k for k in new if k not in old]
		if not bad:
			return
		from .knowledge import components  # lazy: knowledge imports this module
		keys = [c["key"] for c in components(self)["components"]]
		bad = [k for k in bad if k not in keys]
		if bad and not keys:
			if self.backend.project_root() is None:
				raise TicketError(f"components {', '.join(bad)}: this board has no architecture notes (it has no repo linked), so leave components empty")
			if not self.config.get("architecture"):
				raise TicketError(f"components {', '.join(bad)}: this board has no architecture. Set \"architecture\" in {CONFIG_FILE} to a repo folder "
				                  "with one .md note per component (docs/reference.md, Architecture, or run: unblockd docs architecture), or leave components empty")
			raise TicketError(f"components {', '.join(bad)}: this board has no components yet ({self.config['architecture']} has no notes). "
			                  "Add one on the Map (+ Component) or with arch_add_component, or leave components empty")
		if bad:
			raise TicketError(f"unknown component(s) {', '.join(bad)}: this board's components are {', '.join(keys)} (the file names in its architecture folder)")

	def _check_milestone(self, new: str | None, old: str | None) -> None:
		"""Refuse a milestone key the board doesn't list, unless it is already on the ticket (a milestone removed later keeps it editable)."""
		keys = [m["key"] for m in self.config["milestones"]]
		if new is None or new == old or new in keys:
			return
		if not keys:
			raise TicketError(f"milestone {new}: this board has no milestones. Add them to \"milestones\" in {CONFIG_FILE} "
			                  "(in roadmap order: [{\"key\": \"v0.1\", \"title\": \"...\"}]), or leave milestone empty")
		raise TicketError(f"unknown milestone {new}: this board's milestones are {', '.join(keys)} (milestones in {CONFIG_FILE})")

	def rules(self) -> dict:
		"""The board's ticket rules a worker needs before it writes: schema, agent_tickets, review, the human owners and the
		field / note limits. board_info returns the same, and claim context carries it (`context.rules`), so a worker needs no extra call."""
		c = self.config
		return {"schema": c.get("schema"), "agent_tickets": c.get("agent_tickets", "open"), "review": bool(c.get("review")),
		        "claim_gate": c.get("claim_gate"),
		        "require_evidence": (None if (ex := self.evidence_exempt()) is None else {"exempt_tags": ex}),
		        "humans": [o["name"] for o in c["owners"] if o.get("kind") == "human"],
		        "limits": {"fields": LIMITS, "note_kinds": list(NOTE_KINDS_ADD), "question_chars": QUESTION_MAX,
		                   "summary_chars": SUMMARY_MAX, "handoff_chars": 2000, "notes_per_ticket": NOTES_MAX}}

	def evidence_exempt(self) -> list[str] | None:
		"""CORE-23: None = the board does not require evidence on complete(); else the tags whose tickets are exempt."""
		ev = self.config.get("require_evidence")
		if not ev:
			return None
		return list(ev.get("exempt_tags", [EVIDENCE_EXEMPT])) if isinstance(ev, dict) else [EVIDENCE_EXEMPT]

	def _check_evidence(self, raw: dict, tests, images, not_verified) -> None:
		"""Caller holds the lock; before anything changes. On a board with require_evidence: a test line or an image, and a
		not_verified list (may be empty), unless the ticket carries an exempt tag."""
		ex = self.evidence_exempt()
		if ex is None or set(raw.get("tags") or []) & set(ex):
			return
		miss = ([] if tests or images else ["tests=[\"<command> -> <its last line>\"] or images=[\"<screenshot path>\"]"])
		if not_verified is None:
			miss.append("not_verified=[\"<what you did not check>\"] ([] when you checked everything)")
		if miss:
			raise TicketError(f"{raw['id']} not completed: this board requires evidence (require_evidence). Pass {' and '.join(miss)}"
			                  + (f"; a ticket with nothing to test gets the tag {' or '.join(ex)}" if ex else "")
			                  + ". CLI: --test / --image / --not-verified (\"\" = nothing left unverified).")

	def _evidence_names(self, tid: str, pairs: list[dict]) -> list[dict]:
		"""Each pair's before / after resolved to the full stored names of images on tid (caller holds the lock). Every problem in one error."""
		from . import media  # noqa: PLC0415 (media imports errors only, but keep store's imports light)
		have = [m for m in self.backend.media_list(tid, repo=self.config.get("media") == "repo") if media.NAME_RE.match(m["name"])]
		out, bad = [], []
		for i, p in enumerate(pairs, 1):
			q = dict(p)
			for k in ("before", "after"):
				if k in p:
					try:
						q[k] = media.resolve(self, tid, p[k], have=have)
					except TicketError as e:  # NotFound too
						bad.append(f"evidence[{i}].{k}: {e}")
			if "before" in q and q.get("before") == q.get("after") and not bad:
				bad.append(f"evidence[{i}]: before and after are the same image ({q['after']}): attach the shot from before your change")
			out.append(q)
		if bad:
			raise TicketError(f"{tid} not completed: " + "; ".join(bad) + ". Attach images with attach_image (CLI attach-image) and name them by what they show")
		return out

	def worker_tools(self, profile: str | None = None) -> list[str]:
		"""The MCP tools a worker of `profile` gets: the board's base set (`worker_tools`, default WORKER_TOOLS), minus the profile's
		`tools_off`, plus its `tools`. Order: base order, then the additions."""
		base = list(self.config.get("worker_tools") or WORKER_TOOLS)
		ag = next((a for a in self.config["agents"] if a["name"] == profile), {})
		off = set(ag.get("tools_off") or [])
		return [t for t in base if t not in off] + [t for t in ag.get("tools") or [] if t not in base]

	def tools_view(self) -> dict:
		"""What the Agents panel shows: every tool, the default and current base set, and per profile its additions, removals and result."""
		base = list(self.config.get("worker_tools") or WORKER_TOOLS)
		return {"all": list(MCP_TOOLS), "default": list(WORKER_TOOLS), "base": base, "colors": list(AGENT_COLORS),
		        "profiles": [{"name": a["name"], "tools": a.get("tools") or [], "tools_off": a.get("tools_off") or [], "color": a.get("color"),
		                      "effective": self.worker_tools(a["name"])} for a in self.config["agents"]]}

	def set_tools(self, base: list[str], profiles: dict, by: str = "human") -> dict:
		"""Save the worker tool sets to unblockd.json: `base` = every worker's set, `profiles` = {name: {tools: [...], tools_off: [...], color?}}
		(only the differences from base are stored; `color` = the profile's badge colour, one of AGENT_COLORS or None = from the name,
		changed only when the key is sent). Only these keys are rewritten; the rest of the file stays as it is (re-indented)."""
		by = str(by or "human").strip()[:40] or "human"
		if self.profile_of(by):  # a worker must not widen its own tool set (same rule as update_board)
			raise TicketError(f"the worker tool sets are the owner's to change, and {by!r} is a worker: tell the human which tool you need (release with missing=, or ask_human)")
		def check(names, what):
			if not (isinstance(names, list) and all(isinstance(x, str) for x in names)):
				raise TicketError(f"{what} must be a list of tool names")
			bad = [x for x in names if x not in MCP_TOOLS]
			if bad:
				raise TicketError(f"{what}: unknown tool(s) {', '.join(bad)}. Tools: {', '.join(MCP_TOOLS)}")
			return list(dict.fromkeys(names))
		base = check(base, "base")
		if not base:
			raise TicketError("every worker needs at least one tool (claim_next, to take work)")
		if not isinstance(profiles, dict):
			raise TicketError("profiles must map a profile name to {tools, tools_off}")
		names = [a["name"] for a in self.config["agents"]]
		unknown = [p for p in profiles if p not in names]
		if unknown:
			raise TicketError(f"unknown profile(s) {', '.join(unknown)}: profiles are {', '.join(names) or 'none'}")
		for p, ch in profiles.items():
			if isinstance(ch, dict) and ch.get("color") is not None and ch["color"] not in AGENT_COLORS:
				raise TicketError(f"{p}: {_color_rule()}")
		def run():
			raw = self.backend.read_config()[0] or {}
			old = json.loads(json.dumps(raw))  # for the config event's before / after
			if base == list(WORKER_TOOLS):
				raw.pop("worker_tools", None)
			else:
				raw["worker_tools"] = base
			for ag in raw.get("agents", []):
				if ag.get("name") not in profiles:
					continue
				ch = profiles[ag["name"]] or {}
				add = [t for t in check(ch.get("tools", []), f"{ag['name']} tools") if t not in base]
				off = [t for t in check(ch.get("tools_off", []), f"{ag['name']} tools_off") if t in base]
				for k, v in (("tools", add), ("tools_off", off)):
					if v:
						ag[k] = v
					else:
						ag.pop(k, None)
				if "color" in ch:
					if ch["color"]:
						ag["color"] = ch["color"]
					else:
						ag.pop("color", None)
			self._save_config(raw, by, "worker tools and badge colours", before=old)
		self._locked(run)
		return self.tools_view()

	def profile_preview(self, profile: dict | None = None, name: str | None = None) -> dict:
		"""AI-51: what routing would be with `profile` saved (replacing profile `name`, or added last; no profile = the board as it is):
		{profile, gets: {count, tickets}, double: [{id, title, profiles, to}], double_count, unrouted: {count, tickets}} over open
		tickets (not done) not owned by a person (claim_next never offers those). double = tickets two or more profiles match with
		nothing pinning them (with a profile: only those it is one of). Nothing is written; tickets = [{id, title}], PREVIEW_MAX each."""
		agents = [dict(a) for a in self.config["agents"]]
		p = None
		if profile is not None:
			p = self._profile_clean(profile, name, check_refs=False)
			i = next((k for k, a in enumerate(agents) if a["name"] == (name or p["name"])), None)
			if i is None:
				agents.append(p)
			else:
				agents[i] = {**agents[i], **{k: p.get(k, []) for k in ("pillars", "tags", "components")}, "name": p["name"]}
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		ts = [t for t in self.list() if t["status"] != "done" and t.get("owner") not in humans]
		short = lambda t: {"id": t["id"], "title": t["title"]}
		gets, double, unrouted = [], [], []
		for t in ts:
			to = self.route(t, agents)
			if p and to == p["name"]:
				gets.append(short(t))
			m = self.matches(t, agents)
			if len(m) > 1 and not any(x.startswith("agent:") for x in t.get("tags", [])) and (not p or p["name"] in m):
				double.append({**short(t), "profiles": m, "to": to})
			if agents and not to:
				unrouted.append(short(t))
		return {"profile": p["name"] if p else None, "gets": {"count": len(gets), "tickets": gets[:PREVIEW_MAX]},
		        "double": double[:PREVIEW_MAX], "double_count": len(double),
		        "unrouted": {"count": len(unrouted), "tickets": unrouted[:PREVIEW_MAX]}}

	def _profile_clean(self, profile: dict, name: str | None, check_refs: bool = True) -> dict:
		"""Check one profile as the Agents panel edits it (PROFILE_KEYS; tools / tools_off / lease_minutes stay as stored) and return
		it with empty keys dropped. Every problem in one error. check_refs = also refuse component keys the board has no note for."""
		if not isinstance(profile, dict):
			raise TicketError('profile must be an object like {"name": "researcher", "tags": ["research"], "instructions": "..."}')
		unknown = sorted(set(profile) - PROFILE_KEYS)
		problems = [f"unknown key(s) {', '.join(unknown)}: a profile has {', '.join(sorted(PROFILE_KEYS))}"] if unknown else []
		out = {"name": str(profile.get("name") or name or "").strip()}
		if not NAME_RE.match(out["name"]):
			problems.append("name: like researcher or game-developer (a-z, 0-9, - _); its workers are then researcher-1, researcher-2")

		def strs(k, ok=lambda x: True, how=""):
			v = profile.get(k) or []
			if isinstance(v, str):
				v = [x for x in re.split(r"[\s,]+", v) if x]
			if not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
				problems.append(f"{k}: a list of names")
				return []
			v = list(dict.fromkeys(x.strip() for x in v if x.strip()))
			if (bad := [x for x in v if not ok(x)]):
				problems.append(f"{k}: {', '.join(bad)}: {how}")
			return v
		pil = [p["key"] for p in self.config["pillars"]]
		out["pillars"] = strs("pillars", lambda x: x in pil, f"not a {self.config.get('pillar_label') or 'pillar'} of this board ({', '.join(pil) or 'none'})")
		out["tags"] = [x.lower() for x in strs("tags", lambda x: bool(TAG_RE.match(x.lower())) and not x.lower().startswith("agent:"),
		                                       "tags are lowercase a-z 0-9 : . _ - (an agent:<name> tag pins one ticket; it is not a rule)")]
		out["components"] = strs("components")
		out["docs"] = strs("docs", lambda x: len(x) <= 200 and ".." not in x, "repo paths (no ..), up to 200 characters")
		out["skills"] = strs("skills", lambda x: x in self.config["skills"], f"not in the skills registry ({', '.join(self.config['skills']) or 'empty'})")
		out["mcp"] = strs("mcp", lambda x: x in self.config["mcp"], f"not in the mcp registry ({', '.join(self.config['mcp']) or 'empty'})")
		for k, cap in (("model", 80), ("instructions", PROFILE_TEXT_MAX)):
			v = profile.get(k) or ""
			if not isinstance(v, str) or len(v) > cap or (k == "model" and "\n" in v):
				problems.append(f"{k}: {'one line of ' if k == 'model' else ''}up to {cap} characters")
			out[k] = v.strip() if isinstance(v, str) else ""
		if len(out["docs"]) > 20:
			problems.append("docs: up to 20 paths")
		if check_refs and out["components"] and not problems:
			old = next((a.get("components", []) for a in self.config["agents"] if a["name"] == (name or out["name"])), [])
			try:
				self._check_components(out["components"], old)
			except TicketError as e:
				problems.append(str(e))
		if problems:
			raise TicketError(problems[0] if len(problems) == 1 else f"{len(problems)} problems, nothing saved: " + "; ".join(problems))
		return {k: v for k, v in out.items() if v}

	@staticmethod
	def profile_warnings(agents) -> list[str]:
		"""DOCS-33: one how-to-fix line per profile whose instructions pass INSTRUCTIONS_SOFT characters (a long instruction is one
		JSON line, hard to read in a PR; agents[].docs already sends Markdown to that profile's workers). Pure: reads only `agents`."""
		return [f"profile {a.get('name')}: instructions are {len(a['instructions'])} chars; keep one or two lines here and put the rest "
		        "in a Markdown doc in this profile's Docs (sent to that profile's workers)"
		        for a in (agents if isinstance(agents, list) else []) if isinstance(a, dict)
		        and isinstance(a.get("instructions"), str) and len(a["instructions"]) > INSTRUCTIONS_SOFT]

	def set_profile(self, profile: dict, name: str | None = None, by: str = "human") -> dict:
		"""AI-51: create (name None) or edit (name = the profile to change) one agent profile in unblockd.json, from the Agents panel.
		A profile keeps its name (agent:<name> tags and worker names point at it): a different one is refused. Only that entry
		changes; its tools / tools_off / lease_minutes stay. A worker is refused (settings are the owner's). Returns
		profile_preview of the saved profile plus `config` (the board's settings now) and `warnings` for a board's first profile and
		for instructions over INSTRUCTIONS_SOFT (saved anyway, DOCS-33)."""
		by = str(by or "human").strip()[:40] or "human"
		if self.profile_of(by):
			raise TicketError(f"agent profiles are the owner's to change, and {by!r} is a worker: tell the human what to change (ask_human)")
		p = self._profile_clean(profile, name)
		if name and p["name"] != name:
			raise TicketError(f"a profile keeps its name ({name}): agent:{name} tags and worker names like {name}-1 point at it. "
			                  "Make a new profile and delete this one instead")
		names = [a["name"] for a in self.config["agents"]]
		if not name and p["name"] in names:
			raise TicketError(f"there is already a profile called {p['name']}: edit that one, or pick another name")
		if name and name not in names:
			raise NotFound(f"no profile {name}: profiles are {', '.join(names) or 'none'}")
		if not name and (clash := [n for n in names if n.startswith(p["name"] + "-") or p["name"].startswith(n + "-")]):
			raise TicketError(f"{p['name']} and {clash[0]} would share worker names ({max(p['name'], clash[0], key=len)}-1 could belong to "
			                  "either): pick a name that does not start with the other's")

		def run():
			raw, where = self.backend.read_config()
			raw = dict(raw or {})
			old = json.loads(json.dumps(raw))  # for the config event's before / after
			ags = [dict(a) for a in raw.get("agents", [])]
			i = next((k for k, a in enumerate(ags) if a.get("name") == p["name"]), None)
			if (i is None) != (name is None):
				raise TicketError(f"profile {p['name']} {'was deleted' if name else 'was just made'} by someone else: reopen the panel")
			keep = {k: v for k, v in (ags[i] if i is not None else {}).items() if k not in PROFILE_KEYS}
			if i is None:
				ags.append(p)
			else:
				ags[i] = {**p, **keep}
			raw["agents"] = ags
			config_from(raw, where, self.dir)  # the whole board must still load (registries, ...) before anything is written
			self._save_config(raw, by, f"{'edit' if name else 'new'} profile {p['name']}", before=old)
		self._locked(run)
		out = self.profile_preview(p, p["name"])
		out["config"] = self.config
		if not names and not name:
			out["warnings"] = [f"this board now has an agent profile: a worker's name must start with a profile's ({p['name']}-1, "
			                   f"{p['name']}-2), and claim refuses a name that matches none"]
		if (long := self.profile_warnings([p])):
			out["warnings"] = out.get("warnings", []) + long
		return out

	def delete_profile(self, name: str, by: str = "human") -> dict:
		"""AI-51: remove one agent profile from unblockd.json. Refused while an open ticket pins it with agent:<name> (that tag
		would be refused on the ticket's next edit): the error names them. Returns {deleted, profile (the entry as stored, for
		Undo), config}."""
		by = str(by or "human").strip()[:40] or "human"
		if self.profile_of(by):
			raise TicketError(f"agent profiles are the owner's to change, and {by!r} is a worker: tell the human what to change (ask_human)")
		pinned = [t["id"] for t in self.list() if t["status"] != "done" and f"agent:{name}" in t.get("tags", [])]
		if pinned:
			raise TicketError(f"{len(pinned)} open ticket{'s' if len(pinned) > 1 else ''} pin {name} with the tag agent:{name} "
			                  f"({', '.join(pinned[:10])}{'...' if len(pinned) > 10 else ''}): remove that tag first, then delete the profile")

		def run():
			raw, where = self.backend.read_config()
			raw = dict(raw or {})
			old = json.loads(json.dumps(raw))  # for the config event's before / after
			ags = list(raw.get("agents", []))
			gone = next((a for a in ags if a.get("name") == name), None)
			if gone is None:
				raise NotFound(f"no profile {name}: profiles are {', '.join(a.get('name', '') for a in ags) or 'none'}")
			raw["agents"] = [a for a in ags if a is not gone]
			if not raw["agents"]:
				raw.pop("agents")
			self._save_config(raw, by, f"delete profile {name}", before=old)
			return gone
		gone = self._locked(run)
		return {"deleted": name, "profile": gone, "config": self.config}

	def restore_profile(self, profile: dict, by: str = "human") -> dict:
		"""Undo of delete_profile: put the stored entry back whole (tools, lease and all), last in the list. `warnings` like
		set_profile's when its instructions pass INSTRUCTIONS_SOFT (DOCS-33)."""
		by = str(by or "human").strip()[:40] or "human"
		if self.profile_of(by):
			raise TicketError(f"agent profiles are the owner's to change, and {by!r} is a worker: tell the human what to change (ask_human)")
		if not (isinstance(profile, dict) and isinstance(profile.get("name"), str)):
			raise TicketError("profile must be the entry delete_profile returned")

		def run():
			raw, where = self.backend.read_config()
			raw = dict(raw or {})
			old = json.loads(json.dumps(raw))  # for the config event's before / after
			ags = list(raw.get("agents", []))
			if any(a.get("name") == profile["name"] for a in ags):
				raise TicketError(f"there is already a profile called {profile['name']}")
			raw["agents"] = ags + [profile]
			config_from(raw, where, self.dir)
			self._save_config(raw, by, f"restore profile {profile['name']}", before=old)
		self._locked(run)
		out = {"restored": profile["name"], "config": self.config}
		if (long := self.profile_warnings([profile])):
			out["warnings"] = long
		return out

	def _save_config(self, raw: dict, by: str, note: str, before: dict | None = None) -> None:
		"""Write the board's own settings (caller holds the lock; files: unblockd.json re-indented, other keys kept), reload them, log one
		`config` event carrying `changes` = {key: {before, after}} for every top-level key that differs from `before` (each side as JSON
		text, cut at CONFIG_DIFF_MAX; a key that was absent / dropped = null), so a database board, with no git history, still shows what
		changed and who did it."""
		if USER_NAMES is not None:  # sign-in on: a new profile must not make a person's own name worker-shaped
			had = {a["name"] for a in self.config["agents"]}
			users = USER_NAMES()
			for a in raw.get("agents") or []:
				p = a.get("name") if isinstance(a, dict) else None
				if p and p not in had and (u := next((x for x in sorted(users) if x == p or x.startswith(p + "-")), None)):
					raise TicketError(f"profile name {p} would make user {u}'s own actions count as a worker's ({p}-1 ...): "
					                  "pick another profile name")
		self.backend.write_config(raw)
		self.config = config_from(*self.backend.read_config(), self.dir)
		self._cfg_sig = json.dumps(self.config, sort_keys=True)
		diff = None
		if before is not None:
			txt = lambda v: None if v is None else (lambda s: s if len(s) <= CONFIG_DIFF_MAX else s[:CONFIG_DIFF_MAX] + "...")(json.dumps(v, ensure_ascii=False, sort_keys=True))
			diff = {k: {"before": txt(before.get(k)), "after": txt(raw.get(k))} for k in sorted(set(before) | set(raw)) if before.get(k) != raw.get(k)}
		self._log("config", None, by, note, changes=diff or None)

	@staticmethod
	def settings_sha(raw: dict | None) -> str:
		"""Fingerprint of the board's own settings (sha256 of canonical JSON: key order and layout don't count), for update_board(expected=)."""
		return hashlib.sha256(json.dumps(raw or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()

	def update_board(self, changes: dict, by: str = "human", expected: str | None = None) -> dict:
		"""Change the board's own settings (API-16; files: unblockd.json, databases: the board's settings). changes = {key: value}: each
		top-level key is replaced whole (a list or object is not merged: send all of `agents`); null drops the key (back to its default).
		Checked like a hand edit (config_from), under the lock, against the settings as they are now: EVERY problem in one error and
		nothing written; else only these keys change. A worker (a name that resolves to a profile) is refused: settings are the owner's.
		expected = the `sha` an earlier reply (or board_info) gave: settings changed since = Conflict (409) with the current {sha, settings},
		nothing written (two people editing different profiles of one `agents` list would otherwise lose one edit); none = last write wins.
		Returns {changed: [keys that differ], settings: the board's own settings now, sha, warnings?} (warnings: a new id, and when
		`agents` changed, each profile whose instructions pass INSTRUCTIONS_SOFT: saved anyway, DOCS-33)."""
		by = str(by or "human").strip()[:40] or "human"
		if self.profile_of(by):
			raise TicketError(f"board settings are the owner's to change, and {by!r} is a worker: tell the human what to change (ask_human) or add_note")
		if not isinstance(changes, dict) or not changes:
			raise TicketError('changes must be an object of settings, e.g. {"wip_limit": 3} (null drops a key, back to its default); board_info shows the current ones')
		at = changes.get("attachments")
		if isinstance(at, dict) and isinstance(at.get("s3"), str) and self.dir is None:  # the bucket connector must exist (CORE-35)
			from . import s3  # noqa: PLC0415
			s3.bucket(at["s3"])
		rf = changes.get("repo_folder")
		if isinstance(rf, str) and self.dir is None and (rf.startswith("/") or os.path.isabs(rf)) and not os.path.isdir(rf):  # CORE-96: checked when set, not on every read
			raise TicketError(f"repo_folder {rf!r} is not a folder on the server (in Docker: a mounted volume, e.g. /projects/<name>): "
			                  "nothing was changed")
		def put(base: dict, keys) -> dict:
			out = dict(base)
			for k in keys:
				if changes[k] is None:
					out.pop(k, None)
				else:
					out[k] = changes[k]
			return out
		def run():
			raw, where = self.backend.read_config()
			raw = dict(raw or {})
			if expected is not None and str(expected) != self.settings_sha(raw):
				raise Conflict("the board settings changed since you read them: nothing changed; look at the current ones (sha, settings) and send your change again with that sha",
				               {"sha": self.settings_sha(raw), "settings": raw})
			problem = lambda e: str(e).removeprefix(f"{CONFIG_FILE}: ").removeprefix(f"{where}: ")
			unknown = sorted(set(changes) - set(DEFAULT_CONFIG))
			problems = [f"unknown key(s) {', '.join(unknown)}: known keys are {', '.join(DEFAULT_CONFIG)}"] if unknown else []
			keys = [k for k in changes if k in DEFAULT_CONFIG]
			try:
				config_from(put(raw, keys), where, self.dir)  # the usual case: all of it is fine together
			except TicketError:
				# Find every bad key: apply the keys that pass one by one until none does (a key may need another one first,
				# e.g. a new skill in the registry before an agent names it); what is left is wrong on its own.
				done, left, errs = raw, list(keys), {}
				while left:
					moved = False
					for k in list(left):
						try:
							config_from(put(done, [k]), where, self.dir)
						except TicketError as e:
							errs[k] = problem(e)
							continue
						done, moved = put(done, [k]), True
						left.remove(k)
						errs.pop(k, None)
					if not moved:
						break
				problems += [errs[k] for k in left]
			if problems:
				raise TicketError(f"{len(problems)} problem{'s' if len(problems) > 1 else ''}, nothing changed: "
				                  + "; ".join(f"({i}) {p}" for i, p in enumerate(problems, 1)))
			new = put(raw, keys)
			changed = [k for k in keys if (k in raw) != (k in new) or raw.get(k) != new.get(k)]
			if changed:
				self._save_config(new, by, "update_board: " + ", ".join(changed), before=raw)
			return changed, new
		changed, settings = self._locked(run)
		out = {"changed": changed, "settings": settings, "sha": self.settings_sha(settings)}
		if "id" in changed:
			out["warnings"] = [f"the board's id is now {self.config.get('id') or 'the project folder name'}: board=, UNBLOCKD_BOARD and /api/b/<board>/ must use it"]
		if "agents" in changed and (long := self.profile_warnings(settings.get("agents"))):
			out["warnings"] = out.get("warnings", []) + long
		return out

	def next_milestone(self, tickets=None) -> str | None:
		"""The current roadmap step (CORE-117): the first milestone not closed that still has an open ticket; when none has, the first
		not closed with no tickets yet (planned, not started). One whose tickets are all done is passed over, never closed: a person
		closes it after its exit criteria. Derived, so a ticket added to it brings it back. None = nothing left on the roadmap.
		tickets = the whole board's, already read by the caller (statuses and milestones are all it looks at)."""
		keys = [m["key"] for m in self.config["milestones"] if not m.get("closed")]
		if not keys:
			return None
		ts = self._board().values() if tickets is None else tickets
		left, used = {t.get("milestone") for t in ts if t["status"] != "done"}, {t.get("milestone") for t in ts}
		return next((k for k in keys if k in left), None) or next((k for k in keys if k not in used), None)

	def no_milestone(self, t: dict, nxt: str | None) -> list[str]:
		"""CORE-117: a warning for an open ticket created without a milestone on a board that has a next one (nxt). Never a refusal:
		no milestone = the backlog."""
		if not nxt or t.get("milestone") or t.get("status") == "done":
			return []
		return [f"{t.get('id')} has no milestone: the next one is {nxt} (set milestone, or leave it out for the backlog)"]

	def roadmap(self) -> dict:
		"""The milestones in order with derived progress: {milestones: [{key, title, goal, exit_criteria, target, closed, next, all_done,
		counts}], next, unscheduled: counts of tickets with no milestone (or one no longer listed)}. counts = total, done, review, doing,
		ready, waiting_on_human (a question or a proposal), blocked: each ticket in exactly one of the last six."""
		ts = self.list()
		nxt = self.next_milestone(ts)
		def counts(group: list[dict]) -> dict:
			c = dict.fromkeys(("total", "done", "review", "doing", "ready", "waiting_on_human", "blocked"), 0)
			for t in group:
				c["total"] += 1
				st = t["effective_status"]
				c["done" if st == "done" else "review" if st == "review" else "doing" if st == "doing" else "ready" if st == "todo"
				  else "waiting_on_human" if t.get("waiting_on") or t.get("proposed_by") else "blocked"] += 1
			return c
		keys = {m["key"] for m in self.config["milestones"]}
		out = []
		for m in self.config["milestones"]:
			c = counts([t for t in ts if t["milestone"] == m["key"]])
			out.append({"key": m["key"], "title": m["title"], "goal": m.get("goal", ""), "exit_criteria": m.get("exit_criteria", []),
			            "target": m.get("target"), "closed": bool(m.get("closed")), "next": m["key"] == nxt,
			            "all_done": c["total"] > 0 and c["done"] == c["total"], "counts": c})
		return {"milestones": out, "next": nxt, "unscheduled": counts([t for t in ts if t["milestone"] not in keys])}

	def _check_caps(self, clean: dict, old: dict) -> None:
		"""Refuse skill / mcp names that are not in the board's registry, unless already on the ticket (an entry removed later keeps it editable)."""
		for k in ("skills", "mcp"):
			bad = [x for x in clean.get(k, []) if x not in old.get(k, []) and x not in self.config[k]]
			if bad:
				raise TicketError(f"unknown {k} {', '.join(bad)}: this board's {k} are {', '.join(self.config[k]) or 'none (register them in ' + CONFIG_FILE + ')'}")

	def _check_parent(self, tid: str, parent: str | None, extra: dict = {}) -> None:
		"""Refuse a parent that doesn't exist or that would make a ticket its own ancestor. extra = more {id: parent} (a create_many batch)."""
		if parent is None:
			return
		if parent == tid:
			raise TicketError(f"{tid} can't be its own parent")
		raw = self._raw()

		def up(x):
			return extra[x] if x in extra else raw[x].get("parent") if x in raw else None
		if parent not in raw and parent not in extra:
			raise TicketError(f"parent {parent} doesn't exist: create it first or set parent to null")
		chain, x = [tid, parent], up(parent)
		while x and x not in chain:
			chain.append(x)
			x = up(x)
		if x == tid:
			raise TicketError("parent makes a loop: " + " → ".join(chain + [tid]) + " (a ticket can't be part of its own part)")

	# ---------- derived view ----------
	def _decorate(self, tickets: list[dict]) -> list[dict]:
		"""Add derived fields to every ticket (the whole board, re-derived; _board() re-derives only what changed). A todo with an open
		blocker, a waiting_on (a question for a human) or a proposed_by (not accepted yet) shows as pending (effective_status).
		unblocks = not-done tickets downstream, missing_blockers = blocked_by ids with no file,
		stale_days = days since update for a doing ticket, score = priority weight x (1 + unblocks)."""
		return list(self._derive({t["id"]: t for t in tickets}, None, None)[0].values())

	def _derive(self, raw: dict, base: tuple | None, prev: dict | None) -> tuple[dict, dict]:
		"""(decorated board by id, state for the next call). With prev (the last derive's state on this board, same _base()) only what
		changed is re-derived (CORE-85: at 20,000 tickets every write re-derived the whole board, 0.3-0.5 s, mostly under the lock): the
		tickets whose stored object, claim or attachments changed and, when one appeared, went, turned done / not done or changed its
		blocked_by or parent, its dependents (open_blockers), its blockers (blocks), its parents (children, progress) and everything
		upstream of it (unblocks, score). The whole board (_full) when there is no prev, a blocked_by loop, or a big part changed."""
		live = self._live_claims()
		ctx = {"raw": raw, "today": date.today(), "links": self._branch_links(), "attached": self.backend.attachment_names(),
		       "claims": {tid: {**{k: v for k, v in c.items() if k not in ("age_s", "quiet_s")},  # expires_at: profile lease or heartbeat(until=) (CORE-83)
		                        "expires_at": _iso(self._expires(c))} for tid, c in live.items()}}
		out = self._redecorate(ctx, prev) if prev is not None and base is not None and prev["base"] == base else None
		dec, state = out or self._full(ctx)
		state["base"] = base
		return dec, state

	def _full(self, ctx: dict) -> tuple[dict, dict]:
		raw = ctx["raw"]
		rev: dict[str, list[str]] = {}  # blocker id (may not exist) -> tickets naming it in blocked_by, in id order
		kids: dict[str, list[str]] = {}  # parent id -> its children, in id order
		for i, t in raw.items():
			if t.get("parent") is not None:
				kids.setdefault(t["parent"], []).append(i)
			for b in t.get("blocked_by", []):
				rev.setdefault(b, []).append(i)
		# everything downstream of each ticket as one bitset, built in a single pass (a ticket's set = its dependents' sets + them)
		idx = {x: i for i, x in enumerate(raw)}
		open_mask = 0
		for x, t in raw.items():
			if t.get("status") != "done":
				open_mask |= 1 << idx[x]
		down: dict[str, int] = {}
		loop = False
		for root in raw:
			if root in down:
				continue
			acc, onpath, stack = {root: 0}, {root}, [(root, iter(rev.get(root, ())))]
			while stack:
				x, it = stack[-1]
				for y in it:
					if y in down:
						acc[x] |= down[y] | 1 << idx[y]
					elif y in onpath:  # a blocked_by loop in an old file: count it, don't follow it
						acc[x] |= 1 << idx[y]
						loop = True
					else:
						onpath.add(y)
						acc[y] = 0
						stack.append((y, iter(rev.get(y, ()))))
						break
				else:
					stack.pop()
					onpath.discard(x)
					down[x] = acc.pop(x)
					if stack:
						acc[stack[-1][0]] |= down[x] | 1 << idx[x]
		dec = {i: self._dec1(t, ctx, rev, kids, bin(down[i] & open_mask & ~(1 << idx[i])).count("1")) for i, t in raw.items()}
		return dec, {"raw": raw, "dec": dec, "rev": rev, "kids": kids, "claims": ctx["claims"], "attached": ctx["attached"], "loop": loop}

	def _dec1(self, t: dict, ctx: dict, rev: dict, kids: dict, n: int) -> dict:
		"""One ticket decorated; n = its unblocks."""
		raw, i = ctx["raw"], t["id"]
		open_b = [b for b in t.get("blocked_by", []) if b in raw and raw[b].get("status") != "done"]
		eff = "pending" if t.get("status") == "todo" and (open_b or t.get("waiting_on") or t.get("proposed_by")) else t.get("status")
		br = ctx["links"].get(i, []) if t.get("status") != "done" else []
		if eff == "todo" and any(b["active"] for b in br):
			eff = "doing"  # work on an unmerged branch nobody claimed here (another clone, a cloud session): derived, never written
		stale = None
		if t.get("status") == "doing":
			try:
				stale = max(0, (ctx["today"] - date.fromisoformat(str(t.get("updated"))[:10])).days)
			except ValueError:
				stale = None
		ks = kids.get(i, [])
		return {**t, "parent": t.get("parent"), "milestone": t.get("milestone"), "components": t.get("components", []), "skills": t.get("skills", []), "mcp": t.get("mcp", []), "children": list(ks),
		        "progress": {"done": sum(raw[k].get("status") == "done" for k in ks), "total": len(ks)},
		        "effective_status": eff, "open_blockers": open_b, "blocks": list(rev.get(i, [])),
		        "unblocks": n, "missing_blockers": [b for b in t.get("blocked_by", []) if b not in raw],
		        "stale_days": stale, "score": PRIO_WEIGHT.get(t.get("priority"), 1) * (1 + n),
		        "tags": t.get("tags", []), "touches": t.get("touches", []), "agent": self.route(t), **self._also(t),
		        # timestamps only (no ages), so a ticket's JSON doesn't change while nothing happens
		        "docs": t.get("docs", []), "notes": t.get("notes", []), "needs": t.get("needs", []), "files": ctx["attached"].get(i, []), "branches": br,
		        "claim": ctx["claims"].get(i), **({"unreported": True} if _unreported(t) else {})}

	def _redecorate(self, ctx: dict, prev: dict) -> tuple[dict, dict] | None:
		"""_derive's incremental half. None = derive the whole board (a blocked_by loop, or too much changed)."""
		raw, old, claims, attached = ctx["raw"], prev["raw"], ctx["claims"], ctx["attached"]
		if prev["loop"]:
			return None
		changed = {i for i, t in raw.items() if old.get(i) is not t}  # a connector hands out the same object while a ticket is unchanged
		if len(raw) - sum(i not in old for i in changed) != len(old):
			changed |= {i for i in old if i not in raw}
		cap = max(64, len(raw) // 20)
		touched = set(changed)
		touched |= {i for i in claims.keys() | prev["claims"].keys() if claims.get(i) != prev["claims"].get(i)}
		touched |= {i for i in attached.keys() | prev["attached"].keys() if attached.get(i) != prev["attached"].get(i)}
		if len(touched) > cap:
			return None

		def done(t):
			return t.get("status") == "done"
		struct = [i for i in changed if i not in old or i not in raw or done(old[i]) != done(raw[i])
		          or old[i].get("blocked_by", []) != raw[i].get("blocked_by", []) or old[i].get("parent") != raw[i].get("parent")]
		rev, kids = prev["rev"], prev["kids"]
		up: set[str] = set()  # tickets whose unblocks may have changed
		if struct:
			rev, kids = dict(rev), dict(kids)  # copy on write: another thread may be deriving from prev right now
			fix_r, fix_k = set(), set()
			for i in struct:
				o, t = old.get(i) or {}, raw.get(i) or {}
				ob, nb = o.get("blocked_by", []), t.get("blocked_by", [])
				if ob != nb:
					for b in set(ob):
						rev[b] = [x for x in rev.get(b, []) if x != i]
					for b in nb:
						rev[b] = rev.get(b, []) + [i]
					fix_r |= set(ob) | set(nb)
				op, np = o.get("parent"), t.get("parent")
				if op != np:
					if op is not None:
						kids[op] = [x for x in kids.get(op, []) if x != i]
						fix_k.add(op)
					if np is not None:
						kids[np] = kids.get(np, []) + [i]
						fix_k.add(np)
				touched |= set(rev.get(i, [])) | set(prev["rev"].get(i, [])) | set(ob) | set(nb) | ({op, np} - {None})
				for graph, start in ((raw, nb), (old, ob)):  # everything upstream, before and after the change: its downstream changed
					seen, stack = set(), list(start)
					while stack:
						x = stack.pop()
						if x == i and graph is raw:
							return None  # a new blocked_by loop (a hand edit or a pull): the whole board counts it
						if x in seen or x not in graph:
							continue
						seen.add(x)
						stack.extend(graph[x].get("blocked_by", []))
					up |= seen
					if len(up) > cap:
						return None
			if fix_r or fix_k:
				pos = {x: k for k, x in enumerate(raw)}  # id order, as _full builds them
				for d, fix in ((rev, fix_r), (kids, fix_k)):
					for k in fix:
						if d.get(k):
							d[k] = sorted(d[k], key=pos.__getitem__)
						else:
							d.pop(k, None)
		up = {x for x in up if x in raw} | {i for i in changed if i in raw and i not in old}  # a new ticket: count its downstream too
		touched = {x for x in touched | up if x in raw}
		if len(touched) > cap:
			return None
		odec, new, work = prev["dec"], {}, 0
		for x in touched:
			if x in up:  # open tickets downstream of x (not x itself), over the new graph
				seen, stack = {x}, list(rev.get(x, []))
				while stack:
					y = stack.pop()
					if y not in seen:
						seen.add(y)
						stack.extend(rev.get(y, []))
				work += len(seen)
				if work > 20 * cap:
					return None
				n = sum(1 for y in seen if y != x and raw[y].get("status") != "done")
			else:
				n = odec[x]["unblocks"]
			new[x] = self._dec1(raw[x], ctx, rev, kids, n)
		dec = {i: new[i] if i in new else odec[i] for i in raw}
		return dec, {"raw": raw, "dec": dec, "rev": rev, "kids": kids, "claims": claims, "attached": attached, "loop": False}

	def _branch_links(self) -> dict[str, list[dict]]:
		"""{ticket id: [branch]} from branches.json (written by the web server's branches thread; absent = no git evidence).
		active = linked by the branch's name or a ticket file it edits (a commit subject alone is a mention, not a claim on the work),
		with a commit in the last BRANCH_DAYS days, and not dismissed by moving the ticket back to todo (branches_ignored.json)."""
		if self.rt is None:  # a database board: no git checkout, no evidence
			return {}
		try:
			data = json.loads((self.rt / "branches.json").read_text(encoding="utf-8"))
		except (OSError, ValueError):
			return {}
		try:
			ign = json.loads((self.rt / "branches_ignored.json").read_text(encoding="utf-8"))
		except (OSError, ValueError):
			ign = {}
		today, out = date.today(), {}
		for b in data.get("branches") or []:
			try:
				age = (today - date.fromisoformat(str(b.get("at"))[:10])).days
			except ValueError:
				continue
			for tid, via in (b.get("tickets") or {}).items():
				e = {"name": b.get("name"), "sha": b.get("sha"), "at": b.get("at"), "author": b.get("author") or "", "commits": b.get("commits"), "via": via,
				     "active": bool({"name", "file"} & set(via)) and age <= BRANCH_DAYS and b.get("sha") not in ign.get(tid, [])}
				if tid in (b.get("edits") or {}):
					e["edit"] = b["edits"][tid]
				out.setdefault(tid, []).append(e)
		return out

	def _ignore_branches(self, tid: str, shas: list[str]) -> None:
		"""A human moved a ticket that only reads as doing because of a branch back to todo: that branch tip no longer counts
		for it (a new commit on the branch counts again). Runtime state, like claims (caller holds the lock)."""
		if self.rt is None:
			return
		p = self.rt / "branches_ignored.json"
		try:
			ign = json.loads(p.read_text(encoding="utf-8"))
		except (OSError, ValueError):
			ign = {}
		ign[tid] = sorted(set(ign.get(tid, [])) | set(shas))[-20:]
		self._rt()
		p.write_text(json.dumps(ign, indent=1), encoding="utf-8")

	@staticmethod
	def _fits(ag: dict, t: dict) -> bool:
		"""Does profile `ag` match ticket t by its rules: a shared tag, its pillar, or a shared component (the ticket's own
		`components` field: derived-by-touches ones would need the notes read for every ticket on every board read)."""
		return bool(set(t.get("tags", [])) & set(ag.get("tags", [])) or (t.get("pillar") and t["pillar"] in ag.get("pillars", []))
		            or set(t.get("components") or []) & set(ag.get("components", [])))

	def matches(self, t: dict, agents: list[dict] | None = None) -> list[str]:
		"""Every profile whose rules match t, in config order (the first one gets it unless an agent:<name> tag pins it)."""
		return [ag["name"] for ag in (self.config["agents"] if agents is None else agents) if self._fits(ag, t)]

	def route(self, t: dict, agents: list[dict] | None = None) -> str | None:
		"""The agent profile that should work this ticket, or None: its agent:<name> tag, else the first profile that matches.
		agents = a profile list to route with instead of the board's (profile_preview)."""
		for x in t.get("tags", []):
			if x.startswith("agent:"):
				return x[6:]
		return next(iter(self.matches(t, agents)), None)

	def _also(self, t: dict) -> dict:
		"""AI-51: {"also_matches": [names]} when more than one profile matches a ticket nothing pins: the others, which the
		first-match rule passes over without saying so (the drawer says it and offers to pin one). {} otherwise (most tickets)."""
		if any(x.startswith("agent:") for x in t.get("tags", [])):
			return {}
		m = self.matches(t)
		return {"also_matches": m[1:]} if len(m) > 1 else {}

	def unroutable(self, t: dict) -> list[str]:
		"""CORE-82: a warning when no agent profile will take this open ticket (board with profiles, not owned by a person):
		claim_next never offers it to anyone, so the creator is told what to set. [] otherwise (profile-less boards: nothing)."""
		ags = self.config["agents"]
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		if not ags or t.get("status") == "done" or t.get("owner") in humans or self.route(t):
			return []
		pil = list(dict.fromkeys(p for a in ags for p in a.get("pillars", [])))
		tags = list(dict.fromkeys(x for a in ags for x in a.get("tags", [])))
		comps = list(dict.fromkeys(x for a in ags for x in a.get("components", [])))
		how = ", ".join(x for x in (f"set pillar {'/'.join(pil)}" if pil else "", f"a tag {'/'.join(tags)}" if tags else "",
		                                f"component {'/'.join(comps)}" if comps else "",
		                                f"tag agent:<{'|'.join(a['name'] for a in ags)}>") if x)
		return [f"no agent profile takes {t.get('id')}: {how}, or owner a person (claim_next never offers it)"]

	def unmapped(self, t: dict, arch: dict | None = None) -> list[str]:
		"""CORE-93: a warning when the board has architecture notes and this open ticket maps to none of them (no existing key in
		`components`, no `touches` inside a component's `paths`): the Map can't show where it works (7 tickets in progress once sat on
		no component). [] otherwise: boards without architecture (or with no notes yet) never warn. arch = knowledge.components(self),
		passed by a caller warning on several tickets."""
		if t.get("status") == "done":
			return []
		from . import knowledge  # lazy: knowledge imports store
		arch = arch if arch is not None else knowledge.components(self)
		if not arch["components"] or knowledge.ticket_components(t, arch):
			return []
		keys = [c["key"] for c in arch["components"]]
		some = ", ".join(keys[:8]) + (", ..." if len(keys) > 8 else "")
		return [f"{t.get('id')} is on no Map component: set components ({some}) or touches inside a component's paths, so the Map shows where it works"]

	def is_agent(self, name: str, tid: str | None = None) -> bool:
		"""Is this author a worker rather than a person? A name that resolves to a profile, an agent owner, the holder of
		tid's live claim, or a service (github, gitlab). Everyone else (Omri, human, anyone typing in the web board) is a person."""
		agents = {o["name"] for o in self.config["owners"] if o.get("kind") == "agent"}
		held = self._claims().get(tid, {}).get("agent") if tid else None
		return bool(self.profile_of(name)) or name in agents or name == held or name in ("github", "gitlab")

	@staticmethod
	def lean_notes(notes: list[dict]) -> tuple[list[dict], int]:
		"""What a claim sends: every note while their text is short (NOTES_SHORT); past it every pinned note that nothing superseded
		(decisions, findings, warnings, human notes, answers, rejections, approvals), the last NOTES_TAIL others, and the note any kept
		note replies to or supersedes, so nothing arrives without what it refers to. In order. Returns (notes, how many were left out)."""
		if sum(len(n.get("text", "")) for n in notes) <= NOTES_SHORT:
			return notes, 0
		keep = {i for i, n in enumerate(notes) if n.get("pinned") and not n.get("superseded_by")}
		keep |= set([i for i, n in enumerate(notes) if i not in keep][-NOTES_TAIL:])
		for i in list(keep):
			for ref in (notes[i].get("reply_to"), notes[i].get("supersedes")):
				if isinstance(ref, int) and 1 <= ref <= len(notes):
					keep.add(ref - 1)
		return [notes[i] for i in sorted(keep)], len(notes) - len(keep)

	def profile_of(self, agent: str) -> str | None:
		"""The agent profile a worker name belongs to: the profile named exactly like it, or the one it starts with (backend-1 -> backend)."""
		return next((a["name"] for a in self.config["agents"] if agent == a["name"] or agent.startswith(a["name"] + "-")), None)

	def work_plan(self, per_agent: int = 3) -> dict:
		"""Ready tickets not owned by a human, grouped by the agent profile that should take them
		(best first), for an orchestrator to fan out: {"agents": [{profile..., "tickets": [...]}], "unrouted": [...]}.
		A ticket with no event and no write for the board's stale_days carries `idle_days` + `stale_hint` (AI-57): its work may have
		landed under another ticket, so check before handing it out. `stale` = how many such tickets the plan holds."""
		ready = self.next_ready(limit=10_000)
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		ready = [t for t in ready if t.get("owner") not in humans]  # a person's ticket is theirs, whatever its tags
		gated = sum(map(self._gated, ready))
		ready = [t for t in ready if not self._gated(t)]  # claim_gate: not marked go yet (CORE-90)
		idle = self._idle(ready, self.stale_days)
		for t in ready:
			if t["id"] in idle:
				t["idle_days"], t["stale_hint"] = idle[t["id"]], _STALE_HINT
		out = []
		for ag in self.config["agents"]:
			mine = [t for t in ready if t["agent"] == ag["name"]]
			out.append({**ag, "skills": ag.get("skills", []), "mcp": ag.get("mcp", []), "ready": len(mine), "tickets": mine[:max(0, int(per_agent))]})
		unrouted = [t for t in ready if t["agent"] is None]
		return {"agents": out, "unrouted": unrouted[:max(0, int(per_agent))], "unrouted_count": len(unrouted), "stale": len(idle),
		        **({"gated": gated, "claim_gate": self.config["claim_gate"]} if self.config.get("claim_gate") else {})}

	def _idle(self, tickets: list[dict], days: int) -> dict:
		"""AI-57: {id: idle days} for the todo tickets among `tickets` with no activity event and no write (`updated`) for `days` days or
		more (idle days = since `updated`, at least `days`). One newest-first pass over the log, stopped at the cutoff."""
		todo = {t["id"]: t for t in tickets if t.get("status") == "todo"}
		if not todo:
			return {}
		cutoff, recent = time.time() - days * 86400, set()
		for e in self.backend.events_newest_first():
			if _ts(e["ts"]) < cutoff:
				break
			recent.add(e.get("ticket"))
		today, out = date.today(), {}
		for tid, t in todo.items():
			if tid in recent:
				continue
			try:
				idle = (today - date.fromisoformat(str(t.get("updated") or t.get("created") or "")[:10])).days
			except ValueError:
				idle = days
			if idle >= days:
				out[tid] = idle
		return out

	# ---------- CRUD ----------
	def list(self, status: str | None = None, pillar: str | None = None, owner: str | None = None,
	         priority: str | None = None, q: str | None = None, tag: str | None = None,
	         agent: str | None = None, parent: str | None = None, milestone: str | None = None, board: dict | None = None,
	         limit: int | None = None, touches: str | None = None, component: str | None = None, ids=None, stale_days: int | None = None) -> list[dict]:
		"""All tickets, decorated. Filters match effective_status (so 'pending' includes blocked todos; 'open' = all but done). milestone "-" = none.
		board = a _board() the caller already read in this locked step (claim), so it is not read again.
		touches = a path or glob: tickets whose `touches` overlap it by the claim rule (_overlap: same path, one inside the other, a glob
		match), so "who works on store.py?" is not a substring search. component = an architecture key: tickets that name it in
		`components` or whose touches fall in its note's paths (the Map's rule). limit = at most that many (after the filters, in id order;
		with ids, in their order).
		ids = only those tickets (a list, or a comma string: REST / CLI), in that order; ids not on the board are left out (API-23).
		q = words that must ALL appear in one ticket (q_hint says so when nothing matched).
		stale_days = N: only todo tickets with no activity event and no write for N days or more, each with `idle_days` (AI-57: its
		work may have landed under another ticket: close it with complete(closes=[...]) if so)."""
		if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
			raise TicketError(f"limit must be a whole number >= 0, not {limit!r}")
		if stale_days is not None and (isinstance(stale_days, bool) or not isinstance(stale_days, int) or stale_days < 1):
			raise TicketError(f"stale_days must be a whole number of days >= 1, not {stale_days!r}")
		cur = self._board() if board is None else board  # cached: filter first, copy what is returned
		if ids is None:
			res = list(cur.values())
		else:  # case-blind match on the stored id (a-12b finds A-12b), deduplicated after matching (a-2 and A-2 are one ticket)
			upper = {k.upper(): k for k in cur}
			keys = (i if i in cur else upper.get(i.upper()) for i in list_ids(ids))
			res = [cur[k] for k in dict.fromkeys(k for k in keys if k)]
		if status == "open":  # every status but done (the CLI's default, API-22)
			res = [t for t in res if t["effective_status"] != "done"]
		elif status:
			res = [t for t in res if t["effective_status"] == status]
		if pillar:
			res = [t for t in res if (t.get("pillar") or "").upper() == pillar.upper()]
		if owner:
			res = [t for t in res if t.get("owner", "").lower() == owner.lower()]
		if priority:
			res = [t for t in res if t.get("priority") == priority]
		if tag:
			res = [t for t in res if tag.lower() in t["tags"]]
		if agent:
			agent = self.profile_of(agent) or agent  # a worker name (backend-1) means its profile, as in claim
			res = [t for t in res if t["agent"] == agent]
		if parent:
			res = [t for t in res if t["parent"] == parent]
		if milestone:
			res = [t for t in res if t["milestone"] == (None if milestone == "-" else milestone)]
		if touches is not None:
			if not (isinstance(touches, str) and touches.strip()):
				raise TicketError("touches must be a path or glob, e.g. unblockd/store.py or static/*")
			res = [t for t in res if any(_overlap(touches.strip(), x) for x in t.get("touches", []))]
		if component:
			from .knowledge import components, ticket_components  # lazy: knowledge imports this module
			arch = components(self)
			res = [t for t in res if component in t.get("components", []) or component in ticket_components(t, arch)]
		if q:
			words = q.lower().split()
			res = [t for t in res if all(w in json.dumps(t, ensure_ascii=False).lower() for w in words)]
		idle = None
		if stale_days is not None:
			idle = self._idle(res, stale_days)
			res = [t for t in res if t["id"] in idle]
		out = [_copy(t) for t in (res if limit is None else res[:limit])]
		for t in out if idle else ():
			t["idle_days"] = idle[t["id"]]
		return out

	def next_ready(self, owner: str | None = None, pillar: str | None = None, limit: int = 5,
	               agent: str | None = None, tag: str | None = None, board: dict | None = None) -> list[dict]:
		"""Ready tickets (effective todo: not blocked, started or done), best first:
		score = priority weight x (1 + open tickets it unblocks), then the current milestone's tickets (a tie-break: it never beats a
		higher score), then priority, then id."""
		board = self._board() if board is None else board  # read once: the filter and the next milestone
		res = self.list(status="todo", pillar=pillar, owner=owner, agent=agent, tag=tag, board=board)
		nxt = self.next_milestone(board.values())
		res.sort(key=lambda t: (-t["score"], not (nxt and t["milestone"] == nxt), PRIORITIES.index(t["priority"]) if t.get("priority") else 9, t["id"]))
		return res[:max(0, int(limit))]

	def get(self, tid: str) -> dict:
		self._valid(tid)
		t = self._board().get(tid)
		if t is None:
			raise NotFound(f"no ticket {tid}")
		return _copy(t)

	def with_blockers(self, t: dict) -> dict:
		"""t plus `blockers`: every blocked_by id with its effective_status and title (missing = no such ticket), for a reader that
		wants to know which blockers are done without fetching each one (get_ticket, REST GET tickets/<id>, CLI get)."""
		board = self._board()
		return {**t, "blockers": [{"id": b, "effective_status": board[b]["effective_status"], "title": board[b].get("title", "")} if b in board
		                          else {"id": b, "effective_status": "missing", "title": ""} for b in t.get("blocked_by", [])]}

	def board_sig(self) -> tuple:
		"""(signature, board): the key _board() caches the decorated board under (backend.version(), the date, the config, a files
		board's branch stamps) and that board, read in one go, so a caller can cache what it derives from the board (web: the GET
		tickets body and its ETag, CORE-65). Works on every connector: a database board's version is its board row's counter.
		signature None = another thread replaced the cache meanwhile, or a transaction is open: don't cache. Read only: never mutate."""
		b = self._board()
		hit = _DEC.get(self._key)
		return (hit[0] if hit and hit[1] is b else None), b

	def next_id(self, prefix: str) -> str:
		if not PREFIX_RE.match(prefix or ""):
			raise TicketError(f"bad prefix {prefix!r}: expected like BUG or ART")
		pat = re.compile(rf"(?<![A-Z0-9]){re.escape(prefix)}-(\d+)")
		nums = self.backend.numbers(prefix)
		for f in self.legacy_files:
			if f.exists():
				nums += [int(m) for m in pat.findall(f.read_text(encoding="utf-8", errors="ignore"))]
		nums.append(self._taken_elsewhere().get(prefix, 0))
		return f"{prefix}-{max(nums, default=0) + 1}"

	def _taken_elsewhere(self) -> dict[str, int]:
		"""{prefix: highest number} on origin's default branch and on unmerged branches, from branches.json (the web server's branch
		scan; absent = {}). Another clone's lock can't stop it picking the same next number, so a checkout that is behind skips past
		what origin and other branches already hold (CORE-76)."""
		if self.rt is None:
			return {}
		try:
			got = json.loads((self.rt / "branches.json").read_text(encoding="utf-8")).get("id_max") or {}
		except (OSError, ValueError, AttributeError):
			return {}
		return {k: v for k, v in got.items() if isinstance(v, int)} if isinstance(got, dict) else {}

	def create(self, data: dict, tid: str | None = None, prefix: str | None = None, agent: str | None = None, request_id: str | None = None) -> dict:
		"""Create from `data`. Give an explicit `tid`, or a `prefix` to get the next free number (a board whose schema lists exactly
		one prefix needs neither). `agent` = the worker creating it (None = a human). The board's schema is enforced here, not in
		_create, so split children and existing tickets are exempt: an agent breaking it is refused with every problem listed,
		a human gets the ticket plus `warnings` (which also say, for anyone: done without a summary, no profile or Map component
		takes it, no milestone while the roadmap has a next one). On a board with agent_tickets "propose" an agent's ticket is a proposal until accept().
		An `agent` naming a `kind: human` owner is that person (MCP create_ticket requires a name, so their own Claude sends theirs):
		no proposal (they could never accept their own) and no strict schema; the `created` event still names them."""
		agent, strict = self._creator(agent)
		def run():
			if (seen := self._seen_request(agent, request_id, "create")):
				return seen
			pre = self._pick_prefix(tid, prefix)
			problems = self._schema_problems(data, tid.split("-")[0] if tid else pre, strict)
			if problems and strict:
				raise TicketError(self._schema_refusal(problems))
			t = self._create(data, tid, pre, proposed_by=agent if strict and self.config["agent_tickets"] == "propose" else "", agent=agent)
			self._record_request(agent, request_id, "create", t["id"])
			problems = problems + ([_NO_REPORT.format(id=t["id"])] if t["status"] == "done" else []) + self.unroutable(t) + self.unmapped(t) + (self.no_milestone(t, self.next_milestone()) if not t["milestone"] else [])  # a new ticket never has a result
			return {**t, "warnings": problems} if problems else t
		got = self._locked(run)
		return self._already(got) if "already" in got else self._with_help(got, new=True)

	# ---------- create / update help (CORE-77, CORE-78, AI-39): read after the lock, never stored ----------
	HELP_FIELDS = ("title", "body", "done_when", "docs", "touches")

	def hints(self, data: dict, tid: str | None = None) -> dict:
		"""What create() / update() would add to their reply, for a ticket not saved yet (the New ticket / edit form asks while you type):
		{similar: [{id, title, status, words, touches}], suggested_touches: [paths], docs_checked: [{path, kind, error?}],
		suggested_components: [keys]}. data may add components, pillar and prefix (for suggested_components, CORE-93).
		tid = the ticket being edited (left out of similar). Reads only: the board (cached) and repo_index() (one walk per REPO_TTL)."""
		if not isinstance(data, dict):
			raise TicketError("give the ticket fields as an object: {title, body, done_when, docs, touches}")
		t = {"id": tid or "", **{k: data.get(k) for k in self.HELP_FIELDS}}
		t["touches"], t["docs"] = [x for x in t["touches"] or [] if isinstance(x, str)], [x for x in t["docs"] or [] if isinstance(x, str)]
		t["components"] = [x for x in data.get("components") or [] if isinstance(x, str)]
		t["pillar"], t["prefix"] = (v if isinstance(v := data.get("pillar"), str) else None), (v if isinstance(v := data.get("prefix"), str) else None)
		got = self._help(t, similar=True, full=True)
		return {**got, **({"suggested_components": cs} if (cs := self._comp_help(t, got.get("suggested_touches", []))) else {})}

	def _with_help(self, t: dict, new: bool = False, changed: set | frozenset = frozenset(HELP_FIELDS)) -> dict:
		"""t (a create / update reply) plus similar (new tickets only: ids), suggested_touches, docs_checked and suggested_components
		(an unmapped open ticket on a board with components, CORE-93), each only when not empty; a doc agents can't read adds a
		`warnings` line (an image is listed, not warned). Nothing here is written to the ticket."""
		got = self._help(t, similar=new, docs="docs" in changed) if changed & set(self.HELP_FIELDS) else {}
		if (cs := self._comp_help(t, got.get("suggested_touches", []))):
			got["suggested_components"] = cs
		if not got:
			return t
		warn = [f"docs {d['path']}: {d['error']}" for d in got.get("docs_checked", []) if d.get("error")]
		return {**t, **got, **({"warnings": t.get("warnings", []) + warn} if warn else {})}

	def _comp_help(self, t: dict, named: list[str]) -> list[str]:
		"""Component keys to offer an unmapped open ticket (CORE-93): knowledge.component_suggestions over its touches plus the repo
		paths its text names (`named` = suggested_touches), its pillar and its id prefix. Advice only: never written."""
		if t.get("status") == "done":
			return []
		from . import knowledge  # lazy: knowledge imports store
		arch = knowledge.components(self)
		if not arch["components"]:
			return []
		return knowledge.component_suggestions(arch, t, [*(t.get("touches") or []), *named])

	def _help(self, t: dict, similar: bool, docs: bool = True, full: bool = False) -> dict:
		from . import knowledge  # lazy: knowledge imports store
		out = {}
		if similar and (sim := self.similar(t)):
			out["similar"] = sim if full else [x["id"] for x in sim]
		texts = [t.get("title") or "", t.get("body") or "", *(t.get("done_when") or []), *(t.get("docs") or [])]
		if (sug := knowledge.touch_suggestions(self, texts, t.get("touches") or [])):
			out["suggested_touches"] = sug
		if docs and t.get("docs") and (chk := knowledge.check_docs(self, t["docs"])):
			out["docs_checked"] = chk
		return out

	def similar(self, t: dict) -> list[dict]:
		"""Up to SIMILAR_MAX open tickets that look like t (CORE-77: a real board had 3 of 7 feedback tickets filed twice despite a
		"search first" rule): title words shared (>= 2, or 1 plus overlapping touches), scored by cosine of the title word sets, each word
		weighted by how rare it is among open titles (idf), + SIMILAR_TOUCH when touches overlap, at least SIMILAR_MIN. [{id, title, status, words, touches}], best first. Not stored.
		Reads the last decorated board (as fresh as the newest read of it; a look-alike written a moment ago by another process may be missed)."""
		mine = _title_words(t.get("title") or "")
		if not mine:
			return []
		touches = [x for x in t.get("touches") or [] if isinstance(x, str)]
		board = hit[1] if (hit := _DEC.get(self._key)) else self._board()  # the board this request already read (create's get, the UI's poll): no rescan
		open_ = [(o, _title_words(o.get("title") or "")) for o in board.values() if o["id"] != t.get("id") and o.get("status") != "done"]
		df: dict[str, int] = {}
		for _, ws in open_:
			for w in ws:
				df[w] = df.get(w, 0) + 1
		w2 = lambda w: math.log(1 + len(open_) / (df.get(w) or 0.5)) ** 2  # a word most open titles share ("ticket", "board") counts for little
		norm = sum(w2(w) for w in mine)
		hits = []
		for o, theirs in open_:
			shared = mine & theirs
			if not shared:
				continue
			meet = [a for a in o.get("touches") or [] if any(_overlap(a, b) for b in touches)]
			if len(shared) < 2 and not meet:
				continue
			score = sum(w2(w) for w in shared) / ((norm * sum(w2(w) for w in theirs)) ** 0.5 or 1) + (SIMILAR_TOUCH if meet else 0)
			if score >= SIMILAR_MIN:
				hits.append((-score, o["id"], {"id": o["id"], "title": o["title"], "status": o.get("effective_status", o.get("status")),
				                                "words": sorted(shared), "touches": meet}))
		return [h[2] for h in sorted(hits, key=lambda h: h[:2])[:SIMILAR_MAX]]

	# ---------- idempotent writes (CORE-74) ----------
	def _seen_request(self, agent: str | None, request_id: str | None, op: str, tid: str | None = None) -> dict | None:
		"""Caller holds the lock. A request_id this agent already used: {already, ticket, at} for the same write, refused for another
		(an id names ONE write). None = new (or no request_id)."""
		if request_id is None or request_id == "":
			return None
		if not (isinstance(request_id, str) and REQUEST_RE.match(request_id)):
			raise TicketError("request_id must be 1-100 letters, digits or . _ : - (one fresh id per write, e.g. a uuid)")
		e = self.backend.get_doc("requests").get(f"{agent or 'human'} {request_id}")
		if e is None:
			return None
		if e["op"] != op or (tid and e["ticket"] != tid):
			raise TicketError(f"request_id {request_id} was already used for {e['op']} on {e['ticket']}: use a new id for each write")
		return {"already": True, "ticket": e["ticket"], "at": e["at"], "request_id": request_id}

	def _record_request(self, agent: str | None, request_id: str | None, op: str, tid: str) -> None:
		"""Caller holds the lock, and has just made the write."""
		if not request_id:
			return
		doc = self.backend.get_doc("requests")
		doc[f"{agent or 'human'} {request_id}"] = {"op": op, "ticket": tid, "at": _now()}
		for k in list(doc)[:max(0, len(doc) - REQUESTS_MAX)]:
			doc.pop(k)
		self.backend.put_doc("requests", doc)

	def _last_transition(self, tid: str) -> dict | None:
		"""The newest claim-changing event of tid (a note or heartbeat is not one)."""
		return next((e for e in self.backend.events_newest_first(ticket=tid) if e.get("ticket") == tid and e.get("event") in TRANSITIONS), None)

	def _repeat(self, tid: str, agent: str, op: str) -> dict | None:
		"""Caller holds the lock. The same agent repeating the transition it just made (a retry after a timeout that landed):
		{already, ticket, at} instead of "isn't claimed". Only when nobody holds tid now and its newest transition is that agent's `op`."""
		if tid in self._claims():
			return None
		e = self._last_transition(tid)
		if not (e and e.get("agent") == agent and e.get("event") == op):
			return None
		raw = self._fresh(tid)
		if op == "complete" and raw.get("status") not in ("review", "done"):
			return None
		if op == "release" and raw.get("status") == "doing":
			return None
		return {"already": True, "ticket": tid, "at": e["ts"]}

	def _already(self, seen: dict) -> dict:
		"""The reply to a repeated write: the ticket as it is, marked already (nothing was changed)."""
		return {**self.get(seen["ticket"]), "already": True, "first_at": seen["at"], **({"request_id": seen["request_id"]} if seen.get("request_id") else {})}

	def _creator(self, agent: str | None) -> tuple[str | None, bool]:
		"""(agent or None, strict): strict = an agent that is not a `kind: human` owner (schema refuses, proposal gate applies)."""
		agent = agent or None
		human = agent in {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		return agent, agent is not None and not human

	def _pick_prefix(self, tid: str | None, prefix: str | None) -> str | None:
		"""No prefix and no id: a schema with exactly one prefix uses it; several = refused listing them."""
		pf = (self.config["schema"] or {}).get("prefixes") or {}
		if tid is None and not prefix and pf:
			if len(pf) != 1:
				raise TicketError(f"give a prefix or an id: this board's prefixes are {', '.join(pf)} (board_info says what each means)")
			return next(iter(pf))
		return prefix

	@staticmethod
	def _schema_refusal(problems: list[str]) -> str:
		msg = "ticket refused by the board schema: " + "; ".join(problems)
		return (msg[:400] + ("…" if len(msg) > 400 else "")
		        + (" (meanings: board_info; if none fits, ask_human, do not guess a near prefix)" if any(x.startswith("prefix") for x in problems) else ""))

	def create_many(self, items: list, agent: str | None = None) -> dict:
		"""Create up to BATCH_MAX tickets in ONE locked, all-or-nothing step. Each item = what create() takes as data, plus optional
		`prefix` / `id`. `blocked_by` and `parent` may name existing ids or "#N" = the Nth item of this batch (1-based), so a plan's
		tickets can wait on each other before they have ids. Schema and proposal gate apply per item exactly as in create().
		Everything is validated before anything is written: any problem = one TicketError naming every one by item ("#2: ...").
		Returns {tickets, ids: {"#1": "ART-60", ...}, warnings?: {"#N": [...]}} (warnings as in create())."""
		agent, strict = self._creator(agent)
		if not isinstance(items, list) or not items:
			raise TicketError("tickets must be a non-empty list of ticket objects")
		if len(items) > BATCH_MAX:
			raise TicketError(f"{len(items)} tickets in one batch: at most {BATCH_MAX}; create the rest in another call (refer to these by their new ids)")
		def run():
			errs: list[str] = []
			def bad(i, e):
				msg = f"#{i}: {e}"
				if msg not in errs:
					errs.append(msg)
			# 1) ids: explicit ones first, then the next free numbers per prefix, skipping ids taken in this batch
			tids: list[str | None] = [None] * len(items)
			pres: list[str | None] = [None] * len(items)
			for i, it in enumerate(items):
				if not isinstance(it, dict):
					bad(i + 1, "ticket data must be an object")
					continue
				try:
					tid = it.get("id")
					if tid is not None:
						if not isinstance(tid, str):
							raise TicketError(f"invalid id {tid!r}")
						if self._exists(tid):
							raise TicketError(f"{tid} already exists")
						if tid in tids:
							raise TicketError(f"{tid} is given twice in this batch")
						tids[i] = tid
					else:
						pres[i] = self._pick_prefix(None, it.get("prefix"))
						if not pres[i]:
							raise TicketError("give an id or a prefix (e.g. BUG)")
				except TicketError as e:
					bad(i + 1, e)
			nxt: dict[str, int] = {}
			for i, pre in enumerate(pres):
				if pre is None or tids[i]:
					continue
				try:
					n = nxt.get(pre) or int(self.next_id(pre).rsplit("-", 1)[1])
				except TicketError as e:
					bad(i + 1, e)
					continue
				while f"{pre}-{n}" in tids:
					n += 1
				tids[i], nxt[pre] = f"{pre}-{n}", n + 1
			# 2) resolve "#N", clean and check each item against the board plus the rest of the batch
			def ref(x):
				if isinstance(x, str) and x.startswith("#"):
					k = int(x[1:]) if x[1:].isdigit() else 0
					if not 1 <= k <= len(items):
						raise TicketError(f"{x} is not an item of this batch (#1 to #{len(items)})")
					if not tids[k - 1]:
						raise TicketError(f"{x} has no id (see its own problem)")
					return tids[k - 1]
				return x
			datas: list[dict] = []
			for i, it in enumerate(items):
				d = {k: v for k, v in it.items() if k not in ("id", "prefix")} if isinstance(it, dict) else {}
				try:
					if isinstance(d.get("blocked_by"), list):
						d["blocked_by"] = [ref(x) for x in d["blocked_by"]]
					if "parent" in d:
						d["parent"] = ref(d["parent"])
				except TicketError as e:
					bad(i + 1, e)
				datas.append(d)
			known = {x for x in tids if x}
			graph = {tids[i]: d["blocked_by"] for i, d in enumerate(datas) if tids[i] and isinstance(d.get("blocked_by"), list)}
			ups = {tids[i]: d.get("parent") for i, d in enumerate(datas) if tids[i]}
			built, warns = [], {}
			proposed = agent if strict and self.config["agent_tickets"] == "propose" else ""
			for i, d in enumerate(datas):
				if not tids[i]:
					continue  # already reported
				problems = self._schema_problems(d, tids[i].split("-")[0], strict)
				if problems and strict:
					bad(i + 1, self._schema_refusal(problems))
				elif problems:
					warns[f"#{i + 1}"] = problems
				try:
					built.append(self._prepare(d, tids[i], proposed_by=proposed, batch=(known, graph, ups)))
				except TicketError as e:
					bad(i + 1, e)
			if errs:
				raise TicketError(self._batch_refusal(errs))
			# 3) write them all (undone if a write fails), then log
			done = []
			try:
				for t in built:
					self._write(t)
					done.append(t["id"])
			except OSError as e:  # a database connector's write is inside the lock's transaction: it rolls back on its own
				for x in done:
					if self._exists(x):
						self.backend.delete(x)
				raise TicketError(f"could not write the batch ({e}): nothing was created")
			for t in built:
				self._log("created", t["id"], agent, t["title"])
				if proposed:
					self._log("proposed", t["id"], proposed, t["title"])
			out = {"tickets": [self.get(x) for x in done], "ids": {f"#{i + 1}": x for i, x in enumerate(done)}}
			from . import knowledge  # lazy: knowledge imports store
			arch = knowledge.components(self)  # read once for the batch (CORE-93)
			nxt = self.next_milestone()
			for i, t in enumerate(out["tickets"]):
				if (w := ([_NO_REPORT.format(id=t["id"])] if t["status"] == "done" else []) + self.unroutable(t) + self.unmapped(t, arch) + self.no_milestone(t, nxt)):  # done = no summary, as in create() (CORE-83)
					warns.setdefault(f"#{i + 1}", []).extend(w)
			return {**out, "warnings": warns} if warns else out
		return self._locked(run)

	@staticmethod
	def _batch_refusal(errs: list[str], verb: str = "created") -> str:
		msg = f"batch refused, nothing was {verb} ({len(errs)} problem{'s' if len(errs) > 1 else ''}): " + " | ".join(errs)
		return msg[:2000] + ("…" if len(msg) > 2000 else "")

	def _schema_problems(self, data: dict, prefix: str | None, strict: bool) -> list[str]:
		sc = self.config["schema"]
		if not sc:
			return []
		out, pf = [], sc.get("prefixes") or {}
		if pf and prefix not in pf:
			out.append(f"prefix {prefix} is not one of {', '.join(pf)}")
		out += [f"{f} is required" for f in sc.get("required", []) if not data.get(f)]
		if sc.get("tags") is not None:
			bad = [x for x in data.get("tags") or [] if isinstance(x, str) and not x.startswith("agent:") and x.strip().lower() not in sc["tags"]]
			if bad:
				out.append(f"tag {', '.join(bad)} is not one of {', '.join(sc['tags']) or 'none'}")
		if strict and sc.get("body_template") and not (data.get("body") or "").strip():
			out.append("body is required (template: " + " / ".join(x for x in sc["body_template"].splitlines() if x.strip()) + ")")
		return out

	def _create(self, data: dict, tid: str | None = None, prefix: str | None = None, inherited: list[str] = (), inherited_caps: dict = {}, inherited_components: list[str] = (), proposed_by: str = "", agent: str | None = None) -> dict:
		if tid is None:
			if not prefix:
				raise TicketError("give an id or a prefix (e.g. BUG)")
			tid = self.next_id(prefix)
		if self._exists(tid):
			raise TicketError(f"{tid} already exists")
		t = self._prepare(data, tid, inherited, inherited_caps, inherited_components, proposed_by)
		self._write(t)
		self._log("created", tid, agent, t["title"])
		if proposed_by:
			self._log("proposed", tid, proposed_by, t["title"])
		return self.get(tid)

	def _prepare(self, data: dict, tid: str, inherited: list[str] = (), inherited_caps: dict = {}, inherited_components: list[str] = (), proposed_by: str = "", batch: tuple = None) -> dict:
		"""Validate `data` as new ticket `tid` and return the ticket dict, unwritten. batch = (ids, blocked_by graph, parents) of the
		new tickets of a create_many: they count as existing for blocked_by / parent and their edges join the loop checks."""
		clean = self._clean(data, partial=False)
		if clean.get("status") == "review":  # CORE-19: a new ticket never has a result, so it can't be waiting for review (create, create_many)
			raise TicketError(_REVIEW_NEEDS_RESULT.format(id=tid))
		known, graph, ups = batch or ((), {}, {})
		self._check_blockers(clean.get("blocked_by", []), list(inherited) + list(known))
		self._check_loop(tid, clean.get("blocked_by", []), graph)
		self._check_parent(tid, clean.get("parent"), ups)
		self._check_milestone(clean.get("milestone"), None)
		self._check_components(clean.get("components", []), inherited_components)
		self._check_caps(clean, inherited_caps)
		today = date.today().isoformat()
		t = {"id": tid}
		for k, (default, _) in FIELDS.items():
			t[k] = clean.get(k, default if not isinstance(default, list) else list(default))
		if t["owner"] is None:
			t["owner"] = self.config["default_owner"]
		t["created"] = t["updated"] = today
		if t["status"] == "done":
			t["done_at"] = _now()
		if t["waiting_on"]:
			t["asked_at"] = _now()
		t["proposed_by"] = proposed_by
		return t

	def update(self, tid: str, changes: dict, agent: str | None = None, expected_rev: int | None = None, by: str | None = None) -> dict:
		"""Change fields. `agent` = the worker making the change (MCP/CLI agents); None = a human (web, CLI).
		`expected_rev` = the rev the caller last saw: if the ticket was written since, raise Conflict instead of overwriting.
		`by` = who a human change is by (only recorded: the `done` event names agent, else by, else "human"). A move to done with no
		result comes back with `warnings` naming complete() (CORE-68: not refused, so a solo board keeps working)."""
		got = self._with_lease(self._locked(lambda: self._update(tid, changes, agent, expected_rev, by)), agent)
		return self._with_help(got, changed=set(changes) if isinstance(changes, dict) else set())

	def _update(self, tid: str, changes: dict, agent: str | None = None, expected_rev: int | None = None, by: str | None = None) -> dict:
		t, was, clean = self._prepare_update(tid, changes, agent, expected_rev, keepalive=True, by=by)
		return self._commit_update(t, was, clean, agent, by)

	def _prepare_update(self, tid: str, changes: dict, agent: str | None = None, expected_rev: int | None = None,
	                    batch: dict | None = None, keepalive: bool = False, by: str | None = None) -> tuple[dict, str, dict]:
		"""Every check update() makes, nothing written: (the changed ticket, its old status, the clean changes). batch = the other
		items of an update_many {"blocked_by": {id: ids}, "parent": {id: parent}, "status": {id: status}}: their new values count
		for the loop, parent and open-blocker checks (CORE-51). keepalive = renew the holder's lease (update(); a batch renews after writing)."""
		batch = batch or {"blocked_by": {}, "parent": {}, "status": {}}
		t = self._fresh(tid)
		if expected_rev is not None and expected_rev != t["rev"]:
			raise Conflict(f"{tid} changed since you loaded it (rev {t['rev']}, you had {expected_rev}): reload it and apply your change again")
		clean = self._clean(changes, partial=True)
		self._holder_only(tid, agent)
		if keepalive:
			self._keepalive(tid, agent)
		if "blocked_by" in clean:
			self._check_blockers(clean["blocked_by"], t.get("blocked_by", []))
			self._check_loop(tid, clean["blocked_by"], batch["blocked_by"])
		if "parent" in clean:
			self._check_parent(tid, clean["parent"], batch["parent"])
		if "components" in clean:
			self._check_components(clean["components"], t.get("components", []))
		if "milestone" in clean:
			self._check_milestone(clean["milestone"], t.get("milestone"))
		if agent and self.profile_of(agent) and clean.get("status") in ("doing", "done", "review") and clean["status"] != t.get("status"):
			raise TicketError(f"a worker can't set status {clean['status']}: use claim_ticket / complete / ask_human")
		who = access.current()
		if who is not None and clean.get("status") and clean["status"] != t.get("status"):  # signed in: review is a person's decision
			res = t.get("result") or {}
			if t.get("status") == "review" and clean["status"] != "done" and not who.is_admin:
				raise access.Denied(f"{tid} waits for review: approve or reject it (moving it out of review another way needs an admin of this board)")
			if clean["status"] == "done" and (t.get("status") == "review" or (res.get("summary") and not res.get("approved_by"))):
				# done with work nobody approved yet = an approval, whatever the status was (review -> todo -> done included)
				if by and self.profile_of(str(by).strip()):
					raise TicketError(f"moving {tid} to done approves its result, a human action, and {str(by).strip()!r} is a worker: tell the human (ask_human) or add_note")
				_not_own(tid, res, "approve")
		self._check_caps(clean, t)
		if clean.get("status") == "review" and t.get("status") != "review" and not (t.get("result") or {}).get("summary"):
			raise TicketError(_REVIEW_NEEDS_RESULT.format(id=tid))  # CORE-19: about the data, not the caller (Undo of Approve keeps its result)
		if clean.get("status") == "doing" and t.get("status") != "doing":
			if t.get("proposed_by"):
				raise TicketError(f"{tid} is a proposal by {t['proposed_by']}: accept it first")
			open_b = [b for b in clean.get("blocked_by", t.get("blocked_by", []))
			          if self._exists(b) and batch["status"].get(b, self._fresh(b).get("status")) != "done"]
			if open_b:
				raise TicketError(f"{tid} is blocked by {', '.join(open_b)} (still open): finish or unlink it first")
		was = t.get("status")
		if "waiting_on" in clean:  # by hand: age starts now, no asked_by (only ask() names an agent); cleared with the question
			if not clean["waiting_on"]:
				t["asked_at"] = t["asked_by"] = ""
			elif not t.get("asked_at"):
				t["asked_at"] = _now()
		t.update(clean)
		if t["status"] != was:
			t["done_at"] = _now() if t["status"] == "done" else ""
			if t["status"] != "done" and t.get("result"):  # leaving done (Undo of an approval, a reopen): nobody has approved this any more
				t["result"] = {k: v for k, v in t["result"].items() if k not in ("approved_by", "approved_at")}
			if t["status"] not in ("done", "review") and (t.get("result") or {}).get("by") == PARTS_BY:
				t.pop("result")  # UI-101: Undo of a close / reopen of a parent: the generated parts summary is made again on the next close
			if t["status"] == "done" and not (t.get("result") or {}).get("summary") and (res := self._parts_result(tid, {tid})):
				t["result"] = res  # UI-101: a parent closed by hand once all its parts are done says so (no "finished without a summary")
		t["updated"] = date.today().isoformat()
		return t, was, clean

	def _commit_update(self, t: dict, was: str, clean: dict, agent: str | None = None, by: str | None = None, write: bool = True) -> dict:
		"""The side effects of an update _prepare_update checked: drop the claim of a ticket moved off doing by hand, forget the
		branches of one moved to todo, write, log done. Returns update()'s reply (with its warnings)."""
		if clean.get("status", "doing") != "doing":  # moved off doing by hand: the claim ends with it
			self._drop_claim(t["id"], f"status set to {clean['status']}")
		if clean.get("status") == "todo" and (act := [b["sha"] for b in self._board().get(t["id"], {}).get("branches", []) if b["active"]]):
			self._ignore_branches(t["id"], act)  # "it isn't being worked on": the branch that made it read as doing stops counting
		if write:
			self._write(t)
		if t["status"] == "done" and was != "done":  # by hand; an agent's complete() logs its own event
			self._log("done", t["id"], agent or (str(by).strip() if by and str(by).strip() else "human"))  # who moved it (CORE-68)
			self._roll_up(t["id"])
			if not (t.get("result") or {}).get("summary"):
				return {**self.get(t["id"]), "warnings": [_NO_REPORT.format(id=t["id"])]}
		got = self.get(t["id"])
		w = self.unroutable(got) + self.unmapped(got) + (self._touch_warnings(t) if "touches" in clean else [])
		return {**got, "warnings": w} if w else got

	def _touch_warnings(self, t: dict) -> list[str]:
		"""AI-104: touches set on a claimed ticket (the holder adopting files mid-work) are not checked against the claims already
		live, so say which of them overlap (a warning, not a refusal, and not counted in CORE-91's `overlaps`: nothing was refused),
		worded by branch (CORE-80: apart = a merge conflict later), and which entries are folders or globs (they hold back every ticket
		touching a file under them). Reads the claims and the stored tickets only (CORE-85: no board derive under the lock), so a claim
		on a branch known only from branch evidence (no branch= at claim) reads as same-branch here: the stricter wording."""
		claims = self._claims()
		if not (mine := claims.get(t["id"])) or not t.get("touches"):
			return []
		out = []
		for o in self._overlaps(t, {k: c for k, c in claims.items() if k != t["id"]}, self._raw(), mine.get("branch")):
			files = ", ".join(o["files"])
			out.append(f"{o['id']} ({o['agent']} on branch {o['branch']}) also touches {files}: expect a merge conflict there" if o["apart"] else
			           f"{o['id']} (held by {o['agent']}) also touches {files}: add_note to coordinate before you edit it, or narrow your touches")
		base = self.backend.project_root()
		for x in t["touches"]:
			if any(c in x for c in "*?[") or x.endswith("/") or (base is not None and _is_dir(base, x)):
				out.append(f"{x} is a folder or glob: while {t['id']} is held, claim_next holds back every ticket touching a file under it; "
				           "name the files your plan edits if you can")
		return out

	def update_many(self, items: list, agent: str | None = None, by: str | None = None) -> dict:
		"""Change several tickets in ONE locked, all-or-nothing step (re-prioritise, retag, set milestone / parent / components on a
		selection). items = [{"id", "changes", "expected_rev"?}]. Every item gets update()'s checks (fields, holder rule, worker
		guardrails, blockers, loops, expected_rev) with the batch's other new blocked_by / parent / status counted; any problem refuses
		the whole batch naming each one ("#3 UI-12: ..."), nothing written. A Conflict (expected_rev) anywhere = Conflict (REST 409).
		Returns {"tickets": [the updated tickets, in item order], "warnings"?: ["#N ID: ..."] (update()'s: no summary, unroutable)}
		(with lease info for an agent holding them, as update()). by = who a human change is by, as update()."""
		if not isinstance(items, list) or not items:
			raise TicketError("tickets must be a non-empty list of {id, changes} objects")
		if len(items) > UPDATE_MAX:
			raise TicketError(f"{len(items)} tickets in one batch: at most {UPDATE_MAX}; send the rest in another call")
		keys = {"id", "changes", "expected_rev"}

		def run():
			errs, conflict, seen = [], False, set()
			batch = {"blocked_by": {}, "parent": {}, "status": {}}
			for it in items:  # the batch's own new edges and statuses, for the checks below
				if isinstance(it, dict) and isinstance(it.get("id"), str) and isinstance(it.get("changes"), dict):
					for k in batch:
						if k in it["changes"]:
							batch[k][it["id"]] = it["changes"][k]
			batch["blocked_by"] = {k: v for k, v in batch["blocked_by"].items() if isinstance(v, list)}
			planned = []
			for i, it in enumerate(items, 1):
				tid = it.get("id") if isinstance(it, dict) else None
				try:
					if not isinstance(it, dict) or not isinstance(tid, str):
						raise TicketError("each item must be an object {id, changes}")
					if set(it) - keys:
						raise TicketError(f"unknown key(s) {', '.join(sorted(set(it) - keys))}: an item is {{id, changes, expected_rev?}}")
					if tid in seen:
						raise TicketError(f"{tid} is given twice in this batch: put its changes in one item")
					seen.add(tid)
					rev = it.get("expected_rev")
					if rev is not None and (isinstance(rev, bool) or not isinstance(rev, int)):
						raise TicketError("expected_rev must be the ticket's rev (a number)")
					planned.append(self._prepare_update(tid, it.get("changes"), agent, rev, batch, by=by))
				except TicketError as e:
					conflict |= isinstance(e, Conflict)
					errs.append(f"#{i}{' ' + tid if isinstance(tid, str) else ''}: {e}")
			if errs:
				msg = self._batch_refusal(errs, "changed")
				raise Conflict(msg) if conflict else TicketError(msg)
			backup = {t["id"]: self._fresh(t["id"]) for t, _, _ in planned}  # as stored: put back as is on a failed write
			done = []
			try:
				for t, _, _ in planned:
					self._write(t)
					done.append(t["id"])
			except OSError as e:  # a database connector's write is inside the lock's transaction: it rolls back on its own
				for x in done:
					self.backend.write(backup[x])
				raise TicketError(f"could not write the batch ({e}): nothing was changed")
			out, warns = [], []
			for i, (t, was, clean) in enumerate(planned, 1):
				got = self._commit_update(t, was, clean, agent, by, write=False)
				self._keepalive(t["id"], agent)
				warns += [f"#{i} {t['id']}: {w}" for w in got.get("warnings", [])]
				out.append(self._with_lease(got, agent))
			return {"tickets": out, **({"warnings": warns} if warns else {})}
		return self._locked(run)

	def _holder_only(self, tid: str, agent: str | None) -> None:
		"""An agent that is not the live holder of tid may not change, split or delete it. agent None = a human: unchanged."""
		held = self._live_claims().get(tid) if agent else None
		if held and held["agent"] != agent:
			raise TicketError(f"{tid} is claimed by {held['agent']}; only the holder can change it "
			                  "(use add_note to leave a note / ask the holder / wait for the lease to expire)")
		who = access.current()
		if held and who is not None and held.get("principal") != who.name and not who.is_admin:  # the holder's name, another person
			raise TicketError(f"{tid} is claimed by {agent} for {held.get('principal') or 'someone else'}; only they or an admin of this board can act on that claim")

	def _human_only(self, action: str, by: str) -> None:
		"""Worker guardrail (accident prevention, not security): a name that resolves to a configured profile (backend-1) may not
		answer / reject / accept. Boards without profiles, and names matching no profile (claude, omri, human), are unrestricted."""
		if self.profile_of(by.strip()):
			raise TicketError(f"{action} is a human action, and {by.strip()!r} is a worker: tell the human (ask_human) or add_note")

	def split(self, tid: str, titles: list[str] | None = None, sequential: bool = False, by: str | None = None,
	          parts: list[dict] | None = None, claim: int | None = None, principal: str | None = None, branch: str | None = None,
	          session: str | None = None) -> dict:
		"""Break a ticket that is too big into parts (same prefix, next free ids, parent = tid; pillar, owner, priority, tags, touches,
		docs, guidelines, components, skills, mcp, milestone copied unless the part sets its own; every part inherits the parent's blocked_by;
		sequential = each also waits on the one before), and the parent now waits on all of them (a doing parent goes back to todo,
		its claim dropped). titles = the short form, one part per title (body "Split from X."). parts = [{title, done_when, touches,
		body, components, blocked_by, ...}] (CORE-50): each part is what create() takes, minus id / prefix / parent / status; its
		blocked_by may name existing ids or "#N" = the Nth part; validated like create_many items, all or nothing ("#2: ...").
		claim = k: `by` (a worker) claims part #k in the same call (checked before anything is written: it must have no open
		blocker and no human owner; branch as in claim). Returns {"parent", "children", "claimed"?: what claim() returns, "claim_error"?}."""
		if parts is not None and titles:
			raise TicketError("give titles (the short form) or parts, not both")
		if claim is not None:
			if not (isinstance(by, str) and by):
				raise TicketError("claim=k needs by / agent: the worker that takes part #k")
			if isinstance(claim, bool) or not isinstance(claim, int):
				raise TicketError(f"claim must be a part number (1-based), not {claim!r}")
			self.worker_profile(by)  # a name matching no profile is refused before anything is written, as claim() would
			humans = [o["name"] for o in self.config["owners"] if o.get("kind") == "human"]
			if principal and principal not in humans and access.current() is None:  # signed in: the person is the principal
				raise TicketError(f"principal {principal!r} is not a human owner on this board: {', '.join(humans) or 'no human owners configured'}")

		def run():
			parent = self.get(tid)
			self._holder_only(tid, by)
			if parent["status"] == "done":
				raise TicketError(f"{tid} is already done: split a ticket that is still open")
			open_kids = [k for k in parent["children"] if self.get(k)["status"] != "done"]
			if open_kids:
				raise TicketError(f"{tid} is already split into {', '.join(open_kids)}: work those, or split one of them")
			if parts is None:
				if not (isinstance(titles, list) and all(isinstance(x, str) for x in titles)):
					raise TicketError("titles must be a list of strings, one per part")
				items = [{"title": x.strip(), "body": f"Split from {tid}."} for x in titles if x.strip()]
			elif not isinstance(parts, list):
				raise TicketError("parts must be a list of objects: [{title, done_when, touches, body, components, blocked_by: [\"#1\"]}]")
			else:
				items = parts
			if len(items) < 2:
				raise TicketError("split needs at least 2 parts: give 2 or more non-empty titles (for one part, just edit the ticket)")
			if len(items) > BATCH_MAX:
				raise TicketError(f"{len(items)} parts: at most {BATCH_MAX}")
			if claim is not None and not 1 <= claim <= len(items):
				raise TicketError(f"claim={claim} is not a part of this split (1 to {len(items)})")
			prefix = tid.split("-")[0]
			first = int(self.next_id(prefix).rsplit("-", 1)[1])
			ids = [f"{prefix}-{first + i}" for i in range(len(items))]
			keep = {k: parent[k] for k in ("pillar", "owner", "priority", "tags", "touches", "docs", "guidelines", "components", "skills", "mcp", "milestone") if k in parent}
			errs: list[str] = []
			def bad(i, e):
				errs.append(f"#{i}: {e}")
			def ref(x):
				if isinstance(x, str) and x.startswith("#"):
					k = int(x[1:]) if x[1:].isdigit() else 0
					if not 1 <= k <= len(items):
						raise TicketError(f"{x} is not a part of this split (#1 to #{len(items)})")
					return ids[k - 1]
				return x
			datas: list[dict | None] = []
			for i, it in enumerate(items):
				try:
					if not isinstance(it, dict):
						raise TicketError("a part must be an object {title, ...}")
					fixed = sorted(set(it) & {"id", "prefix", "parent", "status"})
					if fixed:
						raise TicketError(f"a part can't set {', '.join(fixed)}: ids come next free with {prefix}, the parent is {tid}, a part starts as todo")
					own = it.get("blocked_by", [])
					if not isinstance(own, list):
						raise TicketError("blocked_by must be a list of ids or \"#N\" (the Nth part)")
					own = [ref(x) for x in own]
					d = {**keep, "body": f"Split from {tid}.", **it, "parent": tid,
					     "blocked_by": list(dict.fromkeys(list(parent["blocked_by"]) + own + ([ids[i - 1]] if sequential and i else [])))}
					datas.append(d)
				except TicketError as e:
					bad(i + 1, e)
					datas.append(None)
			graph = {ids[i]: d["blocked_by"] for i, d in enumerate(datas) if d}
			ups = {x: tid for x in ids}
			built = []
			for i, d in enumerate(datas):
				if d is None:
					continue
				try:
					built.append(self._prepare(d, ids[i], inherited=parent["blocked_by"], inherited_caps=parent,
					                           inherited_components=parent.get("components", []), batch=(set(ids), graph, ups)))
				except TicketError as e:
					bad(i + 1, e)
			if claim is not None and not errs:  # the part to claim must be claimable once the split is written: say so now, not after
				t = built[claim - 1]
				humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
				board = self._board()
				waits = [b for b in t["blocked_by"] if b in ids or (b in board and board[b]["status"] != "done")]
				if waits:
					bad(claim, f"claim={claim} refused: that part waits on {', '.join(waits)}; claim a part with no open blocker")
				elif t["owner"] in humans:
					bad(claim, f"claim={claim} refused: that part is owned by {t['owner']} (a human)")
				elif (gate := self._gate_refusal(t, by)):
					bad(claim, f"claim={claim} refused: {ids[claim - 1]} {gate}")
			if errs:
				if parts is None and len(errs) == 1:
					raise TicketError(errs[0].split(": ", 1)[1])  # the short form keeps its old one-problem messages
				errs.sort(key=lambda e: int(e[1:].split(":", 1)[0]))  # by part number
				raise TicketError(self._batch_refusal(errs, "split"))
			done = []
			try:
				for t in built:
					self._write(t)
					done.append(t["id"])
			except OSError as e:
				for x in done:  # a database connector's write is inside the lock's transaction: it rolls back on its own
					if self._exists(x):
						self.backend.delete(x)
				raise TicketError(f"could not write the parts ({e}): nothing was split")
			for t in built:
				self._log("created", t["id"], None, t["title"])
			changes = {"blocked_by": list(parent["blocked_by"]) + ids}
			if parent["status"] == "doing":
				changes["status"] = "todo"  # update() drops the claim; a doing ticket can't have open blockers
			self.update(tid, changes)
			self._log("split", tid, by, ", ".join(ids))
			out = {"parent": self.get(tid), "children": [self.get(i) for i in ids]}
			if claim is not None:
				try:
					out["claimed"] = self.claim(by, tid=ids[claim - 1], principal=principal, branch=branch, session=session)
				except TicketError as e:  # e.g. its touches overlap another live claim: the split stands
					out["claim_error"] = f"split done, but {ids[claim - 1]} could not be claimed: {e}"
			return out
		return self._locked(run)

	def delete(self, tid: str, agent: str | None = None, reason: str = "", proposal_only: bool = False) -> dict:
		"""Remove a ticket, its claim and attachments. Returns it plus `referenced_by`: tickets still pointing at it. `reason` (a
		human rejecting a proposal) goes into the log. Rejecting a proposal is deleting it. proposal_only = refuse unless the ticket
		is a proposal, read under the lock (a board member rejecting one, with sign-in on; deleting any other ticket is an admin's)."""
		return self._locked(lambda: self._delete(tid, agent, reason, proposal_only))

	def accept(self, tid: str, by: str) -> dict:
		"""A human accepts an agent's proposal: proposed_by is cleared (the ticket is ready as usual), note "Accepted by X", logs `accepted`."""
		if not (isinstance(by, str) and by.strip()):
			raise TicketError("accept needs `by`: who is accepting")
		self._human_only("accept", by)
		def run():
			raw = self._fresh(tid)
			if not raw.get("proposed_by"):
				raise TicketError(f"{tid} isn't a proposal (nothing to accept)")
			if raw["proposed_by"] == by.strip():
				raise TicketError(f"{by.strip()} proposed {tid} and can't accept it: someone else decides")
			if (who := access.current()) is not None:
				ev = next((e for e in self.activity(tid, 2000) if e.get("event") == "proposed"), {})
				if ev.get("principal") == who.name:
					raise TicketError(f"your agent proposed {tid} ({raw['proposed_by']}), so you can't accept it: someone else decides")
			who, raw["proposed_by"], raw["updated"] = raw["proposed_by"], "", date.today().isoformat()
			_append_note(raw, by.strip(), f"Accepted by {by.strip()}", kind="accepted", pinned=True)
			self._write(raw)
			self._log("accepted", tid, by.strip(), f"proposed by {who}")
		self._locked(run)
		return self.get(tid)

	def _delete(self, tid: str, agent: str | None = None, reason: str = "", proposal_only: bool = False) -> dict:
		t = self._fresh(tid)
		if proposal_only and not (t.get("proposed_by") and reason.strip()):
			raise access.Denied(f"{tid} is not a proposal (or no reason was given): deleting a ticket needs an admin of this board; "
			                    "to drop a proposal, send the reason you reject it")
		self._holder_only(tid, agent)
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		if agent and self.profile_of(agent) and t.get("owner") in humans:
			raise TicketError(f"{tid} is owned by {t['owner']} (a human): a worker can't delete it; add_note or ask_human")
		refs = [x["id"] for x in self._raw().values() if tid in x.get("blocked_by", []) or x.get("parent") == tid]
		self.backend.delete(tid)  # and its attachments
		self._drop_claim(tid, "ticket deleted")
		self._log("deleted", tid, agent, t["title"] + (f" (rejected: {reason.strip()})" if reason.strip() else ""))
		return {**t, "referenced_by": refs}  # still list it in blocked_by / parent: not edited, now dangling

	# ---------- claims: which agent is working what, right now ----------
	# Runtime state, not ticket content (files: <tickets>/.unblockd/, git-ignored), so heartbeats never show up as changes in the project repo.
	def _rt(self) -> Path:  # files boards: the runtime folder, created on first use
		return self.backend.runtime()

	def writable(self) -> None:
		"""Refuse every write to an archived board (CORE-170). The choke point is _locked, which every write takes; the few writes
		that don't (knowledge.attach / detach) call this first. Reads never take the lock except to expire claims, which an
		archived board skips (_live_claims)."""
		if self.archived:
			raise TicketError(self.archived)

	def _locked(self, fn):
		"""Run fn under the board lock so two agents can't claim the same ticket. Re-entrant: claim()
		holds it while next_ready() may expire stale claims, which needs it too."""
		self.writable()
		if getattr(self, "_held", False):
			return fn()
		q = _QUEUE.setdefault(self._key, threading.RLock())
		if not q.acquire(timeout=getattr(self.backend, "busy_s", 10)):  # as long as the connector's own lock waits
			raise TicketError("another claim is in progress; try again")
		try:
			with self.backend.lock(lambda p: type(self)._steal(p)):  # looked up per call, so a test can replace Store._steal
				self._held = True
				try:
					out = fn()
				finally:
					self._held = False
		finally:
			q.release()
		self._prune_history()  # after the lock is released: a long delete never holds the board
		return out

	_steal = staticmethod(steal_stale)  # files boards: remove a stale lock file (see files.steal_stale)

	def _claims(self) -> dict:
		return self.backend.claims()

	def _save_claims(self, claims: dict) -> None:
		self.backend.save_claims(claims)

	def _log(self, event: str, tid: str | None, agent: str | None, note: str = "", principal: str | None = None, **extra) -> None:
		line = {"ts": _now(), "event": event, "ticket": tid, "agent": agent, "note": note[:500]}
		if not principal and (who := access.current()) is not None:
			principal = who.name  # signed in: every event says which person it came from
		if principal:
			line["principal"] = principal
		line.update({k: v for k, v in extra.items() if v is not None})  # release outcome, complete worked_minutes (AI-40); config changes {key: {before, after}}
		self.backend.append_event(line, self._locked, ACTIVITY_MAX)
		if not getattr(self, "_held", False):
			self._prune_history()

	def _prune_history(self) -> None:
		"""History cleanup (CORE-37): on a connector with prune_events (SQL, MongoDB; files keep the 5 MB rotation), delete the
		events older than config history_days, at most once a UTC day per board. Runs after a write, outside the lock (from _log,
		or when _locked releases), so every front door cleans (CLI / MCP boards with no web server too); cost when not due = one dict
		lookup, once a day per process = one runtime doc read (`history`: {pruned, deleted, before}), so short CLI processes don't
		all delete. Deletes a prefix by time only, never the event counter: notify's events_after cursor and newer events stay.
		A failure never fails the write that triggered it (it is already done): one line on stderr, tried again the next day."""
		days, prune = self.config.get("history_days"), getattr(self.backend, "prune_events", None)
		if not days or prune is None:
			return
		key, today = self.backend.key, _now()[:10]
		if _PRUNED.get(key) == today:
			return
		_PRUNED[key] = today
		try:
			if self.backend.get_doc("history").get("pruned") == today:
				return
			before = _iso(time.time() - days * 86400)
			n = prune(before)
			self.backend.put_doc("history", {"pruned": today, "deleted": n, "before": before})
		except Exception as e:  # noqa: BLE001 - housekeeping: the write that triggered it already succeeded
			print(f"unblockd: history cleanup of {key} failed: {e}", file=sys.stderr)

	def _live_claims(self) -> dict:
		"""Claims with a recent heartbeat. Expired ones are released here (ticket back to todo)."""
		claims = self._claims()
		if not claims:
			return {}
		now = time.time()
		dead = [tid for tid, c in claims.items() if now > self._expires(c)]
		if dead and self.archived:  # read-only: an expired claim is not listed, and nothing is written
			claims = {tid: c for tid, c in claims.items() if tid not in dead}
		elif dead:
			def sweep():
				cur = self._claims()
				for tid in dead:
					c = cur.pop(tid, None)
					if c is None:
						continue
					t = self.backend.read(tid)
					mins = _fmt_min(self.lease_minutes(c.get("profile")))
					last = " ".join((c.get("note") or "").split())  # AI-22: what the silent worker last said it was doing, for the next one
					said = f"; its last heartbeat said: {last}" if last else ""
					if t is not None:
						if t.get("status") == "doing":
							t["status"] = "todo"
							t["updated"] = date.today().isoformat()
							_append_note(t, c["agent"], f"claim by {c['agent']} expired (no heartbeat for {mins} min){said}", strict=False, kind="expired")
							self._write(t)
					self._log("expired", tid, c["agent"], f"no heartbeat for {mins} min; back to todo{said}")
				self._save_claims(cur)
			self._locked(sweep)
			claims = self._claims()
		return {tid: {**c, "age_s": int(now - _ts(c["claimed_at"])), "quiet_s": int(now - _ts(c["heartbeat_at"]))}
		        for tid, c in claims.items()}

	def lease_minutes(self, profile: str | None) -> float:
		"""The lease of a claim by a worker of `profile`: agents[].lease_minutes, else the board's lease_minutes (AI-58)."""
		ag = next((a for a in self.config["agents"] if a["name"] == profile), None) if profile else None
		return (ag or {}).get("lease_minutes") or self.config["lease_minutes"]

	def _expires(self, c: dict) -> float:
		"""When claim c expires: its last heartbeat + its profile's lease, or the `until` a heartbeat promised, whichever is later."""
		end = _ts(c["heartbeat_at"]) + float(self.lease_minutes(c.get("profile"))) * 60
		return max(end, _ts(c["until"])) if c.get("until") else end

	def _drop_claim(self, tid: str, why: str) -> None:
		claims = self._claims()
		if tid in claims:
			def drop():
				cur = self._claims()
				c = cur.pop(tid, None)
				if c:
					self._save_claims(cur)
					self._log("dropped", tid, c["agent"], why)
			self._locked(drop)

	@staticmethod
	def _on_branch(t: dict) -> list[dict]:
		"""The active branches that make a todo ticket read as doing (none when it is doing for another reason)."""
		return [b for b in t.get("branches", []) if b["active"]] if t.get("status") == "todo" and t["effective_status"] == "doing" else []

	def _gated(self, t: dict) -> bool:
		"""claim_gate "tag:<tag>" is on and t lacks the tag: claim_next and work_plan pass it by (CORE-90). Off = never gated."""
		g = self.config.get("claim_gate")
		return bool(g) and g[4:] not in t.get("tags", [])

	def _gate_refusal(self, t: dict, agent: str | None) -> str | None:
		"""claim_gate refusal for a worker claiming t by id (CORE-90): worker = a name that resolves to a profile (profile_of, the
		_human_only rule); a person (no profile match) is never refused. None = may claim, else "isn't marked <tag>: ask a person ..."."""
		if not (self._gated(t) and agent and self.profile_of(agent)):
			return None
		tag = self.config["claim_gate"][4:]
		return f"isn't marked {tag}: ask a person to tag it {tag}"

	def gated(self) -> dict | None:
		"""Ready tickets claim_next would hand out but for the claim_gate tag (not human-owned): {claim_gate, tag, count, ids},
		or None when the gate is off or none wait (Needs you shows the count: the person tags the ones agents may start)."""
		g = self.config.get("claim_gate")
		if not g:
			return None
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		ids = [t["id"] for t in self._board().values() if t["effective_status"] == "todo" and t.get("owner") not in humans and self._gated(t)]
		return {"claim_gate": g, "tag": g[4:], "count": len(ids), "ids": ids} if ids else None

	def _claimable(self, t: dict, live: dict, by_id: dict, profile: str | None = None, explicit: bool = False, branch: str | None = None) -> bool:
		"""explicit = claimed by id: a ticket that reads as doing only because of a branch may be taken that way (to continue
		that branch's work), and so may an orphaned one (doing, nobody holds it: CORE-79); claim_next never hands either out,
		so two clones don't do the same work and a ticket a person moved to doing by hand is not grabbed.
		branch = where the claimer works (CORE-80): touches overlapping a live claim on ANOTHER known branch do not refuse (they
		only meet at merge: _overlaps reports them as a warning); same branch, or either side unknown, refuses as before."""
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		if (t["effective_status"] != "todo" and not (explicit and (self._on_branch(t) or self._orphaned(t, live)))) or t.get("owner") in humans or t["id"] in live or self._lacks(t, profile):
			return False
		return not any(not o["apart"] for o in self._overlaps(t, live, by_id, branch))

	def _where(self, tid: str, c: dict, by_id: dict) -> str | None:
		"""The branch a live claim works on: the one it named, else the one active branch the board links to its ticket (branch evidence)."""
		if c.get("branch"):
			return c["branch"]
		act = [b["name"] for b in by_id.get(tid, {}).get("branches", []) if b.get("active")]
		return act[0] if len(act) == 1 else None

	def _overlaps(self, t: dict, live: dict, by_id: dict, branch: str | None = None) -> list[dict]:
		"""Live claims whose touches overlap t's: [{id, agent, files: t's touches it meets, branch, apart}]. apart = both sides name a
		branch and they differ (two worktrees: the edits only meet at merge, CORE-80)."""
		mine, out = t.get("touches", []), []
		if not mine:
			return out
		for other, c in live.items():
			theirs = by_id.get(other, {}).get("touches", [])
			files = [a for a in mine if any(_overlap(a, b) for b in theirs)]
			if files:
				where = self._where(other, c, by_id)
				out.append({"id": other, "agent": c["agent"], "files": files, "branch": where, "apart": bool(branch and where and branch != where)})
		return out

	def _overlap_only(self, t: dict, live: dict, by_id: dict, profile: str | None, branch: str | None) -> list[dict]:
		"""The live claims refusing t when its touches are the ONLY reason it can't be claimed (CORE-91), else []."""
		hits = [o for o in self._overlaps(t, live, by_id, branch) if not o["apart"]]
		return hits if hits and self._claimable({**t, "touches": []}, live, by_id, profile, branch=branch) else []

	def _count_overlaps(self, refused: list[tuple[dict, list[dict]]]) -> None:
		"""Caller holds the lock. Count claims refused for overlapping touches in the runtime doc `overlaps` (get_doc / put_doc, like
		prs.json): one row per (ticket, holder ticket) = {ticket, holder, agent, files, count, first, last}; a repeat bumps count and
		last and moves the row to the end, past OVERLAPS_MAX the least recently refused go. No activity event: a worker retrying a
		conflict would flood the 5 MB log and the webhook with telemetry. Why: measure how often file-level touches block a claim."""
		if not refused:
			return
		doc, now = self.backend.get_doc("overlaps"), _now()
		for t, hits in refused:
			for o in hits:
				e = doc.pop(f"{t['id']} {o['id']}", None) or {"ticket": t["id"], "holder": o["id"], "count": 0, "first": now}
				e.update(agent=o["agent"], files=o["files"], count=e["count"] + 1, last=now)
				doc[f"{t['id']} {o['id']}"] = e
		for k in list(doc)[:max(0, len(doc) - OVERLAPS_MAX)]:
			doc.pop(k)
		self.backend.put_doc("overlaps", doc)

	def overlaps(self, reset: bool = False, limit: int = 20) -> dict:
		"""Claims refused for overlapping touches (CORE-91): {pairs: the top `limit` (ticket, holder) rows by count, then latest,
		pairs_total, refusals (sum of counts), since (first refusal kept)}. reset=True empties the doc (under the lock) and answers
		what it held. CLI `overlaps [--reset]`, REST GET overlaps / DELETE overlaps, Remote.overlaps."""
		def read():
			doc = self.backend.get_doc("overlaps")
			if reset and doc:
				self.backend.put_doc("overlaps", {})
			return doc
		doc = self._locked(read) if reset else self.backend.get_doc("overlaps")
		rows = sorted(doc.values(), key=lambda e: (e["count"], e["last"]), reverse=True)
		return {"pairs": rows[:max(0, int(limit))], "pairs_total": len(rows), "refusals": sum(e["count"] for e in rows),
		        "since": min((e["first"] for e in rows), default=None), **({"reset": True} if reset else {})}

	@staticmethod
	def _orphaned(t: dict, live: dict) -> bool:
		"""doing with no live claim (claim expired before the sweep could reset it, claims.json lost, or moved by hand) and nothing else holding it back."""
		return t.get("status") == "doing" and t["id"] not in live and not (t.get("open_blockers") or t.get("waiting_on") or t.get("proposed_by"))

	@staticmethod
	def _lacks(t: dict, profile: str | None) -> list[str]:
		"""Tools this ticket needs that a worker of `profile` reported missing (none = it may take it)."""
		return [n["tool"] for n in t.get("needs", []) if n.get("profile") == profile]

	def _unclaimable(self, t: dict, live: dict, by_id: dict, profile: str | None = None, branch: str | None = None,
	                 agent: str | None = None) -> str:
		"""Why _claimable (or, for a worker `agent`, the claim_gate) said no, in words."""
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		if (lack := self._lacks(t, profile)):
			return f"a worker of this profile has no {', '.join(lack)} (see needs): a human gives the profile the tool, then clears needs"
		if t.get("proposed_by"):
			return f"it's a proposal by {t['proposed_by']} that a human has not accepted"
		if t.get("waiting_on"):
			return f"it's waiting on a human's answer ({t['waiting_on'][:80]})"
		if t["open_blockers"]:
			return "it's blocked by " + ", ".join(b["id"] if isinstance(b, dict) else b for b in t["open_blockers"])
		if (br := self._on_branch(t)):
			return f"branch {br[0]['name']} already has work for it (last commit {br[0]['at']}): claim it by id to continue that branch"
		if t["effective_status"] != "todo":
			return f"it's {t['effective_status']}"
		if t.get("owner") in humans:
			return f"it's owned by {t['owner']} (a human)"
		for o in self._overlaps(t, live, by_id, branch):
			if not o["apart"]:
				return (f"its touches overlap {o['id']}, claimed by {o['agent']}" + (f" on branch {o['branch']}" if o["branch"] else "")
				        + f" ({', '.join(o['files'])}; that claim runs until {_iso(self._expires(live[o['id']]))} unless it heartbeats: wait_s=<seconds> waits for it)"
				        + ("" if branch else ": if you work in your own git worktree, claim with branch=<your branch> (an overlap on another branch is only a warning)"))
		if (gate := self._gate_refusal(t, agent)):
			return f"it {gate}"
		return "it isn't ready"

	def worker_profile(self, agent: str) -> str | None:
		"""profile_of, but on a board with profiles a name matching none is refused (what claim and the MCP next_ready both want)."""
		profile = self.profile_of(agent)
		profiles = [a["name"] for a in self.config["agents"]]
		if profiles and profile is None:
			raise TicketError(f"worker {agent!r} matches no agent profile, so its tickets can't be routed: name workers <profile>-N "
			                  f"(profiles: {', '.join(profiles)}; e.g. {profiles[0]}-1)")  # no "pass profile=": claim_ticket / next_ready have none (API-21)
		return profile

	def claim(self, agent: str, tid: str | None = None, profile: str | None = None, note: str = "", principal: str | None = None,
	          branch: str | None = None, wait_s: float = 0, session: str | None = None) -> dict | None:
		"""See _claim. wait_s (<= WAIT_MAX, with tid only) = when tid is refused only because its touches overlap another live claim,
		look again every WAIT_POLL_S until that claim ends or the time is up (then the refusal, which names the holder and its expiry)."""
		wait_s, start = _wait_s(wait_s) if tid else 0, time.time()
		while True:
			try:
				return self._claim(agent, tid, profile, note, principal, branch, session)[0]
			except Busy:
				left = start + wait_s - time.time()
				if left <= 0:
					raise
				time.sleep(min(WAIT_POLL_S, left))

	def _claim(self, agent: str, tid: str | None = None, profile: str | None = None, note: str = "", principal: str | None = None,
	           branch: str | None = None, session: str | None = None) -> tuple:
		"""(claim()'s reply, the decorated board it read): claim_next reports why nothing was claimable from that same read.
		The step reads the board ONCE (CORE-61: it used to read every ticket 3 times, twice under the lock), on every connector:
		one backend.tickets() under the lock serves _claimable's touches, next_ready and, with the written ticket patched in,
		the reply (decorated after the lock is let go).
		Take a ticket for `agent` (a unique worker name, e.g. backend-1): the given one, or the best
		ready ticket for `profile` (default: the profile named like the agent, else any) that no live
		claim overlaps. Sets it to doing. `principal` = the human owner (kind human) the agent works for; stored in the claim.
		`branch` = the git branch the agent works on (its own worktree; CORE-80): stored in the claim; an overlap with a claim on another
		branch is allowed with a warning, and claim_next takes tickets with no overlap first. `session` = an id of the running worker process
		(stdio MCP server, UNBLOCKD_SESSION; CORE-88): stored in the claim, so a second live worker under the same name is noticed (_holder).
		Returns the ticket, or None when nothing is claimable."""
		if not (isinstance(agent, str) and NAME_RE.match(agent)):
			raise TicketError(f"bad agent name {agent!r}: lowercase a-z, 0-9, - _ (e.g. backend-1)")
		humans = [o["name"] for o in self.config["owners"] if o.get("kind") == "human"]
		principal = (principal or "").strip() or None
		if (who := access.current()) is not None:  # signed in (users.py): the claim is the person's, whatever the body says
			principal = who.name
		elif principal and principal not in humans:
			raise TicketError(f"principal {principal!r} is not a human owner on this board: {', '.join(humans) or 'no human owners configured'}")
		profiles = [a["name"] for a in self.config["agents"]]
		if profile is None:
			profile = self.worker_profile(agent)
		elif profile not in profiles:
			raise TicketError(f"unknown profile {profile!r}: {', '.join(profiles) or 'none configured'}")

		branch = (branch or "").strip() or None
		if branch and (len(branch) > 200 or any(ch.isspace() for ch in branch)):
			raise TicketError("branch is a git branch name (no spaces, <= 200 chars), e.g. core-80")
		session = _session(session)
		orphan: list[bool] = []
		meets: list[dict] = []
		ungated: list[bool] = []  # a person claimed by id without the claim_gate tag (CORE-90; a worker is refused)
		busy: list[Busy] = []  # an overlap refusal, raised after the lock so the count it wrote is kept (a database rolls back on raise)

		def take():
			live = self._live_claims()
			raw = self.backend.tickets()  # THE read of this step (shared with the cache: never changed here)
			board = by_id = self._board(raw)  # _claimable looks up live claims' touches in it
			if tid:
				self._valid(tid)
				if tid not in board:
					raise NotFound(f"no ticket {tid}")
				t = _copy(board[tid])
				if tid in live:
					raise TicketError(f"{tid} is already claimed by {live[tid]['agent']}")
				ok = self._claimable(t, live, by_id, profile, explicit=True, branch=branch)
				why = "" if ok else self._unclaimable(t, live, by_id, profile, branch, agent)
				if why and not why.startswith("its touches overlap"):
					raise TicketError(f"{tid} can't be claimed: {why}")
				if (gate := self._gate_refusal(t, agent)):  # before the overlap: waiting for that claim would not help (CORE-90)
					raise TicketError(f"{tid} {gate}")  # a worker starts only what a person marked go, by id too
				if why:
					self._count_overlaps([(t, [o for o in self._overlaps(t, live, by_id, branch) if not o["apart"]])])  # CORE-91
					busy.append(Busy(f"{tid} can't be claimed: {why}"))
					return None, board
				pick = t
				orphan.append(self._orphaned(t, live))
				ungated.append(self._gated(t))  # a person took it by id: warn
			else:
				ready = self.next_ready(limit=10_000, agent=profile, board=board)
				ok = (t for t in ready if not self._gated(t) and self._claimable(t, live, by_id, profile, branch=branch))
				first = None
				for t in ok:  # best ticket that meets no live claim at all; else the best one that only meets claims on other branches
					if not self._overlaps(t, live, by_id):
						pick = t
						break
					first = first or t
				else:
					pick = first
				if pick is None:  # claim_next's "conflict": count the tickets only overlapping touches hold back (CORE-91)
					self._count_overlaps([(t, h) for t in ready if not self._gated(t) and (h := self._overlap_only(t, live, by_id, profile, branch))])
					return None, board
			meets[:] = self._overlaps(pick, live, by_id, branch)
			claims = self._claims()
			now = _now()
			claims[pick["id"]] = {"agent": agent, "profile": profile, "claimed_at": now, "heartbeat_at": now, "note": note[:300],
			                      "seen": len(pick.get("notes", [])),  # inbox(): notes before the claim came with it, they are not news
				                      **({"principal": principal} if principal else {}), **({"branch": branch} if branch else {}),
			                      **({"session": session} if session else {})}
			self._save_claims(claims)
			fresh = self._fresh(pick["id"])  # one ticket, read now: the read-modify-write starts from what is stored
			fresh["status"], fresh["updated"] = "doing", date.today().isoformat()
			self._write(fresh)
			self._log("claim", pick["id"], agent, note, principal)
			return pick["id"], {**raw, pick["id"]: fresh}  # the step's read with the write in it: no second read

		got, read = self._locked(take)
		if busy:
			raise busy[0]
		if not got:
			return None, read
		hit = _DEC.get(self._key)  # outside the lock; the claim is in claims already. Patched from the cached board (CORE-85), not stored
		board = self._derive(read, self._base(), hit[2] if hit else None)[0]
		t, c = _copy(board[got]), self._claims()[got]
		lease, exp = self.lease_minutes(c.get("profile")), self._expires(c)
		t["notes"], left = self.lean_notes(t["notes"])
		if left:
			t["notes_omitted"] = f"{left} older notes not sent (none of them pinned): get_ticket shows every note"
		warn = [f"branch {b['name']} already has {b['commits']} commit(s) for {got} (last {b['at']}{', by ' + b['author'] if b['author'] else ''}): "
		        "fetch it and build on it instead of starting over, unless it is abandoned" for b in t.get("branches", []) if b["active"]]
		for o in meets:  # only ones on another branch get this far (CORE-80)
			warn.append(f"expect a merge conflict in {', '.join(o['files'])} with {o['id']} ({o['agent']} on branch {o['branch']}): "
			            f"both edit it; merge or rebase on {o['id']}'s branch once it lands, and keep your change there small")
		if orphan and orphan[-1]:
			warn.append(f"{got} was doing with nobody holding it (a claim that expired or was lost, or a hand move): you took it over. "
			            "Read previous_attempts and the latest notes first: someone may have left half-done work")
		if ungated and ungated[-1]:
			warn.append(f"{got} is not marked go (this board's claim_gate is {self.config['claim_gate']}): you took it by id, so claim_next "
			            "would not have handed it out")
		if not principal and len(humans) > 1 and access.current() is None:
			warn.append("no principal: this board has several human owners; pass principal=<the human you work for> so the result says who answers for it")
		near = self._doing_overlaps(t, board)
		steps = self.step_times()  # AI-62: how long this board's usual steps take, for heartbeat(until=)
		return {**t, "lease_minutes": lease, "lease_left_s": int(lease * 60), "expires_at": _iso(exp),
		        "previous_attempts": self.attempts(got, 5), **({"overlapping": near} if near else {}), **({"step_times": steps} if steps else {}),
		        **({"warnings": warn} if warn else {})}, board

	def _doing_overlaps(self, t: dict, board: dict) -> list[dict]:
		"""CORE-47: the OTHER doing tickets (claimed, orphaned, or work on a branch) whose touches meet t's:
		[{id, title, agent (live claim's, or null), files: t's touches it meets, branch}] from a decorated board."""
		mine, out = t.get("touches", []), []
		for o in board.values() if mine else ():
			if o["id"] == t["id"] or o.get("effective_status") != "doing" or not o.get("touches"):
				continue
			files = [a for a in mine if any(_overlap(a, b) for b in o["touches"])]
			if files:
				c = o.get("claim") or {}
				act = next((b["name"] for b in o.get("branches", []) if b.get("active")), None)
				out.append({"id": o["id"], "title": o.get("title", ""), "agent": c.get("agent"), "files": files, "branch": c.get("branch") or act})
		return out

	def claim_next(self, agent: str, profile: str | None = None, note: str = "", principal: str | None = None, branch: str | None = None,
	               wait_s: float = 0, session: str | None = None) -> dict:
		"""claim() for a worker that takes whatever is next: the claimed ticket, or, when there is none, WHY, so the worker
		knows whether to retry: {"ticket": None, "reason": "dry"|"conflict"|"waiting", "counts": {...}, "ids": {same keys: [ticket ids]}, "orphaned": [doing ids with no live claim]}.
		claim_gate on: ready tickets without its tag count as waiting_on_human and are also listed in `gated` (+ `claim_gate`), CORE-90.
		conflict = ready tickets exist but their touches overlap a live claim (retry later; the reply adds `held_by` [{id, agent, files,
		blocks, expires_at}] = the live claims in the way and `retry_after_s` = a hint, at most 60 s and never past the first of their
		leases to end); waiting = open tickets exist but none is ready (in flight, in review, waiting on a human, blocked); dry = nothing
		open for this profile. wait_s (<= WAIT_MAX) = on conflict, look again every WAIT_POLL_S and return as soon as a ticket frees up
		(complete, release, an expired lease) or the time is up; the reply then carries `waited_s`. Other reasons return at once."""
		wait_s, start = _wait_s(wait_s), time.time()
		while True:
			got, board = self._claim(agent, profile=profile, note=note, principal=principal, branch=branch, session=session)
			res = got or self._why_empty(agent, profile, board, branch)
			left = start + wait_s - time.time()
			if got or res["reason"] != "conflict" or left <= 0:
				return {**res, "waited_s": round(time.time() - start, 1)} if wait_s else res
			time.sleep(min(WAIT_POLL_S, left))

	def _why_empty(self, agent: str, profile: str | None, board: dict, branch: str | None) -> dict:
		"""claim_next's answer when _claim found nothing, from the board that step read (see claim_next)."""
		if profile is None:
			profile = self.profile_of(agent)
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		ids: dict[str, list[str]] = {k: [] for k in ("in_flight", "ready_conflicting", "in_review", "waiting_on_human", "blocked")}
		orphaned, gated = [], []
		for t in board.values():  # the read claim() made under the lock (read only, so no copies)
			if t["status"] == "done" or (profile and t["agent"] != profile):
				continue
			if t["effective_status"] == "doing":  # claimed, or work on an unmerged branch (Store._on_branch)
				k = "in_flight"
				if not t.get("claim") and t["status"] == "doing":
					orphaned.append(t["id"])  # doing with no live claim: moved by hand, or the claim was lost (claims.json is not in git)
			elif t["status"] == "review":
				k = "in_review"
			elif t.get("waiting_on") or t.get("proposed_by") or t.get("owner") in humans or self._lacks(t, profile):
				k = "waiting_on_human"  # a missing tool waits on a human too
			elif t["effective_status"] == "todo" and self._gated(t):
				k = "waiting_on_human"  # ready, but no human marked it go (claim_gate): stop, don't retry (CORE-90)
				gated.append(t["id"])
			elif t["effective_status"] == "todo":
				k = "ready_conflicting"
			else:
				k = "blocked"
			ids[k].append(t["id"])
		counts = {k: len(v) for k, v in ids.items()}
		reason = "conflict" if counts["ready_conflicting"] else "waiting" if any(counts.values()) else "dry"
		out = {"ticket": None, "reason": reason, "counts": counts, "ids": ids, "orphaned": orphaned,
		       **({"gated": gated, "claim_gate": self.config["claim_gate"]} if gated else {})}
		return {**out, **self._held_by([board[i] for i in ids["ready_conflicting"]], board, branch)} if reason == "conflict" else out

	def _held_by(self, ready: list[dict], board: dict, branch: str | None = None) -> dict:
		"""For a conflict: the live claims whose touches refuse the ready tickets ({held_by: [{id, agent, files, blocks, expires_at}]}, the
		same overlap rule as _claimable, so a claim on another branch is not in the way), and retry_after_s = when to look again: the
		first of their leases to end, capped at 60 s, at least 5 (a holder that completes frees it sooner). AI-46."""
		live, held = self._live_claims(), {}
		for t in ready:
			for o in self._overlaps(t, live, board, branch):
				if not o["apart"]:
					h = held.setdefault(o["id"], {"id": o["id"], "agent": o["agent"], "files": [], "blocks": [],
					                              "expires_at": _iso(self._expires(live[o["id"]]))})
					h["blocks"].append(t["id"])
					h["files"] += [f for f in o["files"] if f not in h["files"]]
		soonest = min((self._expires(live[i]) - time.time() for i in held), default=60)
		return {"held_by": [held[i] for i in sorted(held)], "retry_after_s": int(max(5, min(60, soonest)))}

	def inbox(self, agent: str, mark: bool = False) -> dict | None:
		"""Notes others left on the tickets `agent` holds that it has not been shown yet: {count, notes: [{ticket, n, by, kind, at,
		text, reply_to?, truncated?}], truncated?} (oldest first, the last INBOX_NOTES), or None. A note on a ticket you hold used to wait
		until you re-read the ticket, so a "please add these 3 lines to your file" request took a human 3 hops. Each note's whole text
		comes along up to INBOX_NOTE_MAX chars, all of them up to INBOX_MAX (the newest get the room first); a note cut short has
		`truncated: true` (and so has the inbox): only then is get_ticket needed. Seen = the claim's `seen` (note count when last shown;
		a claim older than that field: notes newer than claimed_at). mark=True (the heartbeat front doors) records what was shown, so each note comes
		once. Its own mark, not heartbeat_at: the worker's own add_note renews the lease but has not read anyone's note."""
		mine = {tid: c for tid, c in self._live_claims().items() if c["agent"] == agent}
		out, seen = [], {}
		for tid, c in mine.items():
			notes = self.get(tid).get("notes", [])
			seen[tid] = len(notes)
			out += self._unseen(tid, notes, c, agent)
		if mark and mine:
			def save():
				claims = self._claims()
				for tid, k in seen.items():
					if tid in claims and claims[tid]["agent"] == agent:
						claims[tid]["seen"] = k
				self._save_claims(claims)
			self._locked(save)
		return self._pack_inbox(out)

	@staticmethod
	def _pack_inbox(items: list[dict]) -> dict | None:
		"""{count, notes, truncated?} from inbox items: the last INBOX_NOTES, each text cut at INBOX_NOTE_MAX, all of them at INBOX_MAX."""
		if not items:
			return None
		keep, room, cut = items[-INBOX_NOTES:], INBOX_MAX, False
		for it in reversed(keep):  # newest first: the latest request is the one to act on
			cap = min(INBOX_NOTE_MAX, room)
			if len(it["text"]) > cap:
				it["text"], it["truncated"], cut = it["text"][:cap], True, True
			room -= len(it["text"])
		return {"count": len(items), "notes": keep, **({"truncated": True, "hint": "a note was cut short: get_ticket(id) shows it whole"} if cut else {})}

	@staticmethod
	def _unseen(tid: str, notes: list[dict], c: dict, agent: str) -> list[dict]:
		"""Notes by others on tid that claim c has not been shown (its `seen` count; an older claim: notes after claimed_at), whole text
		(_pack_inbox caps it)."""
		first, out = c.get("seen"), []
		for i, n in enumerate(notes):
			new = i >= first if isinstance(first, int) else _ts(n.get("at") or "1970-01-01T00:00:00+00:00") > _ts(c["claimed_at"])
			if new and n.get("by") != agent:
				out.append({"ticket": tid, "n": n.get("n", i + 1), "by": n.get("by"), "kind": n.get("kind"), "at": n.get("at"),
				            "text": (n.get("text") or "").strip(), **({"reply_to": n["reply_to"]} if n.get("reply_to") else {})})
		return out

	def _with_unread(self, t: dict, late: list[dict], what: str) -> dict:
		"""complete / release / ask reply plus `inbox` with the notes others left that the worker had not been shown when its claim
		ended (a note between its last heartbeat and this call was otherwise never read), flagged unread_before_<what> (AI-50)."""
		box = self._pack_inbox(late)
		return {**t, "inbox": {**box, f"unread_before_{what}": True}} if box else t

	def late_notes(self, t: dict) -> list[dict]:
		"""Notes that arrived after the work was finished, for the human who looks next (AI-50). A ticket in review: every note
		after its last `complete` note not by the completer, plus the ones the worker had not read when it completed (`unread: true`,
		from result.unread). A done ticket: a PERSON's note (add_note kinds; is_agent false) written after done_at (old tickets
		without it: after the last complete / approved note) that nobody dismissed. Anything else: []."""
		notes, res = t.get("notes", []), t.get("result") or {}
		kinds = NOTE_KINDS_ADD
		if t.get("status") == "review":
			unread = set(res.get("unread") or [])
			end = max((i for i, n in enumerate(notes) if n.get("kind") == "complete"), default=None)
			out = []
			for i, n in enumerate(notes):
				if n.get("kind") not in kinds or n.get("by") == res.get("by"):
					continue
				if n.get("n") in unread:
					out.append({**n, "unread": True})
				elif end is not None and i > end:
					out.append(dict(n))
			return out
		if t.get("status") != "done":
			return []
		done_at = _ts(t["done_at"]) if t.get("done_at") else None
		end = max((i for i, n in enumerate(notes) if n.get("kind") in ("complete", "approved")), default=None)
		def after(i, n):  # done_at has whole seconds: a note in the same second counts when it comes after the finishing note
			if done_at is None:
				return end is not None and i > end
			at = _ts(n.get("at") or "1970-01-01T00:00:00+00:00")
			return at > done_at or (at == done_at and (end is None or i > end))
		return [dict(n) for i, n in enumerate(notes)
		        if n.get("kind") in kinds and not n.get("dismissed_by") and after(i, n)
		        and not self.is_agent(n.get("by") or "", t["id"])]  # last: it reads claims.json

	def dismiss_notes(self, tid: str, by: str, ns: list[int], undo: bool = False) -> dict:
		"""A person read the late notes `ns` (note numbers) on a finished ticket and nothing needs doing: each gets `dismissed_by` /
		`dismissed_at`, so Needs you stops listing it (undo=True takes that back). The notes themselves are kept as written."""
		if not (isinstance(by, str) and by.strip()):
			raise TicketError("dismiss needs `by`: who read the notes")
		self._human_only("dismiss", by)
		if not (isinstance(ns, list) and ns and all(isinstance(x, int) and not isinstance(x, bool) for x in ns)):
			raise TicketError("dismiss needs `notes`: a list of note numbers, e.g. [4, 5]")
		def run():
			raw = self._fresh(tid)
			notes = raw.get("notes", [])
			bad = [x for x in ns if not 1 <= x <= len(notes)]
			if bad:
				raise TicketError(f"{tid} has notes 1-{len(notes)}, not {', '.join(map(str, bad))}")
			for x in ns:
				if undo:
					notes[x - 1].pop("dismissed_by", None)
					notes[x - 1].pop("dismissed_at", None)
				else:
					notes[x - 1].update(dismissed_by=by.strip(), dismissed_at=_now())
			self._write(raw)
			self._log("dismissed", tid, by.strip(), ("undo " if undo else "") + "notes " + ", ".join(map(str, ns)))
		self._locked(run)
		return self.get(tid)

	def attempts(self, tid: str, limit: int | None = None) -> list[dict]:
		"""Failed claims on a ticket, newest first, from the activity log: [{agent, outcome: expired|released|rejected, at, note,
		release_outcome?: stuck|failed_check}]. A release with outcome handoff was given on on purpose, not failed: left out (AI-40)."""
		out = [{"agent": e["agent"], "outcome": OUTCOMES[e["event"]], "at": e["ts"], "note": e["note"],
		        **({"release_outcome": e["outcome"]} if e["event"] == "release" and e.get("outcome") else {})}
		       for e in self.activity(tid, limit=1_000_000) if e["event"] in OUTCOMES and e.get("outcome") != "handoff"]
		return out[:limit]

	def failing(self, n: int = 3) -> dict[str, list[dict]]:
		"""Tickets with >= n failed attempts (expired / released / rejected) since the last human touch: {id: attempts, newest first}.
		Human touch = an `answered` event, or a `note` by someone who is not an agent. Agent = a name that resolves to a configured
		profile (profile_of) or that has claimed that ticket; so a board with no profiles still tells a person from a worker."""
		events = self.activity(limit=1_000_000)  # newest first
		claimers = {(e["ticket"], e["agent"]) for e in events if e["event"] == "claim"}
		out, closed = {}, set()
		for e in events:
			tid = e["ticket"]
			if tid in closed:
				continue
			if e["event"] == "answered" or (e["event"] == "note" and not self.profile_of(e["agent"] or "") and (tid, e["agent"]) not in claimers):
				closed.add(tid)
			elif e["event"] in OUTCOMES and e.get("outcome") != "handoff":
				out.setdefault(tid, []).append({"agent": e["agent"], "outcome": OUTCOMES[e["event"]], "at": e["ts"], "note": e["note"]})
		return {t: a for t, a in out.items() if len(a) >= n}

	def needs(self, prs: dict | None = None) -> list[dict]:
		"""The open tickets that wait on a person, the Needs you panel's items (REST GET /api/needs via Boards.needs, MCP needs_you):
		an agent's question, work in review, a proposal, work stuck (a doing ticket with an open blocker, untouched for stale_days, a
		blocker that no longer exists, a missing tool, or >= 3 failed attempts) and a person's note on finished work (late_note, AI-50;
		review items carry `late` too). One kind each, in that precedence: late_note (done tickets only), review, proposal, question, stuck. Sorted by score, then oldest first. list() may sweep expired claims, like the notifier does.
		prs = the PR cache already read (web's /api/needs keys its cache on it); None = read it."""
		from collections import Counter
		ts = self.list()
		items, by_id, failing = [], {t["id"]: t for t in ts}, self.failing()
		prs = self.backend.get_doc("prs") if prs is None else prs  # github.py's PR cache (any connector); web passes the one it keyed on
		for t in ts:
			tries = []
			late = self.late_notes(t) if t["status"] in ("review", "done") else []
			if t["status"] == "done":
				if not late:
					continue
				kind, at = "late_note", late[-1].get("at")  # a person wrote on finished work: reopen it or dismiss the note
			elif t["status"] == "review":
				kind, at = "review", (t.get("result") or {}).get("at")
			elif t.get("proposed_by"):
				kind, at = "proposal", None
			elif t.get("waiting_on") and t.get("asked_by"):  # a hand-set waiting_on (no asked_by) is parked, not a question
				kind, at = "question", t.get("asked_at")
			elif t.get("needs") or t["missing_blockers"] or (t["status"] == "doing" and t["open_blockers"]) or (t["stale_days"] is not None and t["stale_days"] >= self.stale_days) or (not t.get("claim") and t["id"] in failing):
				kind, at = "stuck", None
				tries = [] if t.get("claim") else failing.get(t["id"], [])
			else:
				continue
			stuck = kind == "stuck"
			outcomes = Counter(a["outcome"] for a in tries) if stuck else {}
			items.append({"id": t["id"], "kind": kind, "title": t["title"], "priority": t.get("priority"), "score": t["score"],
			              "unblocks": t["unblocks"], "since": at or str(t.get("updated"))[:10] + "T00:00:00",
			              "waiting_on": t.get("waiting_on", ""), "missing_blockers": t["missing_blockers"],
			              "stale_days": t["stale_days"] if t["stale_days"] is not None and t["stale_days"] >= self.stale_days else None, "done_when": t.get("done_when", []), "guidelines": t.get("guidelines", []), "result": t.get("result"),
			              "body": (t.get("body") or "")[-NEEDS_BODY:], "notes": t.get("notes", [])[-NEEDS_NOTES:],
			              **({"proposed_by": t["proposed_by"]} if kind == "proposal" else {}),
			              **({"late": late} if late else {}),
			              **({"needs": t["needs"]} if stuck and t.get("needs") else {}),
			              **({"pr": {k: v for k, v in prs[t["id"]].items() if k != "noted"}} if kind == "review" and t["id"] in prs else {}),
			              **({"open_blockers": [{"id": b, "effective_status": by_id[b]["effective_status"], "title": by_id[b]["title"]} for b in t["open_blockers"]],
			                  "claim_note": ({"by": c["agent"], "at": c["heartbeat_at"], "text": c["note"]} if (c := t.get("claim")) and c.get("note") else None),
			                  "attempts": tries, "failed": f"Failed {len(tries)} times ({', '.join(f'{k} ×{v}' for k, v in outcomes.items())})" if tries else ""} if stuck else {})})
		items.sort(key=lambda i: (-i["score"], i["since"]))
		from . import knowledge  # noqa: PLC0415  (lazy: knowledge imports store)
		return items + knowledge.edit_items(self)  # a worker's doc edits waiting for a person (AI-84), after the tickets

	def _keepalive(self, tid: str, agent: str | None) -> None:
		"""Any write that names the live holder of tid counts as a heartbeat (agents can't ping during a long test run). Caller holds the lock."""
		if agent and (c := self._live_claims().get(tid)) and c["agent"] == agent:
			claims, now = self._claims(), _now()
			claims[tid]["heartbeat_at"] = now
			self._renew_parents(claims, tid, c, now)
			self._save_claims(claims)

	def _renew_parents(self, claims: dict, tid: str, c: dict, now: str) -> list[str]:
		"""AI-59: a lead holds the parent while child agents work its children and can't heartbeat itself. A sign of life on
		child tid (claim c) renews, in `claims` (the caller saves them: one claims write per heartbeat), every LIVE claim up
		tid's `parent` chain that names the same `principal` as c. No principal on either side = no renewal: a name alone is
		no proof the two workers serve the same person, and a stranger's child must not keep someone else's claim alive.
		A lapsed claim is never revived (the sweep already ended it) and no status changes. Reads tickets only when another
		claim with c's principal exists, one ticket per level. Returns the parent ids renewed. Caller holds the lock."""
		p = c.get("principal")
		want = {o for o, x in claims.items() if o != tid and p and x.get("principal") == p}
		out, seen, cur = [], {tid}, tid
		while want and len(seen) <= PARENT_DEPTH:
			par = ((self.backend.read(cur) or {}).get("parent") or "").strip()
			if not par or par in seen:
				break
			seen.add(par)
			if par in want:
				want.discard(par)
				if time.time() <= self._expires(claims[par]):
					claims[par]["heartbeat_at"] = now
					out.append(par)
			cur = par
		return out

	def _lapsed(self, tid: str, agent: str) -> dict | None:
		"""The `claim` event of `agent`'s last claim on tid when that claim EXPIRED and nothing ended or re-took it since
		(no other claim, release, complete, question, drop); else None. Read from the activity log, newest first."""
		expired = False
		for e in self.activity(tid, limit=1_000_000):
			ev = e["event"]
			if ev == "expired":
				if e["agent"] != agent or expired:
					return None
				expired = True
			elif ev == "claim":
				return e if expired and e["agent"] == agent else None
			elif ev in ("release", "complete", "question", "dropped", "rejected", "approved", "done", "deleted", "split"):
				return None
		return None

	def _lost_to(self, tid: str, agent: str, c: dict) -> str | None:
		"""AI-22: when `agent`'s own claim on tid expired and the live claim `c` of another worker came after it, the message that says
		so (WORK_LOOP: `you no longer hold` = stop); else None. Newest first, the first event of `agent` that starts or ends its claim."""
		for e in self.activity(tid, limit=1_000_000):
			if e["agent"] == agent and e["event"] in ("expired", "claim", "release", "complete", "question", "dropped", "rejected"):
				if e["event"] != "expired":
					return None
				return (f"you no longer hold {tid}: your claim expired (no heartbeat for {_fmt_min(self.lease_minutes(self.profile_of(agent)))} min) "
				        f"and {c['agent']} has claimed it since. Stop working on it: add_note({tid}) what you found so {c['agent']} gets it, "
				        "then claim_next")
		return None

	def lease_status(self, tid: str, agent: str | None) -> dict:
		"""What a reply to `agent` about tid adds: {lease_left_s} while it holds the live claim (plus a warning under LEASE_WARN_S),
		a warning when its claim lapsed or someone else holds it, nothing for a caller with no claim history (a human)."""
		if not agent:
			return {}
		c = self._live_claims().get(tid)
		if c and c["agent"] == agent:
			exp = self._expires(c)
			left = max(0, int(exp - time.time()))
			warn = [f"your lease on {tid} ends in {left} s: call heartbeat now, or the ticket goes back to todo"] if left < LEASE_WARN_S else []
			return {"lease_left_s": left, "expires_at": _iso(exp), **({"warnings": warn} if warn else {})}
		if c:
			return {"warnings": [self._lost_to(tid, agent, c) or f"you don't hold {tid}: {c['agent']} does"]}
		if self._lapsed(tid, agent):
			return {"warnings": [f"you no longer hold {tid}: your claim expired (no heartbeat for {_fmt_min(self.lease_minutes(self.profile_of(agent)))} min). "
			                     "heartbeat or complete takes it back while nobody else has claimed it"]}
		return {}

	def _retake(self, tid: str, agent: str, principal: str | None, session: str | None = None) -> dict | None:
		"""Give `agent` back the claim it lost to the lease when nobody claimed tid since and it is still claimable. Caller holds the lock.
		The old claim's session does not count (CORE-88: a restarted worker has a new one and must recover its own ticket); the new claim
		gets the caller's. Returns the new claim, or None."""
		ev = self._lapsed(tid, agent)
		if not ev:
			return None
		who = access.current()
		if who is not None and ev.get("principal") != who.name and not who.is_admin:
			return None  # another person's lapsed claim is not taken back under your name
		live = self._live_claims()
		profile = self.profile_of(agent)
		t = self.get(tid)
		if not self._claimable(t, live, self._raw(), profile):
			return None
		principal = principal or ev.get("principal")
		claims, now = self._claims(), _now()
		claims[tid] = {"agent": agent, "profile": profile, "claimed_at": now, "heartbeat_at": now, "note": "taken back after the lease lapsed",
		               **({"principal": principal} if principal else {}), **({"session": session} if session else {})}
		self._save_claims(claims)
		raw = self._fresh(tid)
		raw["status"], raw["updated"] = "doing", date.today().isoformat()
		self._write(raw)
		self._log("claim", tid, agent, "taken back after the lease lapsed (nobody claimed it since)", principal)
		return {**claims[tid], "retaken": True}

	def _holder(self, tid: str, agent: str, principal: str | None = None, retake: bool = False, session: str | None = None) -> dict:
		"""The live claim on tid when `agent` (for `principal`) holds it, else a TicketError saying why. Caller holds the lock.
		A claim made by another session of the same name (CORE-88) comes back with `clash` = the warning (or, strict_sessions, is refused)."""
		session = _session(session)
		who = access.current()
		if who is not None:
			principal = who.name
		c = self._live_claims().get(tid)
		if not c and retake:
			c = self._retake(tid, agent, principal, session)
		if not c:
			if self._lapsed(tid, agent):
				t = self.get(tid)
				why = self._unclaimable(t, self._live_claims(), self._raw(), self.profile_of(agent))
				raise TicketError(f"you no longer hold {tid}: your claim expired (no heartbeat for {_fmt_min(self.lease_minutes(self.profile_of(agent)))} min) "
				                  f"and it can't be taken back: {why}")
			raise TicketError(f"{tid} isn't claimed (or the claim expired): claim it again")
		if c["agent"] != agent:
			raise TicketError(self._lost_to(tid, agent, c) or f"{tid} is claimed by {c['agent']}, not {agent}")
		if who is not None:  # signed in: only the person the claim was made for, or an admin of this board, acts on it
			if c.get("principal") != who.name and not who.is_admin:
				raise TicketError(f"{tid} is claimed by {agent} for {c.get('principal') or 'someone else'}; only they or an admin of this board can act on that claim")
		elif principal and c.get("principal") and c["principal"] != principal:  # same worker name, another human's worker
			raise TicketError(f"{tid} is claimed by {agent} for {c['principal']}, not for {principal}")
		if session and c.get("session") and c["session"] != session:  # both sides named one, and they differ: two live workers, one name
			c = {**c, "clash": self._clash(tid, agent, c, session)}
		return c

	def _clash(self, tid: str, agent: str, c: dict, session: str) -> str:
		"""CORE-88: `agent` calls about tid from another session than the one that claimed it. strict_sessions: refused. Else logs
		`session_clash`, marks the claim (`clash_at`, shown by agents_now) and returns the warning; the call itself goes through.
		Caller holds the lock."""
		name = f"{c.get('profile') or agent}-<n>"
		if self.config["strict_sessions"]:
			raise TicketError(f"{tid} is held by another session of {agent} (two workers running under one name?): use your own worker name "
			                  f"({name}) and claim your own ticket. If you ARE the worker that claimed it, restarted: wait until its lease lapses "
			                  f"({_fmt_min(self.lease_minutes(c.get('profile')))} min with no heartbeat), then heartbeat or complete takes it back")
		self._log("session_clash", tid, agent, f"session {session[:40]} called; the claim is session {str(c['session'])[:40]}")
		claims = self._claims()
		if tid in claims:
			claims[tid]["clash_at"] = _now()
			self._save_claims(claims)
		return (f"{agent} is another session here: {tid} was claimed by a different running worker named {agent}, so each of you keeps the "
		        f"other's claim alive and either can finish it. Stop and pick another name ({name}) unless you are that worker, restarted")

	def heartbeat(self, tid: str, agent: str, note: str = "", principal: str | None = None, until: str | None = None,
	              session: str | None = None, step: str | None = None) -> dict:
		"""Keep a claim alive and say what you're doing now (shown live on the board). until = an ISO time: the claim stays
		alive until then even without another heartbeat (a long build or render), capped at lease_max_minutes from now (AI-58).
		step = a short label of the step that starts now ("unit tests", "ui smoke"): the board times it until this worker's next
		heartbeat with another (or no) step, note, complete or release, and once it has STEP_MIN_RUNS runs of that label the reply
		carries `step_hint` {step, runs, median_minutes, suggest_minutes, until} (AI-62). Runtime only, never in ticket JSON."""
		label = _step_label(step)
		cap_warn = []
		end = None
		if until:
			try:
				end = _ts(until)
			except (TypeError, ValueError):
				raise TicketError(f"until must be an ISO time like 2026-11-21T18:30:00+00:00 (got {str(until)[:40]!r})")
			now, mx = time.time(), float(self.config["lease_max_minutes"])
			if end <= now:
				raise TicketError(f"until {until} is in the past: give the time your run ends (UTC ISO), or leave it out")
			if end > now + mx * 60:
				end = now + mx * 60
				cap_warn = [f"until capped to {_iso(end)}: this board allows at most {_fmt_min(mx)} min ahead (lease_max_minutes); heartbeat again before then"]

		def beat():
			c = self._holder(tid, agent, principal, retake=True, session=session)
			if c.get("clash"):
				cap_warn.insert(0, c["clash"])
			claims, now = self._claims(), _now()
			claims[tid]["heartbeat_at"] = now
			self._renew_parents(claims, tid, claims[tid], now)
			if end is not None:
				claims[tid]["until"] = _iso(end)
			if note:
				claims[tid]["note"] = note[:300]
			self._save_claims(claims)
			self._log("heartbeat", tid, agent, note)
			self._step_mark(agent, tid, label)
			return c.get("retaken")
		retaken = self._locked(beat)
		out = self._with_lease(self.get(tid), agent, retaken)
		hint = self.step_hint(label) if label else None
		if hint:
			out = {**out, "step_hint": hint}
		return {**out, "warnings": out.get("warnings", []) + cap_warn} if cap_warn else out

	def _step_mark(self, agent: str, tid: str | None, label: str | None = None) -> None:
		"""AI-62 (caller holds the lock): end `agent`'s open step, if any, recording its minutes under its label, unless `label`
		is that same step (a repeated heartbeat: still running); then open `label` (None = just end). Runtime doc `steps`:
		{open: {agent: {step, at, ticket}}, runs: {step: [minutes, ...newest last]}}. A step longer than lease_max_minutes is
		dropped (the worker went quiet or forgot to say it ended): it would only teach the board a wrong time."""
		doc = self.backend.get_doc("steps") or {}
		op, runs = doc.setdefault("open", {}), doc.setdefault("runs", {})
		cur = op.get(agent)
		if not cur and not label:
			return
		if cur and cur.get("step") == label:
			return
		now = time.time()
		if cur:
			try:
				m = (now - _ts(cur["at"])) / 60
			except (KeyError, TypeError, ValueError):
				m = -1
			if 0 < m <= float(self.config["lease_max_minutes"]):
				runs[cur["step"]] = (runs.get(cur["step"], []) + [round(m, 1)])[-STEP_KEEP:]
			op.pop(agent, None)
		if label:
			op[agent] = {"step": label, "at": _iso(now), "ticket": tid}
		self.backend.put_doc("steps", doc)

	def _step_end(self, agent: str | None) -> None:
		"""A note, complete or release by `agent` ends its open step (AI-62)."""
		if agent:
			try:
				self._locked(lambda: self._step_mark(agent, None))
			except (OSError, TicketError):  # timing is a hint: never fail the write it follows
				pass

	def step_hint(self, step: str) -> dict | None:
		"""AI-62: how long `step` usually takes on this board: {step, runs, median_minutes, suggest_minutes, until} once it has
		STEP_MIN_RUNS recorded runs (median x STEP_FACTOR, at least 1 minute, at most lease_max_minutes; until = now + that,
		UTC ISO, for heartbeat(until=)). None with less history: the worker's own guess stands."""
		label = _step_label(step)
		ms = (self.backend.get_doc("steps") or {}).get("runs", {}).get(label) or []
		if not label or len(ms) < STEP_MIN_RUNS:
			return None
		med = statistics.median(ms)
		sug = min(max(1.0, med * STEP_FACTOR), float(self.config["lease_max_minutes"]))
		return {"step": label, "runs": len(ms), "median_minutes": round(med, 1), "suggest_minutes": round(sug, 1),
		        "until": _iso(time.time() + sug * 60)}

	def step_times(self) -> list[dict]:
		"""AI-62: the step labels with enough history, most runs first (STEP_LIST): [{step, runs, median_minutes, suggest_minutes}]."""
		runs = (self.backend.get_doc("steps") or {}).get("runs", {})
		out = [{k: v for k, v in self.step_hint(k).items() if k != "until"} for k, ms in runs.items() if len(ms) >= STEP_MIN_RUNS]
		return sorted(out, key=lambda h: (-h["runs"], h["step"]))[:STEP_LIST]

	def _with_lease(self, t: dict, agent: str | None, retaken: bool = False) -> dict:
		"""t plus lease_status(t, agent), and a warning when the claim was just taken back."""
		info = self.lease_status(t["id"], agent)
		warn = ([f"your claim on {t['id']} had expired; nobody claimed it since, so it is yours again. Heartbeat more often"] if retaken else []) + info.pop("warnings", [])
		return {**t, **info, **({"warnings": t.get("warnings", []) + warn} if warn else {})}

	def release(self, tid: str, agent: str, reason: str = "", principal: str | None = None, missing: str = "", why: str = "",
	            request_id: str | None = None, session: str | None = None, outcome: str | None = None) -> dict:
		"""Give a claimed ticket back: claim ends, ticket returns to todo. missing = a tool the worker needs and does not have (why = one
		line on what it needed it for): recorded in `needs` with the worker's profile, as a pinned warning note, shown in Needs you; workers
		of that profile skip the ticket until a human clears `needs`.
		outcome (AI-40) = stuck (could not do it) | failed_check (a test / gate failed) | handoff (given on on purpose, e.g. to a person):
		logged on the release event; the Agents panel counts only stuck (and no outcome) as stuck, and a handoff is not a failed attempt."""
		missing, why = (missing or "").strip(), (why or "").strip()
		if outcome is not None and outcome not in RELEASE_OUTCOMES:
			raise TicketError(f"outcome must be one of {', '.join(RELEASE_OUTCOMES)}: stuck = could not do it, failed_check = a test or gate failed, "
			                  "handoff = given on on purpose (to a person or another ticket)")
		if missing and not why:
			raise TicketError("release(missing=...) needs `why`: one line on what you needed the tool for")
		if len(missing) > 100 or len(why) > 300:
			raise TicketError("missing is a tool name (<= 100 chars), why one line (<= 300)")
		def rel():
			if (seen := self._seen_request(agent, request_id, "release", tid) or self._repeat(tid, agent, "release")):
				return seen
			c = self._holder(tid, agent, principal, session=session)
			clash[:] = [c["clash"]] if c.get("clash") else []
			claims = self._claims()
			claims.pop(tid, None)
			self._save_claims(claims)
			raw = self._fresh(tid)
			late[:] = self._unseen(tid, raw.get("notes", []), c, agent)
			if raw.get("status") == "doing":
				raw["status"], raw["updated"] = "todo", date.today().isoformat()
			if reason.strip():
				_append_note(raw, agent, reason.strip(), strict=False, kind="released")
			if missing:
				prof = c.get("profile") or self.profile_of(agent)
				raw["needs"] = [n for n in raw.get("needs", []) if not (n["tool"] == missing and n.get("profile") == prof)] + \
				               [{"tool": missing, "why": why, "profile": prof, "by": agent, "at": _now()}]
				_append_note(raw, agent, f"Needs tool `{missing}`: {why}", strict=False, kind="warning", pinned=True)
			self._write(raw)
			self._log("release", tid, agent, reason + (f" (missing tool {missing})" if missing else ""), c.get("principal"), outcome=outcome)
			self._record_request(agent, request_id, "release", tid)
		late: list[dict] = []
		clash: list[str] = []
		seen = self._locked(rel)
		self._step_end(agent)  # AI-62: ends this worker's timed step
		if seen:
			return self._already(seen)
		out = self._with_unread(self.get(tid), late, "release")
		if clash:
			out["warnings"] = clash + out.get("warnings", [])
		waits = [x for x in dict.fromkeys(_ID_TOKEN.findall(reason or "")) if x != tid and self._exists(x)]
		if waits:  # AI-60: "waiting on CORE-68" is usually half done, half waiting; release records nothing of the done half
			out["hint"] = (f"if part of {tid} is done and the rest waits on {', '.join(waits)}: claim it again and "
			               f"complete({tid}, summary, followup={{title, done_when, blocked_by: {waits}}}) records the done part "
			               f"and makes the rest its own ticket, ready by itself once {', '.join(waits)} is done")
		if self._names_human(reason):  # AI-56: a release counts as a failed attempt, and the next worker hits the same question
			ask = (f"if {tid} waits on a decision only a human can make: ask_human({tid}, agent, question) parks it with the question "
			       f"until it is answered (no claim needed on a todo ticket); a release counts as a failed attempt and the next worker hits the same wall")
			out["hint"] = f"{out['hint']}. {ask}" if out.get("hint") else ask
		return out

	def _names_human(self, text: str) -> bool:
		"""text (a release reason) names a person or a decision: a word of _HUMAN_WORDS or a kind-human owner's name."""
		if not (text or "").strip():
			return False
		if _HUMAN_WORDS.search(text):
			return True
		names = [o["name"] for o in self.config["owners"] if o.get("kind") == "human"]
		return any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text, re.I) for n in names if n.strip())

	def ask(self, tid: str, agent: str, question: str, request_id: str | None = None) -> dict:
		"""Hand a decision to a human: the claim ends, waiting_on = question, status todo. A todo with a waiting_on is
		pending (not ready, not claimable) until someone clears it. Works on a ticket you hold, or on an unclaimed todo with no
		question yet (no claim needed, AI-56); a ticket someone else holds is refused."""
		q = question.strip() if isinstance(question, str) else ""
		if not q:
			raise TicketError("ask needs a question: say what the human must decide")
		if len(q) > QUESTION_MAX:
			raise TicketError(f"question is {len(q)} chars, the limit is {QUESTION_MAX}: shorten it, or put the background in add_note and ask the decision")
		if not (agent or "").strip():
			raise TicketError("ask needs who is asking: pass agent (your worker name), so the human sees who the question is from")
		def run():
			if (seen := self._seen_request(agent, request_id, "ask", tid)):
				return seen
			if tid not in self._claims() and (cur := self._fresh(tid)) and cur.get("waiting_on") == q and cur.get("asked_by") == agent:
				return {"already": True, "ticket": tid, "at": cur.get("asked_at", "")}  # the same question again: it is already asked
			raw = self._fresh(tid)
			if tid in self._live_claims() or raw.get("status") != "todo":
				c = self._holder(tid, agent)  # claimed by someone else, or doing / review / done: refused as before
			elif raw.get("waiting_on"):
				raise TicketError(f"{tid} already waits on a human: {raw['waiting_on'][:200]!r}. add_note to add to it, or wait for the answer")
			else:  # AI-56: an unclaimed todo can be asked about without a claim (a lead used to claim it, 24k chars of context, only to ask)
				c = {}
			late[:] = self._unseen(tid, raw.get("notes", []), c, agent) if c else []
			raw.update(status="todo", waiting_on=q, asked_at=_now(), asked_by=agent, updated=date.today().isoformat())
			who = access.current()
			_append_note(raw, agent, q, kind="question", **({"principal": who.name} if who else {}))  # refuses before the claim is touched
			claims = self._claims()
			claims.pop(tid, None)
			self._save_claims(claims)
			self._write(raw)
			self._log("question", tid, agent, q)
			self._record_request(agent, request_id, "ask", tid)
		late: list[dict] = []
		seen = self._locked(run)
		self._step_end(agent)  # AI-62: ends this worker's timed step
		return self._already(seen) if seen else self._with_unread(self.get(tid), late, "ask")

	def add_note(self, tid: str, by: str, text: str, kind: str = "note", pin: bool = False, reply_to: int | None = None,
	             supersedes: int | None = None, request_id: str | None = None) -> dict:
		"""Append a signed, timestamped note under the lock: it can't clobber a concurrent complete or answer
		(update(body=...) replaces the whole body; use this to report progress). Notes are numbered (`n`, from 1).
		kind: note (progress) | decision (a choice and why) | finding (a cause, an error, a fact found) | warning (don't do X: it breaks Y).
		Pinned = always sent to the next worker: decision / finding / warning, a note by a human, or pin=True.
		reply_to = the `n` this note answers (it is then always sent along with it); supersedes = the `n` of a pinned note this one
		replaces (a reversed decision): that one stays in the history but is no longer pinned."""
		if not (isinstance(by, str) and by.strip()):
			raise TicketError("add_note needs `by`: who is writing (your worker name, or a person's name)")
		if not (isinstance(text, str) and text.strip()):
			raise TicketError("add_note needs text: what to record")
		if kind == "progress":  # the protocol says "report progress with add_note": take the word agents reach for
			kind = "note"
		if kind not in NOTE_KINDS_ADD:
			raise TicketError(f"note kind must be one of {', '.join(NOTE_KINDS_ADD)} (progress = note)")
		def run():
			if (seen := self._seen_request(by.strip(), request_id, "note", tid)):
				return seen
			raw = self._fresh(tid)
			notes, who = raw.get("notes", []), by.strip()
			for ref, what in ((reply_to, "reply_to"), (supersedes, "supersedes")):
				if ref is not None and not (isinstance(ref, int) and 1 <= ref <= len(notes)):
					raise TicketError(f"{what} must be a note number of {tid} (1-{len(notes)}), got {ref!r}")
			extra = {k: v for k, v in (("reply_to", reply_to), ("supersedes", supersedes)) if v is not None}
			if kind in PINNED_KINDS or pin or not self.is_agent(who, tid):
				extra["pinned"] = True
			_append_note(raw, who, text.strip(), kind=kind, **extra)
			if supersedes is not None:
				notes[supersedes - 1]["superseded_by"] = len(notes)
			raw["updated"] = date.today().isoformat()
			self._write(raw)
			self._keepalive(tid, by.strip())
			self._log("note", tid, by.strip(), text.strip())
			self._record_request(by.strip(), request_id, "note", tid)
		seen = self._locked(run)
		self._step_end(by.strip())  # AI-62: ends this worker's timed step
		return self._with_lease(self._already(seen) if seen else self.get(tid), by.strip())

	def answer(self, tid: str, by: str, text: str) -> dict:
		"""A human answers an ask(): appends "Answer to: <question> — <text>" as a note, clears waiting_on (the ticket is ready again), logs `answered`."""
		if not (isinstance(by, str) and by.strip()):
			raise TicketError("answer needs `by`: who is answering")
		self._human_only("answer", by)
		if not (isinstance(text, str) and text.strip()):
			raise TicketError("answer needs text: what you decide")
		def run():
			raw = self._fresh(tid)
			if not raw.get("waiting_on"):
				raise TicketError(f"{tid} isn't waiting on anyone (no question to answer): use add_note to comment")
			if raw.get("asked_by") == by.strip():
				raise TicketError(f"{by.strip()} asked this question and can't answer it: someone else decides")
			if (who := access.current()) is not None:
				asked = next((n for n in reversed(raw.get("notes", [])) if n.get("kind") == "question"), {})
				if asked.get("principal") == who.name:
					raise TicketError(f"your agent asked this question ({raw.get('asked_by')}), so you can't answer it: someone else decides")
			_append_note(raw, by.strip(), text.strip(), kind="answer", q=raw["waiting_on"], pinned=True)
			raw["waiting_on"], raw["asked_at"], raw["asked_by"], raw["updated"] = "", "", "", date.today().isoformat()
			self._write(raw)
			self._log("answered", tid, by, text.strip())
		self._locked(run)
		return self.get(tid)

	def approve(self, tid: str, by: str) -> dict:
		"""A human approves work in review: status done, `result.approved_by` / `approved_at` (a plain update to done leaves them empty:
		nobody approved), note "Approved by X", logs `approved`. Refused unless the status is review, for a worker, and for the completer."""
		if not (isinstance(by, str) and by.strip()):
			raise TicketError("approve needs `by`: who is approving")
		self._human_only("approve", by)
		by = by.strip()
		def run():
			raw = self._fresh(tid)
			if raw.get("status") != "review":
				raise TicketError(f"{tid} is {raw.get('status')}, not review: only a ticket waiting for review can be approved")
			res = raw.get("result")  # none = moved to review by hand: the note and the log record the approver, no result is invented
			if res and res.get("by") == by:
				raise TicketError(f"{by} completed {tid} and can't approve it: someone else decides")
			_not_own(tid, res, "approve")
			_append_note(raw, by, f"Approved by {by}", kind="approved", pinned=True)
			if res:
				raw["result"] = {**res, "approved_by": by, "approved_at": _now()}
			res = res or {}
			raw["status"], raw["done_at"], raw["updated"] = "done", _now(), date.today().isoformat()
			self._write(raw)
			self._log("approved", tid, by, res.get("summary", ""), res.get("principal"))
			self._roll_up(tid)
		self._locked(run)
		return self.get(tid)

	def _parts_result(self, pid: str, done: set) -> dict | None:
		"""UI-101: the result a parent gets when every one of its parts is done (done = ids this step closes), else None:
		summary "All N parts done:" + one line per part, refs = the parts' refs (first 50), by = PARTS_BY."""
		kids = [t for t in self._raw().values() if t.get("parent") == pid]
		if not kids or any(k.get("status") != "done" and k["id"] not in done for k in kids):
			return None
		kids.sort(key=lambda k: (k["id"].rsplit("-", 1)[0], int(k["id"].rsplit("-", 1)[1]) if k["id"].rsplit("-", 1)[1].isdigit() else 0))
		refs = list(dict.fromkeys(r for k in kids for r in (k.get("result") or {}).get("refs") or []))[:50]
		summary = f"All {len(kids)} parts done:\n" + "\n".join(f"- {k['id']} {k.get('title', '')}" for k in kids)
		return {"summary": summary[:SUMMARY_MAX], "files": [], "refs": refs, "handoff": "", "by": PARTS_BY, "at": _now()}

	def _roll_up(self, tid: str) -> None:
		"""UI-101 (review boards; caller holds the lock): tid just became done. If it was its parent's last open part and that parent is
		an unclaimed todo (no question, not a proposal), the parent moves to review with the generated parts result, a complete note and
		ONE `complete` event by PARTS_BY ("all parts done"), so Needs you lists it and a person approves (= closes) or rejects it.
		Never straight to done: a parent can have work of its own beyond its parts."""
		if not self.config.get("review"):
			return
		pid = (self._raw().get(tid) or {}).get("parent")
		if not pid or not self._exists(pid) or pid in self._live_claims():
			return
		par = self._fresh(pid)
		if par.get("status") != "todo" or par.get("waiting_on") or par.get("proposed_by"):
			return
		res = self._parts_result(pid, {tid})
		if not res:
			return
		_append_note(par, PARTS_BY, res["summary"], strict=False, kind="complete", status="review")
		par["result"], par["status"], par["updated"] = res, "review", date.today().isoformat()
		self._write(par)
		self._log("complete", pid, PARTS_BY, res["summary"].splitlines()[0])

	def reject(self, tid: str, by: str, reason: str) -> dict:
		"""A human sends a ticket in review back: status todo, "Rejected: <reason>" appended as a note, logs `rejected`."""
		if not (isinstance(by, str) and by.strip()):
			raise TicketError("reject needs `by`: who is rejecting")
		self._human_only("reject", by)
		if not (isinstance(reason, str) and reason.strip()):
			raise TicketError("reject needs a reason: say what is wrong, the worker reads it before redoing the ticket")
		def run():
			raw = self._fresh(tid)
			if raw.get("status") != "review":
				raise TicketError(f"{tid} is {raw.get('status')}, not review: only a ticket waiting for review can be rejected")
			if (raw.get("result") or {}).get("by") == by.strip():
				raise TicketError(f"{by.strip()} completed {tid} and can't reject it: someone else decides")
			_not_own(tid, raw.get("result"), "reject")
			_append_note(raw, by.strip(), reason.strip(), kind="rejected", pinned=True)
			raw["status"], raw["updated"] = "todo", date.today().isoformat()
			raw.pop("result", None)  # rejected work must not show as upstream
			self._write(raw)
			self._log("rejected", tid, by, reason.strip())
		self._locked(run)
		return self.get(tid)

	def complete(self, tid: str, agent: str, summary: str, files: list[str] | None = None,
	             refs: list[str] | None = None, handoff: str | None = None, principal: str | None = None, request_id: str | None = None,
	             followup: dict | None = None, session: str | None = None, closes: list[str] | None = None,
	             touched: list[str] | None = None, usage: dict | None = None, tests: list[str] | None = None, images: list[str] | None = None,
	             not_verified: list[str] | None = None, worked_minutes: int | None = None, evidence: list[dict] | None = None) -> dict:
		"""Finish a claimed ticket: status done (or review when the board's `review` is on), summary appended to the body (dated, signed).
		Also stored as `result` {summary, files, refs, handoff, by, at}: files = paths changed, refs = PR / commit / URL, handoff = what a
		downstream ticket must know. `result.principal` = the human the claim was made for (copied from the claim). Tickets that wait on this one get it in their context() as `upstream`.
		followup = {title, done_when?, blocked_by?, body?, priority?, touches?} (AI-60): the part that could not be done yet becomes its own
		ticket in the same step (same prefix, parent, pillar, owner, tags, touches, docs, components; body "Rest of <id>."), waiting on
		blocked_by, so it turns ready by itself when they are done. All or nothing: a bad followup refuses the complete too.
		closes = ids of other open tickets whose work landed in this one (AI-57): each goes to the same status (done, or review on a review
		board) with a note and result "Done under <id>: <summary>"; all or nothing (a closed, missing, claimed-by-another ticket refuses the
		complete too). result.closes lists them, each one's result.under = this id.
		touched = the paths the work really edited (CORE-47): stored as result.touched; the ones outside the ticket's touches as
		result.outside, and the reply warns about them and about any other doing ticket whose touches meet one of them.
		usage = {input, output, cache_read?, cache_write?, model?, source, from?, to?, opened?, opened_bash?} (AI-65, AI-107: docs read): token counters MEASURED outside the model
		(a Claude Code hook summing the transcript, an orchestrator, a person), stored as result.usage; a worker never guesses it.
		tests = ["<command> -> <its last line>"], images = [screenshot paths], not_verified = [what was not checked] (CORE-23): stored in
		`result` when given; required on a board with require_evidence (tests or images, and not_verified, [] allowed).
		worked_minutes (AI-40) = how long the work itself took, when the claim also covered waiting: logged on the complete event.
		evidence = [{before?, after, caption}] (AI-72): before / after = images on this ticket (media.py; name or a label only one image
		has), stored as result.evidence with the full names; a missing, ambiguous or non-image reference refuses the complete before
		anything changes. Pairs count as images for require_evidence; plain images=[...] stays valid."""
		_check_result_input("complete", summary, files, refs, handoff)
		evidence = _evidence_input(evidence)
		closes = _closes_input(tid, closes)
		if touched is not None:
			_check_result_input("complete", summary, touched, None, None)
			touched = list(dict.fromkeys(x.strip() for x in touched if x.strip()))
		if worked_minutes is not None and not (type(worked_minutes) is int and 0 <= worked_minutes <= WORKED_MAX):
			raise TicketError(f"worked_minutes must be a whole number of minutes, 0 to {WORKED_MAX}: how long the work took (leave it out to count from your first heartbeat)")
		not_verified = None if not_verified is None else [x for x in not_verified if x != "" and not (isinstance(x, str) and not x.strip())] if isinstance(not_verified, list) else not_verified
		for name, v in (("tests", tests), ("images", images), ("not_verified", not_verified)):
			if v is not None and not _short_list(v):
				raise TicketError(f"{name} must be a list of short strings (max 50, each up to 300 chars), e.g. "
				                  + {"tests": '["python -m unittest -> OK (412 tests)"]', "images": '["shots/after-board.png"]', "not_verified": '["a real Docker host"]'}[name])
		used = _check_usage(usage) if usage is not None else None  # refused before anything changes
		result = {"summary": summary.strip(), "files": [x.strip() for x in files or []], "refs": [x.strip() for x in refs or []],
		          "handoff": (handoff or "").strip(), "by": agent, "at": _now(), **({"usage": used} if used else {}),
		          **{k: [x.strip() for x in v] for k, v in (("tests", tests), ("images", images), ("not_verified", not_verified)) if v is not None}}
		def done():
			if (seen := self._seen_request(agent, request_id, "complete", tid) or self._repeat(tid, agent, "complete")):
				return seen
			self._check_evidence(self._fresh(tid), tests, images or evidence, not_verified)  # before the claim is touched (retake writes)
			if evidence:
				result["evidence"] = self._evidence_names(tid, evidence)  # refused here: nothing changed yet
			c = self._holder(tid, agent, principal, retake=True, session=session)
			clash[:] = [c["clash"]] if c.get("clash") else []
			if c.get("principal"):
				result["principal"] = c["principal"]
			raw = self._fresh(tid)
			fu = self._followup(raw, followup, agent) if followup is not None else None  # validated before anything changes
			if fu:
				result["followup"] = fu["id"]
			shut = self._closes(tid, closes, agent) if closes else []  # validated before anything changes too
			if shut:
				result["closes"] = [x["id"] for x in shut]
			if touched:
				result["touched"] = touched
				if (extra := [x for x in touched if not any(_overlap(x, b) for b in raw.get("touches", []))]):
					result["outside"] = extra
			late[:] = self._unseen(tid, raw.get("notes", []), c, agent)
			if late:  # the reviewer is shown them next to the result: the worker finished without reading them
				result["unread"] = [n["n"] for n in late if isinstance(n.get("n"), int)]
			status = "review" if self.config["review"] else "done"
			bar = {"done_when": raw["done_when"]} if raw.get("done_when") else {}  # the bar it was finished against, next to the summary
			_append_note(raw, agent, summary.strip(), kind="complete", status=status, **bar)  # refuses before the claim is touched
			claims = self._claims()
			self._renew_parents(claims, tid, c, _now())  # the lead's parent claim lives on after its child is finished (AI-59)
			claims.pop(tid, None)
			self._save_claims(claims)
			raw["status"], raw["updated"], raw["result"] = status, date.today().isoformat(), result
			raw["done_at"] = _now() if status == "done" else ""
			if fu:
				self._write(fu)
			try:
				self._write(raw)
			except OSError:  # files: take the follow-up back (a database rolls the lock's transaction back on its own)
				if fu and self._exists(fu["id"]):
					self.backend.delete(fu["id"])
				raise
			self._log("complete", tid, agent, summary, c.get("principal"), worked_minutes=worked_minutes)
			if shut:
				self._shut(tid, shut, status, summary.strip(), result, agent)
			if fu:
				self._log("created", fu["id"], agent, f"{fu['title']} (rest of {tid})")
				if fu["proposed_by"]:
					self._log("proposed", fu["id"], agent, fu["title"])
			self._record_request(agent, request_id, "complete", tid)
			return c.get("retaken")
		late: list[dict] = []
		clash: list[str] = []
		retaken = self._locked(done)
		self._step_end(agent)  # AI-62: ends this worker's timed step
		if isinstance(retaken, dict):  # a repeat: nothing changed
			return self._already(retaken)
		out = self._with_unread(self._with_lease(self.get(tid), None, retaken), late, "complete")
		if clash:
			out["warnings"] = clash + out.get("warnings", [])
		if touched and (tw := self._touched_warnings(out)):
			out["warnings"] = out.get("warnings", []) + tw
		if closes and (ids := (out.get("result") or {}).get("closes")):
			out["closed"] = [{"id": x, "status": (b := self.get(x))["status"], "title": b["title"]} for x in ids]
		if followup is not None and (fid := (out.get("result") or {}).get("followup")):
			f = self.get(fid)
			out["followup"] = {k: f.get(k) for k in ("id", "title", "effective_status", "blocked_by", "open_blockers", "proposed_by")}
		return out

	def _touched_warnings(self, t: dict) -> list[str]:
		"""CORE-47: complete(touched=)'s warnings: paths edited outside the ticket's touches, and other doing tickets whose touches meet them."""
		res, warn = t.get("result") or {}, []
		if res.get("outside"):
			warn.append(f"you edited {', '.join(res['outside'])} outside {t['id']}'s touches: claims are kept apart by touches, so another worker "
			            "may have been editing them too. Check the merge, and list such paths in touches next time (update_ticket before you edit)")
		for o in self._doing_overlaps({"id": t["id"], "touches": res.get("touched", [])}, self._board()):
			warn.append(f"{', '.join(o['files'])} also in {o['id']}'s touches ({o['agent'] or 'no live claim'} doing it"
			            f"{', branch ' + o['branch'] if o['branch'] else ''}): tell them (add_note on {o['id']}); expect a merge conflict")
		return warn

	def _closes(self, tid: str, ids: list[str], agent: str) -> list[dict]:
		"""Caller holds the lock. complete(closes=)'s tickets, read and checked (AI-57); every problem refuses the complete, listed at once."""
		live, out, bad = self._live_claims(), [], []
		humans = {o["name"] for o in self.config["owners"] if o.get("kind") == "human"}
		board = self._board()  # decorated: open blockers
		for x in ids:
			raw = self.backend.read(x)
			if raw is None:
				bad.append(f"no ticket {x}")
			elif raw.get("status") in ("done", "review"):
				bad.append(f"{x} is already {raw['status']}")
			elif x in live and live[x]["agent"] != agent:
				bad.append(f"{x} is claimed by {live[x]['agent']}: they finish it, or ask them to release it")
			# guardrails (owner, 2026-11-26): closing is never a way around a person's decision or a blocker
			elif raw.get("waiting_on"):
				bad.append(f"{x} waits on a human ({raw['waiting_on'][:80]!r}): the answer comes first")
			elif raw.get("proposed_by"):
				bad.append(f"{x} is a proposal nobody accepted yet: a human accepts or deletes it")
			elif access.current() is not None and (raw.get("result") or {}).get("summary") and not raw["result"].get("approved_by"):
				bad.append(f"{x} has a result nobody approved yet: a person approves it (approve_ticket)")
			elif raw.get("owner") in humans and self.profile_of(agent):
				bad.append(f"{x} is owned by {raw['owner']}: tell them it looks done (add_note), they close it")
			elif (ob := (board.get(x) or {}).get("open_blockers")):
				bad.append(f"{x} still waits on {', '.join(ob)}: close those first, or leave it")
			else:
				out.append(raw)
		if bad:
			raise TicketError(f"closes refused, {tid} not completed: " + "; ".join(bad))
		return out

	def _shut(self, tid: str, shut: list[dict], status: str, summary: str, result: dict, agent: str) -> None:
		"""Caller holds the lock. Write complete(closes=)'s tickets: same status as tid, a note and result "Done under tid" (AI-57)."""
		claims = self._claims()
		if any(claims.pop(x["id"], None) for x in shut):  # the completing agent's own claim on one of them
			self._save_claims(claims)
		line = f"Done under {tid}: {summary.splitlines()[0][:300]}"
		for raw in shut:
			_append_note(raw, agent, line, strict=False, kind="complete", status=status)
			raw["status"], raw["updated"] = status, date.today().isoformat()
			raw["done_at"] = _now() if status == "done" else ""
			raw["result"] = {"summary": line, "files": result["files"], "refs": result["refs"], "handoff": "", "by": agent, "at": result["at"], "under": tid}
			self._write(raw)
			self._log("done" if status == "done" else "complete", raw["id"], agent, f"done under {tid}")

	def _followup(self, raw: dict, f, agent: str) -> dict:
		"""Caller holds the lock. complete(followup=) as an unwritten, validated ticket (AI-60): placed where the ticket it continues is;
		schema and proposal gate as for create_ticket by this agent."""
		if not (isinstance(f, dict) and isinstance(f.get("title"), str) and f["title"].strip()):
			raise TicketError("followup needs a title: {title, done_when?, blocked_by?: [ids it waits on], body?, priority?, touches?} = the part left to do")
		if (bad := set(f) - FOLLOWUP_KEYS):
			raise TicketError(f"followup takes {', '.join(sorted(FOLLOWUP_KEYS))}, not {', '.join(sorted(bad))} (the rest is copied from {raw['id']})")
		who, strict = self._creator(agent)
		keep = ("pillar", "owner", "priority", "tags", "touches", "docs", "guidelines", "components", "skills", "mcp")
		data = {k: raw[k] for k in keep if raw.get(k) not in (None, "", [])}
		if raw.get("parent") and self._exists(raw["parent"]):
			data["parent"] = raw["parent"]
		if raw.get("milestone") in {m["key"] for m in self.config.get("milestones") or []}:
			data["milestone"] = raw["milestone"]
		data.update({k: v for k, v in f.items() if k != "body"})
		body = f.get("body")
		data["body"] = f"Rest of {raw['id']}." + (f"\n\n{body.strip()}" if isinstance(body, str) and body.strip() else "")
		pre = raw["id"].rsplit("-", 1)[0]
		nid = self.next_id(pre)
		problems = self._schema_problems(data, pre, strict)
		if problems and strict:
			raise TicketError("followup " + self._schema_refusal(problems))
		try:
			return self._prepare(data, nid, inherited_caps=raw, inherited_components=raw.get("components", []),
			                     proposed_by=who if strict and self.config["agent_tickets"] == "propose" else "")
		except TicketError as e:
			raise TicketError(f"followup refused, {raw['id']} not completed: {e}")

	def report(self, tid: str, by: str, summary: str, files: list[str] | None = None, refs: list[str] | None = None) -> dict:
		"""CORE-68: a person writes the summary a done ticket was closed without (moved to done by hand, not finished with complete()).
		Sets `result` {summary, files, refs, handoff "", by, at}, adds a `complete` note, logs `reported`. Refused unless the ticket is
		done, when it already has a summary, and for a worker (a worker finishes its own tickets with complete)."""
		if not (isinstance(by, str) and by.strip()):
			raise TicketError("report needs `by`: who is writing the summary")
		self._human_only("report", by)
		by = by.strip()
		_check_result_input("report", summary, files, refs, None)
		def run():
			raw = self._fresh(tid)
			if raw.get("status") != "done":
				raise TicketError(f"{tid} is {raw.get('status')}, not done: open work is finished with complete(), which records the summary")
			if (raw.get("result") or {}).get("summary"):
				raise TicketError(f"{tid} already has a summary by {raw['result'].get('by')}: add a note instead")
			_append_note(raw, by, summary.strip(), kind="complete", status="done")
			raw["result"] = {"summary": summary.strip(), "files": [x.strip() for x in files or []], "refs": [x.strip() for x in refs or []],
			                 "handoff": "", "by": by, "at": _now()}
			raw["updated"] = date.today().isoformat()
			self._write(raw)
			self._log("reported", tid, by, summary.strip())
		self._locked(run)
		return self.get(tid)

	def activity(self, tid: str | None = None, limit: int = 50, since: str | None = None) -> list[dict]:
		"""Newest first. `since` (ISO timestamp, naive = UTC) keeps only events at or after it."""
		floor = None
		if since:
			try:
				d = datetime.fromisoformat(since.replace("Z", "+00:00"))
			except ValueError:
				raise TicketError(f"since must be an ISO timestamp like 2026-10-08T18:40:00Z, got {since!r}")
			floor = (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
		limit = max(0, int(limit))
		out = []
		for e in self.backend.events_newest_first(ticket=tid):  # stop as soon as the limit or the floor is reached
			if len(out) >= limit:
				return out
			if floor is not None and _ts(e["ts"]) < floor:
				return out
			if tid is None or e.get("ticket") == tid:
				out.append(dict(e))
		return out

	def digest(self, since: str | None = None) -> dict:
		""""While you were away" (API-7): what happened on the board since `since`, ONE row per ticket, grouped the way a person acts
		on it. since = ISO time (naive = UTC) | `<n>h` | `<n>d` | `monday` (this week's Monday 00:00 UTC); default 24h. The log is read
		newest first and stops at since (or after DIGEST_EVENTS events: `truncated`). A ticket's latest digest event picks its section,
		but only while its status still agrees (a claim ended by an ask, a hand move or a git pull logs nothing read here); otherwise its
		status does (`hand`: it got there by a move no event recorded), or New when it was created in the window, or it is left out.
		-> {since (ISO UTC), truncated, sections: [{key, title, rows}] in DIGEST_SECTIONS order (all five, maybe empty), counts}.
		Row = {id, title, priority, pillar, status, event, ts, agent, note, hand, unreported?, claim_note?}, newest first."""
		floor = _since_floor(since)
		last: dict[str, dict] = {}  # ticket -> its newest digest event (first one met, newest first)
		made: dict[str, dict] = {}  # ticket -> its created event in the window
		truncated, n = False, 0
		for e in self.backend.events_newest_first():
			if _ts(e["ts"]) < floor:
				break
			n += 1
			if n > DIGEST_EVENTS:
				truncated = True
				break
			tid = e.get("ticket")
			if not tid or e.get("event") not in DIGEST_KINDS:
				continue
			last.setdefault(tid, e)
			if e["event"] == "created":
				made.setdefault(tid, e)
		by_id = {t["id"]: t for t in self.list()} if last else {}
		rows: dict[str, list] = {k: [] for k, _ in DIGEST_SECTIONS}
		by_status = {"done": "finished", "review": "review", "doing": "in_progress"}
		for tid, e in last.items():
			t = by_id.get(tid)
			if not t:  # deleted since
				continue
			ev, st = e["event"], t["status"]
			if ev == "created":
				k = by_status.get(st) or "new"
			elif ev == "claim":
				k = "in_progress" if st == "doing" else ""
			elif ev in ("expired", "release"):
				k = "stuck" if st == "todo" else ""
			elif ev == "question":  # it waits in Needs you, not here
				k = ""
			else:  # complete, done
				k = {"review": "review", "done": "finished"}.get(st, "")
			if not k:
				e = made.get(tid, e)
				k = by_status.get(st) or ("new" if tid in made else "")
				if not k:
					continue
			hand = k in ("finished", "review") and e["event"] not in ("complete", "done")
			row = {"id": tid, "title": t.get("title", ""), "priority": t.get("priority"), "pillar": t.get("pillar"), "status": st,
			       "event": e["event"], "ts": e["ts"], "agent": "" if hand else (e.get("agent") or ""),
			       "note": "" if hand else (e.get("note") or ""), "hand": hand}
			if t.get("unreported"):
				row["unreported"] = True
			if k == "in_progress" and (t.get("claim") or {}).get("note"):
				row["claim_note"] = t["claim"]["note"]
			rows[k].append(row)
		for r in rows.values():
			r.sort(key=lambda x: _ts(x["ts"]), reverse=True)
		return {"since": datetime.fromtimestamp(floor, timezone.utc).isoformat(timespec="seconds"), "truncated": truncated,
		        "sections": [{"key": k, "title": title, "rows": rows[k]} for k, title in DIGEST_SECTIONS],
		        "counts": {k: len(rows[k]) for k, _ in DIGEST_SECTIONS}}

	def agents_now(self) -> dict:
		"""The live view: one row per working agent, plus recent activity."""
		live = self._live_claims()
		titles = {i: t.get("title", "") for i, t in self._raw().items()}
		working = [{"agent": c["agent"], "profile": c.get("profile"), "ticket": tid, "title": titles.get(tid, ""),
		            "note": c.get("note", ""), "principal": c.get("principal"), "age_s": c["age_s"], "quiet_s": c["quiet_s"],
		            "session": c.get("session"), "clash": bool(c.get("clash_at"))}  # clash = another session of this name called (CORE-88)
		           for tid, c in sorted(live.items(), key=lambda kv: kv[1]["claimed_at"])]
		return {"working": working, "lease_minutes": self.config["lease_minutes"], "recent": self.activity(limit=20)}


_NO_REPORT = ("finish with complete(): {id} is done with no summary of what changed (cause -> fix -> tests, files, PR); it shows as "
              "Finished without a summary until someone adds one (report {id}: REST POST tickets/{id}/report, CLI report)")


_REVIEW_NEEDS_RESULT = ("{id} has no result, so a reviewer has nothing to check: finish it with complete() (it records the summary, files "
                        "and PR link, and lands in review on a review board), or move it to todo / done")


USER_NAMES = None  # sign-in on (users.py): a function returning every user name, set by the server at start; None = off


def _not_own(tid: str, result: dict | None, verb: str) -> None:
	"""Signed in (users.py): nobody approves or rejects their own work, or their own agents' (result.by / result.principal)."""
	who = access.current()
	res = result or {}
	if who is not None and who.name in (res.get("by"), res.get("principal")):
		raise TicketError(f"{tid} is your work (or your agent's): you can't {verb} it; someone else decides")


def _unreported(t: dict) -> bool:
	"""Done after UNREPORTED_SINCE with no result summary (moved to done by hand, not finished with complete())."""
	return t.get("status") == "done" and not (t.get("result") or {}).get("summary") and str(t.get("done_at") or "")[:10] >= UNREPORTED_SINCE


def _closes_input(tid: str, closes) -> list[str]:
	"""complete(closes=) as a clean list of ids (AI-57): refused before anything is read when it is not one."""
	if closes is None or closes == []:
		return []
	if isinstance(closes, str):
		closes = [x for x in closes.replace(",", " ").split() if x]
	if not (isinstance(closes, (list, tuple)) and all(isinstance(x, str) and _ID_TOKEN.fullmatch(x.strip()) for x in closes)):
		raise TicketError("closes is a list of ticket ids, e.g. [\"CORE-12\", \"CORE-14\"]: open tickets whose work landed in this one")
	ids = list(dict.fromkeys(x.strip() for x in closes))
	if tid in ids:
		raise TicketError(f"closes names {tid} itself: list the OTHER tickets this work also finished")
	if len(ids) > CLOSES_MAX:
		raise TicketError(f"closes names {len(ids)} tickets, at most {CLOSES_MAX}")
	return ids


_STALE_HINT = ("no event and no edit for a while: its work may have landed under another ticket. Check (git log, the ticket's touches) "
               "before working it; if it is done, close it with complete(<the ticket that did it>, closes=[this id]) or ask a human")


def _session(s) -> str | None:
	"""A worker session id (CORE-88): any short string, stripped; empty = none (old clients, plain CLI: no check)."""
	s = s.strip() if isinstance(s, str) else ""
	if len(s) > 100 or any(ch.isspace() for ch in s):
		raise TicketError("session is an id of the running worker (no spaces, <= 100 chars), e.g. a uuid")
	return s or None


def _check_result_input(op: str, summary, files, refs, handoff) -> None:
	"""What complete() and report() take, checked before anything changes."""
	if not (isinstance(summary, str) and summary.strip()):
		raise TicketError(f"{op} needs a summary: cause -> fix -> tests, and what was NOT verified")
	for name, v in (("files", files), ("refs", refs)):
		if v is not None and not _short_list(v):
			eg = '["unblockd/store.py"]' if name == "files" else '["https://github.com/o/r/pull/7"]'  # outside the f-string: 3.10 allows no backslash in {} (CORE-89)
			raise TicketError(f"{name} must be a list of short strings (max 50, each up to 300 chars), e.g. {eg}")
	if len(summary.strip()) > SUMMARY_MAX:
		raise TicketError(f"summary is {len(summary.strip())} chars, the limit is {SUMMARY_MAX}: keep cause -> fix -> tests, move detail into an attached file")
	if handoff is not None and not (isinstance(handoff, str) and len(handoff) <= 2000):
		raise TicketError("handoff must be text up to 2000 chars: what the tickets that wait on this one need to know")


def opened_path(x: str) -> str:
	"""One usage.opened path, cleaned (forward slashes, no ./), or TicketError: the usage hook calls it too, so the hook never
	sends a path complete would refuse (AI-107)."""
	x = x.strip().replace("\\", "/")
	while x.startswith("./"):
		x = x[2:]
	if not x or x.startswith("/") or ":" in x or "\n" in x or "'" in x or ".." in x.split("/"):
		raise TicketError("is not a repo-relative path: no leading /, drive letter, colon, quote or ..")
	return x


def _check_usage(u) -> dict:
	"""complete(usage=), checked before anything changes (AI-65): counters are ints >= 0 (input and output required), source says who
	measured them, from / to = the window summed (UTC ISO). Returns the cleaned dict, absent keys left out."""
	how = "usage = {input, output, cache_read?, cache_write?, model?, source, from?, to?, opened?, opened_bash?}: counters measured outside the model (hook, orchestrator, person); leave it out rather than estimate"
	if not isinstance(u, dict):
		raise TicketError(f"usage must be an object: {how}")
	if bad := sorted(set(u) - USAGE_KEYS):
		raise TicketError(f"usage has unknown keys {', '.join(map(str, bad))}: {how}")
	out = {}
	for k in USAGE_COUNTERS:
		v = u.get(k)
		if v is None:
			if k in ("input", "output"):
				raise TicketError(f"usage.{k} is missing: {how}")
			continue
		if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 10**12:
			raise TicketError(f"usage.{k} must be a whole number of tokens >= 0")
		out[k] = v
	for k, cap, need in (("model", 100, False), ("source", 80, True)):
		v = u.get(k)
		if v is None or v == "":
			if need:
				raise TicketError(f"usage.source is missing: name who measured it, e.g. claude-code-transcript, orchestrator, a person's name")
			continue
		if not isinstance(v, str) or "\n" in v or len(v.strip()) > cap or not v.strip():
			raise TicketError(f"usage.{k} must be one line of text up to {cap} chars")
		out[k] = v.strip()
	for k in ("from", "to"):
		if (v := u.get(k)) is not None:
			try:
				_ts(str(v))
			except ValueError:
				raise TicketError(f"usage.{k} must be a UTC ISO time, e.g. 2026-11-22T10:00:00Z")
			out[k] = str(v)
	chars = 0
	for k in ("opened", "opened_bash"):  # AI-107: repo-relative doc paths the harness saw the worker read
		if (v := u.get(k)) is None:
			continue
		if not isinstance(v, list) or len(v) > OPENED_MAX or not all(isinstance(x, str) for x in v):
			raise TicketError(f"usage.{k} must be a list of up to {OPENED_MAX} repo-relative paths")
		clean = []
		for i, x in enumerate(v):
			try:
				clean.append(opened_path(x))
			except TicketError as e:
				raise TicketError(f"usage.{k}[{i}] {e}") from None
		chars += sum(map(len, clean))
		if clean:
			out[k] = clean
	if (cut := u.get("opened_cut")) is not None:
		if not isinstance(cut, bool):
			raise TicketError("usage.opened_cut must be true or false: true when the caps left a doc out")
		if cut:
			out["opened_cut"] = True
	if chars > OPENED_CHARS:
		raise TicketError(f"usage.opened and opened_bash are {chars} chars together, the limit is {OPENED_CHARS}: keep the first ones")
	if "from" in out and "to" in out and _ts(out["from"]) > _ts(out["to"]):
		raise TicketError("usage.from is after usage.to: the window summed runs from the claim to the complete")
	return out


def _append_note(raw: dict, by: str, text: str, strict: bool = True, kind: str = "note", **extra) -> bool:
	"""The one way a note enters a ticket (caller holds the lock and writes): {by, at, kind, text, **extra} at the end of `notes`.
	Over BODY_MAX (body + notes) or NOTES_MAX: strict raises (explicit writes), otherwise the note is skipped and False comes back
	(automatic ones: expiry, release reason; the activity log keeps the event)."""
	notes = raw.setdefault("notes", [])
	size = len(raw.get("body", "")) + sum(len(n.get("text", "")) for n in notes) + len(text)
	if size > BODY_MAX or len(notes) >= NOTES_MAX:
		if strict:
			raise TicketError(f"{raw['id']} would pass {BODY_MAX} chars or {NOTES_MAX} notes: move old detail into an attached file (attach_file) first")
		return False
	notes.append({"n": len(notes) + 1, "by": by, "at": _now(), "kind": kind, "text": text, **extra})
	return True


_NOTE_RE = re.compile(r"— ([^,\n]+), (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:[+-]\d\d:\d\d|Z)?): ([\s\S]*)")
_DONE_RE = re.compile(r"(\d{4}-\d\d-\d\d) \(([^,\n]+), (done|review)\): ([\s\S]*)")
_LEGACY = (("question: ", "question"), ("Rejected: ", "rejected"), ("released: ", "released"))


def split_notes(body: str) -> tuple[str, list[dict]]:
	"""An old body (notes appended as `— by, ISO: text` and complete()'s `YYYY-MM-DD (agent, done): summary`) -> (description, notes).
	A chunk starts at a blank line followed by one of those two shapes; anything else stays with the chunk before it."""
	chunks = re.split(r"\n\n(?=— [^,\n]+, \d{4}-\d\d-\d\dT|\d{4}-\d\d-\d\d \([^,\n]+, (?:done|review)\): )", body or "")
	desc, notes = [], []
	for c in chunks:
		if (m := _NOTE_RE.fullmatch(c)):
			by, at, text = m.groups()
			n = {"by": by, "at": at, "kind": "note", "text": text}
			if text.startswith("Answer to: ") and " — " in text:
				n["q"], n["text"] = text[11:].split(" — ", 1)
				n["kind"] = "answer"
			elif text.startswith(("Approved by ", "Accepted by ")):
				n["kind"] = "approved" if text.startswith("Approved") else "accepted"
			elif text.startswith("claim by ") and " expired" in text:
				n["kind"] = "expired"
			else:
				for pre, kind in _LEGACY:
					if text.startswith(pre):
						n["kind"], n["text"] = kind, text[len(pre):]
			notes.append(n)
		elif (m := _DONE_RE.fullmatch(c)):
			day, by, status, text = m.groups()
			notes.append({"by": by, "at": day, "kind": "complete", "text": text.split("\nDone when:")[0], "status": status})
		elif notes:  # text after a note that is not a note: keep it with that note
			notes[-1]["text"] += "\n\n" + c
		else:
			desc.append(c)
	for i, n in enumerate(notes, 1):
		n["n"] = i
		if n["kind"] in PINNED_KINDS:
			n["pinned"] = True
	return "\n\n".join(desc), notes


def _parse(t: dict) -> dict:
	"""A ticket as stored, from any connector, upgraded from what old files hold (a rule, so it lives here, not in a connector)."""
	if t.get("status") == "pending":  # derived only (effective_status); old files stored it, read as todo
		t["status"] = "todo"
	t.setdefault("rev", 0)
	if "notes" not in t:  # old files: notes were appended to the body; split them out (written back on the ticket's next write)
		t["body"], t["notes"] = split_notes(t.get("body", ""))
	for i, n in enumerate(t["notes"], 1):  # notes written before they were numbered
		n.setdefault("n", i)
	if (r := t.get("result")) is not None and not isinstance(r, dict):  # CORE-99: a result written by hand as text broke every reader
		t["result"] = {"summary": r.strip()} if isinstance(r, str) and r.strip() else None  # (list_boards); saved on the next write
	return t


def _copy(t: dict) -> dict:
	"""A copy of a cached ticket that a caller may change freely (lists and dicts copied two levels deep: result.files, claim)."""
	return {k: v[:] if isinstance(v, list) else {a: b[:] if isinstance(b, list) else dict(b) if isinstance(b, dict) else b for a, b in v.items()} if isinstance(v, dict) else v
	        for k, v in t.items()}


def _step_label(step) -> str | None:
	"""AI-62: one label per step however it is typed: lowercase, words only, single spaces, 40 chars ("UI-smoke!" = "ui smoke")."""
	if not isinstance(step, str):
		return None
	return " ".join(re.sub(r"[^a-z0-9]+", " ", step.lower()).split())[:40].strip() or None


def _now() -> str:
	return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ts(iso: str) -> float:
	d = datetime.fromisoformat(iso[:-1] + "+00:00" if iso.endswith("Z") else iso)
	return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()  # a time without offset is UTC, like every stored one


def _since_floor(since: str | None, now: float | None = None) -> float:
	"""A digest's since as a UTC timestamp: ISO time (naive = UTC), `<n>h`, `<n>d`, `monday` (this week's Monday 00:00 UTC); None = 24h."""
	now = time.time() if now is None else now
	v = (since or "24h").strip().lower()
	m = re.fullmatch(r"(\d{1,4})([hd])", v)
	if m:
		return now - int(m[1]) * (3600 if m[2] == "h" else 86400)
	if v in ("monday", "mon", "week"):
		d = datetime.fromtimestamp(now, timezone.utc)
		return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() - d.weekday() * 86400
	try:
		return _ts(since.strip())
	except ValueError:
		raise TicketError(f"since must be an ISO time like 2026-10-08T18:40:00Z, 24h, 7d or monday, got {since!r}")


def _wait_s(v) -> float:
	"""claim / claim_next wait_s: seconds, clamped to 0..WAIT_MAX (AI-46)."""
	try:
		return min(max(float(v or 0), 0.0), WAIT_MAX)
	except (TypeError, ValueError):
		raise TicketError(f"wait_s must be a number of seconds (0-{WAIT_MAX})")


class Busy(TicketError):
	"""claim(tid) refused only because another live claim holds overlapping touches: waiting (wait_s) can help (AI-46)."""


def _iso(ts: float) -> str:
	return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _fmt_min(m: float) -> str:
	return str(int(m)) if float(m).is_integer() else f"{m:g}"


SIMILAR_MAX = 3  # similar open tickets named in a create reply (CORE-77)
SIMILAR_MIN = 0.5  # score a match needs (cosine of idf-weighted title words: 1 = same words)
SIMILAR_TOUCH = 0.25  # added when the touches overlap too
_STOP = frozenset("the and for with from into onto when that this then than are was were not but its it's can should must will one two all any "
                  "add use make new get set via per out off our your their his her has have had also only just more less done every".split())
_WORDS: dict[str, frozenset] = {}  # title -> its words (similar() reads every open title on each create)


def _title_words(title: str) -> frozenset:
	"""A title's meaningful words: lowercase, 3+ letters, no stop words or numbers, plural folded (dependencies -> dependency, issues -> issue)."""
	got = _WORDS.get(title)
	if got is None:
		ws = set()
		for w in re.findall(r"[a-z0-9]+", title.lower()):
			if len(w) < 3 or w in _STOP or w.isdigit():
				continue
			ws.add(w[:-3] + "y" if w.endswith("ies") and len(w) > 4 else w[:-1] if w.endswith("s") and not w.endswith("ss") and len(w) > 3 else w)
		if len(_WORDS) > 20000:
			_WORDS.clear()
		got = _WORDS[title] = frozenset(ws)
	return got


def _is_dir(base, rel: str) -> bool:
	"""Is a touches entry a folder of the project (one stat)?"""
	try:
		return (base / rel.replace("\\", "/").strip("/")).is_dir()
	except (OSError, ValueError):
		return False


def _overlap(a: str, b: str) -> bool:
	"""Do two paths/globs touch the same files? (same path, one inside the other, or a glob match)"""
	a, b = a.replace("\\", "/").strip("/"), b.replace("\\", "/").strip("/")
	return a == b or a.startswith(b + "/") or b.startswith(a + "/") or fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a)
