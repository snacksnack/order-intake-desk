# 24. Deciding amendments, PO collisions and now-equal repeats

Status: Accepted (RC1-761, 2026-12-10, after implementation review of PR #32).

## Context
PRD IN-07 ("potential normalization collisions require review"), section 5.4 (a changed PO is a possible amendment; a
submitted order goes to an external amendment process), AP-05 and AT-14/15. RC1-745 (ADR 0017) detects these and
records an append-only `case_links` row naming the two revisions it compared, but nothing decided them:

- `case_link_decisions` existed (migration 0007) with a composite key to the link and its two revisions, but nothing
  wrote it, and its `decision` column had no allowed values.
- `_recompare_linked` left a secondary that became equal linked and blocked, "until RC1-761 closes it".
- `verify_evidence` checked quotes against the case's own originals only, while an amendment's evidence lives in the
  later delivery's original.
- `external_ref`, `submission_intents_one_open_per_po` and the 0012 same-reference trigger all key on the normalized
  PO, so two orders whose POs normalize the same for one customer cannot both be submitted.
- PRD section 7: hard blockers "cannot be dismissed into a valid state". Section 11 has no state for a closed
  secondary (`linked_repeat` is already an app extension, ADR 0017).

The design was agreed on RC1-761 on 2026-12-10. Reid's decisions: a rejected collision closes the secondary and asks
for a distinguishable PO, with no exact-PO identity and no change to submission uniqueness; a new `linked_closed`
state; an explicit `close_repeat`; the secondary's queued validations run and are inert; collision rulings bind the
case pair and the two PO strings; `client_request_id` replay. And these requirements: amendment values are
instructions supported by the secondary, never transcriptions of the logical case's original, now and in later
corrections; evidence inheritance is explicit, auditable and granted only by a committed apply; a confirmation's
replacement comparison is checked exactly by the database; decisions read the logical case's current status, not
only its current revision.

## Decision

### 1. The request and what each link kind takes
`POST /api/cases/{secondary}/links/{link_id}/decision {decision, revisions: {this, logical}, reason, evidence,
corrections, client_request_id}`, capability `case.decide` (reviewers). Only a person decides. The reason is 3-500
characters.

| link kind            | decisions                                                       |
|----------------------|-----------------------------------------------------------------|
| `possible_amendment` | apply_amendment, dismiss_amendment, refer_external (L submitted) |
| `external_amendment` | dismiss_amendment, refer_external (apply: EXTERNAL_AMENDMENT_REQUIRED) |
| `po_collision`       | confirm_same_po, reject_same_po (evidence required)              |
| `repeat_content`     | close_repeat                                                     |

- **apply_amendment**: a new `amendment` revision on the logical case L from an RC1-746 correction batch, then the
  secondary S closes.
- **dismiss_amendment**, **refer_external**, **reject_same_po**: S closes; L is not touched. Dismissal does not make
  anything valid: S becomes terminal and can never be approved, and L's blocker clears because no open case competes
  for the PO.
- **confirm_same_po**: S stays linked and is compared again (section 4).
- **close_repeat**: S, left equal by a later revision of L, becomes `linked_repeat` (the existing edge).

### 2. Stale and current
A decision is made on S's **latest** link, and names the two revision numbers that link compared. It is refused with
409 STALE_DECISION (with the current link) when the link is not the latest, when either case has a newer revision,
when the named numbers are not the link's, or when S is no longer an open linked case of L. A decided link is 409
LINK_DECIDED. The logical case's **current status** decides what is allowed, independently of its revision: an
approved or submitted L keeps its revision, so an old `possible_amendment` link still names current revisions, and
apply is refused by `revision_refusal` on L's status now (409 CASE_FROZEN, 422 EXTERNAL_AMENDMENT_REQUIRED, and
CARRY_FORWARD_REQUIRED for a reopened case). `refer_external` needs L submitted now. A confirmation classifies against
L's status at its own commit.

### 3. Amendment evidence: the source-versus-instruction boundary
A quote from S proves what S says. It does not correct the transcription of L's original. So:
- An amendment batch carries instructions and selections only (AMENDMENT_TRANSCRIPTION otherwise), and every item
  needs at least one quote from S's original (AMENDMENT_EVIDENCE_REQUIRED). Quotes may cite S or L; any other case's
  original is EVIDENCE_NOT_IN_CASE. An amendment that changes the customer or the PO is AMENDMENT_CHANGES_IDENTITY
  (a different order; it also keeps the identity-key locks sorted).
- `verify_evidence` now knows which sources are the case's **own**: a transcription quoting any other case's
  original is TRANSCRIPTION_NEEDS_OWN_SOURCE, for every correction, including those after an amendment made S's
  original citable. L's source view, where document arithmetic is checked, can only be changed by L's own document.

**Inheritance is explicit.** `case_inherited_sources` records, per applied amendment, each S artifact it quotes:
position, artifact hash, the exact parser version verified against, and the segments quoted, tied to the decision and
the amendment revision. The revision's `source_set.amendment_sources` carries the same provenance, and later
revisions copy their parent's `source_set`, so every historical revision names the sources it may cite. Only these
rows make S's original citable by L's later corrections (for an instruction or a selection), and they exist only if
an `apply_amendment` commits: a dismissal, referral, confirmation, rejected collision or rolled-back apply grants
nothing. The database binds each row to an apply decision, its amendment revision and S's artifact at that position.

### 4. Collisions
- **Confirm** writes a decision, then a replacement link (`confirms_decision_id`) comparing the same pair and the same
  two revisions by content. The ruling binds this pair and these two PO strings (looked up by `same_po_ruling`):
  while it holds, the spelling difference is not a change of content (the PO term compares as ruled the same; its
  state still counts; the link records the extracted terms and their hash unchanged, and the compared terms with
  their own hash as `this.compared`), and later revisions of the pair are compared by content instead of flagged again. A repeat ends
  `linked_repeat` / `repeat`; changed content is a new open `possible_amendment` (or `external_amendment` if L is
  submitted) that blocks until its own decision.
- **Reject** means "different POs". v1 cannot carry two orders whose POs normalize the same for one customer (the
  destination reference and the intent indexes key on the normalized PO), so S closes and the answer says to ask the
  customer for a PO that can be told apart and send it as a new intake. No exact-PO identity is introduced.
- **Not an alias.** Changing either string invalidates the ruling (a collision again). A third case with the same
  normalized PO is reviewed on its own; earlier rulings on that customer's normalized PO are shown in its link as
  `precedents` and never applied.

### 5. The closed secondary
New terminal status `linked_closed` (edge `draft_ready -> linked_closed`), identity role `closed`, still attached to
L (`logical_case_id`) for history. Nothing leaves it. `revision_refusal` answers 409 CASE_LINK_CLOSED, rejection
NOT_REJECTABLE, approval NOT_REVIEWABLE, and `blockers` is empty. `_promote` and `_recompare_linked` skip it. The
case view shows `identity.decision` on S (decision, actor, reason, revisions, the revision it was applied as) and
`identity.decided_secondaries` on L. Applying an amendment is not rejecting the customer's request, so `rejected` is
not reused.

S's queued validations are not cancelled: they read ERP facts only, and `exception_history.record` now returns
nothing for any closed case (`rejected`, `linked_closed`, `linked_repeat`), so their reports are inert evidence.

### 6. One transaction, and where the second case row goes
The lock order stays job, intent, case, identity. A decision takes no job or intent row. In the **case slot** it
locks both case rows `FOR NO KEY UPDATE` in ascending case-id order, then the identity key, then re-reads everything.
Writes: the decision row, then S's role and close (or the replacement link), then L's amendment revision with
`_after_revision` and the inherited sources. Closing S first keeps it out of L's recomparison.

Why this cannot deadlock:
1. Nothing waits for a case row while holding an identity key: every writer takes the key last, and
   `transition()` only re-locks a row it already holds.
2. Only decisions hold two case rows, and they take them in one global order. Ordering by id, not "logical first",
   because roles are read before the locks and can change under a promotion.
3. A single-case writer holding S or L next waits only for the identity key, which a decision has not taken yet.
   Job-first writers (the validate worker, rejection, the submit worker) hold rows a decision never waits for; the
   decision's insert of L's validate job is for a new revision id.
4. `FOR NO KEY UPDATE`, never `FOR UPDATE`, so foreign-key `KEY SHARE` checks from anyone's link or revision inserts
   never wait on a decision (ADR 0017's deadlock). The extraction worker's `FOR UPDATE` on a case runs only while it
   is `extracting`, which neither case of a decision can be.

Two transactions were rejected: a crash between them would leave S open beside an L that already carries its change.

### 7. Requests
An exact replay (same actor, request id and fingerprint `decide-1` over scope, case, link, the two revisions, decision,
reason, evidence and the normalized batch) returns the original result with 200. A concurrent retry waits on the case
rows, finds the first committed, and replays it. The same id with another body is REQUEST_ID_REUSED.

### 8. What the database enforces (migration 0014)
- `case_link_decisions`: allowed decisions, a person as actor, `UNIQUE (actor, client_request_id)`, a key binding
  `(link_id, case_id, logical_case_id)` to the link, append-only. A bind trigger, under the identity key's lock: the
  link is S's latest, its revisions are both heads, S is an open linked case of L in the decision's scope, and the
  decision is allowed for the link's kind and L's current status.
- A deferred constraint trigger checks at commit that the decision was carried out: a closing decision left S
  `linked_closed` / `closed` on L; an apply has its amendment revision and at least one inherited source;
  `close_repeat` left S `linked_repeat` / `repeat`; a confirmation has exactly one replacement link naming the same
  pair and the decided revisions, which is S's latest, recorded against L's status at commit, whose kind agrees with
  its own comparison (`repeat_content` exactly when it proved a repeat; `external_amendment` exactly when not a repeat
  and L is submitted), and S ends `linked_repeat` for a repeat, or open, linked and undecided for changed content. An
  arbitrary newer link does not satisfy it.
- `revisions`: kind `amendment` exactly when `link_decision_id` is set; the decision is an apply on this case and the
  revision's parent is the logical revision it compared.
- `cases`: `linked_closed`, entered only with a closing decision on the case's latest link and identity `closed`.
- `case_identities`: role `closed`; `(role IN (linked, repeat, closed)) = (logical_case_id IS NOT NULL)`.

## Measured, no model spend
Every case is made by a paste and the worker with a stubbed extraction. 41 tests in
`tests/integration/test_link_decisions.py`:
- **Apply and dismiss:** an applied amendment is revision 2 (`amendment`) on L, validated, with its quoted S segment
  recorded against the decision and revision; S is `linked_closed` and L's blocker clears; the next report feeds
  exception history as a `revision`. A dismissal leaves L unchanged; S's still-queued validation runs and writes a
  report with no history.
- **Current status:** with L moved to approved, outcome_unknown or submitted after the link (no new revision), apply
  is refused CASE_FROZEN / CASE_FROZEN / EXTERNAL_AMENDMENT_REQUIRED and writes nothing; dismissal or referral still
  closes S. A confirmation after L is submitted classifies `external_amendment`.
- **The boundary:** L's document says 2 x $54.00 = $100.00 (TOTAL_MISMATCH on its source view). Transcriptions of
  S's "3" and "$162.00" onto L are refused, writing nothing; applied as an instruction, S's quantity changes the order
  and L's TOTAL_MISMATCH stays blocking. After the apply, a transcription citing S is TRANSCRIPTION_NEEDS_OWN_SOURCE
  and an instruction citing S is accepted; the provenance is copied into the next revision.
- **Grants:** dismissal, confirmation and referral grant nothing (EVIDENCE_NOT_IN_CASE when L cites S). An apply
  failed at three points (after the decision row, after the revision, before commit) leaves no decision, no closed
  secondary, no revision and no inherited source, and S stays uncitable.
- **Collisions:** confirm with equal content ends `linked_repeat`; with changed content stays open and blocking, is
  compared by content on S's next revision, and becomes a collision again when S's PO is respelled. Reject closes S;
  a third case with S's string is a collision again, with the earlier ruling as precedent.
- **Stale and idempotent:** a wrong revision pair, an older link after L moved, and a decided link are refused with
  nothing written; an exact replay is 200 with the original body; another body under the same id is
  REQUEST_ID_REUSED; a concurrent retry waits and replays (one decision); a confirmation replays its own decision
  after a later decision on the replacement link.
- **Races** (hooks plus a lock-waiter check): dismissal first unblocks a waiting approval (approved, one intent);
  apply first makes it stale; an approval holding L is waited for by `close_repeat`. Corrections on L or S first make
  the decision STALE_DECISION; apply first makes a correction on L STALE_REVISION; dismissal first lets it through
  without recomparing S; a decision first makes a correction on S CASE_LINK_CLOSED. Rejection of L first promotes S
  (decision stale); apply first makes the rejection STALE_REVISION after its job-contention retry; dismissal first
  leaves S closed, not promoted. Rejection of S first makes the decision stale; a decision first makes it
  NOT_REJECTABLE. Two reviewers on one link: one decision, LINK_DECIDED. Two secondaries applied to one L: the second
  is STALE_DECISION. The submit worker confirming L (holding its row, no new revision) while an apply waits: the
  apply is EXTERNAL_AMENDMENT_REQUIRED.
- **Free races:** 20 rounds of five transactions (apply S1, dismiss S2, correct L, correct S2, reject S2) after a
  seeded 0-60 ms jitter. One run: apply won 7 and was stale 13; dismissal won 2, stale 18; the correction on L won
  13, stale 7; the correction on S2 won 12, refused CASE_LINK_CLOSED 2 and CASE_REJECTED 6; rejection won 6, refused
  STALE_REVISION 12 and NOT_REJECTABLE 2. 0 deadlocks, 0 unexpected errors, every invariant held every round.
- **Database guards:** disallowed decisions, a dismissal that never closed S, an apply without its revision, a close
  without a decision, a confirmation with no replacement, with a replacement claiming a repeat while S stays open, with
  a kind that disagrees with its comparison, or classified against a status L does not have; an amendment revision
  citing a dismissal; an inherited source for a dismissal; an amendment revision without a decision; changes to
  decisions and inherited sources; an edge out of `linked_closed`: all refused.

`test_identity.py`'s raw-decision test now goes through the guards and the API. `test_auth_policy` changed on
purpose: reviewers gain `case.decide`. The canonical, identity, payload, submission, recovery and reopen measurements
are unchanged and green.

## Consequences
- Screens stay in RC1-760/756: the review screen shows `identity.decision` and `decided_secondaries`.
- Two genuinely different orders whose POs normalize the same for one customer cannot both be processed in v1: the
  later one closes and the customer is asked for a distinguishable PO. Carrying both would need an exact-PO identity
  and a new destination reference version; it is not planned.
- A ruling is never reused: a customer who keeps writing one PO two ways gets a collision review per pair.
- Repeat and closed secondaries stay attached to a rejected logical case (as ADR 0023 already did for repeats).
- The submit worker gained a `confirm_decided` hook point (test seam, like `rejection_decided`).
