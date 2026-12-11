# 27. Adding and removing lines

Status: Accepted (RC1-763, 2026-12-10, after implementation review of PR #38).

## Context
PRD section 9 (TOTAL_MISMATCH from omitted lines) and AP-01. ADR 0018 made field corrections evidenced revisions, but a
reviewer could not add a line the extractor dropped or remove one the document does not contain. Until now, such a
case stayed blocked or was rejected.

What the code showed before building:
- Line IDs were the extraction position, and nothing could create or retire one.
- Validation and identity both read `source_lines[i]` for every effective line. That only worked while the two views
  had the same lines, and it raised KeyError otherwise.
- Document arithmetic was built inside the effective-line loop. A line removed from the order only would have
  dropped out of the document's own arithmetic.
- Nothing dropped a removed line's selections, acceptances or corrections. A product selection left on a missing line
  made `resolve()` refuse every later revision.
- Exception history closed keys on a missing line as `line_gone`, with no attribution.
- The 409 diff would have shown a removal as about seven fields going to null.
- The review screen walks `draft.lines`. After this change it would hide added lines and show removed lines as
  active.
- No frozen dev run drops or invents a line (372/372 line values), so real data never exercises these paths.

Reid approved the design on 2026-12-10, with these decisions and adjustments:
1. Both TOTAL_MISMATCH paths are right. A transcription add repairs the source view and clears only arithmetic that
   now reconciles. An instruction add changes the effective order. Confirming the subtotal never clears an
   unrelated line-arithmetic failure.
2. A removed line comes back only under a new ID. There is no `restore_line`. Restoring what the document says is a
   transcription add; restoring only what was ordered is an instruction add.
3. The ruleset moves to `validate-1.2`. Existing reports must be revalidated before approval.
4. A separate screen story is required, and it blocks deploying line editing to reviewers, not just the demo. A
   writable API must not run beside a screen that hides added lines or shows removed ones as active.
5. Shared segments and evidence that fails to verify are diagnostics, never proof. A transcription removal needs the
   reviewer's explicit finding and reason, and keeps the checked source evidence and any `duplicate_of`.
6. The optional SKU on an add uses the `select_product` structure (`override`) with exactly its rules. It is stored
   as a dependent selection, separate from the immutable add. A line added with a SKU only becomes unresolved when
   that selection is dropped; it never keeps a hidden product binding.
7. An instruction add does not take a quote or an amount. They are refused explicitly, never ignored. The price stays
   server-bound, and an amount the customer confirms is a separate correction, checked against the effective order.
8. Provenance and attribution hold throughout: an added field's evidence keeps its RC1-762 parse record, a removal
   records the parse and evidence it examined, and history tells a transcription repair from an instruction change.
9. The measurement compares business values and outcomes. IDs, evidence and history are asserted separately.

## Decision
1. **Two new correction kinds** on `POST /api/cases/{id}/revisions`, applied in the same atomic batch as ADR 0018's.
   The batch order is customer, address, add, remove, product, transcription, instruction, acceptance.

   `add_line {basis, fields, product?, reason, evidence}`
   - `fields` is a subset of `item_code`, `description`, `quantity`, `unit`, `unit_price`, `amount`. `quantity` is
     required.
   - A transcription states the item as the document does: `item_code` or `description` is required.
   - An instruction takes `item_code`, `description`, `quantity` and `unit` only. A `unit_price` or `amount` is 422
     FIELD_NOT_SUPPORTED, naming the fields. It needs `item_code`, `description` or `product`.
   - `product {sku, override?}` applies the `select_product` rules exactly: ALREADY_RESOLVED, NOT_A_CANDIDATE,
     DISCONTINUED, UNKNOWN_SKU.

   `remove_line {basis, line, finding?, reason, evidence}`
   - A transcription needs `finding {kind: not_in_document | duplicate | not_an_item, duplicate_of?}`.
     `duplicate_of` is required for `duplicate` and refused otherwise, and it must name another line the document
     states.
   - An instruction takes no finding. Its evidence records the customer's request.

   The 201 answer adds `added_lines: [{position, line}]`, the IDs this revision assigned. **This is an additive API
   contract change.** `revision.line_edits` appears in the case view, always present and empty when unused.
2. **Storage: one new payload key, `line_edits`, written only when non-empty**, so a payload without line edits
   hashes exactly as before.
   - Each entry is `{op, basis, line, revision, actor, reason, evidence}`.
   - An add also carries `fields`: each stated field is shaped like an extracted one, and for a transcription it keeps
     only the quotes that contain its value.
   - A transcription removal also carries `finding` and `diagnostics`.
   - The extracted draft is never rewritten.
   - Removal is a **tombstone in the payload's line layer**. The line is absent from the derived view of its basis,
     and its record stays.
3. **Views** (`harbor/draft_views.py`). Line edits apply before field corrections of the same basis.
   - The source view is the draft, plus transcription line edits, plus transcription corrections.
   - The effective view is the source view, plus instruction line edits, plus instruction corrections.
   - A line the customer cancelled stays in the source view, because the document still states it. A line the
     customer added is in the effective view only.
4. **Stable IDs.** An added line takes 1 + the highest ID the case has ever used: extracted lines plus every entry
   of `line_edits`, removals included. IDs are given in request order.
   - A removed ID is never used again, and `submission` line refs (`L{id}`) stay unique.
   - An edit on a removed line is 422 LINE_REMOVED, naming the removal's revision, basis and actor. An ID the case
     never had is NO_SUCH_LINE.
   - An instruction-removed line can still take a transcription, or a later transcription removal.
5. **Evidence.**
   - A transcription add needs quotes from the case's own original (TRANSCRIPTION_NEEDS_OWN_SOURCE otherwise). Each
     quote must appear in its segment, and every stated value must appear in the quotes (EVIDENCE_NOT_VERIFIED).
   - A transcription removal needs the finding (REMOVAL_FINDING_REQUIRED) and an own-original quote of what the
     document says there (QUOTE_REQUIRED). The quote is checked against the stored parse.
   - Instructions take a note or a checked quote, including quotes from inherited sources.
   - Quotes record their parse (`source`: case, position, parser version), as in ADR 0025.
6. **Removal diagnostics, recorded and never decisive.** For a transcription removal the server records:
   - every piece of the line's own evidence, with the parse it was checked against and whether it verified
     (`line_evidence`: none, verified, unverified or partly_verified);
   - the other lines that cite the same segments (`shares_segments_with`).

   Two real lines can share a row, and a real line can carry a wrong citation, so neither finding removes anything.
7. **Dependencies.**
   - Removal always drops the line's product selections and acceptances.
   - A transcription removal also drops all of the line's corrections. An instruction removal drops only its
     instruction corrections and keeps the transcriptions, which feed document arithmetic.
   - A customer change drops product selections on added lines like any other. The add itself stays.
   - A removal sharing a batch with another change of that line is CONFLICTING_CORRECTIONS.
8. **Refusals (all new codes are 422).** LINE_EDITS_DISABLED, FIELD_NOT_SUPPORTED, REMOVAL_FINDING_REQUIRED,
   LINE_REMOVED, BASIS_MISMATCH (removing an instruction-added line as absent from the document), LAST_LINE (reject
   the case instead) and TOO_MANY_LINES (200).

   No new 409s. Freeze, rejection, stale revision and carry-forward conflicts are unchanged.
9. **Validation `validate-1.2`.**
   - The order iterates effective lines, and document arithmetic iterates source lines.
   - An instruction-added line has no document quote, so it is priced `derived`. Its flagged price has nothing to
     accept (NOTHING_TO_ACCEPT), and a confirmed amount on it is `line.confirmed_amount`, checked against the order.
   - A cancelled line's own `line.arithmetic` failure stays as a warning, `superseded_by` the removal. A cancelled
     line is read with the units its own text resolves to.
   - An added or cancelled line marks the stated subtotal obsolete (a warning). A transcription repair does not.
   - The subtotal rule is unchanged. An instruction add leaves TOTAL_MISMATCH blocking until a `stated_subtotal`
     instruction confirms the total, and that confirmation never clears another line's arithmetic.
   - Without line edits, reports are unchanged except for the version string. This was checked once against main's
     `validate-1.1`: 36/36 frozen-run reports were byte-identical apart from the version. It is not pinned, because
     the old code is gone. The canonical measurement still gives 372/372, 21/21 and 36/36.
10. **Identity.** `terms-2` is unchanged. An instruction-added line counts as having no document quote. Lines are a
    multiset of the effective order, so an added line changes the terms and a removed one stops counting. Unedited
    payloads keep their terms and hashes.
11. **Review view, diff and history.**
    - An added line gains `lines.N.status {state: added, basis, revision}`, and its fields show
      `transcription@rN` or `instruction@rN`. A removed line keeps only `lines.N.status {state: removed, ...}`.
      Extracted lines gain no path, so existing diffs are unchanged.
    - `diff()` gives one entry per added or removed line: path `lines.N`, field `line`, and a snapshot on each side
      (none before an add, only the status after a removal).
    - History treats a whole-line change as an input of every rule on that line and of the order rules. It names
      the change in `why.line_edits {line, change, basis, revision}`.
    - A key on a removed line is `superseded` with `how: line_removed`, plus the basis, revision, actor, reason and
      finding.
12. **Amendments and the freeze.**
    - An amendment may add or remove lines as instructions only. A transcription is AMENDMENT_TRANSCRIPTION, as in
      ADR 0024, and quotes from the later delivery are recorded as inherited.
    - Carry-forward copies the payload unchanged, line edits included.
    - Frozen, rejected and linked cases refuse line edits exactly as they refuse any revision.
13. **Off by default.**
    - `HARBOR_LINE_EDITS=1` enables the two kinds on corrections and amendments. Unset, they are refused with 422
      LINE_EDITS_DISABLED.
    - It stays unset in every deployment until the screen story ships. That story renders added and removed lines
      and blocks RC1-757.
    - No migration: the revision kind is `correction`, and history detail is jsonb.

## Measured, no model spend
- **Frozen runs** (`scripts/measure_line_edits.py`, pinned in `tests/test_line_edits.py`). Each of the 99 lines in
  the 36 frozen dev extractions was dropped, then duplicated, and each time repaired with a transcription line edit.
  - Business values and outcomes equal the undamaged run in 99/99 cases each way.
  - All 99 added IDs are fresh, and all 99 duplicates are flagged as sharing segments (a diagnostic only).
  - Validation alone notices a dropped line only where the document states a subtotal: 36 of 99, every one. The other
    63 are invisible without a reviewer reading the original.
  - It notices 48 of 99 duplicates.
- **Pure tests** (`tests/test_line_edits.py`, 44 tests):
  - the switch, both bases, and the evidence rules against a parse;
  - 14 malformed shapes, FIELD_NOT_SUPPORTED, product rules, and a product-only line becoming unresolved after a
    customer change;
  - IDs never reused, and unedited payloads unchanged;
  - dependent choices by basis, and arithmetic on both paths (the subtotal confirmation leaving an unrelated line
    failure blocking);
  - two real lines sharing a row, and a real line with a wrong citation;
  - LINE_REMOVED, BASIS_MISMATCH, LAST_LINE, TOO_MANY_LINES and batch conflicts;
  - identity (an added line changes the terms, a removed one stops counting) and whole-line diffs.
- **Integration tests** (`tests/integration/test_line_edits.py`, Postgres and S3, 8 tests):
  - A dropped row is restored by transcription. The quote is verified against the stored parse with `source`
    recorded, the subtotal is resolved in history with `why.line_edits`, `/evidence` resolves the new references as
    `recorded`, and the case is approved with line refs L1 to L3 under the sandbox contract.
  - The stored-parse refusals.
  - The setting off.
  - A cancelled line: the price blocker is superseded `line_removed` with its actor, a 409 shows one whole-line diff
    entry with `changed_by`, the ID is then LINE_REMOVED, and a re-add gets ID 4.
  - A hallucinated subtotal row removed with a finding and the parse examined.
  - The freeze.
  - An amendment add accepted as an instruction and refused as a transcription.
  - Six concurrent adds: one revision and five 409s that each carry the new line.
- **Contract:** the fixtures gain a line-edit case, the 201 with `added_lines`, the disabled 422 and the whole-line
  409. They regenerate deterministically. Typing them found that `Reason.evidence` can be a note; the type is
  corrected.

## Consequences
- Every existing report is under `validate-1.1`. Readiness refuses other rulesets, so open cases need revalidating
  before approval (local only: nothing is deployed).
- The 201 for a revision and the case view each gain a field. The screen ignores both until the screen story.
- Line editing stays switched off in every deployment until that screen story ships and blocks RC1-757.
- Validation can tell that a line is missing only when the document states a subtotal. That limit is measured above;
  only a reviewer reading the original closes it.
