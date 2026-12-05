# Changelog

## Unreleased

### Upgrading
- Python 3.11 or newer is needed (3.10 reached end of life in October 2026). The Docker image runs Python 3.14.

### Added
- **Done means merged**: with `"done_on_merge": true` in a board's `unblockd.json`, a ticket an agent completes with a pull request or merge request link waits in review until that PR / MR merges, then moves to done by itself (with a GitHub or GitLab token on the server); it asks nobody while the PR is open and green; a merge older than the ticket's claim never closes it. Off by default. On every board, moving a ticket to done or approving it while its PR is still open now says so in the toast (with Undo), and PR sync reads CI only when the PR's head commit changed or checks are still running.
- **Fold all** in the board's bar (or Shift+Z) folds every epic's parts into its card at once, or shows them all again; a single epic's button still works after it (UI-118).
- When the last part of an epic is done, a board with review moves the epic to review with a result listing its parts, for a person to approve or reject; other boards show "All N parts done · close it?" on the epic and a **Close it** button in its ticket panel (UI-101).
- On a phone the tickets start near the top: one header row (board, Needs you, +, ⋯), the views on the next, and search, Filters and Next up on one bar row. Ask AI, Agents (with its live count), Settings and Columns / List live in ⋯ (UI-12).
- A card that an agent works on shows the robot icon on a small tint before the agent's name, the tint picked by its profile, the same colour for every worker of one profile (UI-119).
- A ticket that just finished gets a short jade tick on its Done card (at most 3 at once; none with reduced motion) (UI-121).
- Fold an epic: the button on a parent's card (or `z`) folds its parts off the board into the card. The folded card stays the size of a normal card and shows a small pile of cards under it, the % done, a bar coloured by state and an `N parts ›` button; a "needs you" badge appears when a part waits on a person. A search or filter still shows the parts; each browser remembers what you folded per board (UI-100, UI-124).
- GitLab merge requests work like GitHub PRs: a ticket's result shows an `MR !N` pill (GitLab icon) whose changed files link to their diff in the MR, and with `GITLAB_TOKEN` set the server shows the MR's state and pipeline jobs and moves a ticket in review to done when its MR merges. `UNBLOCKD_GITLAB_URL` points at a self-managed GitLab (default gitlab.com); the token is only sent there.
- `plan_from_spec` challenges its draft before showing it: a separate pass writes per ticket a steelman, the top premortem risk, overlapping tickets and keep / edit / drop, shown as a Challenge column in the plan table.
- `list_tickets(fields=[...], limit=)` adds only the asked keys per row (body and notes only when named), so a planner checks overlap without `full=true`; REST `GET tickets?fields=&limit=`, CLI `list --fields --limit`.
- `split_ticket(parts=[...])`: parts with their own `done_when`, `touches`, `body`, `components` and `"#N"` blockers, validated all or nothing; `claim=k` takes part #k in the same call. `titles` still works. REST `parts` / `claim`, CLI `split --parts FILE --claim K`.
- `update_tickets` changes several tickets in one all-or-nothing call (MCP, REST `PATCH tickets`, CLI `update-many`); the board's bulk bar sends one request (and one for Undo), and a refused bulk edit changes nothing.
- Database boards (SQL, MongoDB) delete activity history older than `history_days` (board setting, default 365, `null` = keep forever), at most once a day after a write; folder boards keep the 5 MB rotation (experimental, CORE-37).
- Two live workers under one name are noticed (CORE-88): claims carry a session id (stdio MCP: one per server; CLI: `UNBLOCKD_SESSION`; REST `session` / `X-Unblockd-Session`), and a heartbeat, complete or release from another session warns and logs `session_clash`; `strict_sessions: true` refuses it. No session = unchanged.
- `complete(closes=[ids])` moves other open tickets whose work landed in this one to done ("Done under X" note and result), all or nothing (AI-57); never one waiting on a human, an unaccepted proposal, one still blocked, or (for a worker) a person's own ticket. `list_tickets(stale_days=N)` lists todo tickets with no event or edit for N days (`idle_days`), and `work_plan` marks them with a hint. REST `closes` / `?stale_days=`, CLI `complete --closes`, `list --stale-days`.
- `complete(touched=[paths])` warns about edits outside the ticket's touches and in other doing tickets' touches (`result.touched` / `outside`); a claim reply lists the doing tickets whose touches overlap (`overlapping`) (CORE-47).
- `list_tickets(touches=PATH)` finds the tickets whose `touches` overlap a path or glob by the claim rule (not a text search), `component=KEY` those on an architecture component; rows show `touches` and `holder`. REST `?touches=&component=`, CLI `--touches --component`.
- `list_tickets(ids=[...])` (REST `?ids=`, CLI `list --ids`) returns exactly those tickets; a `q` that matches nothing says every word must match, and points at `ids=` for a pasted list of ids (API-23).
- `cli knowledge` lists the open tickets that would start with no doc of their own (with the docs suggested for each) and the broken doc references; locally and through `UNBLOCKD_URL`.
- `status=open` on `list_tickets`, REST `GET tickets` and the CLI = every status but done.
- A lead's claim stays alive while its child agents work: a heartbeat, note, `update_ticket` or `complete` on a child ticket renews the live claim on its parent (and further up) when both claims name the same `principal`. No principal, no renewal; a lapsed claim is not revived.
- The system database (`UNBLOCKD_SYSTEM_DB`, default a SQLite file at `~/.unblockd/system.db`, Postgres optional): register boards and connectors with `python -m unblockd.cli system ...`; registered boards appear in the board list next to scanned ones.
- Built-in database upgrades: an older database (system, SQL, MongoDB) is upgraded on start, a newer one refused; `python -m unblockd.cli db status|upgrade` for admins who set `UNBLOCKD_AUTO_UPGRADE=0`.
- Connector passwords are stored encrypted with `UNBLOCKD_SECRET_KEY` (unset: generated when the first password is stored, next to a SQLite system database only; back it up separately from it; needs the optional `cryptography` package) and never shown again; every secret env var also takes a `_FILE` form.
- `claim_gate: "tag:<tag>"` (board config, default off): `claim_next` and `work_plan` hand out only ready tickets with that tag, so agents start only what a person marked go; untagged ready tickets count as waiting on a human (`gated` ids) and Needs you shows how many. An agent claiming an untagged ticket by id (`claim_ticket`, `claim --id`, `split_ticket(claim=)`) is refused ("ask a person to tag it go"); a person is not, and an agent still takes back its own lapsed claim.
- Claims refused for overlapping touches are counted per (ticket, holder) in a runtime doc (no activity events): CLI `overlaps [--reset]`, REST `GET|DELETE overlaps`.
- `complete(usage={input, output, cache_read, cache_write, model, source, from, to})` stores measured token counters in `result.usage` (MCP, REST, CLI `--usage`, Remote); an optional Claude Code PreToolUse hook (`python -m unblockd.hooks.usage`) sums them from the session transcript since the claim, and `usage-from-transcript` prints them. The drawer shows them; the Agents panel adds a per-profile median when any ticket has them. Experimental: the hook is not verified in a live Claude Code session. Workers never report usage themselves.
- Creating a ticket names up to 3 similar open tickets (`similar`), and create / update suggest `touches` from the repo paths the text names (`suggested_touches`) and warn about `docs` agents can't read (missing, outside the project, not text; images are listed, not errors). Nothing is stored. The New ticket and edit forms show them while you type (`POST tickets/hints`); a suggested path is one click to add to Touches.
- Ticket `guidelines` (AI-52): up to 10 lines on HOW to work a ticket (a branch, a word to avoid, a check to run), apart from the why (`body`) and the bar for done (`done_when`). Shown at the top of a worker's context inside untrusted tags, kept by the lean claim, copied by split; a worker follows one only when it narrows the work. MCP `create_ticket(guidelines=)`, CLI `--guideline` (repeatable), REST; the drawer shows them under While working and the edit / New ticket forms take one per line.
- A result's GitHub pull request shows as a **PR #N** pill with the GitHub icon right under the summary (drawer and Needs you), with its state and checks when the GitHub sync knows them, instead of a bare address under References (UI-111).
- Board: add a blocker from the ticket drawer in one pick (`+ Add a blocker…` under Blocked by, `+ Add a ticket this blocks…` under Blocks; `b` opens it), with Undo; a loop is refused with the server's message (UI-8).
- A worker that heartbeats with `until` shows a clock and "busy until 18:30" on its card in place of the live dot, and "overdue" once that time passed with no word; the drawer's claim line says the same (UI-87).
- Keyboard verbs on the focused card or the open ticket: `e` edit, `1`-`4` status, `x` done (Approve in Review), `o` assign to me (`m` stays the Map); in the `?` sheet and the tooltips (UI-7).
- Each file under a result's Files changed links to its lines: its diff in the GitHub PR (or commit) the ticket's refs name, or the file on the branch; no such ref keeps plain text.
- The Docs view shows skills: a Skills band (each skill's file, size and readers, marked not inlined) and a Skills list in a ticket's preview, outside the budget; a skill file that went missing counts as a broken reference. `GET /knowledge` reports skill reads and nodes. Skills are still never inlined into a worker's context.
- `update_board` changes the board settings (`unblockd.json`) without editing the file: every problem in one error and nothing written, other keys kept, one `config` event that records each changed key before and after; refused for a worker. Send `expected` (the `settings_sha` from `board_info` / GET meta) and a change made by someone else since is refused instead of overwritten. MCP, REST `PATCH config`, CLI `update-board`. Saving the worker tool sets and writing repo docs (`PUT docs/<path>`) are refused for a worker too.
- `GET` / `PUT docs/<path>` read and write a repo doc (`.md` / `.txt` inside the project, never the tickets folder or `.git`) with a content-hash `If-Match`: a stale one gets 409 with the current text; line endings kept, one `doc` event per write.
- `complete(tests=, images=, not_verified=)` records the evidence in `result`; a board with `require_evidence: true` refuses a complete without a test line or image and a `not_verified` list (tag `no-evidence`, or `exempt_tags`, exempts a ticket). CLI `--test --image --not-verified`, REST body keys (CORE-23).
- `release(outcome=stuck|failed_check|handoff)` and `complete(worked_minutes=)`. The Agents panel counts only stuck releases and expiries as stuck (failed checks and handoffs get their own column), measures work time from the first heartbeat (or `worked_minutes`), and leaves a lead's claims on parent tickets out of the profile rows. A handoff is not a failed attempt (AI-40).
- The command palette shows each command's shortcut key at the right of its row (n, g, d, m, r, l, i, c, 1-4, p then a digit), read from the same table as the ? sheet, so the two never disagree (UI-93).

### Changed
- A card that others wait on shows a jade "N waiting on it" chip with an open lock instead of grey "Unblocks N" text (UI-110).
- A board that fails to open reads "Can't open" in the board menu, with the server's reason under it, instead of "(config error)" (a down database or a missing folder is not a config error) (UI-102).
- On a board with ID prefixes in its schema, the prefix picker next to "Add a ticket" has the same dashed look as the field beside it (UI-104).
- Cards leave out the owner when it is the board's default AI owner; people always show, and the drawer and List view keep it (UI-120).
- Map: hovering a component (or tabbing to it) shows its lines: what it uses as solid dark lines, what uses it as grey dashed lines, two-way links with a head at each end; the components they reach get a matching border, the rest dims, and a legend in the corner says which is which (UI-109).
- Big boards write fast: a write re-derives only the tickets it reaches instead of the whole board, and a files board reads its folder once per locked step. At 20,000 tickets a write holds the board lock 2-80 ms instead of 0.4-0.9 s, so 200 agents at once no longer give up waiting for it.
- `ask_human` works on an unclaimed todo ticket: no claim (and no context) needed just to ask; a ticket someone else holds is still refused. A `release` whose reason names a person or a decision hints at `ask_human` (AI-56).
- **CLI `list` shows open tickets by default** (every status but done): a planner's `list` no longer prints every finished ticket. `list --all` gives every ticket as before; `--status done` still lists done ones.
- The Docs view's suggestions (GET knowledge) keep what each repo doc names and read a doc again only when it changes: a warm call reads no doc (on a 350-doc, 500-ticket test board 40 s -> 1 s), same suggestions.
- Needs you: a ticket that keeps coming back says what happened in plain words (`Released 3 times`, the last reason, or "the same reason each time"), offers ways to start the note for the next worker, and shows a note that repeats the one before it once, naming everyone who wrote it; the card says the same instead of "Failed N times" (UI-54).
- New ticket form: Title, prefix, Owner, Priority, Blocked by and Details up front, the rest under **More fields** (a schema board's required fields stay up front); the prefix is the one you used last on the board instead of `BUG`; `Ctrl/Cmd+Enter` saves the form from any field. An empty required field no longer turns into a dashed empty-state box (UI-10).
- Search shows its match count, and an exact ticket ID + Enter opens it (UI-11).
- "While you were away" is grouped on the server (`GET digest?since=`, CLI `digest --since`), so every device and teammate sees the same digest for the same window. Its bar picks the window: Last visit, 24 h or Since Mon (Last visit = when this browser last dismissed it).
- Needs you: a collapsed review row shows what was done before its Approve button: the first line of the summary, the NOT verified part in an amber callout, and the files count with the PR link (UI-88).
- Done column: every card puts the ID and its age (or the "no summary" mark) on the first line and the title on its own line, up to two lines, so a marked card no longer cuts its title to a few characters (UI-90).
- Docs and Map views: problem chips that would say 0 are gone; what is all clear is one muted line ("✓ No broken references, nothing too big to send"), and the legend folds under "How to read this view", open or closed as this browser left it (UI-91).
- The chat button reads "Ask AI" (was "Ask Claude"; teams may use another model), with "Ask AI about this board" as its tooltip and name. On a phone the Agents button keeps its "· N live" count and the In progress tab reads "Doing", so the count tabs fit one line (UI-92).

### Fixed
- `docker compose` now passes `GITHUB_TOKEN`, `GITLAB_TOKEN`, `UNBLOCKD_GITLAB_URL`, `UNBLOCKD_GIT_TOKEN` and `UNBLOCKD_SECRET_KEY` from `.env` into the containers; before, PR / MR sync and private-repo branch evidence stayed off under compose even with a token in `.env`.
- The age on an in-progress card that has gone stale no longer draws a red bar and pushes the card's row apart.
- Map: a component card with many ticket counts no longer spills out of its box; its tooltip names the whole title and every count (UI-108).
- Files board on Windows: a write no longer fails with `PermissionError` when another agent or program is reading the same file at that moment; it retries for up to 5 s, then says which file is held open (CORE-86).
- Files board on Windows: `unblockd.json` is written with LF line endings like the ticket files, so `migrate` back to a folder gives it byte for byte and saving tools in the Agents panel no longer turns a committed config CRLF (CORE-87).
- Python 3.10 and 3.11: `unblockd` imports again (one error message used an f-string only 3.12 can parse); CI now compiles everything on 3.10 (CORE-89).
- A link with `?parent=ID`, and the remembered Parent filter, no longer drop the filter on load (it was reset before the tickets arrived).
- Phone (<= 600px): the Filters panel opens right under its button and ends on screen, so tapping a chip no longer moves it; filter pills are 44px tap targets on touch screens.
- On a board with a schema, the toast after a quick add names the missing fields by their form labels ("Done when, Priority"), not by field names like `done_when`.
- Board: Show them on the "no agent profile takes" notice (the Unrouted filter) lists only the tickets the notice counts, not person-owned or done ones too (UI-107).
- The New ticket form no longer pre-fills a prefix the board never uses: it starts with the board's remembered or most used prefix, and on a board with no tickets yet the field is empty with a placeholder and marked required (UI-94).

## v0.2.0 (2026-11-22)

unblockd v0.2.0 lets a board live in SQLite, Postgres or MongoDB as well as in a folder, adds a roadmap, and makes long agent runs safer: leases that fit long work, notes that reach the worker, safe retries and a short tool set for workers. It also brings a faster board UI with a command palette, a list layout and a summary of what happened while you were away.

### Upgrading from v0.1.0
- Ticket files need no migration: v0.1.0 tickets read as before, and notes kept in an old ticket's body move into its `notes` field on the next write. Board config is checked more strictly: every owner needs `kind` "human" or "agent", agent profiles may only use known keys, and `lease_minutes` and `lease_max_minutes` must be more than 0 and at most 1440. A config that breaks these now fails to load with a message naming the key.
- Install: new `pyproject.toml`, so `pip install ".[mcp]"` from a clone gives the `unblockd`, `unblockd-web` and `unblockd-mcp` commands (`[db]` adds the Postgres and MongoDB drivers). The Docker image installs the same package plus the database drivers.
- Scripts that read CLI errors: when stdout is not a terminal (or with `--json`), an error is now one JSON object `{error, code}` on stdout with exit 1, not text on stderr.
- Workers named after a profile (`backend-1`) can no longer set status doing / done / review with `update`, or answer, accept, approve or reject: they use `claim_ticket`, `complete` and `ask_human`; they also can't delete a ticket a person owns. Names that match no profile (and boards without profiles) keep these.
- Nobody approves their own work, on every board and for every name: answering your own question, accepting your own proposal, and approving or rejecting a ticket you completed are refused.
- A worker connected over the MCP server's default stdio transport (one server process per agent session) no longer gets the board's and its profile's docs on every claim: they are sent again after 3 claims or 30 minutes, whichever comes first (`docs_resend` in `unblockd.json`; `{"claims": 0, "minutes": 0}` sends them every time).
- `session_tickets` (default 5): such a stdio MCP worker gets `reason: "session_done"` from `claim_next` after 5 claims and should stop. Set `"session_tickets": null` in `unblockd.json` to turn it off.
- The board looks different by default: tags and the agent hint on cards are hidden (Settings > Tags shows them; the ticket panel always does), an open card shows its age only once it is stale, proposals from agents wait in the Needs you panel (the header button listing what waits on a person) instead of as cards, and the Graph starts with done tickets hidden.
- The CLI refuses a missing board folder (`no board at ...`) instead of creating an empty board there.
- A board inside a linked git worktree uses the main checkout's claims and lock, so workers in different worktrees see each other's claims.
- Moving a ticket into review needs a result: finish it with `complete`, not a bare status change.
- Check the running version: `unblockd --version`, `GET /healthz` and `GET /api/meta` now report it.

### Added
- Storage connectors (experimental): a board can live in SQLite, Postgres or MongoDB as well as in a folder, with the same rules and the same race tests (MongoDB needs a replica set for all-or-nothing writes). Name it in `UNBLOCKD_BOARDS`, `TICKETS_DIR` or `--dir` (`sqlite:///x.db#payments`).
- `unblockd migrate --from <place> --to <place>` (experimental): move a board between a folder and the databases, checked after copying.
- Roadmap: `milestones` in the board config, a `milestone` field on tickets, a Roadmap view with progress per version; `claim_next` prefers the next milestone's tickets when scores tie.
- Branch evidence (tested with local git remotes): when the web server can run git, branches pushed from any clone are linked to their tickets and the board says when its checkout is behind origin. Workers who pass `--branch` get a merge-conflict warning instead of a refusal when the overlapping claim is on a different branch, and new ticket ids skip numbers already used on pushed branches.
- Leases that fit long runs: per-profile `lease_minutes`, `heartbeat(until=)`, replies that say how much lease is left, and a lapsed claim the same agent can take back.
- Notes reach the worker: a note on a claimed ticket arrives in the next heartbeat reply, one written after the last heartbeat comes back from `complete`, and human notes, answers and decisions are always sent with the claim (pinned notes).
- `complete(followup=...)`: finish the part that is done and hand the rest on as a new ticket that waits on what it needs.
- Review gate: `approve` (MCP `approve_ticket`, CLI `approve`) moves a ticket in review to done and records who looked (`result.approved_by`).
- `report` (MCP `report_ticket`, CLI and REST too): a person adds the summary to a ticket that was moved to done without one.
- Late notes: a person's note on a finished ticket shows in Needs you, to reopen the ticket or dismiss the note.
- `create_board(root=...)` picks which projects folder the new board goes in; in Docker the reply also gives `host_path`, a best-effort path of the folder on the mounted source.
- Batch creation: `create_tickets` / `create-many` creates a whole plan in one step, with `#N` references between the new tickets, all or nothing.
- Safe retries: an optional `request_id` on create, complete, release, note and ask, so a write that timed out but landed is not done twice.
- Worker MCP server (`--tools worker`): a short tool set that has every tool the work loop needs, short write replies, the `docs_resend` and `session_tickets` limits above, and `release(missing=...)` to flag a tool the worker lacks. Tool sets per profile in the Agents panel (Profiles and tools tab).
- Board config: docs by tag (`docs_by_tag`), skills and MCP servers per board, profile and ticket, and the human an agent works for (`principal`). The claim carries the board's rules, so a worker needs no `board_info` call before creating tickets.
- Doc sections: a docs entry can point at one heading (`guide.md#setup`); a doc too big to send comes with its outline.
- Docs view: which docs each group of tickets is sent (board-wide, by tag, by profile, by ticket), a preview of exactly what an agent gets (including the budget at which every doc would fit), suggested docs for tickets with none, and Pick sections.
- Board UI: command palette (Ctrl/Cmd+K), List layout, a ticket panel that opens beside the board without covering it (j / k step to the next ticket), switching boards without a reload, "While you were away" digest, loading states, an "I am" setting with a Mine filter, Failed N times on stuck cards, and a finished ticket that opens on its outcome.
- Warnings where work would get lost: a ticket no agent profile will take, a ticket moved to done without a summary, a `doing` ticket nobody holds (reported to workers by `claim_next`; `claim` by id takes it over).
- Creating a board (MCP or REST) returns a short block for the project's CLAUDE.md / AGENTS.md that tells every agent session to claim, heartbeat and complete, and `agents-md --write FILE` adds it.
- `unblockd health` and a clear "server down" message when `UNBLOCKD_URL` points at nothing.
- Versions: `unblockd --version`; `/healthz`, `GET /api/meta` and MCP `board_info` show the version; CI builds no image for a release tag that differs from the code.

### Changed
- Performance: fewer file reads per request (a claim reads the board once; idle polls answer from a cached reply; Docs and Map lookups are cached), and Needs you fetches only the current board. Docker Desktop bind mounts on Windows / macOS are still much slower than a native disk; [docs/reference.md](https://github.com/omri2003/unblockd/blob/v0.2.0/docs/reference.md) has the numbers and faster setups.
- An agent's heartbeat no longer makes every open tab refetch everything.
- A ticket with several bad fields is refused with one message listing each field and the rule it broke.
- The board's look: one header row, cards that show whether the agent holding them is still checking in, compact Done cards, a calmer phone layout with bigger touch targets.
- Each section of the "While you were away" summary folds on its own. On the board view the header warns when the board's files sit on a slow Docker Desktop mount and links to how to speed it up (hidden on phones).

### Fixed
- Ticket files are written with normal permissions (0644 under the usual umask) instead of 0600, and a rewrite keeps the file's mode, so other users can read tickets written by the server (e.g. one running as root in Docker).
- Agent replies are always valid UTF-8, even when an inlined doc is not.
- `create_board` in Docker refuses a folder that is not on a mounted volume (the board would vanish with the container).
- Windows: a write could fail with a permission error right after another process released the lock; it now waits and retries.
- Agent loop: `claim_next`'s empty reply lists the ticket ids behind each count, a ticket can't be split twice, bad board config is refused with a clear message, and the profile hint no longer suggests an argument the tool doesn't have.
- A ticket created by an agent that uses a person owner's name counts as that person's: on a board where agent tickets are proposals it is no longer a proposal nobody could accept.
- The chat, the ticket panel and Needs you open one at a time instead of on top of each other.
- Done cards no longer draw a second box around themselves, and the Move to button no longer covers the title.

## v0.1.0 (2026-10-11)

First public release. One ticket = one JSON file in `<project>/tickets/`, committed with the code.

### Board UI
- Board, dependency graph, Docs view (what agents read) and Map view (architecture notes as a diagram).
- Cards show blockers, parents with progress, live claims with heartbeat age; Done column limited to recent tickets.
- Needs you: one badge and panel for agents' questions, work in review, proposals and stuck tickets, answered inline across boards.
- Several boards per server, filters, search (`/regex/`), bulk edit, priority shortcuts, light/dark, phone layout.

### Agents & MCP
- Lease-based claims: `claim_next` per agent profile, heartbeats, expiry back to todo, file-lock safe across processes.
- `touches` overlap keeps two workers off the same files; `work_plan` groups ready tickets per profile.
- `complete` with summary, files, refs and handoff for dependents; optional review gate; `ask_human` / `answer` / `reject`.
- Worker protocol (`WORK_LOOP.md`) served as an MCP prompt and resource; ticket context bundle with trusted/untrusted split.
- Optional board schema and proposal gate for agent-created tickets; architecture notes editable by agents.
- MCP over stdio or one shared HTTP server.

### CLI & API
- `python -m unblockd.cli` for every operation; `UNBLOCKD_URL` points it at a remote server.
- REST API with ETag, `If-Match` revision checks, activity log, webhook notifications.
- Chat that asks Claude about the boards: experimental, not verified against a live API key.
- GitHub PR sync for tickets in review: experimental, not verified against the live GitHub API.

### Security
- Optional shared token (Bearer or cookie); the server refuses a non-loopback bind without one unless `UNBLOCKD_ALLOW_OPEN=1`.
- CSRF checks on writes (JSON content type, Origin match); file reads stay inside the project.

### Deploy
- Image `ghcr.io/omri2003/unblockd`, runs non-root (OpenShift random UID), `/healthz` probe.
- `docker compose up` serves the board and MCP; stdlib-only Python 3.10+ (the `mcp` package only for the MCP server).
