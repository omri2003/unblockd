---
paths: unblockd/cli.py
---
# CLI
The same operations for agents without MCP. With `UNBLOCKD_URL` set, `Remote` replaces the local `Store` and sends each call to the REST API.

## Connections
- [store](store.md) — direct mode calls Store methods with the same names and arguments as MCP and REST; `Remote` must offer the same method names, so a new Store operation gets a `Remote` method or remote workers lose it
- [web](web.md) — `Remote` is one urllib call per REST route; a server error body comes back as `TicketError` (exit 1) with the message unchanged; 404 = `NotFound`, 409 = `Conflict` (`e.extra` = the rest of the 409 body; `update --rev` sends `If-Match`); no answer at all = `Remote.down()`, one "unblockd server down" message; stdout not a terminal or `--json` = one `{"error", "code"}` object on stdout
- [knowledge](knowledge.md) — `context`, `doc` and `attach` call `kn.*` locally or the matching REST route remotely; `put-doc PATH FILE|- [--sha]` calls `kn.write_doc` locally or `Remote.write_doc` (PUT `docs/<path>` with `If-Match`) (cli.py:246-247, 704-706), and a 409's current text + sha comes back in `e.extra` (cli.py:185). `context ID [ID ...] [--brief]` asks for `with_ticket` (locally, or `Remote.context` with `?ticket=1` and `?brief=1`) and runs `kn.dedupe_contexts` on the client for several ids; a claim's context goes through `Remote.context(ticket=False)`, so its reply does not repeat body and notes; `docs [SECTION]` prints `kn.reference(SECTION)` before any board is opened (a remote CLI prints its own installed copy), as bytes through `sys.stdout.buffer` (no CRLF on Windows), or as `{path: kn.REFERENCE, section, text}` with the `--json` flag (`_json_flag`), and its TicketError goes through `_fail`
- [connectors](connectors.md) — `migrate` calls `connectors.migrate` (cli.py:606); every location the CLI prints goes through `connectors.describe` (cli.py:311, 644)
- [media](media.md) — `attach-image`, `images`, `image`, `detach-image` call `media.*` locally or the matching `Remote` method (cli.py:710-720)
- [system](system.md) — `--dir` and `UNBLOCKD_TOKEN` defaults come from `sy.env` (cli.py:348, 616); `system ...` calls the System methods (cli.py:315-340); `db status|upgrade` starts with `b.system.schema(mode)` (cli.py:300)
- [s3](s3.md) — `system check-bucket NAME` calls `s3.bucket(name).check()` (cli.py:334-337)
- [usage-hook](usage-hook.md) — `usage-from-transcript` imports `hooks.usage` lazily and prints `summarize`'s JSON (cli.py:100-110); the hook reads claims through `cli.Remote`, so `Remote.get` is part of its contract
- [boards](boards.md) — direct mode asks `boards.state_for(--dir)` (`system.peek_states`: read-only, no upgrade, never creates the system database) before the first call: an archived board's Store is read-only, a deleted one is refused, states that can't be read = read-only; `boards archive|unarchive|delete|restore [--by]` and `system purge [--now ID --yes]` are `Boards.set_state` / `purge_due` here, or `PATCH /api/boards/<id>` (with `by`) with `UNBLOCKD_URL`; `migrate --to` an archived or deleted board is refused; `system remove-board` is `Boards.unregister` (clears the location's state)
