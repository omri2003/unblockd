---
paths: unblockd/mcp_server.py, unblockd/WORK_LOOP.md
---
# MCP server
MCP tools, the `work_loop` prompt and the `unblockd://work-loop` resource (`WORK_LOOP.md`, the worker protocol, filled in with `string.Template`). Needs the `mcp` package, the repo's only dependency.

## Connections
- [boards](boards.md) — every tool takes `board=` and resolves it with `BOARDS.get(board)`; no behaviour of its own, each tool is one call into Boards -> Store; the `--http` server starts `boards.start_purger` (stdio does not: a stdio server is one worker's process)
- [knowledge](knowledge.md) — `get_context` (with the ticket's title, body and lean notes; `brief=true` = `kn.brief`), `knowledge_graph`, `architecture_map`, `read_doc` (its `sha` is `write_doc`'s), `write_doc` (a worker's edit = a proposal; `accept_doc_edit` / `reject_doc_edit` are human tools), `attach_file` and the five `arch_*` writes (`agent` is the `by` of the logged `arch` event) pass straight through; `knowledge.PROTOCOL_FILE` is the same `WORK_LOOP.md` served here; the `unblockd://reference` resource returns `kn.reference()` unchanged
- [store](store.md) — add a tool here AND to `store.MCP_TOOLS`; a tool WORK_LOOP.md names must be in `store.WORKER_TOOLS` (or `HUMAN_TOOLS` when it names it only to forbid), else a `--tools worker` worker gets "unknown tool" (AI-41); `boards.AGENTS_MD_TOOLS` is checked against WORK_LOOP.md too (tests/test_agents_md.py); `_ack` passes reply keys a worker needs (`lease_left_s`, `expires_at`, `step_hint`, `warnings`, `already`, `inbox`, `closed`, `suggested_touches`, `docs_checked`, `suggested_components` ...) through (mcp_server.py:133-137); `heartbeat(step=)` is passed to `Store.heartbeat`, whose reply carries `step_hint` once the board has timed that step
- [media](media.md) — `attach_image`, `list_images`, `get_image` and `detach_image` call `media.add` (with `media.decode` for base64) / `listing` / `resolve` + `read` / `remove` (mcp_server.py:722-750); `complete(evidence=)` items with `before_data` / `after_data` are uploaded with `media.add` before complete runs, and their names replace the data (mcp_server.py:608-621)
