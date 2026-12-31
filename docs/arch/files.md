---
paths: unblockd/files.py, unblockd/errors.py
---
# Files
The default storage connector: a board as a folder of JSON files (one per ticket) plus the lock file, `claims.json`, `activity.jsonl`, attachments and small runtime docs. Its public methods are the connector API every connector implements.

## Connections
- [store](store.md) — serves the rules only through its public methods; `write` does not bump `rev` (Store does), `lock(steal)` is not re-entrant (Store makes it so), `tickets()` returns cached dicts the caller must copy; every connector must pass tests/contract.py; `Store._write` bumps `rev` on every ticket write, and `claims.json` is separate, so heartbeats never bump it; connector parse = identity (no rule applied on read), so `migrate` copies tickets exactly as stored; runtime paths go through `store.rt`, never `tdir / ".unblockd"`, so a linked worktree shares the main checkout's lock and claims; `runtime()` and `lock()` refuse ("this board's folder is gone") when the tickets folder no longer exists (moved to the trash by boards.py), never creating it again
- [media](media.md) — `media_list` / `media_put` / `media_get` / `media_delete` keep images in the runtime folder (`<tickets>/.unblockd/media/<ID>/`, git-ignored: `media_put` writes the runtime `.gitignore` first) or, with `repo=True` (board setting `media: "repo"`), in `tickets/media/<ID>/`; `media_put` writes a temp file and replaces, so a reader never gets half an image (files.py:401-428). Rules (types, caps, names) stay in media.py
