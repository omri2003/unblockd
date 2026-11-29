"""Token usage from a Claude Code transcript, for complete(usage=) (AI-65). Stdlib only.

A model cannot see its own token use, so a number it reports would be invented. Claude Code writes every API reply to the session's
transcript (JSONL): assistant entries carry message.usage {input_tokens, output_tokens, cache_read_input_tokens,
cache_creation_input_tokens}, message.model and a timestamp. One reply is split over several entries (one per content block) that
repeat the same message.id and usage, so each id is counted once (the last entry wins).

    summarize(path, since=None, until=None) -> {input, output, cache_read, cache_write, model, source, from, to} | None

As a Claude Code PreToolUse hook (wiring: docs/reference.md "Token usage"):

    python -m unblockd.hooks.usage [--dir TICKETS]

reads the hook's JSON on stdin; when the call is unblockd's complete (the MCP tool, or `unblockd.cli ... complete ID` in a shell) and
has no usage yet, it sums the transcript from the ticket's claim (claimed_at of the live claim, read through the board: --dir,
TICKETS_DIR, the command's own --dir, or UNBLOCKD_URL) to now and answers with updatedInput = the same call plus usage. Anything it
can't work out (no live claim, no transcript, no assistant entries) = no output: the call runs unchanged, without usage. Exit is
always 0: it never blocks a complete.
"""
from __future__ import annotations

import json
import os
import shlex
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


def _claimed_at(tid: str, board: str | None) -> str | None:
	"""The live claim's claimed_at, read like the CLI does (UNBLOCKD_URL, else the board folder / database location)."""
	from .. import cli, store as st  # here, not at the top: summarize() needs neither
	url = os.environ.get("UNBLOCKD_URL")
	if not url and not board:
		return None
	try:
		s = cli.Remote(url, os.environ.get("UNBLOCKD_TOKEN"), os.environ.get("UNBLOCKD_BOARD")) if url else st.Store(board)
		return ((s.get(tid) or {}).get("claim") or {}).get("claimed_at")
	except Exception:  # down, no such ticket, no board: no usage, never a blocked complete
		return None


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


def hook_reply(hook: dict, board: str | None = None) -> dict | None:
	"""What the PreToolUse hook prints for this stdin object, or None (print nothing: the call runs unchanged)."""
	args = hook.get("tool_input") if isinstance(hook.get("tool_input"), dict) else {}
	call = _complete_call(str(hook.get("tool_name") or ""), args)
	if not call:
		return None
	tid, cmd_dir, kind = call
	path = _transcript(hook)
	since = _claimed_at(tid, cmd_dir or board) if path else None
	if not since:
		return None
	try:
		usage = summarize(path, since=since, until=_iso(datetime.now(timezone.utc).timestamp()))
	except (OSError, ValueError):
		return None
	if not usage:
		return None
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
	out = hook_reply(hook, board) if isinstance(hook, dict) else None
	if out:
		print(json.dumps(out))
	return 0  # always 0: a hook error must never stop a complete


if __name__ == "__main__":
	sys.exit(main())
