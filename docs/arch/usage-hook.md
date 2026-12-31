---
paths: unblockd/hooks/usage.py
---
# Usage hook
Token usage for `complete(usage=)`, summed from a Claude Code transcript (a model cannot see its own token use), plus the docs the worker read during the claim (`opened`, AI-107). As an optional PreToolUse hook it rewrites an unblockd complete call to carry `usage`, summed from the live claim's `claimed_at` to now; anything it can't work out prints nothing, and it always exits 0, so it never blocks a complete.

## Connections
- [CLI](cli.md) — the hook reads the live claim and its touches through `cli.Remote` when `UNBLOCKD_URL` is set (usage.py:242-253); `usage-from-transcript` calls `summarize` and prints the JSON `complete --usage` takes (cli.py:100-110); the CLI form of complete is recognised by its words, so the `complete ID` argument order and `--file` are a contract (usage.py:223-239)
- [store](store.md) — without `UNBLOCKD_URL` the claim is read with `store.Store(board)` (usage.py:249); `summarize` and `opened` return only keys in `store.USAGE_KEYS`, and `opened` stays within `store.OPENED_MAX` / `OPENED_CHARS` (usage.py:164, store.py:196-197); every path goes through `store.opened_path` (store.py:3928), the cleaner complete uses, which complete validates before anything changes (store.py:3939)
- [knowledge](knowledge.md) — `graph()` counts `result.usage.opened` per doc over the tickets that carry it, as `opened` {tickets, docs} (knowledge.py:1854); the paths must be repo-relative, like the graph's doc paths
