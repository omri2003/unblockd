"""Who may do what on a board, when local users are on (users.py). One table for every front door: the web API, the HTTP MCP
server and chat all ask check(actor, board, action) with an action from ACTIONS.

Roles per board, lowest first: viewer < member < admin. A server admin is admin on every board. A person sees only the boards
they are a member of: any other board, existing or not, is "no such board" (404), so names of other boards never leak.
A role too low is a Denied (403) worded as how to fix it.

The local CLI, the stdio MCP server and editing ticket files are trusted (whoever runs them already has the files): roles
cover what reaches the server over HTTP only.

The actor of the request in progress is the context variable ACTOR (None = users off, or a local trusted caller): the Store
reads it to record who did what (`principal`), to bind a claim to the person who made it, and to refuse approving your own
work. Agents working through a person's key act as that person; a worker-shaped name (an agent profile's) keeps the worker
limits the Store already has.
"""
from __future__ import annotations

import contextvars
import dataclasses
import fnmatch
import posixpath
from dataclasses import dataclass, field

from .errors import NotFound, TicketError

ROLES = ("viewer", "member", "admin")
RANK = {r: i for i, r in enumerate(ROLES)}

# action -> the lowest role that may do it; human_only = a worker-shaped name (an agent profile's) is refused by the Store.
ACTIONS: dict[str, dict] = {
	"read": {"role": "viewer"},                       # every GET on the board: tickets, meta, docs, files, media, map, plan, ...
	"preview": {"role": "viewer"},                    # write-free previews: tickets/hints, profiles/preview
	"ticket.create": {"role": "member"},
	"ticket.edit": {"role": "member"},                # PATCH a ticket / several, split, dismiss late notes
	"ticket.note": {"role": "member"},
	"ticket.files": {"role": "member"},               # attach / detach files and images
	"ticket.claim": {"role": "member"},               # claim, heartbeat, release (own claim), complete, ask
	"ticket.report": {"role": "member"},
	"ticket.answer": {"role": "member", "human_only": True},
	"ticket.accept": {"role": "member", "human_only": True},
	"ticket.review": {"role": "member", "human_only": True},   # approve / reject work in review
	"ticket.reject_proposal": {"role": "member", "human_only": True},  # DELETE a proposal with a reason
	"doc.write": {"role": "member"},                  # a repo doc no agent follows as instructions
	"arch.write": {"role": "member"},                 # Map components (add / edit) and edges
	"chat": {"role": "member"},                       # every question costs API money
	"doc.write_trusted": {"role": "admin"},           # docs agents follow: board / profile docs, skills, AGENTS.md, CLAUDE.md, .claude/**
	"arch.delete": {"role": "admin"},
	"ticket.delete": {"role": "admin"},               # delete a ticket that is not a proposal
	"claim.release_other": {"role": "admin"},         # end a claim another person's agent holds
	"board.config": {"role": "admin"},
	"profiles.write": {"role": "admin"},
	"tools.write": {"role": "admin"},
	"overlaps.reset": {"role": "admin"},
	"members": {"role": "admin"},
	"board.archive": {"role": "admin", "human_only": True},   # archive / unarchive the board (read-only while archived)
	"board.delete": {"role": "admin", "human_only": True},    # delete it (restorable for 24 h), restore it
}
SERVER_ACTIONS = ("boards.create", "users")  # not per board: a server admin's (boards.create: or everyone, UNBLOCKD_BOARD_CREATORS)
TRUSTED_NAMES = ("agents.md", "claude.md")


@dataclass
class Actor:
	"""The signed-in person of one request or tool call. roles = {board: role}; board / role = the board the call runs on and
	the role there (set only on the copy bind() makes; the Store reads role to let a board admin act on another person's
	claim). via = session | key."""
	name: str
	server_admin: bool = False
	roles: dict = field(default_factory=dict)
	via: str = "session"
	must_change: bool = False
	display: str = ""
	key_id: str | None = None
	session: str | None = None  # the session's hash (a password change keeps this one)
	board: str | None = None
	role: str | None = None

	def role_on(self, board: str | None) -> str | None:
		return "admin" if self.server_admin else self.roles.get(board)

	@property
	def is_admin(self) -> bool:
		"""Admin of the board this copy is bound to (or of every board)."""
		return self.server_admin or self.role == "admin"


ACTOR: contextvars.ContextVar[Actor | None] = contextvars.ContextVar("unblockd_actor", default=None)


def current() -> Actor | None:
	return ACTOR.get()


class Denied(TicketError):
	"""The actor's role is too low (HTTP 403)."""


class SignIn(TicketError):
	"""No one is signed in, or the session ended (HTTP 401)."""


NO_BOARD = "no such board"


def can(role: str | None) -> list[str]:
	"""The actions a role allows, for GET /api/me (the UI hides what is not in it)."""
	if role is None:
		return []
	return [a for a, r in ACTIONS.items() if RANK[role] >= RANK[r["role"]]]


def check(actor: Actor, board: str, action: str) -> str:
	"""Allow `action` on `board` for `actor`, or raise: not a member = NotFound("no such board") whatever the board; a role too
	low = Denied, worded as how to fix it. An action missing from ACTIONS needs admin (fail closed). Returns the actor's role
	there; the actor is never changed (bind() makes the copy a call runs as)."""
	need = ACTIONS.get(action, {"role": "admin"})["role"]
	role = actor.role_on(board)
	if role is None:
		raise NotFound(NO_BOARD)
	if RANK[role] < RANK[need]:
		article = "an" if need == "admin" else "a"
		raise Denied(f"you are a {role} on {board}; ask an admin of {board} to make you {article} {need}")
	return role


def bind(actor: Actor, board: str, role: str) -> Actor:
	"""A copy of `actor` for one call on `board` (role = what check() returned): what ACTOR holds while the Store runs."""
	return dataclasses.replace(actor, roles=dict(actor.roles), board=board, role=role)


def _norm(x) -> str:
	"""A configured doc path as a lowercase project-relative POSIX path: no #section, no leading / or ./, no // or a/./b."""
	p = str(x or "").split("#", 1)[0].replace("\\", "/").strip().lstrip("/")
	p = posixpath.normpath(p) if p else ""
	return "" if p in (".", "") else p.lower()


def _configured(cfg: dict) -> list[str]:
	"""The doc paths a board's settings send to agents: docs, docs_by_tag, every profile's docs, skill paths."""
	paths = list(cfg.get("docs") or [])
	for v in (cfg.get("docs_by_tag") or {}).values():
		paths += v if isinstance(v, list) else [v]
	for a in cfg.get("agents") or []:
		paths += a.get("docs") or []
	for s in (cfg.get("skills") or {}).values():
		if isinstance(s, dict) and s.get("path"):
			paths.append(s["path"])
		elif isinstance(s, str):
			paths.append(s)
	return [p for p in map(_norm, paths) if p]


def trusted_doc(store, path: str, others=()) -> bool:
	"""Is `path` a doc agents follow as instructions: AGENTS.md / CLAUDE.md anywhere, anything under a .claude folder, or a path
	the settings of this board or of `others` (boards on the same project folder) send to agents (a file; a folder = everything
	in it; a glob). Decided on the path the write would really reach (knowledge._doc_path: resolved, so ./, //, %2F, symlinks and
	Windows short names land on the real name), compared without case. A path the write refuses anyway is not trusted (the
	write's own error says why). Writing a trusted doc needs admin."""
	from . import knowledge as kn  # noqa: PLC0415 - knowledge imports store, which imports this module
	try:
		_, rel = kn._doc_path(store, path)
	except TicketError:
		return False
	low = rel.lower()
	parts = low.split("/")
	if parts[-1] in TRUSTED_NAMES or ".claude" in parts:
		return True
	for s in (store, *others):
		for e in _configured(s.config):
			if any(ch in e for ch in "*?[") and fnmatch.fnmatchcase(low, e):
				return True
			if low == e or low.startswith(e.rstrip("/") + "/"):
				return True
	return False


class Scoped:
	"""A Boards limited to the boards one person may read (chat): other boards are "no such board", existing or not."""

	def __init__(self, boards, allowed):
		self._b, self.allowed = boards, set(allowed)
		self.system = boards.system

	def all(self) -> dict:
		return {k: v for k, v in self._b.all().items() if k in self.allowed}

	def get(self, board: str | None = None):
		if board is None:
			ids = list(self.all())
			if not ids:
				raise NotFound(NO_BOARD)
			board = ids[0]
		if board not in self.allowed:
			raise NotFound(NO_BOARD)
		return self._b.get(board)

	def summary(self) -> list[dict]:
		return [r for r in self._b.summary() if r["id"] in self.allowed]

	def needs(self, board: str | None = None) -> list[dict]:
		if board is not None and board not in self.allowed:
			raise NotFound(NO_BOARD)
		return [r for r in self._b.needs(board) if r["id"] in self.allowed]
