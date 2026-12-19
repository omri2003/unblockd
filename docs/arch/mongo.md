---
paths: unblockd/mongo.py
---
# MongoDB
The MongoDB storage connector: many boards in one database, the board lock as a lock document taken with one atomic update (server clock expiry), and one transaction per lock where the server supports it (replica set, mongos). Same methods as Files.

## Connections
- [store](store.md) — serves the rules only through the connector methods; every write takes the board lock; inside the lock on a replica set it is one transaction, on a standalone server writes apply in Store's order; must pass tests/contract.py in both modes; the ticket cache is never filled inside a transaction (it could roll back); `prune_events(before)` (from `Store._prune_history`, at most once per UTC day, `history_days`) deletes by `ts`, never by event number, so `events_after` cursors stay right
- [mirror](mirror.md) — `project_root()` returns `mirror.root(self)` (mongo.py:165-168); docs and notes live in `ub_repo` behind the same `repo_*` methods as SQL (mongo.py:408-430), and `drop()` calls `mirror.forget` (mongo.py:480-481)
- [s3](s3.md) — `s3.stash` before the document, so a failed upload writes nothing (mongo.py:381); `s3.fetch` by `loc` (mongo.py:397); strict `s3.discard` on delete, rolled back where transactions exist (mongo.py:405); non-strict on replace and drop (mongo.py:299, 391, 477)
- [media](media.md) — images are `ub_files` documents named `media/<name>` (as in sql.py), matched by `_MEDIA_RE` and left out of the attachment lists (mongo.py:362-378)
