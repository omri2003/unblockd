---
paths: unblockd/hooks/usage.py
---
# Usage hook
Token usage for `complete(usage=)`, summed from a Claude Code transcript (a model cannot see its own token use). As an optional PreToolUse hook it rewrites an unblockd complete call to carry `usage`, summed from the live claim's `claimed_at` to now; anything it can't work out prints nothing, and it always exits 0, so it never blocks a complete.

## Connections
- [CLI](cli.md) — the hook reads the live claim through `cli.Remote` when `UNBLOCKD_URL` is set (usage.py:106-116); `usage-from-transcript` calls `summarize` and prints the JSON `complete --usage` takes (cli.py:100-110); the CLI form of complete is recognised by its words, so the `complete ID` argument order is a contract (usage.py:87-103)
- [store](store.md) — without `UNBLOCKD_URL` the claim is read with `store.Store(board)` (usage.py:113); `summarize` returns only keys in `store.USAGE_KEYS`, `model` only when a model ran (usage.py:73-84, store.py:195), which complete validates before anything changes (store.py:3882-3889)
