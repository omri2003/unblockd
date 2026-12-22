---
paths: unblockd/cli.py
---
# CLI
The same operations for agents without MCP. With `UNBLOCKD_URL` set, `Remote` replaces the local `Store` and sends each call to the REST API.

## Connections
- [store](store.md) — direct mode calls Store methods with the same names and arguments as MCP and REST; `Remote` must offer the same method names, so a new Store operation gets a `Remote` method or remote workers lose it
- [web](web.md) — `Remote` is one urllib call per REST route; a server error body comes back as `TicketError` (exit 1) with the message unchanged; 404 = `NotFound`, 409 = `Conflict` (`e.extra` = the rest of the 409 body; `update --rev` sends `If-Match`); no answer at all = `Remote.down()`, one "unblockd server down" message; stdout not a terminal or `--json` = one `{"error", "code"}` object on stdout
- [knowledge](knowledge.md) — `context`, `doc` and `attach` call `kn.*` locally or the matching REST route remotely
- [boards](boards.md) — direct mode asks `boards.state_for(--dir)` (`system.peek_states`: read-only, no upgrade, never creates the system database) before the first call: an archived board's Store is read-only, a deleted one is refused, states that can't be read = read-only; `boards archive|unarchive|delete|restore [--by]` and `system purge [--now ID --yes]` are `Boards.set_state` / `purge_due` here, or `PATCH /api/boards/<id>` (with `by`) with `UNBLOCKD_URL`; `migrate --to` an archived or deleted board is refused; `system remove-board` is `Boards.unregister` (clears the location's state)
