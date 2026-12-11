# 29. Case audit timeline

Status: Accepted (RC1-750, 2026-12-11, after review of PR #44).

## Context
PRD AP-06 asks for appended events for intake, processing, edits, exception resolution, validation, approval,
dispatch, retry, reconciliation, rejection, confirmation and administrative pause/reset. Each event carries an actor
or service identity, a time, IDs, a reason and the relevant hashes, and the application role cannot alter past audit
rows. The PRD describes an application-enforced log, not cryptographic proof or protection from a database
administrator.

Most of those events were already written to append-only tables (ADR 0010 through 0025), but nothing read them as
one history. RC1-750 was split on 12-11: this story is the read-only timeline. Pause (RC1-772), wait reasons
(RC1-773), reset (RC1-774), privacy (RC1-775), retention (RC1-776) and conflict resolution (RC1-777) are separate.

What the code showed before building:
- **No migration has a GRANT or REVOKE.** The app, the migrator and the tests all connect with one URL, so the
  runtime role owns every table. The `refuse_change` triggers refuse row UPDATE and DELETE, but row triggers do not
  fire on TRUNCATE, and the owner can `ALTER TABLE ... DISABLE TRIGGER` (the tests do this to seed states).
- **Who asked for a revalidation was recorded only on `jobs.requested_by`**, a mutable state row. The report it
  produced names `service:worker`.
- **A submit job's retry schedule and exhaustion live only on `jobs`** (`retry_scheduled`, `exhausted`,
  `not_before`, the remote deadline). Attempts and THROTTLED answers do not record when scheduling happened.
- **Every event time is taken inside the writing transaction** (`now()`, `clock_timestamp()`, or the DB clock for
  `approved_at`), before commit. A transaction can commit after another that stamped a later time, so paging by
  timestamp alone can skip a row behind a cursor already handed out.

## Decision

### 1. Inventory: what the timeline reads
"No" means a trigger refuses ordinary UPDATE and DELETE (and, from migration 0016, TRUNCATE) while it is enabled.
Request ID means the server-minted X-Request-Id.

| AP-06 event | Table | One row is | App role can change? | Actor column | Request ID |
|---|---|---|---|---|---|
| Intake | `deliveries` | an arrival of an original (first or repeat) | No | `submitted_by` | yes |
| Processing | `extraction_results` | an extraction outcome, holds included | No | none | no |
| Every state change | `case_events` | a case status edge, written by the `cases_transition` trigger | No | `actor` | no |
| Edits | `revisions` | an immutable revision: resolved, selection, correction, carry-forward, amendment | No | `created_by` | no |
| Exception resolution | `exception_events` | opened, reopened, resolved or superseded, per blocker | No | `actor` (reviewer-caused only) | no |
| Exception resolution | `case_links`, `case_link_decisions` | a comparison of two cases; a reviewer's decision on it | No | `created_by`, `actor` | decisions |
| Validation | `validation_reports` (+ `validation_exceptions`, `exception_history_runs`) | a report on one revision | No | `created_by` (service) | no |
| Validation | `revalidation_requests` (new) | an accepted revalidation request | No | `actor` | yes |
| Approval | `approvals` | an approval of the exact revision | No | `approved_by` | yes |
| Approval | `approval_requests` (`confirmed_existing` only) | a re-confirmation of an existing approval | No | `actor` | yes |
| Dispatch | `submission_intents` (guarded columns only) | the intent's creation | status yes; id, case, hashes, `created_at` no; no DELETE | none | no |
| Dispatch | `submission_attempts` | an authorized dispatch, committed before the HTTP call | No | none | no |
| Dispatch, confirmation, rejection | `submission_attempt_outcomes` | the recorded outcome of one attempt | No | none | no |
| Retry | the above, plus `submission_resumes` | the next attempt; a person's resume of a held submission | No | `actor` | no |
| Reconciliation | `submission_lookups`, `submission_lookup_outcomes` | a lookup authorized; its outcome | No | none | no |
| Reconciliation | `submission_conflicts` | contradictory evidence | No | `detected_by` | no |
| Rejection | `case_rejections` | a reviewer's rejection of an unsubmitted case | No | `actor` | yes |
| Rejection | `approval_invalidations`, `case_reopenings` | a verified no-create rejection's invalidation; the reopening | No | `invalidated_by`, `reopened_by` | no |
| (originals) | `artifact_access` | a presigned URL issued | No | `actor` | yes |
| Pause, reset | none yet | added by RC1-772 and RC1-774 | | | |

Not audit records, not read: `cases`, `jobs`, `case_identities`, `sessions` and `submission_intents.status` hold
mutable state. `model_calls` lets a reserved row be updated once, and spend is not an AP-06 event. `case_transitions`,
`intake_requests`, `case_artifacts`, `artifact_identities`, `case_inherited_sources` and `parsed_documents` are
structural or repeat what a read table already says.

What some entries prove, and what they don't:
- `submission.dispatch_authorized` shows that a dispatch was authorized and committed before the HTTP call. It does
  not show that a request was sent or reached the destination.
- `original.link_issued` shows that a presigned URL was issued. It does not show that anyone opened the original.

### 2. Coverage
- **Covered:** intake, processing, edits, exception resolution, validation (including who requested a
  revalidation), approval, dispatch, reconciliation, rejection, confirmation.
- **Partial:** retry. The timeline shows each attempt, each THROTTLED outcome with its `retry_after`, lookups,
  manual resumes, and the case's move to `submission_hold`. It does not show when a retry was scheduled or when a job
  was exhausted. **RC1-779** adds durable events for both.
- **Not yet:** administrative pause (RC1-772) and reset (RC1-774).
- **Not yet enforced against the runtime role:** see 4. **RC1-778** is required before AP-06 is called complete.

RC1-750 delivers partial AP-06 coverage. It does not claim complete coverage.

### 3. Revalidation requests are recorded
`revalidation_requests` gets one row per accepted request, written in the request's transaction: actor, case,
revision, job, server request ID and time. `outcome` is `queued` when the request created the job, and
`already_pending` when a validation of that revision was already pending (then `job_id` names that job and no other
job was created). A refused request (stale revision, no draft, no capability, no such case) writes nothing, because
it raises before the insert and the transaction rolls back.

### 4. TRUNCATE guards, and what they don't do
Migration 0016 adds a `BEFORE TRUNCATE` statement trigger (`refuse_truncate`) to every append-only table. Postgres
fires it on each table a `TRUNCATE ... CASCADE` reaches. This is defense in depth.

The accurate statement: ordinary UPDATE, DELETE and TRUNCATE are refused while the triggers are enabled; the runtime
role owns the tables and can disable them, then do any of those operations. `test_the_owner_can_still_bypass_the_guards`
shows this. **RC1-778** separates the roles: a non-owner runtime role, separate migration credentials, and a test
that runs with the actual runtime credentials. Until then this is not protection from the owner, and not
cryptographic proof.

### 5. Entries
`GET /api/cases/{id}/timeline` (case.read, the caller's scope; another scope's case is 404). Each entry:

```json
{"id": "attempt_outcome:41", "source": "attempt_outcome", "kind": "submission.dispatch_outcome",
 "at": "2026-12-11T15:04:05.123456Z", "actor": null, "reason": "THROTTLED",
 "refs": {"attempt_id": 41, "intent_id": "..."}, "hashes": {"checked_sha256": "..."},
 "request_id": null, "detail": {"classification": "THROTTLED", "http_status": 429, "retry_after": 7.0}}
```

- **Stable ID:** `<source>:<row key>`, the row's primary key (for `approval_requests`, `actor:client_request_id`).
- **Whitelist only.** Never copied: draft and report bodies, destination responses and their detail text,
  filenames, quoted evidence, idempotency keys, SKUs. Keys in `case_events.ref` are whitelisted, and nested values
  are dropped.
- **No invented values.** An actor appears only where the row has an actor column; a request ID only where the row
  recorded one. Older rows and rows without the column show `null`. No correlation IDs are inferred.
- Links and decisions appear on both cases, with a `role` (`secondary` or `logical`); both cases must be in the
  caller's scope.

### 6. Order
Event timestamp, then source name, then row key (numeric keys as numbers). The order is deterministic. The response
labels it "event timestamp order, then source and row; not causal or commit order": each timestamp is taken inside
its writing transaction, before commit, so the order does not prove what caused what or what committed first.

### 7. Paging: a materialized snapshot
The first request (no cursor) captures every entry of the case, ordered and whitelisted, in one REPEATABLE READ
transaction, and writes the copy to `timeline_snapshots` and `timeline_snapshot_entries`. It returns page one and an
opaque cursor: base64 of `{snapshot id, position, page size}`. Later pages read that fixed copy by position.

- **No gaps, no duplicates, same page for the same cursor**, whatever commits during paging. A row committed after
  the capture is not in the copy, even when its timestamp sorts before the cursor. A new first-page request includes
  it in place.
- **Bound to the case and scope; authorized again on every request.** A cursor used on another case is 400
  `INVALID_CURSOR`. A case moved out of the caller's scope is 404, cursor or not.
- **Expiry:** 15 minutes. An expired copy, or one evicted because the actor has more than 20, answers 410
  `CURSOR_EXPIRED`; the client starts again without a cursor.
- **Bounded:** at most 10,000 entries per copy (more is refused with 422, never truncated), and at most 20 live
  copies per actor (a new capture evicts that actor's oldest).
- **Capture is two transactions.** The read is REPEATABLE READ and read-only, and holds no lock. Publishing is
  READ COMMITTED: it first takes the actor's advisory lock, then deletes expired copies and the actor's oldest
  beyond the cap, then inserts. Concurrent captures by one actor therefore publish one at a time, and each eviction
  sees every earlier publisher's commit, so the cap holds (eight simultaneous captures with a cap of two leave two).
- **A page is one statement.** The copy's metadata and the page's entries are read by a single SELECT, so a copy
  deleted at any moment (expired or evicted) is read whole or not found, never half. A missing copy answers 410; a
  page shorter than the metadata promises is refused with 410 rather than returned. The first page is read the same
  way from the copy just published, so a copy evicted before that read also answers 410.
- No database transaction stays open between HTTP requests.
- **`snapshot.captured_at`** is when the copy was taken. It does not promise that every event stamped before it is
  included: a transaction that stamped earlier and committed later is not.

This is a new, temporary write path on a GET. Snapshot rows are not audit records: they hold only what the entries
already say, they have no append-only triggers, and they are deleted.

Rejected: a cutoff time taken from the oldest open transaction in `pg_stat_activity`. It depends on transaction
visibility, privileges and clocks, and it does not retain a database snapshot. A clock rollback can let a later
insert take an earlier timestamp, and an unrelated idle transaction could hide recent history indefinitely.

## Tests (tests/integration/test_timeline.py)
- Catalog: every table in `READ_TABLES` has an enabled BEFORE UPDATE/DELETE row guard and a BEFORE TRUNCATE guard.
- Isolated database: TRUNCATE and TRUNCATE ... CASCADE refused on each table, and through `cases`, `jobs`,
  `case_events` and `submission_intents` with CASCADE; rows survive. The owner bypass is shown, then rolled back.
- Behavior: the row behind every entry in every scenario refuses UPDATE and DELETE from the runtime role.
- Revalidation: `queued` then `already_pending` with the same job and their request IDs; stale, forbidden and unknown
  requests record nothing.
- A scripted case: intake, original link, extraction, validation, selection, correction, revalidation, approval, a
  THROTTLED attempt, a retry and confirmation, in order, with actors, IDs, hashes and request IDs where recorded.
- Focused scenarios: technical hold and resume; submission hold, lookups and an administrator's resume; a no-create
  rejection, invalidation, reopening and a late conflict; a reviewer's rejection; links and an applied amendment on
  both cases with an inherited original; a second approver's reconfirmation.
- Races: eight concurrent captures by one actor with the cap at two leave exactly two, and each request gets its page
  or 410; a copy deleted just before a page read (cursor and first page) answers 410, never an empty page.
- Paging: pages join to the snapshot; the same cursor repeats its page; a late commit stamped before the cursor plus
  an ordinary append during paging change nothing; equal timestamps order by source then row key numerically;
  expiry and eviction answer 410; cross-case, malformed and wrong-size cursors; viewer access; another scope is 404.

## Consequences
- A reviewer or administrator can read one case's history without database access. The pane is RC1-756.
- Coverage is partial and stated: retry scheduling (RC1-779), pause and reset (RC1-772, RC1-774), and enforcement
  against the runtime role (RC1-778) remain.
- Each new append-only table that records an AP-06 event needs a source in `harbor/timeline.py`, an entry in
  `READ_TABLES` and a TRUNCATE guard. The catalog test checks the guards of listed tables; it cannot notice a table
  that was never listed, so adding the source is part of the story that adds the table.
- Reading the timeline writes a temporary copy. Its size is bounded per case and per actor, and it expires.
