---
paths: static/index.html
---
# UI
The whole board in one file: vanilla JS, no build step, no CDN libraries. Board, graph and docs views, drawer, Needs you panel, chat sidebar. Colours are `light-dark()` CSS tokens.

## Connections
- [web](web.md) — talks only to `/api/*`: asks for what a page needs in parallel, polls tickets every 4 s with `If-None-Match` and re-renders when the JSON text changed, so the ticket JSON must be stable (timestamps, never "seconds ago"); every write is a PATCH, POST, PUT or DELETE that the store validates and the UI shows the error of (the Map's architecture edits repaint from the payload the server answers with); the reply shapes of `/api/needs`, `/knowledge`, `/architecture`, `context?content=0`, `GET meta` and `GET /api/boards` (`state`, `purge_after`: the overview's Archived and Deleted sections, the archived banner) are read by index.html (grep it before renaming a key); GETs of `/api/boards` and a board's knowledge and architecture may carry `X-Unblockd-Snapshot: 1`: a reply with the same header came from the server's memory, is painted at once and checked right away by the same request without it (`If-None-Match` = its ETag); Docs reads `/knowledge?suggest=0` (`suggest` null = not computed) and `?suggest=only`, together on a first visit; server error text reaches people verbatim in toasts (`jf` throws `Error(server message)`), so refusals are worded as how-to-fix
