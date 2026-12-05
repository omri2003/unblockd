---
paths: unblockd/chat.py
---
# Chat
Messages API over urllib: resolves `#ID`, `#board/ID` and `@board`, then runs a read-only tool loop (max 8 calls). Needs `ANTHROPIC_API_KEY`.

## Connections
- [boards](boards.md) — reads tickets only through `Boards` -> `Store`; its single "write" is `propose_tickets`, which creates nothing and returns the proposals for the UI to submit
- [knowledge](knowledge.md) — `get_context` and `read_doc` tools call `kn.context` (budget 15000) and `kn.read_doc`
- [ui](ui.md) — `propose_tickets` returns whitelisted fields as `proposals`; the UI draws each as a card whose Create is a normal `POST /tickets` (the store validates); `blocked_by` / `parent` may hold `"#N"` = Nth proposal of that message, the same convention as `create_many`; the server passes them through untouched
