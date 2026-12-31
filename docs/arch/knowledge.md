---
paths: unblockd/knowledge.py
---
# Knowledge
Docs linked to tickets (board, profile, ticket `docs`), files attached to tickets, the knowledge graph, the architecture notes, and `context()`: the bundle a worker reads before it starts. Each call makes one `files.Look`, so a file is stat-ed and opened at most once per request; a request that calls `context()` more than once passes it one `reading()`.

## Connections
- [store](store.md) — project root is the tickets folder's parent and `_inside()` refuses anything outside it; it never writes ticket JSON, only attachments (through `store.backend`: put / get / delete / list_attachments) and the architecture notes (the writes run under `store._locked()` and log one `arch` event with `_log`); missing or bad doc entries come back as an `error` item, never an exception; knowledge imports store, so `Store._check_components` imports knowledge lazily, and `ticket_components(t, arch)` takes no store
- [web](web.md) — `graph(store, hints)`: False = `suggest` None and the repo not walked, "only" = `{suggest}`; together they equal the whole reply, whose keys the Docs view reads
- [files](files.md) — reads the repo through `Look`, `each` and `peek`; its own caches (`_IDX`, `_INFO`, `_EXP`, `_COMPS`) are checked against a stat on every call
- [mcp-server](mcp-server.md) — `claim_next` / `claim_ticket` return `{...ticket, context}` via `with_context`; the bundle keys (`docs`, `upstream`, `architecture`, `protocol`) are what `WORK_LOOP.md` tells workers to read
