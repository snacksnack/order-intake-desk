# 28. Resolving submission conflicts from evidence

Status: Accepted (RC1-777; accepted by Reid 2026-12-11). Design reviewed by Reid on 2026-12-11. Approved: Q5 (one administrator), Q6
(nine lookups per 30-minute episode, plus an explicit renewal) and the replacement limitation. The ORDER_IDS_DIFFER
row was revised. Implemented in migration 0018, `harbor/conflict_resolution.py` and `harbor/conflict_verify.py`.

## Context and scope

The [inventory](../rc1-777-inventory.md) lists every conflict writer, trigger reference, evidence set, blocked action
and lock path on main `24b1c2f`. Sources: [RC1-777](https://hirereidcollins.atlassian.net/browse/RC1-777), the PRD
v1.0 attached to [RC1-738](https://hirereidcollins.atlassian.net/browse/RC1-738) (section 16 and NF-07, read through
REST), and ADRs 0012, 0021, 0022, 0023, 0029 and 0030.

**Outcomes are "created" or "unresolved" only. Absence is never proof that no order exists, and no time-based rule
turns "not found" into "not created".**

This story adjudicates contradictions, not business terms. An administrator cannot choose the outcome, alter an
approved command, invent a receipt, mint a key, or turn a timeout into a no-create rejection. Verification never
POSTs. A resolution never resumes dispatch, reopens a case, creates a carry-forward, releases the PO or lifts a pause.

## 1. Proof matrix

Proof is a **fresh, verified lookup** of the target intent. It is a FOUND answer to a lookup by external reference,
and its receipt verifies against the intent's exact command, command hash and dataset. The server re-runs that check
from the stored answer before it resolves. Fresh means the lookup was authorized after the newest open conflict on
the PO was recorded. Conflicts are recorded when their evidence is stored, so a fresh lookup's request left after
every contradicting answer had been received. Both timestamps come from the same database clock.

| Code | Settles as created(O) when | Stays unresolved when |
|---|---|---|
| CREATED_AND_REJECTED | Fresh proof of O. Every REJECTED answer is **set aside** as contradicted by the proof. | No fresh proof; any verified receipt of another order; any rule in section 2. Repeated NOT_FOUND changes nothing. |
| RECEIPTS_DISAGREE | Fresh proof of O. Each receipt that does not verify is set aside; verified receipts of O **corroborate**. | No fresh proof; proof fails re-verification; a verified receipt of another order. |
| ORDER_IDS_DIFFER | Fresh proof of O, and no verified receipt names another order. A receipt that does not verify and names P is set aside as **not the order for this reference**. | Two verified receipts name different orders (VERIFIED_ORDER_IDS_DIFFER), or no fresh proof. |

The ORDER_IDS_DIFFER row relies on the destination contract. ADR 0012 makes `orders (dataset, external_ref)` unique,
ADRs 0019 and 0022 already treat that uniqueness as the last guard against a second order, and every intent for a
logical PO reuses one external reference. A verified receipt for the exact command, found by that reference, leaves
no room for a second order under it. P is recorded as "not the order for this reference", never as "does not exist".
Two verified receipts naming different orders would mean the destination broke its own guarantee, so they stay
unresolved.

Every created or rejected answer about the target intent gets exactly one role: proof, corroborates or set_aside.
Answers set aside by an earlier resolution are already adjudicated. The database refuses a role the answer cannot
have: a verified receipt of another order fits no role, so no resolution can be written while one exists. Nothing is
deleted or rewritten.

## 2. Scope of a resolution, and the state edges it may take

Conservative boundary for this story. Each rule yields a stable, value-free code:

- Every open conflict on the PO is on the target intent (else CONFLICT_ON_OTHER_INTENT).
- Every other intent on the PO is `rejected_no_create` (else REPLACEMENT_RECONCILIATION_REQUIRED) and claims no
  order (else COMPETING_CREATED_CLAIM). Nothing is cancelled, relabeled or marked submitted on another intent's
  behalf.
- The target is its case's latest intent (else NOT_LATEST_INTENT).
- No submit claim of the target holds a live lease (else SEND_IN_FLIGHT). An expired lease does not block: a late
  answer from it is evidence like any other (section 4).
- **A rejected target is not supported** (REJECTED_TARGET_NOT_SUPPORTED), whether or not its case was reopened.
  The draft offered a guarded `rejected_no_create -> confirmed` edge for a target whose case stayed
  `submission_rejected`. That state needs a conflict on another intent to exist when the rejection is decided: with a
  created answer on the target itself, the verdict is a conflict, never a rejection. So that edge could only be used
  together with CONFLICT_ON_OTHER_INTENT, which is refused anyway. Leaving it out keeps ADR 0022's rejection
  invariants (the no-create proof CHECKs, the intent edge list) untouched. The reachable case, a contradiction that
  arrives after the rejection already reopened review, stays unresolved by the approved limitation. It is a named
  follow-up: **reopened-then-contradicted resolution** (ticket to be opened by Reid).

| Target | Case | Result |
|---|---|---|
| `dispatching` or `outcome_unknown` | `submission_hold`, `submitting` or `outcome_unknown` | `confirm`: the intent is confirmed by the proof lookup, the case moves to `submitted`, the submit job is finished. Nothing is sent or scheduled. |
| `confirmed` | `submitted` | `adjudicate`: the resolution is recorded; the original confirmation pointer and case state are unchanged. The proof must name the confirmed order. |
| anything else | | Unresolved (REJECTED_TARGET_NOT_SUPPORTED or TARGET_STATE_UNSUPPORTED). |

`submission_hold -> submitted` is a new case edge. A trigger allows it only with a `confirm` resolution of the
case's latest intent, written in the same transaction, whose proof is the intent's `confirmed_lookup_id`. It is not
a generic hold release, and the manual-resume allow-list is unchanged.

## 3. Records and database enforcement (migration 0018)

- `conflict_verify_episodes`: one verification budget per PO at a time. Append-only and linear per identity: one
  root, then each episode names its predecessor at `seq - 1`. Each episode records its target intent, actor, trimmed
  reason, request ID and why it opened (`new` or `renewal`). It owns one `conflict_verify` job.
- `submission_conflict_resolutions`: outcome `created` only, plus the target, proof lookup, order ID, edge, before
  and after states, actor, reason, client and server request IDs, and the transaction ID. A bind trigger checks that
  the proof is a verified FOUND lookup of this intent naming this order, checked against the intent's hash and
  dataset.
- `submission_conflict_resolution_items`: the conflicts closed, each at most once (UNIQUE conflict_id), only
  conflicts of the resolution's own intent, and only in the resolution's own transaction.
- `submission_resolution_evidence`: one row per answer with its role, with real foreign keys to attempt or lookup
  outcomes. Each role is checked against what the answer is.
- A deferred constraint checks at commit that a resolution closes at least one conflict, records its proof, gives
  every created or rejected answer about the intent a role, and, for `confirm`, actually confirmed the intent by that
  proof and moved the case to `submitted`. Inserting a resolution alone changes nothing anyone relies on.
- `conflict_requests`: stored results for exact replays of verify, renew and resolve.
- `open_submission_conflicts(scope, customer, po)`: conflicts no resolution has closed.

All new tables refuse UPDATE, DELETE and TRUNCATE (row and statement triggers). The four the timeline reads are in
`READ_TABLES`, so the catalog test covers them.

The draft proposed a separate immutable "candidate" record of each evaluation. It was not built. A resolve request
names the open conflict set the caller reviewed, and the server re-runs the whole evaluation under the locks in
section 5. A changed set is refused (EVIDENCE_CHANGED), and the resolution records every answer it evaluated, with
its role. That keeps the same stale-view protection with one fewer table.

## 4. Readers, verdict and later evidence

**Readers keep counting every conflict row.** The eight readers that block approval, reopening, a replacement intent
or a dispatch (inventory, "Readers and blocked actions") are unchanged. A resolved conflict still blocks them. A
created resolution means an order exists for the PO, so none of those actions may proceed. The resolved intent's
uniqueness reservation would refuse a replacement too. ADR 0022's reopening and carry-forward rules are untouched.
`open_submission_conflicts` is used only by resolution, verification and the conflict view.

**verdict() reads adjudications.** Answers a resolution set aside are left out of `submit_worker.verdict`. The
proof and corroborating receipts stay in. So recomputing the old contradiction does not reopen it, and any **new**
answer is judged against the proof: a new rejection, an unverified receipt or another order ID is a new conflict with
its own `trigger_ref`, through the existing `_record_conflict` path (job, intent, case, identity). A terminal intent
stays terminal and keeps its receipt; the new conflict blocks the PO again and shows on the timeline.

A verification lookup adds a conflict only if it adds a contradiction: a receipt that does not verify, or a verified
receipt of an order that no standing verified answer named. A verified receipt of an order already verified
corroborates it.

## 5. Locks and atomic re-check

Writes run in READ COMMITTED with no network calls while locks are held. Every write path (verify, renew, resolve)
locks, in this order: the target intent's job rows (submit and verification, by ID), the intent row, the case row
(FOR NO KEY UPDATE), then the identity key. It then re-reads the job list, and if a job appeared, it starts the
transaction over rather than lock a job after the intent (at most five tries, then 409 CONCURRENT_CHANGE). Under
these locks it re-reads the open conflicts, other intents and all evidence, and decides.

Only the target's rows are locked. Other intents on the PO are read under the identity lock. A new intent for the
PO needs that lock (`submission_intents_replacement`), and a decision on another intent can only add a conflict
row, which also takes it. A resolution that commits first leaves a confirmed reservation and a conflict row that
refuse a waiting approval. An approval that commits first is refused by the open conflict. Late evidence waits on
the job or intent lock and is judged against the committed resolution.

No dispatch control lock is taken: nothing here authorizes a POST, and neither path reads pause state. POST
authorization stays job, intent, case, identity, shared control lock (ADR 0030). Resolution is allowed while paused
and writes no pause record.

## 6. Verification and its budget (Q6, approved)

`conflict_verify` jobs are claimed separately from `submit` jobs. Each claim authorizes at most one lookup by
external reference, recorded in `submission_lookups` (naming its job, fencing token and window) and committed before
the request. There is no path to `_start_attempt`, the only writer of `submission_attempts`, and no ERP database
access.

- **Budget:** at most nine authorized lookups per episode, within 30 minutes of the job's first claim, shared by
  every actor and request. A worker killed after authorizing still spent its lookup. Lease takeovers, pauses, other
  actors and new request IDs reset nothing. Backoff between misses is 5 s doubling to 300 s.
- **Destination waits:** a Retry-After recorded on the intent's submit job is honored, never shortened. An
  unresolved wait stops verification (REMOTE_WAIT_UNRESOLVED).
- **Stopping:** at the first fresh verified receipt that adds no contradiction (PROOF_FOUND), when the conflicts
  close, or at exhaustion (VERIFICATION_BUDGET_EXHAUSTED). A lookup that outlives its window is still recorded and can
  still be proof: the budget limits network work, never a decision.
- **Renewal, explicit only:** an administrator may open a new episode for the same intent with an audited request
  (reason, request ID), and only after the current episode's window has closed (409 BUDGET_NOT_EXHAUSTED before
  then). The old episode's lookups stay counted against it. Nothing renews automatically.
- One episode per PO at a time: duplicate verify requests join it, and a request for another intent of the same PO
  is refused. A resolution closes its episode; a later conflict opens a new one.

The verification budget is separate from, and never replenishes, the submission budget (ADR 0021).

## 7. Requests and roles (Q5, approved)

| Endpoint | Capability | Result |
|---|---|---|
| `GET /api/submissions/{intent}/conflicts` | `case.read` | Open and resolved conflicts, resolutions, the current episode's budget, and the current evaluation (advisory; codes and IDs only). |
| `POST .../conflicts/verify` | `admin.operate` | 201 opened; 200 joined, exhausted or replayed. |
| `POST .../conflicts/verify/renew` | `admin.operate` | 201 renewed; 409 BUDGET_NOT_EXHAUSTED or NO_VERIFICATION. |
| `POST .../conflicts/resolve` | `admin.operate` | 201 created; 200 already resolved or replayed; 409 UNRESOLVED (with codes), EVIDENCE_CHANGED or NO_OPEN_CONFLICT. |

All are scope-checked: another scope's intent is 404. Writes need a reason (3-500 characters after trimming) and a
client request ID (8-200). The ID binds the actor, scope, action, intent, trimmed reason and, for resolve, the
conflict set. An exact retry returns the stored result, even after the state changed. Any other request under the
same ID is 409 REQUEST_ID_REUSED. Refusals, an unresolved evaluation included, write nothing, so a retry after
refusal is evaluated afresh.

**Q5:** one administrator. The server derives the outcome and there is no override, so a second person could not
repair missing proof. Two-person sign-off, if wanted later, needs separate proposal and endorsement records bound to
the evaluated evidence.

## 8. Timeline, tests and boundary

Timeline (ADR 0029 paging unchanged): `reconcile.verification_opened` / `reconcile.verification_renewed` (actor,
reason, request ID), the verification lookups as `reconcile.lookup_*`, any new conflict as
`reconcile.conflict_recorded`, `reconcile.conflict_resolved` (actor, reason, request ID, proof lookup, order ID,
closed conflict IDs, edge, corroborating and set-aside counts), and the case's `submission_hold -> submitted` event
naming `resolution_id`. Entries appear on the target's case, scope-checked.

`tests/integration/test_conflict_resolution.py` (29 tests) covers:

- The matrix, positive and negative, for each code, including fresh-proof absence and NOT_FOUND backoff.
- Replays and request-ID reuse; four concurrent resolves recording one resolution.
- Stale views; late contradictory evidence in both orders (with hook points), plus a corroborating late answer.
- An approval racing a resolution.
- Behavior while paused; no resume and no reopen.
- The budget: nine lookups, renewal after the window, a dead worker's spent lookup, destination waits, late proof.
- Roles and scope; database guards (proof binding, deferred wholeness, same-transaction items, role checks, the
  case edge, immutability, the episode chain); and the timeline.
- The 0018 tables are in the timeline catalog test.

Boundary: no screen (RC1-756), no deployment (RC1-757), no ERP mutation, no change to dispatch control (ADR 0030), and
no change to reopening or carry-forward (ADR 0022). The audit log remains application-enforced and incomplete:
runtime-role separation (RC1-778) and retry events (RC1-779) are outstanding. RC1-774 follows this story.
