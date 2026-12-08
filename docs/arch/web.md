---
paths: unblockd/web.py
---
# Web server
Stdlib HTTP server and the REST API (`Handler._route`). Per-board routes live under `/api/b/<board>/`, the same paths without the prefix use the first board. Optional shared-token auth, ETag + 304 on every GET.

`main` also starts the PR sync (`github.py` + `gitlab.py`, when a forge token is set) and branch evidence (`branches.py`) threads. They keep results in runtime docs (`prs.json`, `branches.json`), never in ticket JSON, and they live in the web server, not in Store, because agents write from their own CLI / MCP processes: a store hook would never see them.

## Connections
- [boards](boards.md) — every route gets its Store through `Boards`, never by opening a folder; the route table in the module docstring is kept in sync
- [knowledge](knowledge.md) — `knowledge`, `architecture`, `doc` and `tickets/<id>/context` call `kn.*` read-only and return its result unchanged; `architecture/components` (POST, PATCH, DELETE) and `architecture/edges` (PUT, DELETE) call the `kn` write ops (`by` defaults to `human`) and answer with the new architecture payload, so the UI repaints from the answer; `knowledge/marks`, `knowledge/improve` (201) and `tickets/<id>/doc-check` (POST) call `kn.mark_doc` / `improve_docs` / `doc_check`
- [chat](chat.md) — `POST /api/chat` calls `chat.ask`; chat errors come back as JSON with the fix-it message
- [notify](notify.md) — `main` starts the notifier thread only when `UNBLOCKD_WEBHOOK` is set; notify gets the Boards object and must not need the HTTP server
- [ui](ui.md) — serves `static/index.html` at `/`; JSON field names in responses are the UI's contract, and a new Store operation needs a route here AND a `Remote` method in the CLI
- [store](store.md) — unfiltered GET tickets keeps body + ETag in `web._BODY` keyed by `Store.board_sig()`; `/api/needs` keeps one body per `?board=` in `web._NEEDS`, keyed by each listed board's signature + `backend.events_after(None)` cursor + `prs` doc, and is built from `Store.needs` with the same keys (UI contract); `/architecture` is not cached (its notes are not in the signature)
