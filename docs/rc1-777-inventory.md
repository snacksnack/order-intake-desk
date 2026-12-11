# RC1-777 conflict inventory

Inspected before drafting ADR 0028. Base: `24b1c2f` (current `origin/main`, PR #46 merged),
2026-12-11. No implementation changes. RC1-777's Jira criteria and the PRD v1.0 DOCX
attachment on RC1-738 (attachment 10135, downloaded through Jira REST) were read.
PRD §16 requires support decisions to name their evidence and prohibits a new key for an
uncertain outcome. NF-07 preserves bounded reconciliation while dispatch is paused.

## Writers and evidence

There is one application INSERT, `submit_worker._record_conflict`, and no separate SQL
conflict producer. `submission_conflicts_lock` is a BEFORE INSERT lock trigger, not a
producer. The insert is unique on `(intent_id, trigger_ref)`; repeat insertion of that
pair does nothing. Production callers are:

| Caller | When | `trigger_ref` | Locks held before insertion |
|---|---|---|---|
| `begin -> _decide` | Saved evidence decides conflict on a new claim, before network budget checks | `claim:<job_id>:<fencing_token>` | job FOR UPDATE, intent FOR UPDATE, case FOR NO KEY UPDATE, identity advisory |
| `after_lookup -> _decide` | Current claim records a lookup and finds conflict | `lookup:<lookup_id>` | job, intent, case, identity |
| `finish -> _decide` | Current claim records a POST outcome and finds conflict | `outcome:<attempt_id>` | job, intent, case, identity |
| `after_lookup` stale fallback -> `_late_evidence` | Lost claim's answer contradicts a terminal intent | `lookup:<lookup_id>` | intent, case, identity; failed fenced transaction has rolled back, no job lock |
| `finish` stale fallback -> `_late_evidence` | Lost claim's answer contradicts a terminal intent | `outcome:<attempt_id>` | intent, case, identity; no job lock in fallback |

`_late_evidence` does not decide nonterminal intents: it saves the answer for a later
claim. Terminal evidence is never discarded because the sender lost its lease.
`_record_conflict` reads other open intents for alerts, but does not lock or cancel them.
None of these conflict-writing paths takes the dispatch control lock. The POST path
takes that lock shared, after identity, only after the conflict guard passes.

Each conflict records its intent, case, `(scope, customer_id, po_normalized)`, status at
detection, codes, `trigger_ref`, `detected_by`, timestamp, and an evidence JSON object:

- `outcomes`: **attempt IDs**, naming `submission_attempt_outcomes.attempt_id`. Includes
  all CREATED and REJECTED answers used in that verdict, not UNKNOWN/throttle answers.
- `lookups`: lookup IDs naming FOUND `submission_lookup_outcomes`, not NOT_VISIBLE reads.
- These JSON references are not foreign keys today. Reconstructing a resolution must
  validate their ownership and also read all other evidence, including unanswered authorizations.
- Attempt outcomes bind through attempts to intent, command hash and dataset. Lookup
  outcomes bind through lookup authorizations to intent, dataset, external reference and
  command hash. `applied=false` evidence is still evidence.

| Code | Actual `verdict()` predicate |
|---|---|
| CREATED_AND_REJECTED | At least one CREATED/FOUND answer and one REJECTED answer |
| ORDER_IDS_DIFFER | More than one distinct order ID among CREATED/FOUND answers, including unverified answers |
| RECEIPTS_DISAGREE | At least one verified receipt and at least one unverified CREATED/FOUND answer |

Codes can overlap. Only unverified receipts, without another contradiction, are a
RECEIPT_MISMATCH hold, not a `submission_conflicts` row. That separate repair is not
silently included in this story.

## Readers and blocked actions

All eight direct readers currently equate any conflict row with an open conflict. The
five SQL readers below use the identity lock. Later migrations replace functions rather
than creating additional active readers.

| Reader | Blocked action / current behavior |
|---|---|
| `readiness.submission_conflict` | Approval readiness returns SUBMISSION_CONFLICT; readiness with locking takes case then identity |
| `approval._submission_conflict` | Approval refuses the PO; approval uses case then identity, and creates new intent/job only afterward |
| `submit_worker.open_conflicts` | `_start_attempt` holds SUBMISSION_CONFLICT before authorizing a POST, job -> intent -> case -> identity; no control lock reached |
| `case_reopenings_check` (0012) | Refuses reopening record for latest rejected intent while conflict exists |
| `submission_intents_replacement` (0012) | Refuses new intent on the PO; also requires every older intent to be rejected with its invalidation and keeps the external reference |
| `submission_attempts_match_intent` (0012) | Refuses authorization INSERT while any conflict exists, even for an already-committed replacement intent |
| `cases_transition` (latest 0014) | Refuses submission_rejected -> draft_ready with an open conflict, in addition to requiring the reopening and rejected latest intent |
| `submission_record_rejection` (0012) | Records approval invalidation with blocking conflict IDs and skips the reopening when conflict exists |

Additional restrictions are not all conflict-table reads:

- `rejection._refuse_state` refuses every `submission_rejected` case as
  REOPEN_BLOCKED_BY_CONFLICT, using the recorded invalidation for explanation. Rejection
  takes eligible job locks, then case, then identity before `identity.release`.
- Normal rejection of a reviewable case releases its logical identity and may promote a
  linked case (ADR 0023). Resolution must not call this path.
- Three partial unique indexes reserve PO, external reference and case for every intent
  whose status is not `rejected_no_create` (0009). A terminal rejection releases these
  reservations; the open conflict is then the barrier to replacement approval/dispatch.
  Changing an older rejection to confirmed can collide with an active replacement.
- Confirmation must name exactly one verified own-intent receipt. Rejected evidence and
  `no_create_proof` are immutable; current checks require them iff rejected. Current
  status edges do not allow rejected -> confirmed. These need explicit, narrow changes
  if a resolution confirms a previously rejected intent.
- The case's submitted guard names its latest confirmed intent. A previously reopened
  case may have a different latest intent/revision; resolving the older one must not
  label that later revision submitted.
- Existing manual resume does not allow RECEIPT_CONFLICT or SUBMISSION_CONFLICT. It is
  not a conflict-resolution API. Scope resume only releases pause parking, not conflicts.

## Extension boundaries

Use a shared open-conflicts query in the eight readers, preserving their other rules.
Created resolution must retain an effective PO barrier after conflicts close. Verdict,
late evidence, terminal confirmation guards and timeline need explicit adjudication support.
No new POST authorization path, no change to ADR 0030's control lock or pause state.

Verification can reuse the checked lookup evidence tables, but needs a separate job kind
and durable budget. Current `jobs_intent_matches_kind` permits an intent only for `submit`;
the new kind needs an explicit schema extension. The submit claim stays kind='submit'.
Verification must not use `after_lookup`'s POST fall-through.

The API has an external-reference lookup and a key lookup at the sandbox. Harbor only
uses the former. NOT_FOUND on either is no proof of absence or cancellation of an
already-authorized request. No endpoint adjudicates an allegedly different order ID directly.
ADR 0012's one-order-per-reference guarantee does: see ADR 0028 section 1, as revised after review.

## Source map

- `harbor/submit_worker.py`: `_record_conflict`, `_late_evidence`, `verdict`, `begin`,
  `after_lookup`, `finish`, `_start_attempt`.
- `harbor/approval.py`, `harbor/readiness.py`, `harbor/rejection.py`, `harbor/identity.py`.
- `migrations/0009_approval.sql`, `0011_recovery.sql`, `0012_reopen.sql`,
  `0014_link_decisions.sql`, `0017_dispatch_pause.sql`.
- ADRs 0021, 0022, 0023, 0029 and 0030. ADR 0030 remains labeled Proposed in the merged
  file; this inventory uses the merged implementation and the user's accepted pause rules.
- `sandbox_erp/orders.py`: lookup by external reference and by key; `harbor/erp.py`:
  classification and `verify_receipt`.

Jira metadata still showed RC1-777 as Idea and RC1-772 as In Review when read; merged
main includes 772. No Jira status or comments were changed during this inventory.
