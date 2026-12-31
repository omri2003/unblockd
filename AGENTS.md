# unblockd: notes for agents working on this repo

Read first: what exists, why it's built this way, traps that already bit. Keep it current: **docs move with the code**, in same commit (this file, docs/internals.md, the docs/arch note of the component you changed).

## What it is

Dependency-aware ticket board for humans and AI agents. One ticket = one JSON file in project repo (`<project>/tickets/`), committed with code it describes. Front doors over one core: web board (`unblockd.web`), MCP server (`unblockd.mcp_server`), CLI (`unblockd.cli`), chat asking Claude about boards (`unblockd.chat`).

Where the rest lives (DOCS-18 moved it out so this file fits a session and a worker's `context_budget`; nothing was dropped):
- docs/internals.md: how each part works and why, under the headings this file used to have: per-file detail ("Files"), "Data model" (fields, derived fields, store rules), "Config: `<tickets>/unblockd.json`", "How the pieces work" (Boards, Routing, Claims, Knowledge, Architecture, Auth, Notifications, Branch evidence, PR sync, Chat, Milestones, Schema and proposal gate, Remote CLI ...), "Why files, not a database" (the cache, load-test numbers). Search it before you change a behaviour.
- docs/arch/<component>.md: one note per component; its `## Connections` lines are the contracts between files.
- .claude/skills/unblockd-design/UI-REFERENCE.md: UI conventions. docs/reference.md: user-facing reference (env vars, CLI, REST, MCP).

## Files

One line per file; detail in docs/internals.md "Files".

```
unblockd/__init__.py    `__version__` = THE version (CORE-84); bump it only in a release PR (CONTRIBUTING.md).
scripts/release_notes.py  Drafts release notes from merged PRs joined to tickets (DOCS-21); steps: docs/releasing.md. Release PRs need merge commits, not squash.
scripts/check_version.py  CI: a v* tag must equal `__version__`, else exit 1 and no image.
scripts/check_test_bites.py  Do a commit's changed tests fail without its source change (red/green; `--mutate` local only)? DOCS-41; CI job `bites`.
scripts/arch_drift.py   CI, PRs, warn-only: new cross-module imports / `self.backend` calls no docs/arch Connections line names.
unblockd/store.py       THE rules: ticket CRUD, validation (`FIELDS`), config, derived fields (`_decorate`), routing, claims, activity. Never touches storage: every read/write goes through `self.backend` (CORE-29).
unblockd/files.py       Files connector (default): one JSON file per ticket, lock file, claims.json, activity.jsonl, attachments, runtime docs, caches. Its public methods ARE the connector API; tests/contract.py is the bar.
unblockd/sql.py         SQL connector (CORE-30): many boards in one SQLite or Postgres database; board lock = ONE transaction.
unblockd/mongo.py       MongoDB connector (CORE-31): lock document; one transaction per lock on a replica set.
unblockd/s3.py          S3-compatible bucket (CORE-35): stdlib SigV4 signing, path-style `Bucket`; a bucket = system-database connector of kind `s3`.
unblockd/mirror.py      A database board's docs + architecture notes (CORE-94): stored in the connector, read through a per-process mirror folder.
unblockd/connectors.py  Board LOCATION (folder, or database URL + `#board`), `open_backend`, `describe()` (password hidden: use it in every message), `migrate` (CORE-32).
unblockd/system.py      System database (CORE-34): unblockd's own data (orgs, connectors, registered boards), NOT any board's.
unblockd/secret.py      Secret key + encrypted connector passwords (CORE-41); every secret env var goes through `system.env`.
unblockd/users.py       Local users (CORE-70): scrypt passwords, sessions, personal keys, members, first admin, audit, in the system database; off unless UNBLOCKD_USERS=1 or a user exists at start.
unblockd/access.py      Roles: `ACTIONS` (viewer/member/admin), `check` (non-member = 404 "no such board"), the request's actor (`ACTOR` ContextVar) Store reads.
unblockd/upgrade.py     Built-in schema upgrades (CORE-38): numbered `STEPS`; NEVER edit a released step, add one.
unblockd/errors.py      TicketError / NotFound / Conflict, shared by rules and every connector.
requirements-db.txt     Optional database drivers (psycopg, pymongo); core stays stdlib only.
requirements-images.txt Optional Pillow (CORE-101: ticket images stored as WebP); extra `[images]`.
unblockd/boards.py      Several boards: discovery, registered boards, `create()`, the `agents_md` block (AI-55). Every front door: Boards -> Store.
unblockd/web.py         Stdlib HTTP server + REST API (`Handler._route`); serves static/index.html; `GET /healthz`.
pyproject.toml          Package; extras `[mcp]` = requirements.txt, `[postgres]` / `[mongo]` / `[db]` = requirements-db.txt (keep them equal). static/ and docs/reference.md ship as package data (DOCS-31: `unblockd docs`, unblockd://reference).
Dockerfile              Image (runs as 1001, HEALTHCHECK on /healthz); compose.yaml adds `postgres` / `mongo` profiles. Deploy notes: docs/reference.md.
unblockd/mcp_server.py  MCP tools and prompts (`work_loop`, `plan_from_spec`); stdio, or `--http` for one shared server.
unblockd/WORK_LOOP.md   THE worker protocol, as doc. Not per-board.
unblockd/cli.py         Same operations for agents without MCP; `Remote` = same over REST (UNBLOCKD_URL).
unblockd/github.py      PR sync for tickets in review (GitHub and GitLab), one daemon thread started by web.main.
unblockd/gitlab.py      GitLab merge requests for that syncer.
unblockd/branches.py    Branch evidence from git (any host), one daemon thread started by web.main; needs the `git` binary.
unblockd/notify.py      Webhook notifications (UNBLOCKD_WEBHOOK), one daemon thread started by web.main.
unblockd/hooks/usage.py Optional Claude Code PreToolUse hook: token usage for complete(usage=) (AI-65); never blocks.
unblockd/chat.py        Messages API over urllib, read-only tool loop, #ID / @board resolution.
unblockd/media.py       Images on tickets (CORE-101): review evidence, not attachments; type by magic bytes, caps, WebP with Pillow, served with nosniff + sandbox CSP.
unblockd/knowledge.py   Docs linked to tickets, attachments, `context()` (bundle a worker reads), knowledge graph, architecture notes + their writes.
unblockd/cochange.py    context()'s `update` (AI-101): big docs a change often updates, from git co-change, + top section anchors; cached per HEAD.
.claude/skills/unblockd-compress/  Skill: shorter agent docs; check.py refuses a rewrite that lost a fact.
docs/arch/              This repo's own architecture notes, one per component; keep their Connections lines true. A new unblockd/**/*.py (except `__init__.py`) needs a note whose `paths` names it, linked by an edge (DOCS-30, tests/test_architecture.py `RepoArchTest`).
static/index.html       The whole UI, one file, vanilla JS. Before designing or reviewing a change to it, load `.claude/skills/unblockd-design/SKILL.md` + `UI-REFERENCE.md`; keep both true when the UI changes.
tests/                  stdlib unittest; tests/__init__.py points `UNBLOCKD_SYSTEM_DB` at a temp file per run (never ~/.unblockd); tests/contract.py = THE connector contract.
tests/load.py           Load test (CORE-40), NOT a unittest module.
tests/ui_smoke.mjs      Playwright smoke; fails on page/console errors or horizontal overflow (CI job `ui`).
tests/ui_audit.mjs      Whole-app look audit against a running server (rows that don't line up, cut-off hints); NOT in CI. Checklist: .claude/skills/unblockd-design/APP-AUDIT.md.
README.md               60-second pitch + walkthrough + glossary (keep under ~1000 words); every command in it must have been run.
CHANGELOG.md            One entry per release, drafted by scripts/release_notes.py then edited for people upgrading; mark unverified features experimental.
docs/writing-for-agents.md  Style guide for docs agents load (DOCS-17). Follow it when editing this file.
docs/internals.md       How each part works and why: the long reference moved out of this file (DOCS-18).
docs/reference.md       Everything long for users: env vars, boards, profiles, claims, config, ticket format, UI, MCP, CLI, REST API.
docs/screenshots/       README images; how to regenerate: docs/internals.md "Files".
example/tickets/        Demo board + config; what `docker compose up` shows with no .env.
.github/workflows/ci.yml  Jobs `test`, `py311`, `ui`, `bites` (not required), `image-db`, `image` (detail: docs/internals.md "Files").
```

## Decisions

Owner decisions: do not re-argue them. Date, ticket, decision, one-line reason; detail in docs/internals.md at the named heading.
- 2026-10-24 (FB-1): roadmap = ordered `milestones` list in committed config, not milestone tickets; Roadmap view was the owner's pick. Why: list position is explicit order ("Milestones").
- 2026-11-01 (CORE-27): files stay the DEFAULT connector; organisations also get SQL / MongoDB, chosen per board, with migration. Why: one JSON file per ticket in the project's git repo is the product ("Why files, not a database").
- 2026-11-14: Docs preview UI (cards, From badges, section picker) was the owner's pick (UI-REFERENCE.md "Knowledge").
- 2026-11-16 (DOCS-17): UI conventions moved to `.claude/skills/unblockd-design/UI-REFERENCE.md`. Why: non-UI agents don't load them.
- 2026-11-16 (UI-66): suggest counts folder mentions only in a doc that also names one of the ticket's files; offers a too-big doc only when its mentions sit under a heading (`outline` + `sections`); weak matches only when a ticket gets no real suggestion. Why: plain matching was too loose to put an Add button behind ("Knowledge graph").
- 2026-11-16 (UI-77, steelman + premortem): skills are never inlined into `context()`, only descriptors. Why: inlining loads a skill twice, breaks its relative files and eats the ticket's budget ("Skills in the graph").
- 2026-11-20..22 (DOCS-24): a new idea gets a separate agent's steelman + premortem + overlap review before it becomes a ticket. Why: that review caught duplicates (see Filing new ideas).
- 2026-11-26 (AI-57): `complete(closes=)` is never a way around a person's decision or a blocker. Why: closing must not skip a human ("Closes and idle todos").
- 2026-11-30 (API-16): worker-shaped `by` is refused for every board-settings key and for `set_tools`. Why: there is no per-user identity to accept a worker's proposal; a worker must not widen its own tools ("Writing it").
- 2026-12-02 (CORE-23): evidence is self-reported; unblockd stores the test line and image paths, never runs the command or opens the file ("Evidence").
- CORE-26: the name of a `kind: human` owner creates as a human, not an agent. Why: as agent it became a proposal its owner could never accept ("Schema and proposal gate").
- CORE-38: no migration library, no hand-run scripts: built-in numbered upgrade steps (upgrade.py).
- CORE-41: Fernet from optional `cryptography`; never hand-roll a cipher (secret.py).
- CORE-88: session clashes warn first; `strict_sessions` refuses only when a board opts in ("Session").
- 2026-12-21 (CORE-70): local users first, roles viewer/member/admin + server admin, first admin Jenkins-style (random password in the log, changed at first sign-in). Why: no directory service needed to start; roles checked through one table (docs/internals.md "Users and roles").
- CORE-90: `claim_gate` = one tag, off by default. Why: the owner wanted agents to start only what he knows about ("Claim gate").

## Conventions

- **Stdlib only** in Python (except `mcp` for MCP server). Tabs. Python 3.11+ (CI: 3.11 and 3.14; image 3.14).
- **One-file UI**: vanilla JS in `static/index.html`, no build step, no CDN libraries. **UI work: load `.claude/skills/unblockd-design` (SKILL.md + UI-REFERENCE.md) first.** UI-REFERENCE.md holds the UI conventions that used to be in this file (tokens and look, settings, views, filters, cards, drawer, Needs you, pickers, Docs / Map views, digest, palette, loading, helpers, motion), under the same bullet names; it is their source of truth (moved 2026-11-16, DOCS-17).
- **UI rules a non-UI change can break** (details in UI-REFERENCE.md):
  - The UI polls `/tickets` every 4 s with `ETag` / 304 (`web.Handler._send` adds an md5 ETag to every 200 GET) and re-renders only when the JSON text changes. Server side (CORE-65): unfiltered GET tickets keeps body + ETag in `web._BODY` keyed by `Store.board_sig()` (`_board()` cache key: `backend.version()`, date, config, files board's branch stamps, so database board is cached too); `/api/needs` in `web._NEEDS[board]` (the `?board=` asked for, None = every board, so one board's body never answers another's) keyed by each listed board's signature + `backend.events_after(None)` cursor (files: activity.jsonl's size; databases: event counter) + `prs` doc; unchanged poll does no `json.dumps` / md5, only board read (`/architecture` not cached: its notes are not in signature; UI fetches it only when tickets changed), so ticket JSON must be stable while nothing happens: store timestamps, never "seconds ago" (ages are computed in the browser). A heartbeat may change only `claim.heartbeat_at` / `seen` (the UI's no-render path). Runtime caches (PR state, branch scans) stay out of ticket JSON.
  - New Store operation: REST route + `Remote` method (see docs/internals.md "Remote CLI"), and a UI path where a human needs it; tests/test_front_doors.py (API-31) fails a write missing on REST, Remote, MCP or CLI unless its `EXEMPT` line says why. UI writes go through `jf()` as JSON (see docs/internals.md "Auth", CSRF).
  - A reply shape the UI reads (`/api/needs`, `/knowledge`, `/architecture`, `context?content=0`, `GET meta`) is a contract with `static/index.html`: grep it before renaming a key.
  - `store.AGENT_COLORS` (a profile's `agents[].color`) is the UI's `AGC` in `--ag0..5` token order (UI-123; tests/test_tools.py pins it): reorder or add both, never one.
  - New filter → a URL param (UI-REFERENCE "View in the URL"); new popover → `MENUS`; new shortcut → the `?` sheet AND the tooltip; shortcut keys taken: see UI-REFERENCE "Priority".
  - Server error text reaches people verbatim in toasts (`jf` throws `Error(server message)`): word refusals as how-to-fix (see Errors below).
  - UI-related traps stay in Traps below (they bite from both sides).
- Profile `instructions` = one or two lines; the rest goes in a Markdown doc listed in that profile's `agents[].docs` (sent to its workers). Over `store.INSTRUCTIONS_SOFT` (300 chars) set_profile, update_board, board_info and GET meta warn, never refuse; `PROFILE_TEXT_MAX` (4000) stays the hard cap (DOCS-33).
- Errors are `TicketError` with message saying how to fix it; HTTP 400/404, MCP tool error. Field errors (API-14): `_clean` collects EVERY refused field into one `N problems: ...` error, each worded by `store._field_problem` as `invalid <field>[<i>]: <rule>` (`done_when[1]: 251 chars, max 200`), never echoing input; numbers live in `store.LIMITS` (tests/test_tool_docs.py checks them against the `FIELDS` validators at edge), which board_info returns as `limits` with note / question / summary caps. `add_note(kind="progress")` = note. `Store.with_blockers(t)` adds `blockers` [{id, effective_status (or missing), title}] for get_ticket, REST `GET tickets/<id>` and CLI `get`.
- Commits: author `omri2003 <omri2003@users.noreply.github.com>`. Run `python -m unittest` first.

## How to verify a change

1. `python -m unittest` (all green; say how many skipped).
2. `NODE_PATH=$(npm root -g) node tests/ui_smoke.mjs` (CI runs it; ~5 s; `PW_CHANNEL=msedge|chrome` = installed browser, `PW_BROWSER=firefox|webkit` = other engine after `npx playwright install firefox webkit`). Fix what it reports before going on.
3. UI: run `UNBLOCKD_ROOT=<a temp folder with a copy of example/ or real tickets> PORT=8822
   python -m unblockd.web`, then headless Chromium via Playwright (preinstalled in Claude's
   container; `NODE_PATH=$(npm root -g) node script.js`; never `playwright install`). Screenshot
   light, dark and 390 px wide; check zero page errors and `scrollWidth === 390` on mobile.
4. Chat without key: point `ANTHROPIC_BASE_URL` at tiny fake server (pattern in tests/test_chat.py) and set `ANTHROPIC_API_KEY=x`.
5. Say what you did NOT verify (real Docker, real API key, real MCP client, touch devices).
6. A measured gain (hints, ranking, eval) needs a dumb control beside it, e.g. "always the most common answer": AI-101's co-change hints tied "always the 2 most-changed docs" (AI-106).

## Tests that bite

DOCS-41; check: `python scripts/check_test_bites.py [COMMIT]` (`--mutate` local only).
1. Fail without the fix: run the script, or revert the source and rerun. A weak bite (only a missing name or file): also assert the result, or the bite only proves a name is new. Why: 7 of 9 AI-84 tests failed only on a missing keyword. Tests for code already on the base: name each in a trailer `Bites: hardening test_x, Class.test_y` + mutation evidence in the PR; an unnamed test that passes without the change still fails.
2. Expected values from `done_when`, the ticket or docs; documented numbers as literals. Why: AI-84's unpinned caps survived mutation.
3. Assert results, not calls: exact values or `assertRaisesRegex`; never bare `assertTrue` / `assertIsNotNone` / `assertRaises(Exception)`. Why: AI-114's argv-only tests passed red/green.
4. Never edit or skip a test to get green; `add_note` why. Why: ImpossibleBench: agents gamed tests on 39-76% of impossible tasks.
5. A new Store write: a test through each front door it adds (MCP, CLI, REST, `Remote`). Why: AI-113's `Remote` claim shipped untested.

## Traps that already bit

- `.board` is board's grid class: any other element with class `board` turns into 4-column grid. (Board links in chat use `.bref`.) Same for `.empty` (`emptyState()`'s dashed centred box): the form's empty required field used it and became that box (UI-10: now `.rqe`).
- `[hidden]{display:none!important}` is required: component classes set `display` and would override attribute. `[hidden]` on `#depSeg` works only because of it (`.vico-g` sets `display:inline-flex`).
- `_locked` steals lock older than 30 s through `_steal`, which holds `lock.steal` and re-checks age first. A bare `lock.unlink()` after reading stale mtime lets two processes both "steal": second deletes fresh lock first just created and both run critical section. After `_steal` loop falls through to deadline check and sleep (stuck `lock.steal` guard must not busy-spin or outlive 10 s deadline). `claims.json` that is not valid JSON raises `TicketError` telling user to delete that file (runtime state; live workers re-claim); it used to read as `{}`, silently dropping every live claim.
- **Windows lock re-create**: right after holder deletes `lock`, Windows keeps it "delete pending" and `os.open(O_CREAT|O_EXCL)` raises `PermissionError`, not `FileExistsError`; `_locked` once let that escape, so under contention concurrent `add_note` was lost (flaky test_claims concurrent-note test, ~1 full run in 4). It now waits and retries like for held lock (real permission problem still fails after 10 s deadline, with clear message). Same family: `os.replace` over a file an unlocked reader has open (claims.json, ticket), and that open() racing the replace, raise PermissionError -> `files.replace` / `read_text` retry `REPLACE_WAIT` 5 s, then TicketError (CORE-86, tests/test_replace.py).
- **Refused body = read it first** (CORE-116, tests/test_refused_body.py): `web.Handler._refuse` drains a too-big body (up to `DRAIN_MAX` 64 MB) and sends `Connection: close` before the 400; answering with unread request bytes made Windows reset the socket, so the client got WinError 10053 instead of the message (test_media flaked ~1 in 2 full runs).
- `_locked` must stay re-entrant: `claim()` holds lock and calls `next_ready()`, which may sweep expired claims under same lock.
- Expired claims are swept at START of `list()`/`get()`; sweeping inside `_decorate` was too late (tickets were already read as doing).
- **Indicator measured before its frame** (UI-37): `slidePill` must add `.sl` (makes control `position:relative`) BEFORE it creates and measures new `.ind`; measured first, `offsetLeft/Top` were relative to drawer (e.g. 20, 124 px) and ticket's status pill slid in from below on its first open.
- **Holder rule** (`Store._holder_only`): ticket with live claim + caller naming itself as agent that is not holder → `update` (any field), `split` (`by`) and `delete` (`agent`) refused; no agent identity (web without `agent`, human CLI) is unchanged. MCP `split_ticket`/`delete_ticket` require `agent`; CLI `--agent` on update/delete (`split --by`); REST `DELETE tickets/<id>?agent=`, `Remote.delete`.
  **Worker guardrails** (accident prevention, NOT security: agent with shell can edit JSON files; there are no per-user tokens). "Worker-shaped" = name resolves to configured profile (`profile_of`: `backend`, `backend-1`). Such actor cannot `answer` / `reject` / `accept` / `approve` (`_human_only`: "tell the human (ask_human) or add_note"), cannot `update` status to doing / done / review ("use claim_ticket / complete / ask_human"; todo is allowed; closes review-gate bypass and ghost `doing`) and cannot `delete` human-owned ticket. EVERY actor: no self-approval (`answer` by == `asked_by`, `accept` by == `proposed_by`, `approve` and `reject` by == `result.by`). Boards without profiles, and names matching no profile (`claude`, `omri`, `human`, owner's own Claude on solo board), are unrestricted, so solo flow is unchanged. Tests: tests/test_guardrails.py.
- Anything `chips()`/`slidePill` reaches runs during init (`applyConfig` -> `renderBar`), so every `const` it reads must be declared above first call: `reduce` used to sit at line ~1215 and page died with "Cannot access 'reduce' before initialization". A `startViewTransition` callback is async: tests (and code) clicking view button must wait for state (`waitForFunction`), not assert right after click.
- **Git worktrees** (`Store.rt`, `store.linked_worktree`): each worktree has its own copy of committed `tickets/`, so CLI run there used to get its own lock and its own (gitignored, empty) `claims.json` and could claim ticket another worktree's worker held; where `tickets/` is NOT committed (this repo: board is separate repo) worktree had none and `Store()` silently created empty board. Now tickets folder inside linked worktree (its `.git` is file whose gitdir has a `commondir`; submodules have none) keeps runtime state in main checkout's same folder, and CLI refuses missing `--dir`. Every runtime path goes through `store.rt` (github.py `load(rt)`, notify.py), never `tdir / ".unblockd"`.
- `pending` is derived, never settable: bulk bar, move menu and drawer omit it; chat prompt lists it only as filter value.
- `pkill -f <pattern>` in shell whose own command line contains pattern kills shell (exit 144). Use `pgrep -f "[u]nblockd.web" | xargs -r kill` in command that doesn't start server too.
- urllib capitalises header names (`X-api-key`); compare headers case-insensitively in tests.
- A regex like `/^BUG-10$/` never matches `id + ' ' + title` (the `$` meets title), hence extra test on bare id in `matches()`.
- Closing drawer rewrites URL: keep `location.search` (`?board=`) when clearing hash.
- `compose.yaml` must pass `.env` values into container explicitly (`environment:`); `.env` alone only feeds `${...}` interpolation.
- An ETag (or any "last seen" token) must be stored WITH data it describes. `loadNeeds` once set `nEtag` before parsing body; when newer request superseded it, data was dropped but tag stayed, every later poll got 304, and panel never showed answer (flaky smoke: ~1 run in 3). Race-test anything with overlapping fetches by firing two refreshes at once.
- **Back moves the address before the page follows** (UI-126): after popstate, `location` is the old entry while `switchBoard` awaits meta and state still describes the board being left; `urlWrite` must not run then (it skips when the address's board != `BOARD`). Smoke: `page.unroute` continues any request still in its handler and the handler's `fulfill` throws 'Route is already handled!' (UI-103): rewrite replies with `stub()` (its `off()` waits for handlers in flight); hold replies to force an order with `gate()`. Collect a page's browser errors with `watchErrors(page, errs, skip?)` (UI-127: ERR_NO_BUFFER_SPACE is a warning in every block).
- **Click handlers match by attribute, first one wins** (AI-84): the one document click handler tests `g('[data-...]')` in order, so a new button whose attribute is already a hook runs someone else's action (`data-edit` opens the ticket editor; a doc-edit Accept with `data-edit` / `data-path` did that, and a second `docEdit()` function shadowed the Docs editor's, sending GET docs/<board>). Grep `index.html` for an attribute and a function name before using it.
- **Focus left in a hidden drawer**: `closeDrawer` returns focus to `lastFocus`; when that is hidden (the palette's input) focus stayed on the drawer's field until the next frame, and a shortcut pressed then (`i`) counted as typing. It now blurs what is still inside the drawer (smoke flake: Needs you panel again).
- The Needs panel and drawer share `#scrim`: whoever closes second must not leave it up or hide it from other (`closeNeeds(true)` = drawer is taking over; `openNeeds` closes drawer first, then shows scrim). `Esc` order in keydown handler: hint (`p`), command palette, `?` sheet, menus, panel, drawer, chat. Chat is third right-hand panel: opening any of three closes others (UI-58).
- `<input value>` drops newlines: multi-line draft collapsed back to one-line input shows them stripped, so `submitNeeds` sends `DRAFTS[key]`, not field's value.
- **"Waiting on <first word>" bug**: question's `waiting_on` is free text (question), never person. Cards and drawer show `<asked_by> asks` (+ the question quoted, UI-96) for agent question and `Parked: <waiting_on>` for hand-set one; never split `waiting_on`.

## Speed rules

Each found by hand on slow Docker board (CORE-58); mechanics in docs/internals.md "The cache" and code comments.
- Read board ONCE per request or locked step; build reply from that read (CORE-61: `_claim` read every ticket 3 times). Files: one stat pass per lock hold (CORE-85).
- A write re-derives only what it reaches, never the whole board (CORE-85: 20,000 tickets, 0.4-0.9 s under lock, 150 of 200 agents gave up); checks that only read never `_all_raw()` (copies every ticket): `_raw()`.
- Know what changed from stamp (name + `mtime_ns` + size); re-parse only changed files (files cache; `knowledge` `_COMPS` CORE-59, `_EXP` / `_INFO` CORE-63, `_IDX` CORE-67).
- Own write drops cache at once (`FileBackend._wrote`, `_HAS.clear()`); time-based reuse only for what may lag (`SCAN_REUSE_S` 1 s, web only; `DEAD_TTL` 60 s), never under lock (`_held`: locked reads always stat) (CORE-60, CORE-59).
- One `os.scandir` walk using DirEntry type bits, not stat / `resolve()` per path (CORE-62, `knowledge.repo_files`).
- Request reads only board it is about: `GET /api/needs?board=` (API-18).
- Idle polls answer from cached body + ETag, rebuilt only when `Store.board_sig()` / stamps change; ticket JSON stable while idle (CORE-65; see Conventions).
- New GET route gets filesystem-call budget in tests/test_perf.py (counts, not wall clock; ~1.5x measured) (CORE-64).
- Measure slow case: ~500 tickets on Docker Desktop bind mount (~0.6 ms per stat, 75-100x native; docs/reference.md) (DOCS-16).
- Keep LF line endings: worktree `core.autocrlf false`, `git diff --stat` must equal `git diff --ignore-cr-at-eol --stat` (CRLF flip made 52-line PR #82 show 2,500 lines).
- Claim before you start, even in your own worktree; pass `--branch` / `UNBLOCKD_BRANCH` so touches overlapping claim on another branch warn, not refuse (CORE-80).

## Filing new ideas

- Before a new idea (feature, redesign, process change) becomes a ticket, a SEPARATE agent (never the proposer) reviews it: steelman (strongest case), premortem (how it fails), overlap (search existing titles, bodies, notes). Ticket body records outcome in 2-3 lines (DOCS-24).
- Skip: bugs and owner-requested chores, filed as stated.
- Why: 2026-11-20..22 review caught duplicates (DOCS-14, UI-76), made UI-85 a recommendation not a push, swapped UI-84's overlay tour for a guided flow, made CORE-88 warn-first.

<!-- unblockd:agents-md start -->
## Tickets: unblockd board `unblockd`
Work on this repo is tracked as tickets. Follow the worker protocol (MCP prompt `work_loop`, resource unblockd://work-loop); in short:
1. Claim before you start: `claim_next(agent=<profile>-<n>)` or `claim_ticket(id, agent)`. Never build on a ticket you did not claim.
2. Read the ticket, ALL its notes and its `context` first; `done_when` is the bar for done.
3. `heartbeat(id, agent, note)` at least every 5 minutes: a silent claim expires and the ticket goes back to todo.
4. Finish with `complete(id, agent, summary, files, refs)`: cause -> fix -> tests (tests: <name> failed without the fix); NOT verified: ... Never move a ticket to done with update.
5. A decision only a human can make: `ask_human(id, agent, question)`. Can't finish: `release(id, agent, reason)`.
Without MCP: `python -m unblockd.cli --dir tickets claim --agent NAME [--id ID]`, `heartbeat ID --agent NAME --note ...`,
`complete ID --agent NAME --summary ... --file PATH --ref PR`, `ask ID --agent NAME --question ...` (other machine: set UNBLOCKD_URL).
<!-- unblockd:agents-md end -->
