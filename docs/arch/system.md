---
paths: unblockd/system.py, unblockd/secret.py
---
# System database
unblockd's own data, separate from every board: organisations, named connectors (database addresses and S3 buckets, passwords encrypted) and registered boards, in a SQLite file by default (`UNBLOCKD_SYSTEM_DB`), tables prefixed `us_`. `env(NAME)` reads every secret setting (NAME or NAME_FILE, both set = refused). secret.py holds the secret key and Fernet encryption of stored passwords (optional `cryptography`); a wrong or lost key is told apart from a broken password by `key_check`; `fingerprint` (CORE-126) names a key without showing it.

## Connections
- [boards](boards.md) — Boards lists registered boards after the scanned ones from `system.locations()`; a system database that fails is warned once and its boards are left out, never a crash (boards.py:67-72); a location that can't be read comes back as `sy.Broken` and is shown with its error (boards.py:139, 167)
- [SQL](sql.md) — the system database uses the SQL connector's connection class `sql._Conn` (system.py:112-116), so SQLite WAL and Postgres behave the same as for boards
- [upgrade](upgrade.md) — schema `STEPS` (system.py:38-48) are applied by `upgrade.sql(c, "us_meta", ...)` on first connection (system.py:136-138); never edit a released step
- [connectors](connectors.md) — `add_connector` and `add_board` validate locations with `is_db` / `split` and word errors with `describe`, so a password never reaches a message (system.py:245-257, 285-300); `connector_url` puts the decrypted password back only for connecting (system.py:175-186)
- [s3](s3.md) — `add_connector` tells a bucket by `s3.is_s3` and parses it with `s3.Bucket`, so a missing host, bucket or key id is refused when added; a refused URL is shown through `s3.redact` (system.py:252-257)
