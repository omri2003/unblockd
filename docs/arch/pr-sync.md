---
paths: unblockd/github.py, unblockd/gitlab.py
---
# PR sync
One daemon thread in the web server, on when a GitHub or GitLab token is set: for each ticket in `review` whose `result.refs` hold a PR or merge request URL of a forge that has a token, it reads the PR and its CI, caches the summary in the board's `prs` runtime doc (never in ticket JSON), and moves the ticket to done when it is merged. One syncer serves every forge (a forge = `by`, `match`, `label`, `check`), because each poll rewrites the whole `prs` doc.

## Connections
- [store](store.md) — the syncer reads `store.list(status="review")` (github.py:97), keeps its cache with `store.backend.get_doc("prs")` / `put_doc("prs", ...)` (github.py:96, 119), and moves a merged ticket with `store.update(..., by=forge.by)` + `add_note` (github.py:111-112), so the done event names the forge; Store.needs reads the same doc (store.py:2986)
- [boards](boards.md) — `Syncer.poll` walks `boards.all()`, `_board` opens each with `boards.get(bid)`; one broken board is printed and skipped (github.py:85-95)
- [system](system.md) — tokens are read with `sy.env` (github.py:124-127); `_match` sends a token only to the host of the forge it belongs to: a ref on a host with no token matches no forge (github.py:76-83)
- [web](web.md) — `/api/needs` keys its cached body on the `prs` doc (web.py:168), so a PR state change shows on the next poll
