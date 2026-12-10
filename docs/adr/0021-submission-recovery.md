# 21. Recovering failed or uncertain submissions: evidence decides, budgets bound, a person resumes

Status: Proposed (RC1-749). Stays Proposed through implementation review.

## Context
RC1-748 (ADR 0020) does one bounded dispatch per claim and stops safely: an uncertain answer leaves the intent
`outcome_unknown` and the job held; a 429 leaves the job `retry_scheduled`, which nothing claimed; a reclaim after
dispatch holds `WORKER_LOST_AFTER_DISPATCH`; a late answer from a worker that lost its claim is kept as
`applied = false` evidence. Nothing looked an order up, retried a key or resumed a hold.

What the code showed before building:
- The sandbox builds lookup and create receipts with the same function, so `verify_receipt` checks a lookup exactly
  like a create receipt. The accepted payload carries `traceability.approval_id`, so only this intent's command
  verifies; an order under another key does not.
- The adapter's lookup was not hardened (`raise_for_status`, bare `r.json()`): anything but 200 or 404 raised.
- `delay_lookup_visibility` delays lookup only. A retry with the same key reads the key's stored result and replays
  it, so it reconciles a commit that a lookup cannot see yet.
- Lookup by key (`GET /v1/idempotency/{key}`) is in contract v1.2 but not in the PRD 12.1 adapter interface, and adds
  nothing the same-key retry does not. Harbor does not call it.
- The job's `attempts` column counts claims, so ADR 0020's `MAX_CLAIMS` would have stopped normal retries.
- `replay_concurrently` is wired (`faults.take_special` in the create route); my inventory said otherwise and was
  wrong.

Design agreed on RC1-749 on 2026-12-10 with Reid's changes, incorporated below. Reopening after a verified no-create
rejection (SU-07) moved to **RC1-767** (blocked by 749, blocks 757): 749 records the terminal rejection with its proof
and leaves the case `submission_rejected`.

## Decision

### 1. Per claim: decide from evidence, else look up, else the same key
Each claim of a `submit` job does at most one lookup and at most one POST.
1. **Begin** (fence, intent row FOR UPDATE). Past pending, decide from the persisted evidence first (section 2),
   before any budget or deadline is consulted: budgets limit network work, never a decision the evidence already
   proves. Then the window: a claim after the deadline exhausts without calling. Intent `pending`: authorize the first
   dispatch, as in 748. Otherwise, if any attempt might have created an order (an UNKNOWN answer or none recorded),
   **authorize a lookup**: a `submission_lookups` row naming the job's budget window, committed before the request,
   exactly like an attempt row before a POST. If every attempt was proven not created (throttles), authorize the next
   POST directly.
2. **Lookup**, outside any transaction, hardened like create (`classify_lookup`: `FOUND`, `NOT_VISIBLE` only for the
   contract's 404 `NOT_FOUND`, `UNKNOWN` otherwise, never raising). A found receipt goes through `verify_receipt`
   against the stored command, its stored hash and the intent's dataset. Its answer is appended to
   `submission_lookup_outcomes` (at most one per lookup, remote values only there), then the claim decides again. A
   worker killed between the request and the answer leaves the authorization without an answer: the budget is spent.
   **Not visible proves nothing:** the next step is the same key and the stored bytes, never a new key.
3. **Dispatch** and **outcome** as in 748; the outcome is recorded with the hash and dataset it was checked against
   (`checked_sha256`, `checked_dataset`; a trigger requires them to be the intent's), then the claim decides.

### 2. Evidence, not ownership, decides; one lock serializes it
- Every evidence insert (create answer or lookup, `applied` true or false) holds the intent row FOR UPDATE, and every
  decision reads **all** evidence for the intent under that same lock. `applied = false` means the writer had lost its
  claim, not that its evidence is false: a late verified receipt can confirm the intent at the next claim.
- The verdict, over all evidence:
  - an order seen and a no-create rejection seen: `CREATED_AND_REJECTED`; two order ids: `ORDER_IDS_DIFFER`; a
    verified receipt and an unverified one: `RECEIPTS_DISAGREE`. Any of these is a **conflict**.
  - only unverified receipts: mismatch (AT-27, `RECEIPT_MISMATCH`, as 748).
  - a verified receipt checked against this intent's hash and dataset: **confirm**.
  - a REJECTED answer with all three guarantees **and no order seen**: **reject**. Conflict checks run before a
    rejection is accepted, so a replayed rejection never releases the PO when earlier evidence says an order exists.
  - otherwise open.
- Before a decision: a conflict holds the case `RECEIPT_CONFLICT` (intent `outcome_unknown`, PO kept), writes a
  `submission_conflicts` row and logs `ALERT`.
- After a decision (evidence that arrives once the intent is terminal): the intent stays terminal, keeping its
  receipt or proof and (for a confirmation) its uniqueness reservation. A contradiction is recorded as an audited
  conflict (`ALERT`). An open conflict on a PO identity refuses approval of that PO (`SUBMISSION_CONFLICT`), so a
  released PO (a rejected intent contradicted by a late order) can never lead to another create. "Never submitted"
  cannot be guaranteed retroactively for evidence that had not arrived; it is flagged when it does.

### 3. Terminal states point at their evidence
`submission_intents.confirmed_attempt_id | confirmed_lookup_id | rejected_attempt_id` (migration 0011). The guard
trigger refuses `confirmed` unless exactly one names a verified receipt of this intent checked against its command
hash and dataset, and refuses `rejected_no_create` unless it names this intent's own REJECTED answer, the same one the
proof names. The references are immutable. Reference, intent status, case transition and job completion commit in
one transaction. The case trigger refuses `submitted` unless the latest intent is `confirmed`, `submission_rejected`
unless it is `rejected_no_create`, and a move out of `submission_hold` that the intent's state does not support. So
no status change, API or SQL path can turn an unknown outcome into a success or a rejection.

### 4. Retry policy and two budgets (SU-08)
`harbor/retry_policy.py` is pure (counts, times and a random draw in; a plan out).
- **Backoff** before retry n: 5 s x 2^(n-1), capped at 300 s, plus 0-25 % jitter, capped again. Never under 5 s, never
  over 5 min. **Retry-After** is honored: the wait is the longer of the two.
- **Dispatch budget:** at most 8 POSTs (attempt rows) per window. The ninth POST is never sent.
- **Reconciliation budget:** at most 9 lookups authorized per window, counted from the authorization rows (so a crash
  after the request still counts). When the eighth POST's outcome is uncertain, one more claim may look the order up
  and confirm it; it may not POST.
- **Window:** 30 minutes, anchored at the window's first claim (the job's first claim, or the first after a manual
  resume), so crashes before any attempt still run its clock. Nothing is scheduled after the deadline (the last claim
  is placed 5 s before it), and a claim that starts after the deadline exhausts without calling the destination.
- `MAX_CLAIMS` (3) applies only to a pending intent's claims in the window (crashes before the first dispatch). It
  never stops a retry: the 5xx test makes nine claims.
- A Retry-After that does not fit the remaining window, or above 86,400 s (`TOO_LONG`, typed by the adapter), exhausts
  now (`THROTTLE_EXCEEDS_WINDOW`). Absent or unusable values use the backoff.
- The destination's deadline is kept whole: a two-day Retry-After is a `remote_not_before` two days out (the adapter
  returns the deadline with `TOO_LONG`, and the outcome row records it as `retry_until`). A wait no timestamp can hold
  (`inf`, `1e300`) is kept as `remote_wait_unresolved`, never as a shorter one. A deadline only ever grows.
- **Exhaustion:** job `exhausted` (new), case `submission_hold` with `SUBMISSION_BUDGET_EXHAUSTED` or
  `THROTTLE_EXCEEDS_WINDOW`, intent untouched. The event records `remote_outcome`, derived from explicit evidence only: `created` if any answer or
  lookup (from any worker) saw an order, `not_dispatched` with no attempt, `not_created` only if every attempt has an
  answer whose class guarantees no create (throttled, conflict, invalid, rejected), otherwise `unknown`.
- The destination's wait is kept on the job (`remote_not_before`), separately from the resettable budget.
- UNKNOWN now schedules a retry (job `retry_scheduled`, case and intent `outcome_unknown`); a reclaim after dispatch
  reconciles instead of holding. CONFLICT and INVALID still hold: the key's result is final.

PRD 11's job ledger maps to: queued = `queued`, leased = `running`, succeeded = `done`, retry-scheduled =
`retry_scheduled`, exhausted = `exhausted`; `held` is a decision that needs a person.

### 5. Manual resume (administrator only)
`POST /api/submissions/{intent_id}/resume {reason, client_request_id}`, capability `submission.resume` (administrator
only; reviewers keep `case.resume` for extraction holds).
- Continues the same intent: same job, key and stored bytes; never builds a payload or mints a key.
- Requires a reason (3-500 characters), kept in `submission_resumes` (append-only).
- **Once per hold:** recorded against the job's fencing token while held (`UNIQUE (job_id, held_token)`), under the
  job row lock. A concurrent or later second resume of the same hold gets the first back (`already_resumed`) and
  resets nothing; the same request id replays; a request id reused for another submission is refused.
- Only for holds a retry can change: `SUBMISSION_BUDGET_EXHAUSTED`, `THROTTLE_EXCEEDS_WINDOW`,
  `WORKER_LOST_BEFORE_DISPATCH`, and 0010's `OUTCOME_UNKNOWN` / `WORKER_LOST_AFTER_DISPATCH`. Never a hash mismatch,
  receipt mismatch or conflict, or a destination conflict or invalid request.
- Never schedules before `remote_not_before`, and refuses (`REMOTE_WAIT_UNRESOLVED`) while the destination's wait is
  unresolved. Lifting an unresolved wait needs its own decision (RC1-750's operator controls); 749 has no override.
- The case moves where the evidence allows (and the database checks): pending -> `approved`; every attempt proven not
  created -> `submitting`; otherwise -> `outcome_unknown`, so the first claim reconciles before any POST.
- New case edges: `outcome_unknown -> submitted | submission_rejected | submission_hold`, `submission_hold ->
  approved | submitting | outcome_unknown`.

### 6. Migration of 0010's unscheduled throttles
A NULL `not_before` meant two things in 0010; the outcome's recorded reason tells them apart.
`submission_backfill_unscheduled_throttles()` (run once by 0011, kept so tests can run it on 0010-shaped rows):
`Retry-After above 86400 s` -> job `exhausted` `THROTTLE_EXCEEDS_WINDOW`, case `submitting -> submission_hold` (actor
`migration:0011`, `remote_outcome: not_created`). 0010 did not record how long that wait was, so it is kept as
`remote_wait_unresolved` rather than assumed to be a day, and an ordinary resume refuses it. Absent or unusable ->
`not_before` = the answer + 5 s. Then a CHECK requires every `retry_scheduled` job to carry a `not_before`. 0010 holds
(`OUTCOME_UNKNOWN`, `WORKER_LOST_AFTER_DISPATCH`) are left held for an administrator to resume.

### 7. Boundaries
- RC1-767: reopening after a verified no-create rejection (automatic, a new revision before replacement approval,
  the `UNIQUE (revision_id)` question), and an end-to-end replacement approval refused while a conflict is open.
- RC1-750: pausing dispatch, the audit timeline, actionable holds on screen, health, resolving conflicts, fencing jobs
  on dataset reset.

## Measured, no model spend
All on local Postgres and the sandbox; CI runs the same tests.
- **Recovery measurement** (`tests/integration/test_recovery_measurement.py`): 21 approved submissions through the
  production path (paste, stubbed extraction, corrections, live-facts validation, the approval API, the worker's
  claims, attempts, lookups and recovery), each with a fresh destination dataset and its own PO, 3 each of: response
  dropped after commit; answer lost in transit with lookups lagging; worker killed (SIGKILL) after the answer arrived;
  429 x3; 503 x2; two live workers after lease expiry; the destination replaying the request concurrently.
  **9 lost responses injected, 21 orders for 21 logical orders, 0 duplicate orders, 21 submitted, 0 submitted without
  a verified receipt of their own intent**, reservations equal to the approved base quantities, one key per intent.
- **Recovery tests** (`tests/integration/test_submit_recovery.py`):
  - AT-20: dropped after commit (a real socket timeout) -> retry scheduled -> the lookup confirms; one POST, one order.
  - AT-21: killed after the answer -> the reclaim's lookup confirms with no second POST; killed after attempt start
    (nothing reached the destination) -> lookup misses, the same key creates once (`test_submit_worker.py`).
  - AT-22: two live workers after lease expiry, in both orders of arrival: one order, two requests under one key, the
    late answer fenced out and kept as `applied = false` evidence that agrees.
  - AT-23: 429 x3 honors Retry-After then backs off (7, 10, 20 s); 429 x11 exhausts after 8 POSTs, remote outcome
    `not_created`, zero orders, then resume creates once; 503 x8 exhausts after 8 POSTs and a final lookup, remote
    outcome `unknown`, then resume reconciles first and creates once; the final lookup confirms an eighth attempt that
    committed; a claim after the window exhausts without calling; a Retry-After beyond the window exhausts and a
    resume cannot schedule before it.
  - AT-24: answer lost, lookup not visible for 120 s -> the same key replays the original order; two POSTs, one key,
    one order.
  - Rejection while reconciling: `outcome_unknown -> submission_rejected`, the proof naming the second attempt.
  - Contradictions: a created answer landing before a rejection is decided -> `RECEIPT_CONFLICT`, PO kept; after the
    rejection -> audited conflict that blocks approval of the PO; a wrong receipt arriving after a confirmation ->
    receipt and PO kept, conflict and `ALERT`; the race the lock closes (a verified lookup in hand, a wrong receipt
    recorded first) -> held, not confirmed; a stale lookup is kept as evidence.
  - Evidence behind terminal states: confirming on an UNKNOWN answer or rejecting with a forged proof is refused by the
    database; `submitted` and `submission_rejected` through `states.transition` without the evidence are refused.
  - Resume: 403 for viewer, reviewer, approver; reason required; six concurrent resumes make one; replay; request id
    reuse refused; `RECEIPT_MISMATCH` not resumable.
  - Hostile lookups: a planted secret and `1e400` in a lookup never reach logs, events or results and are kept in the
    lookup row.
  - The 0011 backfill on 0010-shaped rows, for a wait above a day (unresolved) and an unusable one.
  - From the review of 793b145, each failing on that commit: a 172,800 s Retry-After stays two days through a resume;
    an `inf` wait is unresolved and resume is refused; nine workers SIGKILLed after their lookup request spend the
    nine lookups, and the tenth claim exhausts without calling; a late CREATED answer from a worker that lost its claim
    confirms at a claim after the deadline with no lookup or POST (and `remote_outcome` reads `created`, not
    `not_created`).
- `tests/test_retry_policy.py`: backoff bounds, Retry-After, both budgets, the window, typed Retry-After problems, the
  lookup classifier.
- The canonical, identity, payload and submission measurements are unchanged and green.

"Exactly once" is not claimed. 749 shows one order per approved intent in every case above, read at the destination
after every worker and fault settled.

## Consequences
- 748 tests changed on purpose: UNKNOWN schedules a retry instead of holding; a reclaim after dispatch reconciles
  (killed after attempt start: created once; killed after the answer: confirmed by lookup); a late answer is evidence
  that can confirm.
- The local dev database is still at 0007; 0008-0011 apply with `python -m harbor.db`.
- RC1-767 must refuse a replacement approval while a submission conflict is open on the PO, end to end.
