---
paths: unblockd/upgrade.py
---
# Upgrade
Built-in schema upgrades, no migration library. Each database stores its schema version and has a list of numbered `STEPS` (step n takes schema n to n + 1); on first connection the missing steps run: SQL all in one transaction, MongoDB one idempotent step at a time. A database newer than this unblockd is refused; `UNBLOCKD_AUTO_UPGRADE=0` leaves an older one refused until `python -m unblockd.cli db upgrade`.

## Connections
- [SQL](sql.md) — `STEPS` (sql.py:58-65) are applied by `upgrade.sql(c, "ub_meta", STEPS, ...)` (sql.py:176-177); a released step is never edited, a change is a new step
- [MongoDB](mongo.md) — `STEPS` (mongo.py:108-115) are applied by `upgrade.mongo(db, STEPS, ...)` (mongo.py:119-121); each step must be idempotent, because the version is raised after each one and a crash resumes there
- [system](system.md) — the system database's `STEPS` (system.py:38-48) go through the same `upgrade.sql` on `us_meta` (system.py:136-138)
