---
paths: unblockd/web.py
---
# Web server
Stdlib HTTP server and the REST API (`Handler._route`). Per-board routes live under `/api/b/<board>/`, the same paths without the prefix use the first board. Optional shared-token auth, ETag + 304 on every GET.

**Snapshots** (tests/test_snapshot.py): `/api/boards`, `/api/needs` and per board knowledge (each `?suggest=` its own key) and architecture (`SNAP_ROUTES`) go through `_strict(key, build)`, which keeps each answer in `_SNAP`; a request with `X-Unblockd-Snapshot: 1` gets it back with no file call (`_snap`), marked by the same response header, and the client then asks again without the header. Tickets, meta and git are always read: an unchecked ticket on the page is a lost edit. The rules (sign-in off only, writes, clock, memory) are listed above `SNAP` in web.py. A new write route needs nothing: `_dispatch` calls `_begin_write` for every non-GET; a POST that only reads goes in `READ_POSTS`. A build must read everything after `_strict` calls it (or pass `seen`), or a write could be missed. `main` reads every active board once in a daemon thread (`_warm`): tickets first, then what the UI asks snapshots of.

`main` also starts the PR sync (`github.py` + `gitlab.py`, when a forge token is set) and branch evidence (`branches.py`) threads. They keep results in runtime docs (`prs.json`, `branches.json`), never in ticket JSON, and they live in the web server, not in Store, because agents write from their own CLI / MCP processes: a store hook would never see them.

## Connections
- [boards](boards.md) — every route gets its Store through `Boards`, never by opening a folder; the route table in the module docstring is kept in sync; `main` starts `boards.start_purger` (deleted boards past their 24 h move to the trash in that thread, never inside a request)
- [knowledge](knowledge.md) — `knowledge`, `architecture`, `doc` and `tickets/<id>/context` call `kn.*` read-only and return its result unchanged (`knowledge?suggest=0|only` = `kn.graph(store, hints)`: `suggest: null`, or `{suggest}` alone); `architecture/components` (POST, PATCH, DELETE) and `architecture/edges` (PUT, DELETE) call the `kn` write ops (`by` defaults to `human`) and answer with the new architecture payload, so the UI repaints from the answer
- [chat](chat.md) — `POST /api/chat` calls `chat.ask`; chat errors come back as JSON with the fix-it message
- [notify](notify.md) — `main` starts the notifier thread only when `UNBLOCKD_WEBHOOK` is set; notify gets the Boards object and must not need the HTTP server
- [ui](ui.md) — serves `static/index.html` at `/`; JSON field names in responses are the UI's contract, and a new Store operation needs a route here AND a `Remote` method in the CLI
- [store](store.md) — unfiltered GET tickets keeps body + ETag in `web._BODY` keyed by `Store.board_sig()`; what `/api/boards` and `/api/needs` say about one board is kept per board in `web._ROWS`; `/api/needs` keeps one body per `?board=` in `web._NEEDS`, keyed by each listed board's signature + `backend.events_after(None)` cursor + `prs` doc, and is built from `Store.needs` with the same keys (UI contract); a strict `/architecture` is not cached (its notes are not in the signature), only its snapshot is kept
