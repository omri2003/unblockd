# Writing tickets and finish summaries

The owner reads tickets and finish summaries to decide: approve, ask for changes, or move on. Write for that person first,
then for the next agent. DOCS-26 (owner, 2026-11-23: a dense summary "feels confusing even though it has important information").
For docs agents load every session, see docs/writing-for-agents.md.

## A ticket

1. **Problem**: one sentence a person understands without the code. "Approving a ticket moves it to Done even when its PR is not merged."
2. **Why it matters**: what goes wrong for whom.
3. **Details**: what was found, where, ideas for the fix. Paths and names go here.

`done_when` = short checks a person can tick (each <= 200 chars). Background stays in the body.

## A finish summary: three parts, in this order

Pass it as `complete(summary=...)`, short lines, a blank line between parts:

1. **What changed for you**: 1-3 plain sentences, as if telling the owner. No function, file or field names.
2. **How to see it**: where to click, or what to run. One line each.
3. **Technical**: cause -> fix -> tests, then `NOT verified: ...` (what you did not check, never left out).

Work someone checks by eye also gets before / after image pairs (`complete(evidence=...)`, see the work loop): say in part 1 what a
person saw before and sees now.

## Example: AI-72's summary, both ways

Before (one block, written for agents):

> Cause: UI work was reviewed through hand-built HTML pages; complete() had only a flat images list. Fix: complete(evidence=[{before?,
> after, caption}]) stores pairs in result.evidence with full stored image names; shape checked first, every reference resolved under
> the lock ... Front doors: MCP (inline upload before_data / after_data), CLI complete --pair ... Tests: tests/test_evidence_pairs.py (6) ...

After:

> What changed for you:
> A worker that finishes UI work now hands in before / after screenshot pairs, each with a one-line caption, instead of building an
> HTML page. A pair that names a missing picture is refused before anything changes.
>
> How to see it:
> Run `python -m unblockd.cli complete ID --agent A --summary ... --pair before.png after.png "what to look at"`; the ticket's result
> lists the pairs (the drawer shows them since UI-98).
>
> Technical:
> Cause: review went through hand-built pages; complete() had only a flat images list. Fix: complete(evidence=[{before?, after,
> caption}]) -> result.evidence with full image names, checked before the claim is touched; MCP before_data / after_data, CLI --pair,
> REST + Remote. Tests: tests/test_evidence_pairs.py (6); full suite.
> NOT verified: a real MCP client.
