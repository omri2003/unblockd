---
paths: unblockd/users.py, unblockd/access.py
---
# Users and roles
Local users (users.py: passwords, sessions, personal keys, members, the first admin, audit) and the role check (access.py: actions, roles, `check`, the request's actor). Off unless `UNBLOCKD_USERS=1` or a user exists when the server starts; off, nothing here runs on a request.

## Connections
- system database (`unblockd/system.py`, no note of its own): users.py keeps everything in the system database (`us_users`, `us_members`, `us_keys`, `us_sessions`, `us_audit`, `us_meta.users_version`) through `system.c`, created by system step 2; a database error becomes `users.Unavailable` (503), never an open door
- [web](web.md) — `Handler._dispatch` identifies the person (cookie or `Bearer ubk_` key), checks `web.ROUTES[(method, route)]` with `access.check` and sets `access.ACTOR` for the request; every 2xx without a check is a 500 (`_checked`); a new route needs a ROUTES line and its route-docstring line (tests/test_access.py)
- [mcp-server](mcp-server.md) — `BearerAuth` takes a personal key and keeps each session with the key that opened it; every tool call resolves its person from its own HTTP request (`_caller`) and has an entry in `TOOL_ACTIONS` checked by `_guard` (a new tool without one fails tests/test_access.py)
- [store](store.md) — Store reads the actor through `access.current()` (None = no sign-in: everything as before; a copy bound to the call's board by `access.bind`): `_log` records `principal`, claims bind to it, self-approval and done-without-approval compare people, `delete(proposal_only=)` decides under the lock; `store.USER_NAMES` (set by `users.start`) refuses a profile named like a user; Store never imports users.py
- [chat](chat.md) — the web server hands chat an `access.Scoped` boards object, so its tools see only the person's boards
- [cli](cli.md) — `users`, `members`, `keys` call users.py directly against `UNBLOCKD_SYSTEM_DB` (the server's machine); a personal key works as `UNBLOCKD_TOKEN` with `Remote`
