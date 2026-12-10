# 20. The submission worker: one bounded dispatch, verified or safely stopped

Status: Proposed (RC1-748, 2026-12-09). Stays Proposed through implementation review.

## Context
RC1-747 commits an approval, an immutable submission intent (stored `order-1.0` command, business and command hashes,
`external_ref` under `xref-1`, idempotency key `harbor-intent-<uuid>`, status `pending`) and a queued `submit` job
in one transaction. Nothing claimed submit jobs. The sandbox ERP and adapter exist (ADR 0012, contract v1.1).

What the code showed before building:
- The command is a `jsonb` column, so no stored bytes exist, and the adapter posted `json=payload`: httpx encodes
  compactly but in dict order, so the request bytes were not the bytes that were hashed. The sandbox hashed its own
  pydantic dump; nothing had compared that hash with `command_sha256`.
- `verify_receipt` recomputed the expected hash from whatever dict it was given, never compared `dataset`, tolerated
  a missing `accepted` payload, and had no `price_unit` to compare (receipt lines did not carry it).
- The adapter's replayed-success rejection path checked `rejected` and `no_order_created` but not
  `no_stock_reserved`; non-object JSON or a non-numeric `Retry-After` raised.
- The only hold state, `technical_hold`, has one edge: `-> received`, the extraction resume. An approved case put
  there would have a path back to re-extraction.
- `harbor.submission_jobs.claim` reclaims `running` jobs whose lease expired, so a crash after dispatch would hand
  the job to a second worker.

Design agreed on RC1-748 on 2026-12-09 with Reid's adjustments, incorporated below.

## Decision

### 1. Attempts are evidence, committed on both sides of the call
`submission_attempts` (one row per authorized dispatch) and `submission_attempt_outcomes` (at most one per attempt),
both append-only (migration 0010).
- **Attempt start**, one transaction: fence the claim, lock the intent, require `pending`, check that the stored
  command's canonical bytes hash to the stored `command_sha256`, insert the attempt (bound to job id and fencing
  token; a trigger requires the intent's key and command hash; a CHECK requires body hash = command hash), move the
  intent `pending -> dispatching` and the case `approved -> submitting`. Committed before any byte is sent.
- An attempt row proves the dispatch was **authorized and may have happened**, not that any byte reached the
  destination (tested: killed at `started`, the sandbox received nothing).
- **Dispatch** happens outside any transaction: one call, 10 s timeout.
- **Outcome**, one transaction: fence again, require the intent still `dispatching`, insert the outcome
  (`applied = true`), move intent, case and job by class (section 3).

### 2. The stored bytes, never a rebuild
The worker sends `canonical_bytes(stored command)` (sorted keys, compact, UTF-8, the encoding every hash in the
system uses) as the request body under the stored key. Before sending it checks the bytes hash to the stored
`command_sha256`; on a mismatch it sends nothing (section 4). `verify_receipt` takes the stored hash and the
intent's dataset explicitly.

To prove byte equality at the destination, the sandbox (contract v1.2) logs the SHA-256 of every create request's
raw body in `received_requests`. That is simulator-only ground truth for tests; the order API never returns it, and
production reconciliation (RC1-749) must rely on the public contract.

### 2a. Hostile answers are evidence, never a crash, never a log line
Found in review of 225d000 (three fixes before merge):
- **Parsing.** `harbor.erp.parse_response` turns a non-finite number (`1e400`, `NaN`, `Infinity`) into the marker
  string `<non-finite number>` and replaces NUL and unpaired surrogates (escapes like `\ud800`, in keys or values)
  with U+FFFD, so the body can always be hashed and stored as `jsonb` (second review, 92fc9bd: a lone surrogate
  made Postgres refuse the outcome row with `InvalidTextRepresentation`).
  Before, `1e400` parsed to infinity and hashing the accepted payload raised `ValueError`, killing the worker before
  the outcome was recorded. Anything that is not JSON (including nesting deep enough to exhaust the parser, or an
  integer beyond Python's digit limit) is UNKNOWN. Whenever the stored body is absent or not a faithful copy, the
  outcome row keeps the bounded raw text (`response_raw`, at most 65,536 characters). `verify_receipt` treats an
  unhashable `accepted` payload as a mismatch, not an exception. A success whose `order_id` is not a plain
  identifier is UNKNOWN.
- **Retry-After bound.** A wait above 86,400 s (1 day), like any unusable value, is THROTTLED with no scheduled
  time and the reason recorded. Before, `1e300` reached Postgres interval arithmetic, failed, and rolled back the
  outcome transaction.
- **Logs.** Case events, job hold reasons, results and log lines carry identifiers, classifications and stable
  codes only: receipt problems have value-free codes (`MISMATCH:subtotal`, `LINE_MISMATCH:L1.amount`, built from
  field names and the approved line references), destination error and reason codes are repeated only if contract v1.2
  defines them (`harbor.erp.ERROR_CODES`, `REJECTION_CODES`; a test checks the lists against every code the
  sandbox sends), else `UNRECOGNIZED`. A shape check was not enough: a code-shaped value such as
  `CUSTOMER_SECRET_123456` passed it (second review). and `detail` never quotes a received value. The
  received values stay in the outcome row (and a rejection's proof on the intent).

### 3. Outcome mapping

| Adapter class | Intent | Case | Job |
|---|---|---|---|
| CREATED, receipt verified | `confirmed` | `submitted` (receipt in the outcome row) | done |
| CREATED, receipt problems (AT-27) | `outcome_unknown` | `submission_hold`, `RECEIPT_MISMATCH`; log `ALERT` | held |
| REJECTED, all three guarantees (AT-25) | `rejected_no_create` + proof | `submission_rejected` | done |
| CONFLICT / INVALID | `outcome_unknown` | `submission_hold`, `CONFLICT:<code>` / `INVALID:<code>` | held |
| THROTTLED | stays `dispatching` | stays `submitting` | `retry_scheduled`, `not_before` = now + Retry-After |
| UNKNOWN | `outcome_unknown` | `outcome_unknown` | held, `OUTCOME_UNKNOWN` |

- CONFLICT and INVALID prove nothing was created **by this request**, not that no order exists for the logical PO
  (`EXTERNAL_REFERENCE_EXISTS` means one does), so the intent keeps its uniqueness reservation.
- THROTTLED is proven no-create for this request, so nothing says the remote outcome is unknown: the case stays
  `submitting` and the job is `retry_scheduled` with the destination's wait time. No claim picks it up; RC1-749
  retries it with the same key.
- The `ALERT` log line is the 748 half of PRD 16's alert; the monitor belongs to RC1-754/757.

### 4. Holds before dispatch leave the intent pending
A command whose bytes no longer hash to its approval (`COMMAND_HASH_MISMATCH`) or a job claimed more than three
times without reaching an attempt (`WORKER_LOST_BEFORE_DISPATCH`): no attempt row, intent stays `pending`, job
`held`, case `approved -> submission_hold` with `"dispatched": false` in the event.

### 5. Reclaimed jobs and late outcomes
- Intent still `pending` on reclaim (crash after claim, before attempt start): dispatch normally. AT-19.
- Intent `dispatching` or `outcome_unknown` on reclaim: never dispatch again here. Intent to `outcome_unknown`, case
  to `outcome_unknown`, job `held` `WORKER_LOST_AFTER_DISPATCH`, with the last attempt and any late outcome named
  in the event.
- The original worker returning after a takeover: its fenced transaction raises and rolls back; it then writes its
  outcome alone, in a separate transaction, with `applied = false`, bound to the original attempt and token (a
  composite foreign key). Nothing else changes. Writing the same outcome again is a no-op; a different outcome for
  the same attempt is refused. Both orders of arrival are tested.
- Lock order everywhere: job row (`fence`, FOR UPDATE), then intent row (FOR UPDATE), then case row
  (`states.transition`, FOR NO KEY UPDATE). Approval creates the intent and job inside its case-locking
  transaction, so no submission transaction can see them earlier.

### 6. States
- New case status `submission_hold`. It is frozen (`identity.FROZEN`: revisions refused `CASE_FROZEN`), keeps the
  intent's uniqueness reservation, counts as having an intent for approval confirmations, and has no outgoing edge in
  748: no extraction resume (`technical_hold` is never used for submission). Resuming is RC1-749/750.
- New case edges: `approved -> submitting | submission_hold`; `submitting -> submitted | submission_rejected |
  outcome_unknown | submission_hold`. No new intent edges: 0009's guard already allows what 748 uses.
- New job state `retry_scheduled` (submit jobs only) and column `not_before`.

### 7. Worker wiring and the model boundary
- `harbor.submit_worker` holds the logic. `harbor.worker.work_one` takes submit jobs first (one bounded call; PRD 16
  warns when an approved intent waits five minutes), then extraction, then validation, when given a destination
  (`orders=`). Without one it leaves submit jobs queued and untouched.
- `harbor.worker.main` refuses to start without `HARBOR_ERP_URL`/`HARBOR_ERP_TOKEN`, and refuses a destination that
  does not declare the four required capabilities.
- `tests/test_boundary.py`: nothing reachable from `harbor.submit_worker` is an extraction module, `harbor.worker`,
  `harbor.spend` or `harbor.cost`, and no file on that path imports the model SDK.

### 8. Boundary with RC1-749
748 does one bounded dispatch per claim, confirms only on a verified receipt, and preserves a rejection or an
uncertainty without acting on it. RC1-749 owns lookup by external reference, retries with the same key, backoff and
Retry-After, resuming `retry_scheduled` and held jobs, reconciling late outcomes, AT-20/21/22/24, and reopening a
case after a verified no-create rejection (SU-07). Nothing in 748 mints a new key.

## Measured, no model spend
All on local Postgres and the sandbox; CI runs the same tests.
- **Frozen dev commands** (`tests/integration/test_submit_measurement.py`): the 18 approvable runs of the 36 frozen
  Haiku 5.5 extractions, built by the production path and sent by the worker's own `dispatch`.
  - Isolated (a fresh destination dataset per run): 18 of 18 created, 18 receipts verified, each run exactly one
    order, reservations equal to the command's base quantities per SKU, and the received body's SHA-256 equal to the
    command hash every time.
  - Shared (all 18 into one fresh dataset, a key each): 5 logical orders (distinct external references), 5 orders
    at the destination, 13 `CONFLICT EXTERNAL_REFERENCE_EXISTS`, reservations equal to the 5 created orders only.
- **Worker tests** (`tests/integration/test_submit_worker.py`, through the real approval API with the dev-local approver):
  - AT-01: the wire bytes equal the canonical bytes of the stored command; their hash equals the stored command hash,
    the attempt's body hash, the sandbox's raw-body hash and the sandbox's `payload_sha256`; the sandbox's accepted
    payload equals the stored command; one order, reservations equal to the base quantities.
  - AT-25 (`reject_before_create`, `change_price`, `change_stock`): `rejected_no_create` with proof, no order, no
    reservation moved.
  - AT-27 (wrong subtotal, dropped line, changed quantity, wrong hash): held, never submitted, one order at the
    destination, an `ALERT` line.
  - 429 (`retry_scheduled`, Retry-After 7 s kept), 503 (unknown, no order), a real-socket timeout after commit
    (unknown, one order), another key's order for the external reference and a retired dataset (held), and five
    malformed answers (none release the intent).
  - Holds before dispatch: nothing sent, no attempt, intent `pending`.
  - Crashes (SIGKILL): after claim, a fresh worker submits once (AT-19); after attempt start, nothing was received
    and nothing is sent again; after the answer, one order and nothing sent again.
  - Late outcomes: the original worker returning after a takeover, in both orders of arrival, leaves its answer as
    evidence only.
  - Hostile answers through the worker: `1e400`, `-1e400`, `NaN`, `Infinity` in a receipt are recorded (raw text
    kept) and the case held `RECEIPT_MISMATCH`; NUL characters and an unparseable body are stored; a Retry-After of
    `1e300`, `86401`, year 9999 or `nan` keeps the throttle with no schedule. A planted secret in a receipt, a
    rejection, a conflict code, a Retry-After header and a 5xx body never appears in logs, results, case events or
    hold reasons, and is present in the outcome record; so does a code-shaped secret as a rejection, conflict,
    invalid-request and 5xx code. Unpaired surrogates in keys and values, in a receipt and in an error body, are
    persisted with the raw text kept; the receipt still verifies when only uncompared fields were damaged, and is
    held when a compared field was.

"Exactly once" is not claimed. 748 shows one order per approved intent in the cases above, read at the destination.
Recovery under concurrency and lost responses is RC1-749's.

## Consequences
- `submission_hold`, `outcome_unknown` and `retry_scheduled` cases wait for RC1-749/750 to resume them; until then an
  operator sees them and their attempt evidence, and nothing retries automatically.
- The sandbox now runs its create route as async (to read the raw body) and calls the same code in a thread.
- Fly/Neon for the sandbox stays deferred to RC1-757; everything here is local and CI.
