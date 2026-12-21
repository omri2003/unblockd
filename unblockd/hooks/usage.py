"""Token usage from a Claude Code transcript, for complete(usage=) (AI-65). Stdlib only.

A model cannot see its own token use, so a number it reports would be invented. Claude Code writes every API reply to the session's
transcript (JSONL): assistant entries carry message.usage {input_tokens, output_tokens, cache_read_input_tokens,
cache_creation_input_tokens}, message.model and a timestamp. One reply is split over several entries (one per content block) that
repeat the same message.id and usage, so each id is counted once (the last entry wins).

    summarize(path, since=None, until=None) -> {input, output, cache_read, cache_write, model, source, from, to} | None
    opened(path, since, until, root, skip=()) -> {opened: [...], opened_bash: [...]}  (AI-107: the docs the worker read)

As a Claude Code PreToolUse hook (wiring: docs/reference.md "Token usage"):

    python -m unblockd.hooks.usage [--dir TICKETS] [--opened]

reads the hook's JSON on stdin; when the call is unblockd's complete (the MCP tool, or `unblockd.cli ... complete ID` in a shell) and
has no usage yet, it sums the transcript from the ticket's claim (claimed_at of the live claim, read through the board: --dir,
TICKETS_DIR, the command's own --dir, or UNBLOCKD_URL) to now and answers with updatedInput = the same call plus usage. Anything it
can't work out (no live claim, no transcript, no assistant entries) = no output: the call runs unchanged, without usage. Exit is
always 0: it never blocks a complete.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SOURCE = "claude-code-transcript"
_KEYS = (("input", "input_tokens"), ("output", "output_tokens"), ("cache_read", "cache_read_input_tokens"), ("cache_write", "cache_creation_input_tokens"))


def _ts(iso: str) -> float:
	d = datetime.fromisoformat(iso[:-1] + "+00:00" if iso.endswith("Z") else iso)
	return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _iso(ts: float) -> str:
	return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _int(v) -> int:
	return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def summarize(path, since: str | None = None, until: str | None = None) -> dict | None:
	"""Sum the assistant replies in the transcript at `path` whose timestamp is in [since, until] (UTC ISO, both optional).
	None when nothing in the window carries usage. model = the one model seen, else every model joined with "+" (most output first)."""
	lo = _ts(since) if since else None
	hi = _ts(until) if until else None
	seen: dict[str, tuple[float, str, dict]] = {}
	with open(path, encoding="utf-8", errors="replace") as f:
		for n, line in enumerate(f):
			try:
				e = json.loads(line)
			except ValueError:
				continue  # a half-written last line, or noise
			if not isinstance(e, dict) or e.get("type") != "assistant":
				continue
			m = e.get("message")
			if not isinstance(m, dict) or not isinstance(m.get("usage"), dict) or not e.get("timestamp"):
				continue
			try:
				t = _ts(str(e["timestamp"]))
			except ValueError:
				continue
			if (lo is not None and t < lo) or (hi is not None and t > hi):
				continue
			key = m.get("id") or e.get("requestId") or e.get("uuid") or f"line {n}"
			seen[key] = (t, str(m.get("model") or ""), m["usage"])  # same reply again: the last entry wins
	if not seen:
		return None
	out = {k: 0 for k, _ in _KEYS}
	by_model: dict[str, int] = {}
	for _, model, u in seen.values():
		for k, src in _KEYS:
			out[k] += _int(u.get(src))
		if model and not model.startswith("<"):  # "<synthetic>" = a message Claude Code wrote itself, no model ran
			by_model[model] = by_model.get(model, 0) + _int(u.get("output_tokens"))
	times = [t for t, _, _ in seen.values()]
	if by_model:
		out["model"] = "+".join(sorted(by_model, key=lambda k: (-by_model[k], k)))[:100]
	out.update({"source": SOURCE, "from": since or _iso(min(times)), "to": until or _iso(max(times))})
	return out


DOC_EXT = (".md", ".txt")
READ_TOOLS = ("Read", "Grep")  # Grep's `path` when it names one doc (a search inside it)
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
CMD_MAX = 20_000  # a longer shell command (a pasted blob, a big script) is not scanned: the regexes stay fast
DOC_IN_CMD = re.compile(r"[\w./\\:-]{1,300}\.(?:md|txt)(?![\w.])", re.I)  # a doc path inside a shell command (lower confidence)
READ_CMD = re.compile(r"^\s*(?:\w+=\S*\s+)*(?:cat|sed\s+-n|head|tail|less|more|type|nl|get-content|gc|select-string|grep|rg|diff)\b", re.I)
_DRIVE = re.compile(r"^[A-Za-z]:/")
_HEREDOC = re.compile(r"""<<-?[ \t]*(['"]?)(\w+)\1[^\n]*\n.*?(?:\n[ \t]*\2[ \t]*(?=\n|$)|$)|@'.*?'@|@".*?"@""", re.S)  # bash heredoc, PowerShell here-string


def _segments(cmd: str) -> list[str]:
	"""A command split at unquoted && || ; | and newlines: a `\\|` inside a quoted grep pattern does not split it."""
	out, cur, q, i = [], [], None, 0
	while i < len(cmd):
		ch = cmd[i]
		if q:
			if ch == "\\" and q == '"' and i + 1 < len(cmd):
				cur.append(cmd[i:i + 2])
				i += 2
				continue
			q = None if ch == q else q
		elif ch in "'\"":
			q = ch
		elif cmd.startswith(("&&", "||"), i) or ch in ";|\n":
			out.append("".join(cur))
			cur = []
			i += 2 if cmd.startswith(("&&", "||"), i) else 1
			continue
		cur.append(ch)
		i += 1
	out.append("".join(cur))
	return out


_CD = re.compile(r"""^\s*(?:cd|set-location|sl|pushd)\s+(?:-\w+\s+)?(['"]?)([^'";|&\n]+?)\1\s*$""", re.I)


def _cmd_docs(cmd: str, cwd: str | None = None) -> list[tuple[str, str | None]]:
	"""(doc path, folder it is relative to) for each doc named in the segments of a shell command that print or search a file
	(READ_CMD: cat, sed -n, head, grep, Get-Content ...), after dropping heredoc / here-string bodies (a script's own text). The
	folder is `cwd` moved by each `cd` before that segment (None when unknown). An edit (`sed -i`), a commit message or an echo is
	no read. Commands over CMD_MAX chars give nothing."""
	if len(cmd) > CMD_MAX:
		return []
	out, here = [], cwd
	for seg in _segments(_HEREDOC.sub(" ", cmd)):
		if m := _CD.match(seg):
			to = _bash_path(m.group(2).strip())
			here = to if to.startswith("/") or _DRIVE.match(to) else ((Path(_bash_path(here)) / to).as_posix() if here else None)
		elif READ_CMD.match(seg):
			out += [(x, here) for x in DOC_IN_CMD.findall(seg)]
	return out


def _bash_path(p: str) -> str:
	"""Git Bash / MSYS spelling of a Windows path (/c/Users/x) as Windows spells it (C:/Users/x); others unchanged."""
	p = p.replace("\\", "/")
	return f"{p[1].upper()}:/{p[3:]}" if os.name == "nt" and re.match(r"^/[A-Za-z](?:/|$)", p) else p


def _worktrees(root: Path) -> list[Path]:
	"""root and every other checkout of the same repo (git worktree list), deepest first so a worktree inside the main checkout
	(.claude/worktrees/x) wins over it. Only root when git is missing or fails."""
	out = [root]
	try:
		r = subprocess.run(["git", "-C", str(root), "worktree", "list", "--porcelain"], capture_output=True, text=True, timeout=5)
		out += [Path(ln[9:].strip()).resolve() for ln in r.stdout.splitlines() if ln.startswith("worktree ")]
	except (OSError, subprocess.SubprocessError, ValueError):
		pass
	return sorted(dict.fromkeys(out), key=lambda d: -len(d.parts))


def _rel(p, roots, base: str | None = None) -> str | None:
	"""A doc path as the project names it (repo-relative, forward slashes), or None: not .md / .txt, not a file in any of `roots`
	(the repo's checkouts, or one root), a network path, or one the store would refuse (store.opened_path: `..`, `:`, a quote the
	CLI's JSON cannot carry). A relative path is taken from `base` (the call's folder) when known, else from the repo root."""
	from ..store import TicketError, opened_path
	roots = [Path(roots)] if isinstance(roots, (str, Path)) else roots
	if not isinstance(p, str) or not p.strip() or len(p) > 1000:
		return None
	p = _bash_path(p.strip()).partition("#")[0]
	if not p.lower().endswith(DOC_EXT) or p.startswith("//") or "'" in p:
		return None
	if not (p.startswith("/") or _DRIVE.match(p)) and base:
		p = (Path(_bash_path(base)) / p).as_posix()
	try:
		if p.startswith("/") or _DRIVE.match(p):
			full = Path(p).resolve()
			r = next((r for r in roots if full.is_relative_to(r)), None)
			if r is None:
				return None
			p, found = full.relative_to(r).as_posix(), full.is_file()
		else:
			found = any((r / p).is_file() for r in roots)
		return opened_path(p) if found else None
	except (TicketError, OSError, ValueError):
		return None


def _covered(p: str, skip) -> bool:
	return any(p == s or p.startswith(s.rstrip("/") + "/") for s in skip)


def opened(path, since: str | None, until: str | None, root, skip=(), roots=None) -> dict:
	"""The docs (.md, .txt) the transcript's tool calls in [since, until] read: {opened: Read / Grep / unblockd read_doc paths,
	opened_bash: doc paths a Bash or PowerShell command names (lower confidence)}, repo-relative to `root`, first read first, at most
	OPENED_MAX each and OPENED_CHARS in all (store.py), every path one the store accepts. A read in any checkout of the repo
	(`roots`, default: git worktree list from root) counts under its repo-relative path. Left out: paths that are not a file now, docs the window edits or writes with a tool, and `skip` (the ticket's touches and the complete's files): those are
	the work itself, not something read to do it. Shell commands count only in their reading segments (_cmd_docs). Empty lists are
	left out. opened_cut = True when a cap left a doc out."""
	from ..store import OPENED_CHARS, OPENED_MAX  # here: summarize() needs no store
	root = Path(root).resolve()
	roots = _worktrees(root) if roots is None else [Path(r).resolve() for r in roots]
	lo, hi = (_ts(since) if since else None), (_ts(until) if until else None)
	got, bash, edited, ids = [], [], set(), set()
	with open(path, encoding="utf-8", errors="replace") as f:
		for line in f:
			try:
				e = json.loads(line)
			except ValueError:
				continue
			if not isinstance(e, dict) or e.get("type") != "assistant" or not isinstance(e.get("message"), dict):
				continue
			try:
				t = _ts(str(e.get("timestamp") or ""))
			except ValueError:
				continue
			if (lo is not None and t < lo) or (hi is not None and t > hi):
				continue
			for b in e["message"].get("content") or []:
				if not isinstance(b, dict) or b.get("type") != "tool_use" or not isinstance(b.get("input"), dict):
					continue
				if (bid := str(b.get("id"))) in ids:
					continue
				ids.add(bid)  # one call is repeated over entries: count it once
				name, a, here = str(b.get("name") or ""), b["input"], e.get("cwd") if isinstance(e.get("cwd"), str) else None
				if name in READ_TOOLS:
					got.append(_rel(a.get("file_path") or a.get("path"), roots, here))
				elif name.endswith("__read_doc") and "unblockd" in name:
					more = a.get("paths") if isinstance(a.get("paths"), list) else []
					got += [_rel(x, roots) for x in [a.get("path"), *more]]  # read_doc paths are repo-relative already
				elif name in EDIT_TOOLS:
					edited.add(_rel(a.get("file_path") or a.get("notebook_path"), roots, here))
				elif name in ("Bash", "PowerShell") and isinstance(a.get("command"), str):
					bash += [_rel(x, roots, d) for x, d in _cmd_docs(a["command"], here)]
	out, chars = {}, 0
	for key, xs, other in (("opened", got, set()), ("opened_bash", bash, set(got))):
		keep = []
		for x in dict.fromkeys(x for x in xs if x):
			if x in edited or x in other or _covered(x, skip):
				continue
			if len(keep) >= OPENED_MAX or chars + len(x) > OPENED_CHARS:
				out["opened_cut"] = True
				continue
			keep.append(x)
			chars += len(x)
		if keep:
			out[key] = keep
	return out


def _root(cwd) -> Path | None:
	"""The project the hook runs in: the nearest folder holding .git (a file in a linked worktree), from the hook's cwd up; the cwd
	itself when none has one."""
	if not isinstance(cwd, str) or not cwd:
		return None
	p = Path(cwd).resolve()
	for d in (p, *p.parents):
		if (d / ".git").exists():
			return d
	return p


def _complete_call(tool: str, args: dict) -> tuple[str, str | None, str] | None:
	"""(ticket id, board dir or None, "mcp" | "cli") when this tool call is unblockd's complete without usage, else None."""
	if tool.startswith("mcp__") and tool.endswith("__complete") and "unblockd" in tool:
		return (args["id"], None, "mcp") if args.get("usage") is None and isinstance(args.get("id"), str) else None
	cmd = args.get("command")
	if tool not in ("Bash", "PowerShell") or not isinstance(cmd, str) or "unblockd.cli" not in cmd or "\n" in cmd.strip():
		return None
	try:
		words = shlex.split(cmd, posix=True)
	except ValueError:
		return None
	if "complete" not in words or "--usage" in words or any(w in ("&&", "||", ";", "|", "&") or w.endswith(";") for w in words):
		return None  # one plain command only: an appended flag could land on the wrong one
	i = words.index("complete")
	tid = words[i + 1] if i + 1 < len(words) and not words[i + 1].startswith("-") else None
	d = words[words.index("--dir") + 1] if "--dir" in words[:i] and words.index("--dir") + 1 < i else None
	return (tid, d, "cli") if tid else None


def _claimed(tid: str, board: str | None) -> tuple[str | None, list]:
	"""(the live claim's claimed_at, the ticket's touches), read like the CLI does (UNBLOCKD_URL, else the board folder / database location)."""
	from .. import cli, store as st  # here, not at the top: summarize() needs neither
	url = os.environ.get("UNBLOCKD_URL")
	if not url and not board:
		return None, []
	try:
		s = cli.Remote(url, os.environ.get("UNBLOCKD_TOKEN"), os.environ.get("UNBLOCKD_BOARD")) if url else st.Store(board)
		t = s.get(tid) or {}
		return (t.get("claim") or {}).get("claimed_at"), [x for x in t.get("touches") or [] if isinstance(x, str)]
	except Exception:  # down, no such ticket, no board: no usage, never a blocked complete
		return None, []


def _transcript(hook: dict) -> str | None:
	"""The transcript of whoever makes the call: inside a subagent (agent_id set), its own file under <session>/subagents/ when it exists."""
	main = hook.get("transcript_path")
	if not main:
		return None
	aid, sid = hook.get("agent_id"), hook.get("session_id")
	if aid and sid:
		sub = Path(main).parent / str(sid) / "subagents" / f"agent-{aid}.jsonl"
		if sub.is_file():
			return str(sub)
	return main if Path(main).is_file() else None


def _flag_values(cmd: str, flag: str) -> list[str]:
	try:
		w = shlex.split(cmd, posix=True)
	except ValueError:
		return []
	return [w[i + 1] for i in range(len(w) - 1) if w[i] == flag]


_PROBE = "from unblockd import store; print(int('opened' in getattr(store, 'USAGE_KEYS', ())))"


def _cli_takes_docs(cmd: str, cwd) -> bool:
	"""Does the unblockd this CLI command will run accept usage.opened (AI-110)? Asked of the command's own python, in the hook's
	cwd (where the command runs), so a newer hook never sends keys an older store refuses. Remote CLI (UNBLOCKD_URL): the server
	decides, unknown here: False. Any failure: False."""
	if os.environ.get("UNBLOCKD_URL"):
		return False
	try:
		words = shlex.split(cmd, posix=True)
		env = dict(os.environ)
		while words and re.match(r"^[A-Za-z_]\w*=", words[0]):  # PYTHONPATH=... python -m unblockd.cli: the same env for the probe
			k, _, v = words.pop(0).partition("=")
			env[k] = v
		exe = words[: words.index("-m")] if "-m" in words else []
		if not exe or words[words.index("-m") + 1] != "unblockd.cli":
			return False
		r = subprocess.run([*exe, "-c", _PROBE], cwd=cwd if isinstance(cwd, str) and cwd else None, env=env, capture_output=True, text=True, timeout=10)
		return r.returncode == 0 and r.stdout.strip() == "1"
	except (OSError, ValueError, IndexError, subprocess.SubprocessError):
		return False


def hook_reply(hook: dict, board: str | None = None, docs: bool = False) -> dict | None:
	"""What the PreToolUse hook prints for this stdin object, or None (print nothing: the call runs unchanged). The docs read
	(opened) go in only when the receiver accepts them: `docs` (--opened: you know your MCP server / remote board is new enough),
	or a local CLI command whose unblockd says so (_cli_takes_docs). Else token counts only, which every version takes."""
	args = hook.get("tool_input") if isinstance(hook.get("tool_input"), dict) else {}
	call = _complete_call(str(hook.get("tool_name") or ""), args)
	if not call:
		return None
	tid, cmd_dir, kind = call
	path = _transcript(hook)
	since, touches = _claimed(tid, cmd_dir or board) if path else (None, [])
	if not since:
		return None
	until = _iso(datetime.now(timezone.utc).timestamp())
	try:
		usage = summarize(path, since=since, until=until)
	except (OSError, ValueError):
		return None
	if not usage:
		return None
	try:
		if not (docs or (kind == "cli" and _cli_takes_docs(args["command"], hook.get("cwd")))):
			raise LookupError("receiver may refuse opened")  # token counts only
		files = args.get("files") if kind == "mcp" else _flag_values(args["command"], "--file")
		root = _root(hook.get("cwd"))
		usage.update(opened(path, since, until, root, [*touches, *(f for f in files if isinstance(f, str))] if isinstance(files, list) else touches) if root else {})
	except Exception:  # anything in the docs part: the token counts still go
		pass
	if kind == "mcp":
		new = {**args, "usage": usage}
	else:  # JSON with no single quote inside, so one '...' works in bash and PowerShell alike
		new = {**args, "command": args["command"].rstrip() + " --usage '" + json.dumps(usage, separators=(",", ":")).replace("'", "") + "'"}
	return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": new}}


def main(argv: list[str] | None = None) -> int:
	argv = sys.argv[1:] if argv is None else argv
	board = argv[argv.index("--dir") + 1] if "--dir" in argv and argv.index("--dir") + 1 < len(argv) else os.environ.get("TICKETS_DIR")
	try:
		hook = json.loads(sys.stdin.read() or "{}")
	except ValueError:
		return 0
	try:
		out = hook_reply(hook, board, "--opened" in argv) if isinstance(hook, dict) else None
	except Exception:  # never a traceback, never exit 1: the complete runs unchanged
		out = None
	if out:
		print(json.dumps(out))
	return 0  # always 0: a hook error must never stop a complete


if __name__ == "__main__":
	sys.exit(main())
