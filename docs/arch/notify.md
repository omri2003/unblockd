---
paths: unblockd/notify.py
---
# Notify
Webhook notifications: one daemon thread started by the web server (`UNBLOCKD_WEBHOOK`) that batches claim, complete, question and stuck events into one message per board per tick.

It lives in the web server, not in Store, because agents log from their own CLI / MCP processes: a store hook would never see their events. Webhook settings are env, not board config: webhook URLs are secrets and config is committed.

## Connections
- [knowledge](knowledge.md) — `doc_proposed` / `doc_accepted` / `doc_rejected` events (a worker's doc edit, AI-84) get their own lines; their `note` is the path and reason knowledge logged
- [store](store.md) — calls `store.list()` first so expired claims are swept and reported, then reads each board's new events with `store.backend.events_after(cursor)`, one cursor per board key (None at first sight = start at the end; the files connector follows a rotation)
