---
paths: unblockd/cli.py
---
# CLI
The same operations for agents without MCP. With `UNBLOCKD_URL` set, `Remote` replaces the local `Store` and sends each call to the REST API.

## Connections
- [store](store.md) — direct mode calls Store methods with the same names and arguments as MCP and REST; `Remote` must offer the same method names, so a new Store operation gets a `Remote` method or remote workers lose it
- [web](web.md) — `Remote` is one urllib call per REST route; a server error body comes back as `TicketError` (exit 1) with the message unchanged; 404 = `NotFound`, 409 = `Conflict` (`e.extra` = the rest of the 409 body; `update --rev` sends `If-Match`); no answer at all = `Remote.down()`, one "unblockd server down" message; stdout not a terminal or `--json` = one `{"error", "code"}` object on stdout
- [knowledge](knowledge.md) — `context`, `doc`, `attach`, `doc-mark`, `doc-health`, `doc-improve` and `doc-check` call `kn.*` (or `doccheck`) locally or the matching REST route remotely
