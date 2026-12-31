---
paths: unblockd/boards.py
---
# Boards
Discovers boards under `UNBLOCKD_ROOT` (`<project>/tickets/unblockd.json`, opt-in), explicit `TICKETS_DIR` / `UNBLOCKD_BOARDS` folders or database locations (`sqlite:///x.db#b`; id = the `#board`), ids and `create()`. Scanned on every call (`DISCOVER_REUSE_S`, off by default, lets a server reuse the folder scan for a few seconds; states and the registry are always read); the first board is the default. Archive (read-only) and delete (hidden, restorable for 24 h, then moved to a trash folder) per board location, kept in the system database.

## Connections
- [files](files.md) — finds boards with `Look`, `each` and `peek`; `over()` runs its own threads (never the io pool's), so a board read inside it may use `each`
- [store](store.md) — builds one `Store` per tickets folder or database location and hands it out; it never reads or writes ticket files itself and adds no ticket logic; a registered database board is opened with `open(create=False)` (a missing `#board` is an error naming `system remove-board`), only `register()` creates one; an archived board's Store gets `archived` set from the listing it was opened with (the Store refuses every write; all boards when the states can't be read); the only time it touches a board's files is the purge of a deleted board, in the purger thread (`start_purger`), never a request: one rename of the whole `tickets/` folder into `.unblockd-trash` under the board's lock file, or a database board's full export (`export_db`, read back) then `drop()` under the board lock; both only while the purge's claim token is still in the system database row
