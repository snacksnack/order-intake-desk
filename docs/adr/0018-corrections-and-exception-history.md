# 18. Corrections, exception history and approval readiness

Status: Accepted (RC1-746, 2026-12-09; PR #21 merged bd4b7ec).

## Context
PRD 6.2, 9, 13.1, AP-01, AP-04, AT-09 and AT-17: a reviewer clears a blocker by recording an evidenced correction. That
correction becomes a new immutable revision, which is validated again. The same blocker on the next revision shows
as resolved, reopened or still open. Approval waits for the validation of the current revision. A stale write gets
409 with the current revision and a field-level diff.

What the code showed before building:
- Only two blockers could be corrected, both through `revisions.select()` with no endpoint: CUSTOMER_UNRESOLVED (choose
  a customer) and AMBIGUOUS_PRODUCT (choose a product, which also clears UNKNOWN_UNIT when the product defines the unit).
  ADDRESS_UNRESOLVED cleared only if the ship-to text matched after a customer choice.
- No PO, ship-to, date, quantity, unit or amount could be corrected, and the authoritative price could not be accepted.
- A product the resolver matched automatically could not be changed (ALREADY_RESOLVED).
- The 409 carried only the current number, and none on the unique-violation path.
- The case view did not show a pending validation or any exception history.
- A nonzero charge's exception key had no charge index, so two charges collapsed into one listed exception. The
  report still blocked.

The design was agreed on RC1-746 on 2026-12-09, with Reid's changes. Originals, locators and CORS were split into
RC1-762 (blocks RC1-760, not RC1-747). Adding missing lines and removing hallucinated lines is RC1-763 (blocks the
demo, RC1-757). Identity decisions stay in RC1-761.

## Decision
1. **Three layers stay distinct.** A revision payload keeps the extracted draft unchanged. Corrections are stored
   beside it, never merged into it. Two views are derived from it (`harbor/draft_views.py`):
   - the *source view*: the extracted draft plus **transcription** corrections ("the document says 12; extraction read
     17"). Document arithmetic is checked here;
   - the *effective view*: the source view plus **instruction** corrections ("the customer confirmed 12 by phone"). The
     order, resolution, identity and every other check use this one.

   Each corrected field records its basis, revision, actor, reason, evidence and the prior value with its source
   (`extraction`, `transcription@rN` or `instruction@rN`). Actor and revision are set by the server, never the client.
2. **Correction kinds** (`POST /api/cases/{id}/revisions {revision, corrections: [...]}`):
   - `select_customer {customer_id}`;
   - `select_address {address_id}`, which must be one of the chosen customer's approved addresses;
   - `select_product {line, sku, override?}`. Without `override`, the SKU must be one of the line's candidates (AT-08).
     With `override: true`, the reviewer can choose any active catalog SKU, including on an automatically matched line.
     A discontinued SKU is always refused: replacing one needs a revised customer request;
   - `set_field {basis, field, line?, value}`. Header fields are `po_number`, `requested_date` (ISO date only) and
     `stated_subtotal`. Line fields are `quantity`, `unit` and `amount`. `amount` and `stated_subtotal` are document
     values: a transcription correction fixes a misreading, and an instruction correction records an amount the
     customer confirmed;
   - `accept_authoritative_price {line, sku, price, price_unit, currency}`.
3. **Evidence.**
   - A **transcription** needs at least one source quote `{artifact, segment, quote}`. `artifact` is the original's
     SHA-256, so a reference stays unambiguous once follow-up artifacts arrive. The quote must appear in that segment
     of that artifact's stored parse, and the corrected value must appear in the quotes. This is the same check
     extraction evidence passes.
   - An **instruction**, a selection or a price acceptance needs at least one evidence item: a checked quote, or a
     reviewer note `{note}` recording the clarification. The server attributes the note to the actor and the revision.
   - Every correction needs a reason.
4. **Dependencies.**
   - Changing the customer drops every choice that depends on it: product selections, the address, price
     acceptances and unit instructions.
   - Changing a product drops that line's unit instructions and price acceptance.
   - Transcriptions and other instructions are facts about the document or the request, so they stay.
   - Resolution, validation and identity are recomputed from the payload on every revision.
5. **Price acceptance is bound and checked.**
   - An acceptance is bound to the customer, SKU, currency, price unit and exact unit price. The server takes those
     values from the latest report on the current revision, which must flag that line's price (PRICE_MISMATCH,
     unreadable quote, or a price SOURCE_CONFLICT). What the client sends must equal them, or the request is refused
     (422 ACCEPTANCE_MISMATCH, with the server's values). The client's price fields are never authority.
   - Validation passes an accepted line only while live facts still equal the bound price. Otherwise the line fails
     PRICE_MISMATCH again, naming both prices.
   - A quote is read in the unit the document wrote it in, never the unit an instruction changed it to.
   - **Acceptances are material terms (`terms-2`, review round).** Identity compares each line's accepted binding
     (customer, SKU, currency, price unit, canonical price) and the quote's own unit. Two cases that differ only in
     the price they accepted are a possible amendment, never a repeat. `terms-1` missed both: acceptances sat outside
     the effective draft, and the quote's unit was taken from the order unit.
6. **Arithmetic boundary (`validate-1.1`).**
   - Document arithmetic (TOTAL_MISMATCH) runs on the source view.
   - An existing arithmetic error stays blocking until an instruction correction addresses that specific amount or
     subtotal. "2 x $10 = $30" is not cleared by an unrelated quantity change.
   - When the error is addressed, the original failure stays in the report as a warning, with what superseded it.
     The confirmed amount is then checked against the effective order's amount, and a mismatch blocks.
   - When a later instruction or a price acceptance makes a correct stated amount or subtotal obsolete, that is a
     warning, never a block.
   - The charge index now appears in the charge exception's key.
   - **An address selection settles conflicting ship-to evidence (review round).** With a valid address of the
     customer selected, header.ship_to passes. The conflicting values and the selection are recorded on the check,
     with a `header.ship_to_selected` warning. The earlier SOURCE_CONFLICT is resolved in history, not erased.
     Identity treats the ship-to as `selected`, which is not a gap. Other contradictory fields are settled by
     `set_field`, and a contradictory quote by a price acceptance.
7. **Atomic batches.**
   - A request applies its corrections in dependency order: customer, address, product, transcription, instruction,
     acceptance.
   - Two corrections of the same target in one batch are refused (422 CONFLICTING_CORRECTIONS). So is an acceptance
     next to a product or customer change, because the report it is checked against no longer applies.
   - A correction that changes nothing is refused (422 NO_CHANGE).
   - The whole batch is one transaction and one revision: it succeeds or fails as a unit.
8. **Stable line IDs.** A line's ID is the number it had in extraction order. Lines are never renumbered. Resolution,
   validation, identity, corrections, diffs and history all address lines by ID. RC1-763 adds new IDs and retires
   removed ones without reuse.
9. **Writes, capability and 409.**
   - `revise()` is the single writer. It runs `assert_revisable` first (the case row `FOR NO KEY UPDATE`) and
     `_after_revision` last (identity, then a queued validation). `select()` is kept as a one-item wrapper.
   - The revision kind is `selection` when every item is a selection, otherwise `correction` (migration 0008).
   - The endpoint needs the new capability `case.correct`, which only reviewers hold. An approver-only identity cannot
     edit. An identity holding both roles can, which the PRD allows.
   - A stale write (or a lost race on `UNIQUE (case_id, number)`) answers 409 STALE_REVISION. The body carries the
     current revision (number, hash, kind, actor, time, reason), the revisions written since, and a field-level diff
     from the caller's revision to the current one. Revalidate returns the same body.
10. **Exception history** (migration 0008). `exception_events` is append-only and keyed by `exception_key`.
    - It is written in the transaction that stores a report, under the case row lock. A report on a revision that is
      no longer current is stored but writes no history.
    - Events:
      - `opened`: the first time a key blocks;
      - `reopened`: a key that was resolved or superseded blocks again. A key already open writes nothing;
      - `resolved`: the same check ran and passed;
      - `superseded`: the check now gives another key (its scope changed), cannot run because an earlier check failed,
        its line is gone, or it was addressed and kept as a warning.
    - Every event records its *trigger*: `revision`, a new revision since the last recorded report, or `revalidation`,
      the same revision with new facts.
    - It also records a *cause*, judged from the rule's own inputs and the facts it reads (review round). "Something
      on this line changed" is not enough: the price rule reads the customer, the line's product, quote, quote unit
      and acceptance, but not its quantity.
      - `correction`: a revision changed the rule's inputs and the facts did not change. The revision's actor and
        reason are recorded.
      - `facts`: only the facts it read changed, such as an ERP price or stock move. No actor is recorded.
      - `mixed`: both changed. The revision and the facts before and after are recorded, so neither is blamed alone.
      - `uncertain`: a fact-reading rule changed with neither change visible.
      - `dependency`: another rule changed because an upstream check did.

      Each event keeps `why`: the input paths that changed and, when the facts moved, their values before and after.
    - `exception_history_runs` records which report each history step compared with.
    - Identity blockers keep their own history in `case_links` and `case_link_decisions` (append-only, naming both
      revisions; decisions are RC1-761's). The case view merges both into one blocker list marked
      `source: validation | identity`.
    - History never decides approval. The report does.
11. **Approval readiness** (`harbor/readiness.py`). RC1-747 calls it in its approval transaction. It locks the case row
    `FOR NO KEY UPDATE`, then the identity keys (`identity.blockers(lock=True)`), and only then reads the jobs, the
    report and `clock_timestamp()`, so a wait for a lock cannot make the freshness check stale. It refuses, in order:
    1. a case that is not `draft_ready`;
    2. a revision that is not current;
    3. VALIDATION_PENDING: a validate job for the current revision is queued or running, or that revision has no
       report;
    4. a latest report that is incomplete, not approvable, or under another ruleset;
    5. facts observed more than 300 s before the database clock;
    6. identity blockers.

    A pending revalidation refuses approval even when an approvable report exists. Revalidate takes the same row
    lock, so a job cannot slip in between. The case view shows the unlocked reading as `approval` and `revalidating`.
    RC1-747 must still enforce the approver capability and the submission-intent invariants itself.

## Measured, no model spend
- **Unchanged under `validate-1.1`**, as expected and not as evidence for the new paths: the canonical measurement
  in `tests/test_validation.py` (372/372 line values, 21/21 exceptions, 36/36 outcomes) and the identity measurement
  in `tests/test_identity.py` (under `terms-2`). Every key without a charge index is byte-identical to `validate-1.0` (tested).
- **`tests/test_corrections.py` (pure):**
  - *Layers:* the extracted draft is never rewritten. The source view shows transcriptions and the effective view
    shows instructions, each with its prior value and source.
  - *Refusals:* 14 malformed shapes are refused. So are 5 kinds of conflicting batch.
  - *Order and dependencies:* a batch runs in dependency order. A customer change drops the product picks, the
    address, the acceptances and the unit instructions, and keeps the transcriptions and other instructions. A product
    change drops only that line's unit instruction and acceptance.
  - *Selections:* an override is allowed to any active SKU and never to a discontinued one. An address must be the
    customer's.
  - *Arithmetic:* "2 x $54.00 = $110.00" stays blocking after a quantity change on either line. A quoted
    transcription clears it. A confirmed amount supersedes it, keeps it as a warning, and blocks if it does not equal
    the order. A correct amount made obsolete is a warning. A subtotal error needs its own correction.
  - *Price acceptance:* it is refused unless sku, price, unit and currency equal the server's. It passes only while
    live facts equal the bound price. A quote is read in the unit the document wrote.
  - *Diff:* it names the changed paths and their sources.
- **`tests/integration/test_corrections.py` (Postgres and S3):**
  - *Correction to report:* correction, then revision, then report, ending in a report that allows approval.
    Transcription evidence is checked against the stored parse of this case's own original: wrong value, wrong segment
    and another artifact are refused.
  - *Atomicity:* a batch with one bad item writes no revision and no job. Approver-only and viewer get 403, and
    reviewer+approver gets 201.
  - *The 409:* it carries the current revision, the revisions since, and a diff attributed to the revision and actor
    that made each change. Revalidate returns the same body.
  - *Concurrency:* 6 concurrent writers give 1 revision, 5 conflicts naming the winner, and one validation job.
  - *History:* opened, resolved by a correction (with actor), resolved by acceptance, then reopened by an ERP price
    move with cause `facts` and no actor. A blocker that stays open writes no second opening. A correction on line 1
    while the ERP moves line 2's price is not blamed for it. A report on a superseded revision writes no history.
    History is append-only.
  - *Readiness:*
    - refused while a revalidation is pending, even with an approvable report;
    - refused for a stale revision, for 400 s old facts, and for an identity blocker (a later amendment);
    - a correction waits for an approval transaction holding the locks;
    - with facts 296 s old and a 6 s wait on the case row, freshness is judged after the lock (refused);
    - a frozen case takes no correction.
- **Review round on PR #21:** 8 regressions, each failing on f9649d9 and passing now.
  - *Accepted prices (pure):* accepting $54 versus $55 is provable and not a repeat. $54 versus $54.0000 is a
    repeat. "3 box @ $9.60" versus "3 pen @ $9.60" changed to box is not a repeat.
  - *Accepted prices (through identity reconciliation):* a later case of the same PO accepting $55 stays a
    `possible_amendment`, with the comparison provable and differing only in `lines`. Accepting $54 becomes a
    `repeat_content`.
  - *Ship-to conflict:* a contradictory ship-to blocks until an address is selected, then passes, keeping a warning.
    In history it is opened (first validation), then resolved by correction.
  - *Same-line quantity change during a price move:* the price reopens with cause `facts` and no actor.
  - *Acceptance during a price move to the quote:* the price resolves with cause `mixed`, naming revision 3 and
    the price before and after.
- **Mutation checks:** reading `now()` instead of `clock_timestamp()` fails the freshness test. Attributing every
  change to the last revision fails the "not blamed" test.

## Consequences
- `terms-2` changes link comparisons. Links already stored keep the version they record.
- `validate-1.1` changes reports: the arithmetic boundary, price acceptance and charge keys. RC1-747 refuses reports
  under another ruleset, so existing local reports must be revalidated.
- The corpus has no corrections, so the canonical scores (372/372, 21/21, 36/36) and the identity measurement must stay
  the same. That shows nothing new broke. It does not show that the new paths work: the correction, history and
  concurrency tests do.
- Until RC1-763, a case that needs a line added or removed stays blocked or is rejected.
- Until RC1-756 stores follow-up artifacts, a clarification is a reviewer note. Notes are labeled as notes and never
  presented as quoted source.
