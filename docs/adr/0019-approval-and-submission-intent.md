# 19. Approval of the exact revision and the submission intent

Status: Proposed (RC1-747, 2026-12-09). Stays Proposed until Reid reviews the implementation.

## Context
PRD AP-02..05, SU-01/02, NF-04 and AT-16..19/30: an approver commits exactly the payload they reviewed, and that
approval, an immutable submission command and its job are durable together. RC1-746 left
`harbor.readiness.approval_readiness` as the approval predicate (case row `FOR NO KEY UPDATE`, then identity keys,
then `clock_timestamp()`), and the freeze states from migration 0007 that nothing entered yet.

What the code showed before building:
- No order-1.0 payload builder existed outside a test helper. The validation report's `order` already holds the
  customer, ship-to address id, per-line SKU, unit, quantity, base quantity, authoritative price and line amount, and
  the subtotal. The sandbox contract requires `traceability.approval_id`, which cannot exist when the preview is shown.
- Five raw `UPDATE cases SET status` statements (four in the worker, one in identity). No transition function, no
  audit of state changes.
- The ruleset is `validate-1.1` since RC1-746; approval reads `harbor.validation.RULESET_VERSION`, never a literal.

The design was agreed on RC1-747 on 2026-12-09 with Reid's requirements, incorporated below. Reject moved to
**RC1-764** (blocks RC1-757), together with its capability, job cancellation and identity release.

## Decision

### 1. Two hashes: business payload and command
- `harbor.submission.build_business` returns the order-1.0 payload **without** `traceability`, and its SHA-256 (the
  *business hash*). The preview shows it, and the approver confirms that hash.
- Approval adds server-generated `traceability` {case_id, revision, approval_id} to make the *command*, and stores the
  command and its SHA-256 (the *command hash*, the value the ERP's receipt carries). The approval stores both hashes.
- Removing `traceability` from the stored command reproduces the approved business payload byte for byte (tested).
- RC1-748 dispatches the stored command as stored. It never rebuilds it.

### 2. Pinned inputs, checked relationships
The payload is built from exactly one revision, its latest report, the case's identity row, and the reference
version recorded in the revision's `rule_versions`, never a hard-coded `reference/v1`. The server checks:
- the report belongs to the revision, uses the revision's reference version and the current ruleset;
- the identity row was computed on that revision, the case is the logical case, and the report's customer and PO
  agree with it;
- the facts came from the ERP and name a dataset; the ship-to address belongs to the customer in that reference;
- every line is resolved and priced, and the subtotal is the sum of the line amounts.
A broken relationship refuses approval (`INPUTS_INCONSISTENT`); it never builds a best-effort payload.

**External reference.** `HOS-` + the first 32 hex digits of SHA-256 over canonical JSON
`["xref-1", scope, customer_id, po_normalized, po_norm_version]`. The encoding version is stored with each intent.
Every case of one logical PO gets the same reference, so the ERP's external-reference uniqueness is the last guard
(SU-03). If an earlier intent exists for the same identity, its stored reference is reused rather than recomputed,
so a replacement intent (SU-07, RC1-748/749) keeps it even if the encoding changes.

**Idempotency key.** `harbor-intent-<intent uuid>`, one per intent, fixed for every retry of it.

### 3. The approval transaction
`POST /api/cases/{id}/approve {revision, report_id, payload_sha256, client_request_id}`, capability `case.approve`.
The client's values are compared, never trusted. The lock order is the shared protocol of ADR 0017:
1. Authorization (FastAPI dependency, before anything runs), then the case must exist in the caller's scope (404).
2. Exact request replay (below), checked before and again after the case lock.
3. Case row `FOR NO KEY UPDATE`.
4. `approval_readiness(lock=True)`: identity advisory locks, pending validations, report, freshness against
   `clock_timestamp()`, identity blockers.
5. Compare: a stale `revision` gets the RC1-746 409 body; a `report_id` that is not the latest gets 409
   `REPORT_SUPERSEDED`; a recomputed business hash that differs gets 409 `PAYLOAD_CHANGED` with the server's payload.
6. No open intent for the identity on another case (`PRIOR_SUBMISSION_UNRESOLVED`; the unique index is the guard).
7. Insert approval, intent, `submit` job, the request record; transition `draft_ready -> approved`; commit.
All of 3-7 is one transaction. A refusal writes nothing.

`approvals.approved_by` must match `okta:<sub>` or `dev:local` (CHECK), so no service or model identity can approve.
Nothing under `harbor/extraction` may import the approval or submission modules (boundary test).

### 4. Requests, replays and confirmations
- **Request fingerprint**: SHA-256 of canonical `["approve-1", scope, case_id, revision, report_id, payload_sha256]`.
  `approval_requests (actor, client_request_id)` is the primary key.
- **Exact replay** (same actor, request id and fingerprint): the original result, with the intent's current status,
  even if the case has since moved on (approved, submitting, outcome_unknown, submitted, submission_rejected).
- **Same request id, different fingerprint**: 409 `REQUEST_ID_REUSED`. Nothing about the other request is revealed.
- **Concurrent use of one request id on two cases**: the case lock does not serialize them, so the primary key does.
  The loser's transaction rolls back; it re-reads the winning request and answers with its replay or
  `REQUEST_ID_REUSED`, never a 500 and never the other case's result.
- **Another approver confirming an already-approved revision** (case approved, submitting, outcome_unknown or
  submitted, and revision, report id and business hash all equal the active approval's): 200 with the existing
  approval and intent, `outcome: already_approved`. It records a `confirmed_existing` request for that approver and
  creates no approval or intent; the approval stays attributed to whoever made it.
- **A different confirmation on such a case**: 409 `ALREADY_APPROVED` with the existing approval's revision and hash.
  It never creates another intent.
- `submission_rejected`, `rejected`, `linked_repeat` and the processing states refuse as not reviewable.

### 5. Intents: immutable command, one open intent per logical PO
`submission_intents` stores the command, both hashes, the external reference and its encoding version, the dataset,
the idempotency key and a status (`pending | dispatching | outcome_unknown | confirmed | rejected_no_create`; RC1-747
writes only `pending`). A trigger refuses deletes and any change to everything except status, proof and timestamps.
Status changes follow a fixed edge set and nothing leaves `confirmed` or `rejected_no_create`.

Partial unique indexes on (scope, customer, normalized PO), on (dataset, external reference) and on case, all
`WHERE status <> 'rejected_no_create'`. Only a verified no-create rejection releases them: that status requires a
proof whose classification is `REJECTED` with `no_order_created` and `no_stock_reserved` both true (CHECK). Status
cannot become an escape hatch: no other status releases the index, and the proof cannot be removed.

### 6. One path for business state (PRD 14)
`harbor.states.transition(conn, case_id, to, actor=, reason=, ref=)` is the only writer of `cases.status`. It sets
a transaction-local context naming the case, the from and to states, the actor and reason, then updates the row. A
trigger on `cases`:
- refuses a status change without a context that matches that case and edge, so a direct SQL update along an
  *allowed* edge is refused like a forbidden one;
- refuses an edge not in `case_transitions` (itself append-only);
- writes the `case_events` row in the same statement and clears the context, so every successful change has its
  event and a context cannot be reused.
New cases must start as `received`. The five existing writers move to `transition`; behavior is unchanged.
Edges today: received -> extracting; extracting -> draft_ready, technical_hold, needs_manual; technical_hold ->
received; draft_ready -> linked_repeat, approved. RC1-748 and RC1-764 add theirs with their migrations.
Tests that need a state no code reaches yet (submitted, outcome_unknown, ...) set it with the trigger disabled
inside one test transaction; no bypass exists in application code.

### 7. Approval preview (advisory)
`GET /api/cases/{id}/approval`, capability `case.read`, reads one coherent snapshot (`REPEATABLE READ`, read only):
readiness (unlocked), the revision number and hash, the report id, hash, facts time, age and expiry, the business
payload and its hash (or null with the reason it cannot be built), per-field and per-line evidence with the
reviewer's selections, corrections and acceptances, the report's warnings, and any existing approval and intent.
Every check is repeated inside the approval transaction; the preview decides nothing.

### 8. Failure injection
Kill tests (SIGKILL, the worker thread parked after the kill, as in RC1-741):
- **between the inserts and COMMIT**: no approval, intent, job or event; the case is still `draft_ready`; a retry
  with the same request id makes exactly one of each;
- **after COMMIT, before the response and any claim**: all rows are present; the retry replays; a fresh process's
  `harbor.submission_jobs.claim` claims the job with fencing token 1, and the claimed intent's command hash equals the
  approval's.
"Atomic" is used for this transaction only because both pass. AT-19's end-to-end submit is RC1-748's.

## Measured, no model spend
- `tests/test_submission.py` replays the 36 frozen Haiku 5.5 (effort medium) dev extractions through the production
  revision build, validation and `build_business`. **18 of 36 runs validate approvable** (DG-03 3, DG-04 6, LF-01 3,
  LF-02 3, SD-01 3): exactly the dev cases whose canonical outcome is `ready`, and none of the `needs_review` ones.
  The count and the set are pinned, so the test cannot pass with zero. All 18 completed commands, traceability
  included, validate against the sandbox's own `OrderPayload`, and Harbor's, the adapter's and the sandbox's hashes
  agree byte for byte. The measurement stamps snapshot facts as ERP facts of a test dataset; provenance is checked
  separately at approval.
- `tests/integration/test_approval.py` (Postgres + S3):
  - **Transaction:** one approval, intent, submit job, `draft_ready -> approved` event and request record; the stored
    command minus traceability equals the previewed payload, and its hash is the stored command hash.
  - **Refusals write nothing:** stale revision (the RC1-746 409 body with the diff), superseded report, changed
    payload, pending validation, old facts, snapshot facts without ERP provenance, a `service:` actor (CHECK).
  - **Requests:** exact replay after the case moved to submitting, outcome_unknown, submitted and
    submission_rejected; request id reuse with each confirmed field changed; a second approver in approved,
    submitting, outcome_unknown and submitted gets the existing intent and is recorded as `confirmed_existing`; a
    different confirmation gets `ALREADY_APPROVED`.
  - **AT-16:** 8 concurrent approvals plus a double click with one request id give one approval, one intent, one job,
    one event and 9 request records. One request id on two cases at once: the second waits on the primary key and gets
    `REQUEST_ID_REUSED` (verified to fail as a raw `UniqueViolation` with the handler removed).
  - **Races:** a correction and a revalidation wait for an approval in flight and are refused once it commits; an
    amendment waits on the identity key and records the logical case as frozen.
  - **AT-18/30:** viewer, reviewer and administrator get 403 and nothing is written; another scope and a guessed id
    get 404 on the preview and the approval.
  - **State path:** a direct update along an allowed edge is refused; a forbidden edge is refused through
    `transition`; a context is used once and cannot name another case; a case must start `received`; events and edges
    are append-only.
  - **Intent:** command, key and reference cannot change; pending cannot jump to confirmed; a no-create
    rejection without a complete proof is refused; nothing leaves `rejected_no_create`; all three open-intent indexes
    are partial on `status <> 'rejected_no_create'`.
  - **Crash injection:** both kill tests pass (process exit by SIGKILL asserted). Killed before COMMIT: nothing
    written, case still `draft_ready`, the retry makes exactly one of each. Killed after COMMIT: everything present,
    the retry replays, and a fresh claim gets fencing token 1 with the approved command hash and key.
- `tests/test_validation.py` (the canonical measurement) and `tests/test_identity.py` are unchanged and green. 557
  tests in all.

## Consequences
- RC1-748 claims `submit` jobs with `harbor.submission_jobs.claim`, sends the stored command under the stored key,
  and adds the submission edges (approved -> submitting -> submitted / outcome_unknown / submission_rejected).
- RC1-764 adds reject, its capability, cancellation and identity release on top of `transition`.
- RC1-760 renders the preview and posts back `revision`, `report_id` and `payload_sha256`.
