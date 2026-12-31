---
paths: unblockd/sql.py, requirements-db.txt
---
# SQL
The SQL storage connector: many boards in one SQLite or Postgres database (tables prefixed ub_), with the board lock as one transaction on the board's row. Same methods as Files.

## Connections
- [store](store.md) — serves the rules only through the connector methods; `lock()` = one transaction (commit or roll back as a whole), `version()` changes on every ticket / claim / attachment write and is never reused inside a transaction; must pass tests/contract.py on SQLite and Postgres; the ticket cache is never filled inside a transaction (it could roll back); `prune_events(before)` (from `Store._prune_history`, at most once per UTC day, `history_days`) deletes by `ts`, never by event number, so `events_after` cursors stay right
- [mirror](mirror.md) — `project_root()` returns `mirror.root(self)` (sql.py:223-226); the board's docs and notes live in `ub_repo` behind `repo_stamp` / `repo_list` / `repo_read` / `repo_write` / `repo_delete` (sql.py:460-486), and `drop()` calls `mirror.forget` (sql.py:524-525)
- [s3](s3.md) — `put_attachment` calls `s3.stash` before the row, so a failed upload writes no row (sql.py:434); `get_attachment` calls `s3.fetch` when the row has a `loc` (sql.py:448); delete calls `s3.discard` strict inside the transaction, so a bucket that refuses keeps the row (sql.py:457); replace and drop discard old objects non-strict (sql.py:339, 442, 521)
- [media](media.md) — images are `ub_files` rows named `media/<name>`, so the bucket setting, delete and drop apply to them; `media_list` matches them with `LIKE ?` and the pattern as a parameter (Postgres reads a literal `%` as a placeholder), and `list_attachments` leaves them out (sql.py:416-430)
