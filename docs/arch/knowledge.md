---
paths: unblockd/knowledge.py
---
# Knowledge
Docs linked to tickets (board, profile, ticket `docs`), files attached to tickets, the knowledge graph, the architecture notes, and `context()`: the bundle a worker reads before it starts.

## Connections
- [store](store.md) — project root is `store.backend.project_root()` (knowledge.py:45-48: a folder board's repo, the tickets folder's parent; a database board's mirror) and `_inside()` refuses anything outside it; a database board's `repo_folder` (`linked()`, knowledge.py:91-99) is read only for file and touches suggestions and the Map's dead paths, never written; it never writes ticket JSON, only attachments (through `store.backend`: put / get / delete / list_attachments) and the architecture notes (the writes run under `store._locked()` and log one `arch` event with `_log`); missing or bad doc entries come back as an `error` item, never an exception; knowledge imports store, so `Store._check_components` imports knowledge lazily, and `ticket_components(t, arch)` takes no store; Store also calls `components` and `component_suggestions(arch, t, paths)` (store.py:765-783, 1764-1773), so both stay store-free in their arguments past `store`
- [mcp-server](mcp-server.md) — `claim_next` / `claim_ticket` return `{...ticket, context}` via `with_context`, built after the claim is saved, so the profile (routed, else the claim's `profile`: `_profile_name`) is the claimer's on an unrouted ticket; the bundle keys (`docs`, `upstream`, `architecture`, `protocol`) are what `WORK_LOOP.md` tells workers to read; `with_context` never passes `with_ticket` (the claim reply already carries body and lean notes), while `get_context` passes `with_ticket=True` and runs `brief()` for `brief=true`
- [mirror](mirror.md) — on a database board every knowledge write goes through `_write_locked`: under the board lock it re-reads the mirror (`root()`), runs the write, then `mirror.push` saves what changed in the same locked step; any failure calls `mirror.forget`, so the next read rebuilds the mirror from the database (knowledge.py:56-72). A new knowledge write must use `_write_locked`, never `store._locked` directly

## Outside callers
- `_scan` (one note -> paths, Connections section, links) is also read by tests/test_architecture.py and scripts/arch_drift.py (with `store._overlap`), so the repo checks and the CI drift checklist map files to notes exactly as the Map does; keep its return keys `paths`, `parts`, `section`, `links`.
- `reference(section)` (the shipped docs/reference.md, `REFERENCE`: the installed `unblockd/docs/` copy, else the checkout's) is read by the CLI `docs` command and the MCP resource `unblockd://reference`; it reads no board and no repo, and an unknown section is a TicketError listing the `##` sections.
