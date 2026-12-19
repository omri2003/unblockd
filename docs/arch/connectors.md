---
paths: unblockd/connectors.py
---
# Connectors
A board's LOCATION as one string (a folder path, or a database URL + `#board`), the connector that serves it (`open_backend`), `describe()` (the location with its password hidden, for every message and log), `reach()` (a database that could not be reached is not tried again for `RETRY_S`) and `migrate` (copy a board between locations, checked before answering).

## Connections
- [Files](files.md) — `open_backend` returns `FileBackend` for a folder that exists, else a TicketError naming the folder (connectors.py:66-70); `migrate` copies only through the public connector methods every connector shares, so tickets arrive exactly as stored (connectors.py:99-102)
- [SQL](sql.md) — `open_backend` returns `SqlBackend(url, board, create)` for every non-Mongo URL (connectors.py:75-76); `describe` hides the password with `sql.redact` (connectors.py:57-61); SqlBackend connects through `reach` (sql.py:101-102), so one unreachable server fails fast for `RETRY_S` instead of stalling every board list
- [MongoDB](mongo.md) — `open_backend` returns `MongoBackend` for `mongodb://` and `mongodb+srv://` (connectors.py:72-74); its connect goes through `reach` (mongo.py:73-74)
- [store](store.md) — `migrate` checks the source settings with `store.config_from` against the target BEFORE opening it, so settings that need a repo stop the move with nothing written (connectors.py:103-111); Store opens a database location with `open_backend` on first use (store.py:614-615)
- [boards](boards.md) — Boards tells a folder from a database location only with `is_db`, takes the board id from `split()[1]` and shows paths only through `describe` (boards.py:59, 97, 163)
