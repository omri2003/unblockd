---
paths: unblockd/branches.py
---
# Branch evidence
One daemon thread in the web server reads git for every folder board: a private bare mirror of `origin` in the runtime folder (the user's repository is never written), every branch not merged into the default branch, and the tickets each is linked to by branch name, commit subjects or ticket files it edits. It writes `<rt>/branches.json` only when something changed; no ticket file is written. Off with `UNBLOCKD_GIT=0` or with no git binary.

## Connections
- [store](store.md) — branches takes ticket ids with `store.ID_RE` (branches.py:34) and reads tickets with `store._all_raw()` (branches.py:147); its only output is `<rt>/branches.json`, written atomically and only on change (branches.py:289-298). Store derives from that file: its stamp is part of `_base()` (store.py:681-683), `_branch_links` (store.py:1422) and `_taken_elsewhere` (store.py:1701) read it, so a changed file re-derives the board and an unchanged one costs nothing
- [boards](boards.md) — `Syncer.poll` walks `boards.all()` and opens each with `boards.get(bid)`; one broken board is printed and skipped, and a database board (no `store.dir`) is skipped (branches.py:266-275)
- [system](system.md) — `UNBLOCKD_GIT_TOKEN` and `GITHUB_TOKEN` are read with `sy.env` (branches.py:307), so `NAME_FILE` secrets work; the token reaches git only through `GIT_CONFIG_*` env scoped to that host (branches.py:78-90), never on a command line

## Outside callers
- `_git(cwd, *args, timeout=)` / `GitError` are also used by cochange.py (AI-101: `git rev-parse`, `ls-tree`, `log` for context()'s `update`), which catches `GitError` as "no history": keep its signature and that it raises only `GitError` (missing binary and timeouts included).
