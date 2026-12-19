---
paths: unblockd/mirror.py
---
# Mirror
A database board's docs and architecture notes are stored in its database (`ub_repo`); knowledge works on files, so `project_root()` of a database board is a mirror folder of this process (in the temp folder, removed at exit). Every `root()` compares the stored stamp (count, newest ver: one query) with the mirror's and copies only changed files; a knowledge write edits the mirror under the board lock, then `push()` saves what changed in the same locked step.

## Connections
- [knowledge](knowledge.md) — `knowledge.root(store)` is `store.backend.project_root()` (knowledge.py:44-48); `_write_locked` re-reads the mirror under the lock, runs the write, then `mirror.push` in the same locked step, and `mirror.forget` on any failure so the mirror is rebuilt from the database on the next read (knowledge.py:56-72)
- [SQL](sql.md) — `project_root()` returns `mirror.root(self)` (sql.py:223-226); the mirror needs `key`, `repo_stamp`, `repo_list`, `repo_read`, `repo_write` and `repo_delete` (sql.py:461-486); `drop()` calls `mirror.forget` (sql.py:524-525)
- [MongoDB](mongo.md) — the same methods (mongo.py:409-430): `project_root()` returns `mirror.root(self)` (mongo.py:166-168), `drop()` calls `mirror.forget` (mongo.py:480-481)
