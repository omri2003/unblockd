---
paths: unblockd/system.py, unblockd/secret.py, unblockd/upgrade.py
---
# System database
unblockd's own data, apart from every board's tickets: registered boards and connectors (tables prefixed us_). SQLite file at `~/.unblockd/system.db` by default (Docker image: `/data/system.db`), or Postgres via `UNBLOCKD_SYSTEM_DB`. Connector passwords are stored encrypted with `UNBLOCKD_SECRET_KEY` (or a generated `secret.key` next to a SQLite file); every server sharing one system database must use that one key, and a web or `mcp_server --http` server whose key does not open its `key_check` refuses to start. `upgrade.py` runs the numbered schema steps here and for the SQL / MongoDB connectors.

## Connections
- [boards](boards.md) — `Boards.all()` lists registered boards after the scanned ones (`System.locations()`); a board whose connector password can't be read shows as one broken board and never hides the others
- [web](web.md) — `main` creates the database on first start, refuses to start on a secret key that does not match `key_check` (`system.refuse_wrong_key`), then prints the schema and key source; it never prints the key or a password
- [mcp-server](mcp-server.md) — `main --http` refuses to start on a mismatched secret key, like web; stdio servers are not checked
- [cli](cli.md) — `system ...` registers boards and connectors (passwords from stdin, never argv) and `system set-password` re-enters a password after a lost key, moving `key_check` to the new key; `db status|upgrade` run the schema steps
- [sql](sql.md) — reuses its per-thread connection class (`sql._Conn`) and `redact()`; tables never collide (us_ here, ub_ there), so both may share one database
