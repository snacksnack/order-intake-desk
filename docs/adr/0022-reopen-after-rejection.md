# 22. Reopening review after a verified no-create rejection

Status: Accepted (Reid, 2026-12-10; RC1-767, PR #29, reviewed at 96f46ab).

## Context
PRD SU-07, section 11 (`CONFIRMATION_PENDING -> NEEDS_REVIEW after definitive no-create rejection`), AP-05 and AT-25:
a validated no-create rejection closes that attempt, invalidates its approval and returns the case for correction; a
replacement gets a new approval and a new key only after the earlier intent is terminal with an explicit no-create
guarantee; the logical external reference stays the same; remote uniqueness is the final guard.

Where RC1-749 (ADR 0021) stopped:
- `_decide(reject)` set the intent `rejected_no_create` with its proof (the guard trigger checks that the proof names the
  intent's own REJECTED answer), moved the case to `submission_rejected`, and nothing left that state.
- Only `rejected_no_create` releases the three partial unique indexes on `submission_intents`.
- Contradictory evidence after a decision is an audited `submission_conflicts` row and an `ALERT`; approval refused a
  PO with a conflict (`SUBMISSION_CONFLICT`), tested by calling the check directly, not through a replacement approval.
- `approvals` is `UNIQUE (revision_id)` (ADR 0019); the external reference is reused by `_prior_external_ref`; the key
  is `harbor-intent-<uuid>`, fixed per intent.

What the code showed before building:
- An "invalid" approval existed only as its intent's status. After a reopening, the head revision would be the one
  already approved, and approving it again would hit `UNIQUE (revision_id)` as an unhandled 500.
- External-reference reuse and the per-intent key were application code only.
- The approval read conflicts with a plain query, and conflict inserts took no lock approval also took: an approval
  could read "no conflict" while one was being written.
- The late-answer path (`_late_evidence`) held the intent row but not the case row before recording a conflict.

The design was agreed on RC1-767 on 2026-12-10 with Reid's three decisions and implementation requirements,
incorporated below.

## Decision

### 1. Reopening is automatic, in the rejection's transaction
`_decide(reject)`, in one transaction, in this order:
1. The intent becomes `rejected_no_create` with its proof and `rejected_attempt_id` (749, unchanged).
2. `submitting | outcome_unknown -> submission_rejected` through `harbor.states.transition` (749's edge and check).
3. `submission_record_rejection(intent, actor, reasons)` (a database function, also used by the 0012 backfill):
   - locks the case row, then the identity key;
   - writes **`approval_invalidations`**: approval, intent, case, rejected attempt, reason codes (contract codes only,
     through `rejection_code`), `reopen` = `reopened` or `blocked_by_conflict` with the conflict ids, and the actor;
   - if no conflict is open on the PO identity, the case is still `submission_rejected` and this is its latest intent,
     writes **`case_reopenings`**: case, intent, approval, rejected attempt, and the approved revision (the
     carry-forward's parent).
   It writes no case status. It is idempotent: an existing invalidation or reopening is returned, never written twice.
4. With a reopening: `submission_rejected -> draft_ready` through `transition`. Two events, one transaction.
5. The job is done.

The approval row is never changed or deleted. The invalidation is the append-only record that it is no longer
actionable.

Database enforcement (migration 0012):
- The invalidation is bound to its intent (composite foreign key on intent, approval and case, and a trigger requiring
  the intent to be `rejected_no_create` with the same rejected attempt). One per intent, one per approval.
- A **deferred constraint trigger** refuses to commit an intent in `rejected_no_create` without its invalidation.
- A reopening references its invalidation (composite key: intent, approval, case, rejected attempt) and its approved
  revision (`approvals (id, revision_id)`); a trigger requires it to name the case's latest intent while the case is
  `submission_rejected` and no conflict is open on the identity (under the identity lock). `UNIQUE (intent_id)`: one
  rejection, one reopening cycle.
- New edge `submission_rejected -> draft_ready`. The case trigger refuses it unless the latest intent is
  `rejected_no_create`, its reopening exists, and no conflict is open on the identity (under the identity lock).

### 2. The carry-forward: a reviewer's explicit revision (decision 1)
Automatic reopening restores review access; the carry-forward explicitly starts the replacement decision.
`POST /api/cases/{id}/carry-forward {revision, reason}`, capability `case.correct` (reviewers), reason 3-500 characters,
the expected revision compared under the case lock.
- A new revision of kind `carry_forward`, `reopening_id` set (unique: one per reopening), and `basis` =
  `{reopening_id, intent_id, approval_id, rejected_attempt_id, reasons}` written by the server from the invalidation.
- **Business content equality is separate from revision identity:** the payload and its hash are the parent's, but the
  revision has its own id and number, its reviewer (`created_by`, a person: CHECK), its reason and its basis, so each is
  auditable on its own.
- Its validation job is enqueued in the same transaction and targets the new revision, against the ERP's live facts.
- Before it exists, `revise`, `revalidate` and approval refuse with 409 `CARRY_FORWARD_REQUIRED`; the preview shows it.
- A case that stayed `submission_rejected` gets 409 `REOPEN_BLOCKED_BY_CONFLICT` with the conflict ids.

The revisions trigger enforces it for any writer: after a reopening without its carry-forward, any other revision is
refused (`revisions_carry_forward_first`). A carry-forward must cite the **latest** reopening (not any), not yet carried;
its parent must be that reopening's approved revision **and** the current head (number = parent + 1, nothing newer);
its payload and hash must equal the parent's; its basis must equal the invalidation's; the case must be `draft_ready`.

### 3. The replacement approval and intent
- Readiness refuses `CARRY_FORWARD_REQUIRED` while a reopening lacks its carry-forward or the head revision already has
  an approval, and `SUBMISSION_CONFLICT` when a conflict is open on the PO identity. Both are read after the identity
  lock (`blockers(lock=True)`), so approval sees them under the lock; each has its own 409 code.
- An approvals trigger refuses an approval before the latest reopening's carry-forward
  (`approvals_after_carry_forward`).
- A submission-intents insert trigger, under the identity lock: the key must be `'harbor-intent-' || id`; no conflict on
  the identity (`submission_intents_no_conflict`); every earlier intent for the identity must be `rejected_no_create`
  with its invalidation (`submission_intents_prior_closed`); the external reference must be the identity's first
  intent's (`submission_intents_same_ref`).
- So the next approval mints a new intent and key and reuses the reference, and no row can carry the old key again.

### 4. Conflicts: lock paths and the two race orders (decision 3)
**One lock order, everywhere:** job row, then intent row, then case row, then the identity key (advisory, last).
- `harbor.identity.lock_keys` now takes the lock through the database function `identity_xact_lock`, so application
  code and triggers serialize on the same lock.
- **Late answer** (`_late_evidence`, a worker that lost its claim): intent row (held), then the case row, then the
  identity key, then the conflict. `_record_conflict` takes the case and identity locks itself, so this path is explicit.
- **Decision with a conflict** (`_decide` conflict): job, intent, case, identity, then the conflict.
- **Dispatch** (`_start_attempt`): job, intent, case, identity; with a conflict open on the identity the claim holds
  `SUBMISSION_CONFLICT` before any POST (not resumable).
- **Approval**: case, identity (in readiness), then the inserts.
- **Triggers:** inserts into `submission_conflicts`, `case_reopenings`, `submission_intents` and
  `submission_attempts`, and the reopening edge, take the identity lock before they read conflicts. A plain query in a
  trigger would not serialize against a concurrent conflict insert; the lock does.

Race orders:
- **Conflict commits first:** the approval waits on the identity lock in readiness, then sees the conflict: 409
  `SUBMISSION_CONFLICT`, nothing written.
- **Replacement approval commits first:** the conflict insert waits, then commits. The approval cannot be invalidated
  after the fact and is not: its intent stays `pending`, and the `ALERT` names it. Its next claim holds
  `SUBMISSION_CONFLICT` before any dispatch (the attempts trigger refuses the same). If it had already dispatched, the
  evidence decides as in 749, and the destination's external-reference uniqueness is the last guard.

**Conflict-blocked cases stay `submission_rejected`** (decision 3): if a conflict is open when a rejection is decided,
the invalidation records `blocked_by_conflict` and no reopening is written. Reopening waits for RC1-750's explicit
conflict resolution. A conflict that arrives after a reopening leaves the case reviewable but blocks approval and
dispatch.

### 5. Approvals stay `UNIQUE (revision_id)` (decision 2)
A separate decision, not folded into the migration (0012 adds only `UNIQUE (id, revision_id)` as a foreign-key target).
- **Keep (chosen):** a revision is approved at most once, ever, so audit, replays and `ALREADY_APPROVED` stay simple. A
  replacement needs a new revision and a new approval, even when its business content is unchanged: that is what the
  carry-forward is. Cost: one revision whose payload duplicates its parent's.
- `UNIQUE (report_id)` would allow re-approving the same revision after a revalidation: a stock-only rejection could be
  re-approved on fresh facts without anyone citing the rejection, and the one-approval-per-revision assumption in
  `_confirm` and ADR 0019 section 4 would break.
- A partial unique index excluding invalidated approvals is not possible: the invalidation is another table and
  approvals are immutable.

### 6. Migration 0012 on earlier rejections
`submission_backfill_rejections(actor)` (run once by 0012, kept so tests can run it on 0011-shaped rows): every
`rejected_no_create` intent gets its invalidation (reason codes from the case event that recorded the rejection, which
holds contract codes only). A case still `submission_rejected` whose latest intent it is, with no conflict, reopens
(actor `migration:0012`); with a conflict it stays. Running it again changes nothing. The deferred trigger alone would
not repair existing rows.

### 7. Crashes
The rejection's answer and its decision share one transaction (`finish`), so a kill before COMMIT can lose the
REJECTED evidence too. Two cases:
- **Rejection evidence already persisted** (recorded by a worker that lost its claim): a worker killed while deciding
  leaves no invalidation and no reopening; the next claim decides from the persisted evidence and reopens with no
  second POST.
- **Rejection evidence lost with the decision:** the attempt is uncertain, so the next claim looks the order up (not
  visible proves nothing), then sends the same key and stored bytes; the destination replays its rejection, and the
  case reopens once.
So the claim is **no dispatch authorized under a rejected intent's key after Harbor committed its rejection**. "No
request after the ERP rejected" would be too strong under lost responses and requests already authorized.

## Measured, no model spend
All on local Postgres and the sandbox; CI runs the same tests.
- **Reopen measurement** (`tests/integration/test_reopen_measurement.py`): 15 logical POs through the production path,
  each with a fresh destination dataset and its own PO, 3 each of: stock rejection, still short, then restocked;
  price rejection, then the reviewer accepts the new price; rejected twice; rejected, then the replacement's response
  dropped after commit; rejected, then two live workers on the replacement. **18 no-create rejections injected, 18
  reopenings, 18 replacement approvals, 15 orders for 15 logical POs, 0 duplicate orders, 15 submitted, 1 external
  reference per PO, 1 key per intent, 0 dispatches authorized under a rejected key after its rejection committed, 0
  reservation mismatches** (reservations equal the final intent's approved base quantities), 3 lost responses on
  replacements. Read from the destination's orders, reservations and received requests after every worker and fault
  settled.
- **Reopen tests** (`tests/integration/test_reopen.py`):
  - AT-25 stock: invalidation, reopening and both events in the rejection's transaction; the approval row unchanged;
    no order, no reservation. Still short after the carry-forward: blocked. Restocked and revalidated: a new intent and
    key, the same reference, the same business content with its own command hash; approvals on revisions 3 and 4; one
    order; the old key received only its own request.
  - AT-25 price: the carry-forward's report blocks; the reviewer accepts the new price on a later revision; one order at
    the new price.
  - Before the carry-forward: approve, revise and revalidate refused (`CARRY_FORWARD_REQUIRED`), shown in the preview.
  - Carry-forward: 403 for viewer, approver, administrator; reason required; stale revision 409; one per reopening;
    same payload and hash as the parent, its own id, reviewer, reason and basis; its validation targets it.
  - Database: a correction before the carry-forward, a wrong basis, changed content, a second approval of the spent
    revision, a second reopening of one rejection, updates and deletes of invalidations and reopenings, an attempt under
    a rejected key, a replacement intent with another reference or the old key: all refused.
  - Crashes (SIGKILL before COMMIT): persisted rejection evidence reopens with no second POST; lost evidence recovers by
    the same key, the ERP replays its rejection, the case reopens once.
  - Conflicts (deliberately inconsistent destination evidence: the real sandbox commits one worker's order while a
    scripted answer tells another that the key was rejected; the normal contract never answers both for one key):
    a conflict after reopening refuses the replacement approval end to end through the API, nothing written; a
    replacement approved before the conflict is held before any dispatch and is not resumable; a conflict open when the
    next rejection is decided keeps the case `submission_rejected` (carry-forward, approval, a reopening row and the
    edge all refused). One order at the destination in each.
  - Lock races, both orders: a conflict committed first is seen by the approval waiting on the identity lock; an
    approval committed first stands, the conflict waits for it, and the intent cannot dispatch.
  - Two rejections in a row: three intents, three keys, one reference, approvals on revisions 3, 4 and 5, one order.
  - Eight concurrent replacement approvals: one approval and one intent.
  - The 0012 backfill on 0011-shaped rows: invalidates and reopens once (idempotent); a conflicted one stays.
- 749 tests changed on purpose: a rejection now ends in `draft_ready` (with `submission_rejected` as the event between),
  and the late-conflict test expects the reopened case to stay reviewable.
- The canonical, identity, payload, submission and recovery measurements are unchanged and green.

"Exactly once" is not claimed. 767 shows at most one order per logical PO across reject, reopen and re-approve, read at
the destination after every worker and fault settled.

## Consequences
- RC1-750 resolves conflicts and reopens a conflict-blocked case by writing a `case_reopenings` row once no conflict is
  open (the triggers already allow that), and may lift `SUBMISSION_CONFLICT` holds.
- RC1-760 renders `CARRY_FORWARD_REQUIRED` and the carry-forward action on the review screen.
- The local dev database is still at 0007; 0008-0012 apply with `python -m harbor.db`.
