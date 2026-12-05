---
paths: unblockd/boards.py
---
# Boards
Discovers boards under `UNBLOCKD_ROOT` (`<project>/tickets/unblockd.json`, opt-in), explicit `TICKETS_DIR` / `UNBLOCKD_BOARDS` folders or database locations (`sqlite:///x.db#b`; id = the `#board`), ids and `create()`. Scanned on every call; the first board is the default.

## Connections
- [store](store.md) — builds one `Store` per tickets folder or database location and hands it out; it never reads or writes ticket files itself and adds no ticket logic; a registered database board is opened with `open(create=False)` (a missing `#board` is an error naming `system remove-board`), only `register()` creates one
