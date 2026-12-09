# 17. Repeat deliveries, business identity and amendments

Status: Accepted (RC1-745, 2026-12-09; PR #19 merged c935d1d).

## Context
PRD IN-07, AP-05, section 5.4 and AT-14/15: the same order can arrive more than once, a customer can change an order
it already sent, and two customers can use the same PO number. A repeat must never become a second order, a change
must be reviewed explicitly, and a case that approval has committed cannot be revised.

What the code showed before building: identical bytes under a new Idempotency-Key made a new case, a new extract job
and a full model spend. A normalized PO was computed nowhere. DG-04's second message is a quoted "Re:" resend, so its
bytes differ while its order is the same (canonical: 2 deliveries, 1 logical order). PDF and pasted intake carry no
sender, so the dental cases have no customer until a reviewer selects one. No dev fixture has an amendment, a PO shared
by two customers or a normalization collision.

The design was agreed on RC1-745 on 2026-12-09, with Reid's revisions: compare all material terms, never link without a
resolved customer, a locking protocol shared with approval, links that name the revisions they compared, submitted
orders kept apart, and `rejected` not revisable. Reviewer decisions on the blockers were split into RC1-761.

## Decision
1. **Artifact identity at intake.** `artifact_identities (scope, sha256) -> case` is the arbiter: the intake transaction
   claims it, and a concurrent upload of the same bytes under another key waits on the unique key and becomes a
   repeat. A repeat writes a `deliveries` row (`repeat_artifact`) and an idempotency record. It creates no case and no
   job, and makes no model call. It answers 200 with the logical case and `repeat_of`, the case that first received
   the bytes. The idempotency record keeps the answer it gave, so replaying the key that created a case later found to
   be a repeat still returns that case. `intake_requests.case_id` is no longer unique. Lookups are scoped, so another
   distributor's case is never revealed.
2. **PO normalization, `po-norm-1`.** Trim, NFKC, case-fold, one space per run of internal whitespace. Punctuation and
   leading zeros are kept. The original is stored next to the normalized value and the rule version.
3. **Business identity is (scope, resolved customer, normalized PO), computed on every revision.** It is computed in
   the transaction that writes the revision (`create_first`, `select`, and through the shared `_after_revision`
   helper RC1-746's corrections). There is no identity without a resolved or selected customer and a PO that is
   plainly present, so a PO alone never links cases. `case_identities` holds the current state: role `none`,
   `logical`, `linked` or `repeat`. A unique partial index allows one logical case per identity.
4. **A later case with the same identity is compared with the logical case's current revision** (`terms-1`), and an
   append-only `case_links` row records the result together with both revision ids:
   - *PO collision first.* Different original strings that normalize the same are `po_collision`
     (PO_MISSING_OR_COLLISION), even when the content is equal.
   - *Proven repeat.* Every material term is equal and both sides are verified: customer, PO as written, resolved
     ship-to, requested date, stated subtotal, currency, each charge, and per line the SKU, order unit, quantity,
     quoted price (a canonical decimal with currency and unit) and stated amount. Each source field carries its state,
     so `missing` is not `present`. Lines and charges are multisets. Any unresolved customer, ship-to, line or unit,
     and any field that is ambiguous, contradictory, unreadable, unverified or unparseable, is a gap, and with a gap
     nothing is a proven repeat. The wording and evidence are kept in the link for the reviewer and never compared.
     A proven repeat closes the later case as `linked_repeat`. It queues no validation, and its deliveries show on the
     logical case.
   - *Otherwise* it is `possible_amendment` (POSSIBLE_AMENDMENT), or `external_amendment` when the logical case is
     submitted. Neither touches the logical case: not its status, revisions or receipt.
5. **The locking protocol, shared with approval (RC1-747).** Lock your own case row `FOR NO KEY UPDATE`. Then take the
   advisory lock of every identity key you read or change, in sorted order. Only then touch `case_identities`, and
   never lock another case's row. `FOR NO KEY UPDATE` and not `FOR UPDATE`: inserting a link runs foreign-key checks
   that take `KEY SHARE` on the other case's row, and with `FOR UPDATE` the customer-correction race deadlocked.
   Approval calls `identity.blockers(conn, case, lock=True)` under its row lock, so approval and link creation
   serialize on the key: whichever goes first, the other sees its result.
6. **Blockers outside the report.** A validation report stays a pure function of one revision (ADR 0015).
   `identity.blockers` returns PRD-coded blockers with stable `exception_key`s, shown in the case view under
   `identity`:
   - a case with no identity;
   - a linked or repeat case, which can never be approved itself;
   - for a logical case, each open linked case whose latest link is a blocking kind with no decision.

   A decision (`case_link_decisions`, written by RC1-761) has a composite foreign key to the link and its two
   revisions, so a decision on an older comparison cannot settle a newer one. `RULESET_VERSION` stays `validate-1.0`.
7. **Identity changes.** When the logical case leaves its identity (a customer correction, or a PO that is no longer
   established), the earliest open linked case takes it over (`released` link), and the remaining linked cases are
   compared with the new owner. When the logical case gets a new revision, its open linked cases are compared again.
   Their case rows are not touched, so one that is now equal stays linked and blocked until RC1-761 closes it. Repeat
   cases stay attached to their logical case.
8. **The freeze (AP-05).** Migration 0007 adds the states `approved`, `submitting`, `outcome_unknown`, `submitted`,
   `rejected`, `submission_rejected` and `linked_repeat`. Transitions into the first six belong to RC1-747/748.
   `assert_revisable` runs first in every revision writer:
   - `draft_ready` is the only state that takes a revision;
   - `approved`, `submitting` and `outcome_unknown` answer 409 CASE_FROZEN. The freeze starts when approval commits
     the intent, before a job is queued;
   - `submitted` answers 422 EXTERNAL_AMENDMENT_REQUIRED;
   - `rejected` answers 409 CASE_REJECTED, `submission_rejected` answers 409 REOPEN_REQUIRES_PROOF (AP-05 proof that
     the earlier attempt cannot create an order), and `linked_repeat` answers 409 CASE_IS_REPEAT.

## Measured, no model spend
- `tests/test_identity.py` replays the 36 frozen Haiku 5.5 (effort medium) dev extractions, taking every pair that
  claims the same identity. There are no cross-case pairs, because every dev case has its own PO.
  - **DG-04:** all 9 message-1/message-2 pairs (15 of 15 DG-04 pairs) are proven repeats.
  - **LF-01 and LF-03:** 4 of 6 pairs differ only in the currency *state*. The extractor reads a bare "$" as
    present in some runs and missing in others, so a re-extracted resend of those PDFs would go to amendment review.
    That is the safe direction, and an identical upload never re-extracts.
  - **DG-02, SD-02 and SD-04:** 9 pairs are unprovable by design (an ambiguous product, a contradictory ship-to, a
    discontinued item).
  - DG-01 has no PO and claims no identity.
- Synthetic changes to DG-04 are all not repeats: freight (even $0.00), currency, stated subtotal, quantity, quoted
  price, stated amount, requested date, an extra line. Reordered lines and "$31.35" versus "31.350" are the same.
- `tests/integration/test_identity.py` (Postgres):
  - **Repeats:** a same-content resend becomes `linked_repeat` with two deliveries on the logical case, no
    validation, and its extraction still readable. Identical bytes of a repeat case resolve to its logical case, and
    the original key still replays. 8 concurrent uploads of the same bytes under different keys give one case, one
    201 and eight deliveries.
  - **Amendments and collisions:** a changed quantity or a new freight charge is a possible amendment that blocks
    both cases. A PO written in different letter case is a collision even with equal content. AT-15: the same PO for two
    customers gives two logical cases. A PO alone never links: once the customer is selected, the amendment appears.
    A decision on an old comparison is refused by the foreign key or does not clear a newer one.
  - **Frozen and submitted:** a change after approved, outcome_unknown or submitted leaves the logical case
    untouched. The freeze refuses revisions in every new state.
  - **Races:** an amendment waits for an approval in flight and records it as frozen. An approval waits for a link in
    flight and refuses. Customer corrections in both orders and 5 free races leave one logical case per identity. Two
    workers finishing the same PO at once give one logical case and one repeat.
- `tests/test_validation.py`, the canonical measurement (372/372, 21/21, 36/36), is unchanged and green.

## Consequences
- The currency-state finding is the cost of including field states, as asked: same-document re-extractions can differ
  only in how the model reads "$". If it becomes noisy with .eml resends (RC1-755), the fix is a rule that a stated
  "$" and a missing currency mean the same for USD-only v1, made as `terms-2`. Equality must not be loosened silently.
- Existing cases have no `case_identities` row until their next revision. Their approval is blocked as "no identity"
  until then, which is safe and affects local data only.
- A rejected logical case keeps its PO until RC1-747's reject transition releases it. That transition must call the
  identity code under the same protocol.
- Multi-artifact cases (.eml with attachments, RC1-755) need a decision on which artifacts register an artifact
  identity. Today a case has one artifact.
- Until RC1-761 exists, an identity blocker clears only when a new revision changes the comparison.
- A test or demo that pastes identical text twice now gets one case: the integration helpers add a reference line.
