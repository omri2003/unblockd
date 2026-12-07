# Whole-app design audit

Use this when you look at the entire UI, not one change: before a release, after a run of UI work, or when something "looks off". For one change, SKILL.md section 6 is the checklist. This file adds the screens to walk and the checks that only show up when you compare screens.

## 1. Run the machine pass first

1. Start a server on a big board (real tickets, not only example/): `UNBLOCKD_ROOT=<folder> PORT=8822 python -m unblockd.web`.
2. `AUDIT_URL=http://localhost:8822/?board=<id> NODE_PATH=$(npm root -g) node tests/ui_audit.mjs` (`PW_CHANNEL=msedge` on Windows).
3. It walks every screen below at 1400 and 390 px, light and dark, and lists: controls side by side with different heights, a typeable box flat next to a raised one, placeholders cut off, page errors. Each finding names the screen it shows on first.
4. Fix or ticket each finding, then do the eye pass. The script measures; it cannot judge.

## 2. Screens to walk

Each at 1400 px and 390 px, light and dark, comfortable and compact:

- Header bar: board switcher, search, Filters, Next up, New ticket, Agents, Settings, More (phone).
- Board: columns, List layout (`l`), empty board, filters hiding everything, 50+ tickets, a 130-character title.
- Filters panel, active filter pills.
- Bulk bar (Ctrl+click two cards), with a dropdown open.
- Quick add in To do.
- Drawer: todo, doing (claimed), review, done with an open PR, a ticket waiting on a question.
- Edit form and New ticket form, with the More fold open.
- Needs you panel: empty, one of each kind.
- Chat, command palette (`Ctrl+K`), `?` sheet, Settings menu, toasts with Undo.
- Graph, Docs, Map (and its add-component form), Roadmap.
- Errors: unknown board, server gone, a refused save.

## 3. Checks across screens

Consistency (what one change never shows):
- [ ] Controls in one row share one height and one look (SKILL.md "Same row, same control").
- [ ] The same kind of control looks the same on every screen: every dropdown is a `.ddb`, every typeable box next to one is raised like it, every segmented control is a grey track with a pill.
- [ ] Buttons: one primary (filled) per area at most; the rest ghost. Same label for the same action everywhere (Close, not Cancel in one place and Dismiss in another).
- [ ] Spacing comes from the same few gaps (4, 8, 10, 16 px); radii only `--r` and `--rc`; shadows only `--sh1`-`--sh3`.
- [ ] Type: body, `.8rem` muted hints, mono only for IDs and paths.
- [ ] Colour: status and priority colours mean the same on cards, list, drawer, filters, bulk bar, Roadmap; each also has a word or shape.
- [ ] Icons: one style (stroke width, size) across header, cards and drawer.

Text:
- [ ] No placeholder or label cut off at 390 px; long words wrap, not overflow.
- [ ] Empty, loading and error states each say what happened and what to do next.
- [ ] No internal names (`effective_status`, `pending`) on screen.

Fit:
- [ ] `scrollWidth === innerWidth` at 390 px on every screen.
- [ ] Touch targets about 44 px on a touch screen (`pointer: coarse`).
- [ ] Nothing floats over something it hides (drawer over header buttons, a list under the bulk bar).

Motion and focus:
- [ ] Focus ring visible on every control; Tab order follows the screen; Esc closes the top layer only.
- [ ] Reduced motion: nothing slides or fades.

## 4. Report

One line per finding, as in SKILL.md section 8, grouped by screen. File each as a ticket (prefix UI) unless it is fixed in the same pass. Say what was not checked (real touch device, screen reader, 200% zoom, Firefox, Safari).
