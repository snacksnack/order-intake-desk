# 23. Rejecting an unsubmitted case and releasing its PO

Status: Accepted (Reid, 2026-12-10; RC1-764, PR #30 merged bbe412e).

## Context
PRD section 4 (a reviewer may "reject an unsubmitted request"), AP-05 ("drafts can be edited or rejected before
approval"), section 11 (REJECTED: "reviewer rejected an unsubmitted request with a reason; terminal") and the API
contract `POST /api/cases/{id}/reject` ("reject only an eligible unsubmitted request; persist actor and reason").

Where the code stood after RC1-767 (ADR 0022):
- `rejected` was a case status (0007), `identity.CLOSED` included it and `revision_refusal` answered CASE_REJECTED, but
  no edge led to it.
- ADR 0017's consequences left the release open: "a rejected logical case keeps its PO until the reject transition
  releases it". `case_identities_one_logical` ignores case status, so a rejected logical case would have held its PO
  forever and its linked cases would have pointed at a closed owner.
- Jobs had no cancelled state and no guard on their state changes. `revise`, `revalidate` and approval lock the case
  first and insert jobs; the validate worker and `worker.resume` lock a job, then the case.
- `exception_history.record` would have written history for a case rejected while its validation ran.

The design was agreed on RC1-764 on 2026-12-10 with Reid's adjustments: the rejection record exists before any job is
cancelled; no blocking job lock after the case lock (contention rolls back and retries); every row the rejection cites
is bound to its case by a composite key; a refusal never cancels anything.

## Decision

### 1. Scope: three states, narrower than the PRD
`draft_ready -> rejected`, `technical_hold -> rejected`, `needs_manual -> rejected`. Nothing leaves `rejected`.
The PRD's table also allows REJECTED from RECEIVED and PROCESSING. They are left out on purpose: `received` and
`extracting` have extraction queued or in flight, and rejecting during a paid model call would mean fencing it. A
pre-draft hold has no revision (extraction never wrote one) and no business identity, so its request names no revision.

Refused with no side effect: `received`, `extracting`, the frozen states (`approved`, `submitting`, `outcome_unknown`,
`submission_hold`), `submitted`, `linked_repeat` (NOT_REJECTABLE); `rejected` (CASE_REJECTED); and a conflict-blocked
`submission_rejected` (REOPEN_BLOCKED_BY_CONFLICT). That last one stays RC1-750's: an open submission conflict means
the destination's answers disagree about whether an order exists, so the request is not provably unsubmitted;
releasing its PO gains nothing (every new intent on the identity is refused while the conflict is open); and
rejecting it would close the case that holds the evidence RC1-750 must resolve. Once RC1-750 reopens it to
`draft_ready`, it is rejectable like any draft.

A case reopened after a verified no-create rejection (ADR 0022) is `draft_ready` and rejectable, before or after its
carry-forward: the reviewer may decide not to replace the order. Its earlier intents are `rejected_no_create`, so the
intent indexes are already released. The invalidation and the reopening are append-only and stay true (the ERP did
invalidate that approval); the reopening simply ends, and the rejection records which reopening it ended and whether
its carry-forward existed.

### 2. The request
`POST /api/cases/{id}/reject {revision, reason, client_request_id}`, capability `case.reject`, held by the reviewer
role only (PRD section 4). `revision` is the current revision for a draft (REVISION_REQUIRED without it, the RC1-746
STALE_REVISION body when it is not current) and null for a pre-draft hold (REVISION_NOT_EXPECTED otherwise). The
reason is 3-500 characters. Only a person (an Okta subject or the local developer) can reject.

201 for a new rejection; an exact replay (same actor, request id and fingerprint over scope, case, revision and
reason) returns the original result with 200 and writes nothing; the same id with another fingerprint is
REQUEST_ID_REUSED. Any other request on a rejected case is CASE_REJECTED, with the existing rejection: a rejection is
made once. `client_request_id` was added to the ticket's `{revision, reason}` so a lost response can be retried.

### 3. One transaction, in the shared lock order
Job rows, then intent rows, then the case row, then the identity key (ADR 0022). A rejectable case has no open intent
and its `rejected_no_create` intents are terminal and only read, so the rejection takes no intent lock.

1. Lock the case's `queued` and `held` extract and validate jobs, `FOR UPDATE`, by id.
2. Lock the case row `FOR NO KEY UPDATE`; replay check; state, revision and open-intent checks.
3. Read the eligible jobs again, without a lock. A job that became eligible after step 1 (an extraction that finished
   into technical_hold, a revalidation that committed) is not locked now: `worker.resume` holds that job and waits for
   this case row, so locking it would deadlock. The transaction rolls back and starts again from step 1, up to five
   times, then answers 409 CONCURRENT_CHANGE. Holding the case row does not stop every job from becoming eligible:
   writers that queue a job, and the extraction worker's hold, need the case row, but the validate worker holds an
   exhausted job (more than MAX_CLAIMS claims, WORKER_LOST) under its job lock alone. A validation that becomes held
   after this re-read is caught by the case trigger at the transition (`cases_rejected_jobs_cancelled`, step 5), and
   that refusal is retried the same way: the transaction has rolled back, and the next try locks the job at step 1.
4. Release the identity under its key (`identity.release`): a logical case becomes `released` and the earliest open
   linked case takes the PO over (`_promote`, the rest compared again with it); a linked case becomes `released` with
   a `released` link to its logical case. The released row keeps its customer and PO for history.
5. Insert the `case_rejections` row (reason, actor, request, revision, the identity outcome, the reopening and
   carry-forward), then set each locked job's state to `cancelled` and its `rejection_id` together, then move the case
   through `harbor.states.transition` with the reviewer's reason and a ref naming the rejection, the revision, the
   cancelled jobs, the released role, the promoted case and the reopening.

A running job is not cancelled. A running validation finishes and stores its report; `exception_history.record`
returns nothing for a rejected case, and approval and revalidation refuse it, so the report is inert. If that worker
dies, a reclaim after its lease runs the validation again (at most three claims): ERP reads only, no model spend,
equally inert.

### 4. What the database enforces (migration 0013)
- `case_rejections`: one per case, `UNIQUE (actor, client_request_id)`, append-only. Composite keys bind the
  revision `(case_id, revision_id)`, the reopening `(reopening_id, case_id)` and the carry-forward
  `(case_id, carry_forward_revision_id, reopening_id)` to the rejected case, and the carry-forward to the recorded
  reopening. A bind trigger checks the record is true when written: the case is in the state and scope it names, a
  draft's revision is current, the reopening is the case's latest and the carry-forward is exactly that reopening's
  (or none).
- Jobs: state `cancelled`, only for extract and validate jobs, only from `queued` or `held`, with
  `(state = 'cancelled') = (rejection_id IS NOT NULL)` and `(rejection_id, case_id)` referencing the rejection of the
  same case. A cancelled job never changes again (`jobs_cancelled_final`), so no claim, resume or fence revives it.
- `case_identities.role` gains `released`.
- The case trigger lets a case into `rejected` only with its rejection record for the state it leaves (and the current
  revision for a draft), no submission intent other than `rejected_no_create`, no queued or held extract or validate
  job, and no identity still `logical` or `linked` and no linked case still pointing at it.

### 5. Deferred
The PRD says "a new intake may link to the rejected case". Keeping the released identity row makes such a link
possible but does not implement it: a new case for the PO becomes its logical case with no link to the rejected one.
It is tracked as deferred work on RC1-764, not assigned to a story yet. The reject screen stays in RC1-756.

## Measured, no model spend
Every case is made by a paste and the worker with a stubbed extraction; the reopened cases run against the sandbox
ERP. 41 tests in `tests/integration/test_reject.py` and `tests/integration/test_reject_reopened.py`:
- **Reject vs approve:** approval first, the rejection waits on the case row and is refused NOT_REJECTABLE (one
  intent); rejection first, the approval waits and is refused NOT_REVIEWABLE (no intent, no submit job).
- **Reject vs correction:** correction first, the rejection answers STALE_REVISION and both validations stay queued;
  rejection first, the correction waits and gets CASE_REJECTED (no revision 2).
- **Reject vs link creation:** rejection first, the new case becomes logical with no link; link first, the rejection
  waits on the identity key and promotes the linked case (`possible_amendment`, then `released`). 10 free races of a
  rejection against two workers linking amendments of the same PO: 10 rejections, 0 identity violations (one logical
  case per PO, every open case logical or linked to it, every rejected case released), no deadlock.
- **Job contention:** an extraction held, or a validation queued, after the job locks is retried once and cancelled;
  the reviewed reject/resume interleaving (rejection holds the case row, resume holds the newly held job) completes
  with one retry, resume wins and the retried rejection is refused with nothing written. With the old design (a
  blocking job lock after the case lock) the same test fails with `DeadlockDetected`. A running validation exhausted
  through the real path (`validation_jobs.process` past MAX_CLAIMS) right after the re-read is refused by the trigger,
  retried once and cancelled; before the retry covered the trigger's refusal it was an unhandled CheckViolation (500).
- **Jobs and reports:** a queued validation and a held extraction are cancelled and carry the rejection id; a running
  validation finishes with a report and no history; resume of a cancelled extraction is CASE_REJECTED.
- **Refusals:** every other state, shape, revision and role refusal leaves status, events, jobs, identity, links,
  revisions and rejections unchanged.
- **Reopened cases:** before the carry-forward, the reopening, invalidation and approval rows are unchanged, the
  linked case takes the PO over, approves and submits under the same external reference with a new key: one order at
  the destination. After the carry-forward, its revision is recorded and its validation cancelled. After two
  reopenings, the record names the latest; naming the earlier carry-forward is refused by the trigger and by the key.
- **Database guards:** a rejection without its record, with a job left, with the identity kept, or with an open
  submission; records naming another case's revision or reopening, or a carry-forward of another reopening; a job
  cancelled by another case's rejection; changes to rejections and cancelled jobs; an edge out of `rejected`; a
  cancelled running job: all refused.

The canonical, identity, payload, submission, recovery and reopen measurements are unchanged and green.

## Consequences
- RC1-756 builds the reject action on the review screen. Linking a new intake to a rejected case is deferred (above).
- RC1-750 owns conflict-blocked `submission_rejected` cases; after it reopens one, this path applies.
- Repeat cases (`linked_repeat`) stay attached to a rejected logical case: a repeat of a rejected order is not
  promoted.
- `test_auth_policy` changed on purpose: the reviewer role gains `case.reject`.
