---
paths: unblockd/web.py
---
# Web server
Stdlib HTTP server and the REST API (`Handler._route`). Per-board routes live under `/api/b/<board>/`, the same paths without the prefix use the first board. Optional shared-token auth, ETag + 304 on every GET. A body too big for its route is read and dropped (up to `DRAIN_MAX`, 64 MB) before the 400, with `Connection: close` (`Handler._refuse`, web.py:118, 243), so the client gets the message, not a reset.

`main` also starts the PR sync (`github.py` + `gitlab.py`, when a forge token is set) and branch evidence (`branches.py`) threads. They keep results in runtime docs (`prs.json`, `branches.json`), never in ticket JSON, and they live in the web server, not in Store, because agents write from their own CLI / MCP processes: a store hook would never see them.

## Connections
- [boards](boards.md) — every route gets its Store through `Boards`, never by opening a folder; the route table in the module docstring is kept in sync; `main` starts `boards.start_purger` (deleted boards past their 24 h move to the trash in that thread, never inside a request)
- [knowledge](knowledge.md) — `knowledge`, `architecture`, `doc`, `docs?path=` and `tickets/<id>/context` call `kn.*` read-only and return its result unchanged (`doc?wiki=1` = `read_doc(wiki=True)`, sent by the doc viewer; context: `?ticket=1` = `with_ticket`, `?brief=1` = `kn.brief`; the UI sends neither); `docs/<path>` GET is `kn.get_doc` ({path, content, sha}) and PUT is `kn.write_doc` with `If-Match: <sha>` (+ `ticket`, `reason`; 202 = a worker's proposal), 201 when created, a 409 carrying the current text + sha to merge into (web.py:460-468, 568); `doc-edits` (GET `kn.edit_items`, POST `<id>/accept|reject` = `kn.accept_doc_edit` / `reject_doc_edit`, AI-84); `POST tickets/<id>/files` sizes its body limit from `kn.attach_limit(store)` (board setting `attachment_max_mb`), and `kn.attach` checks the bytes (web.py:483); `architecture/components` (POST, PATCH, DELETE) and `architecture/edges` (PUT, DELETE) call the `kn` write ops (`by` defaults to `human`) and answer with the new architecture payload, so the UI repaints from the answer
- [chat](chat.md) — `POST /api/chat` calls `chat.ask`; chat errors come back as JSON with the fix-it message
- [notify](notify.md) — `main` starts the notifier thread only when `UNBLOCKD_WEBHOOK` is set; notify gets the Boards object and must not need the HTTP server
- [ui](ui.md) — serves `static/index.html` at `/`; JSON field names in responses are the UI's contract, and a new Store operation needs a route here AND a `Remote` method in the CLI
- [store](store.md) — unfiltered GET tickets keeps body + ETag in `web._BODY` keyed by `Store.board_sig()`; `/api/needs` keeps one body per `?board=` in `web._NEEDS`, keyed by each listed board's signature + `backend.events_after(None)` cursor + `prs` doc, and is built from `Store.needs` with the same keys (UI contract); `/architecture` is not cached (its notes are not in the signature)
- [branches](branches.md) — `main` starts the branches thread (web.py:604) and `GET git` answers `branches.load(store.rt)` ({} for a database board) (web.py:404-405)
- [pr-sync](pr-sync.md) — `main` starts the PR sync (web.py:602); `/api/needs` keys its cached body on the `prs` doc too (web.py:168), so a PR state change is never answered with a stale 304
- [media](media.md) — `tickets/<id>/media` routes call `media.listing` / `resolve` + `read` / `add` / `remove` (web.py:281-294); a JSON upload's base64 goes through `media.decode` first (web.py:293); a too-big upload is refused after `media.limits` (web.py:290); images are served only through `Handler._image` (nosniff, sandbox CSP) (web.py:308)
- [system](system.md) — `UNBLOCKD_TOKEN` is read with `sy.env` (web.py:354, 588), so `UNBLOCKD_TOKEN_FILE` works and both set is refused
- [connectors](connectors.md) — the start banner shows board locations only through `connectors.describe` (web.py:599), so no password reaches the log
