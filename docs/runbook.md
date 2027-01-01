# Runbook

PRD v1.0 section 16: for each failure, what is known, which actions are safe and which are prohibited. "Create a new
key and retry" is prohibited for an uncertain prior outcome, everywhere in this document.

Entries: provider outage, object storage failure, database outage, queue and lease problems, ERP rate limiting,
remote response loss, mismatched receipt, stale catalog, failed deployment (RC1-794, delivered in RC1-757), and
Harbor's database restored from a backup (RC1-784).

Roles: `case.resume` is reviewer or administrator; `case.revalidate` reviewer or approver; `submission.resume` and
`admin.operate` (pause, dataset, conflict verify and resolve) administrator only; every read needs only `case.read`.
What an operator can see: `/healthz` (process up), `/readyz` (200 only if `SELECT 1` and the bucket's `head_bucket`
both pass; else 503 with `{"database", "object_store"}`), a case's timeline (`GET /api/cases/{id}/timeline`),
`GET /api/admin/dispatch` and `GET /api/admin/dataset`. There is no queue-depth or oldest-job view: that is SQL on
`jobs` for now.

Audit caveat: Harbor's audit record is application-enforced and not complete (RC1-778 role separation, RC1-779 retry
events). A restore makes it less complete, as below.

## Model provider outage

### What is known
- The worker's client makes no retries of its own (`max_retries=0`, 120 s timeout). The first connection or status
  error from `count_tokens` or `messages.create` holds the case: case `technical_hold`, job `held`,
  `PROVIDER_ERROR`.
- Spend is never understated. A reservation is committed before each paid call. A connection error after sending is
  charged at the worst case (`billing_unknown`, ADR 0011).
- The parse is stored. A resume sends the model the same input, inside the same case budget.
- Nothing resumes on its own (ADR 0011): held cases wait for a person.

### Safe
- Wait for the provider to recover, then `POST /api/cases/{id}/resume` (reviewer or administrator). It requeues the
  same job and moves the case back to `received`.
- `RESUME_LIMIT` after 3 resumes: the case needs technical attention, not another resume.

### Prohibited
- Resuming in a loop while the provider is still failing: each resume spends one of three.
- Re-uploading the order as a new intake to get round a hold: it is the same document and becomes a repeat delivery.
- Raising the case budget to get past `BUDGET_EXHAUSTED`. That cap is the $0.25 per-case maximum (Gate 0).

## Object storage failure

### What is known
- Intake stores the original first (create-only, SHA-256 checksum, three botocore attempts), then writes the case in
  one Postgres transaction (ADR 0010). If the store fails, nothing is written. The client gets a 500, with no named
  error code yet.
- A retry with the same `Idempotency-Key` is safe: the same content returns the case, different content 409.
- A crash between the put and the commit leaves at most an unreferenced object. It is harmless.
- The worker reads each original once and keeps the parse. If that read fails, the worker process exits. The job
  waits out its 300 s lease, is reclaimed, and after 3 claims is held as `WORKER_LOST` (resumable).
- Presigned links are signed locally. An outage does not stop a link being issued, and the browser shows the store's
  error. `/readyz` checks the bucket, not any one object.

### Safe
- Watch `/readyz` until `object_store` is true, then restart any worker that exited.
- Retry an intake with the same `Idempotency-Key`.
- Resume `WORKER_LOST` extraction holds (`POST /api/cases/{id}/resume`).

### Prohibited
- Writing, overwriting or deleting objects by hand. Objects are keyed by content hash and never rewritten.
- Pointing Harbor at a different bucket that lacks the originals.
- Making the bucket public to work round a signing problem.

## Database outage

### What is known
- `/readyz` returns 503 with `database: false`. Other API calls fail with a 500.
- A worker that loses its connection exits. Nothing in the repo restarts it: locally, restart it by hand; deployed, the
  process manager's restart policy must (set in the deploy config).
- Committed state survives a restart: cases, originals, approvals, intents (NF-01, `tests/integration/test_restart.py`).
  An intake that did not commit wrote nothing, and a retry with the same key creates it.
- Work in flight is recovered by lease expiry and reclaim with a new fencing token: extract 300 s, submit 120 s,
  validate 60 s. Writes from the old claim are refused.
- A submit attempt is committed before any byte is sent. If the database drops after the POST and before the outcome
  is written, the answer is lost. The reclaim looks it up first, with no second POST (AT-21).
- On Fly the database suspends when idle (ADR 0052). The first request after that is slower; it is not an outage.
  Fly's own check is `/healthz`, so Fly does not notice a database outage: check `/readyz`.
- `WORKER_WAKE_FAILED` in the API log: the worker did not answer. Queued work waits for its next scheduled wake, at
  most 30 minutes. Restarting the worker makes it poll at once.
- A lost or corrupt database is not an outage: see "Harbor's database restored from a backup".

### Safe
- Wait for the database, confirm `/readyz`, then restart the API and workers.
- Let leases expire and reclaims run. Resume anything held `WORKER_LOST`.

### Prohibited
- Restoring from a backup to "fix" an outage.
- Editing `jobs`, `submission_*` or case status rows by hand to unstick work.
- Creating a new key or approval for a submission whose answer the outage swallowed.

## Queue and lease problems

### What is known
- One `jobs` table, claimed `FOR UPDATE SKIP LOCKED`. Each claim increments a fencing token, and a result from an
  older token is discarded.
- Kinds: `extract`, `validate`, `submit`, `conflict_verify`. States: `queued`, `running`, `done`, `held`,
  `retry_scheduled`, `exhausted`, `cancelled`. Each worker takes submit work first, then conflict verification, then
  extraction, then validation.
- After more than 3 claims, a job is held instead of retried:
  - extraction: `WORKER_LOST`, resumable with `case.resume`;
  - validation: `WORKER_LOST`; request a new validation (`POST /api/cases/{id}/revalidate`);
  - submission before dispatch: `WORKER_LOST_BEFORE_DISPATCH`, case `submission_hold`, resumable by an administrator.
- Not built: queue depth, oldest job, and the PRD's five-minute warning for an approved intent waiting. Query `jobs`
  read-only for now.
- Pause dispatch (ADR 0030): `POST /api/admin/dispatch/pause` and `.../resume` (administrator, `{reason,
  client_request_id}`).
  - It stops new POST authorizations in the scope. Pending submissions are parked (`DISPATCH_PAUSED`), and uncertain
    ones keep reconciling by lookup only.
  - A request already authorized may still reach the ERP. Budget windows keep running while paused.

### Safe
- Read `jobs` (state, `lease_until`, `hold_reason`, `attempts`) and the case timeline.
- Pause dispatch while you investigate submissions, then resume.
- Restart workers: a reclaim is fenced.

### Prohibited
- Setting `lease_until`, `fencing_token`, `state` or `attempts` by hand.
- Running a second copy of a job, or a script that sends to the ERP outside the worker.
- Treating a pause as a stop for requests already authorized.

## ERP rate limiting

### What is known
- A create answered 429 with `no_order_created: true` is `THROTTLED`, a proven no-create. A 429 without it is
  `UNKNOWN` and handled as a lost response (below).
- The wait is the longer of the backoff (5 s doubling, at most 300 s, plus jitter) and the Retry-After. The destination's
  wait is kept as `remote_not_before` and only grows.
- Budgets per 30-minute window: 8 POSTs (the ninth is never sent) and 9 lookups (ADR 0021).
- While within budget: job `retry_scheduled` (`THROTTLED`), and the case stays `submitting`.
- Out of budget, or a Retry-After that will not fit the window or is over a day: job `exhausted`, case
  `submission_hold` (`SUBMISSION_BUDGET_EXHAUSTED` or `THROTTLE_EXCEEDS_WINDOW`). The intent is untouched, and the
  event records `remote_outcome`.
- A wait that cannot be represented sets `remote_wait_unresolved`. There is no override yet.
- Validation's price and stock reads retry 3 times. They then report unknown checks, `complete=false`, never
  approvable.

### Safe
- Wait out the destination's limit. Then `POST /api/submissions/{intent}/resume` (administrator, `{reason,
  client_request_id}`). It continues the same job, key and bytes in a new window, never before `remote_not_before`.
- Pause dispatch if the destination asks for quiet.
- Revalidate a case whose facts came back incomplete.

### Prohibited
- Resuming before the destination's wait. The resume refuses it anyway (`REMOTE_WAIT_UNRESOLVED` for an unresolved
  wait).
- A new key, approval or intent to "start fresh" after exhaustion, whatever the recorded `remote_outcome`.
- Raising the budgets in code to push a stuck submission through.

## Remote response loss

### What is known
- A timeout (10 s), a lost connection, a 5xx, or a malformed success is `UNKNOWN`: the order may or may not exist.
  Job `retry_scheduled` (`OUTCOME_UNKNOWN`); case and intent `outcome_unknown`.
- The next claim looks the order up before any POST. The lookup is authorized and committed before the request is
  sent.
  - A verified `FOUND` confirms the intent.
  - `NOT_VISIBLE` proves nothing, and the same key and stored bytes follow. The destination's idempotency returns
    the original order if it exists (AT-20, AT-21, AT-24).
- Terminal intent states must point at verified evidence. The database refuses them otherwise.
- Measured: see the recorded fault run under `eval/results/faults/`. "Exactly once" is not claimed: the claim is one
  order per approved intent, read at the destination.

### Safe
- Let the worker reconcile. Watch the case timeline.
- If it exhausts, resume it (administrator). The resume looks up first.

### Prohibited
- Creating a new key, a new approval or a new intent for it. This is the case "create a new key and retry" is
  prohibited for.
- Treating a lookup that found nothing, or an `outcome_unknown` status, as proof that no order exists.
- Marking the case submitted or failed by hand.

## Mismatched receipt

### What is known
- A created answer whose receipt does not match the approved command is held:
  - intent `outcome_unknown`, case `submission_hold`, job `held` (`RECEIPT_MISMATCH`);
  - the log has an `ALERT receipt mismatch` line with value-free codes, such as `MISMATCH:subtotal`.
- Contradicting evidence is held as `RECEIPT_CONFLICT`, with a `submission_conflicts` row: `CREATED_AND_REJECTED`,
  `ORDER_IDS_DIFFER` or `RECEIPTS_DISAGREE`. An open conflict blocks approval of that PO and any dispatch for it.
- Not resumable: `RECEIPT_MISMATCH`, `RECEIPT_CONFLICT`, `COMMAND_HASH_MISMATCH`, `CONFLICT:*`, `INVALID:*`.
- Conflicts (ADR 0028):
  - `GET /api/submissions/{intent}/conflicts`;
  - `POST .../conflicts/verify`: lookup only, at most 9 lookups per 30-minute episode;
  - `.../verify/renew` after the window closes;
  - `.../conflicts/resolve`: to "created" only, from a fresh verified lookup.
- A plain `RECEIPT_MISMATCH` with no conflict row has no repair path yet. Verify and resolve need an open conflict,
  and resume refuses it.

### Safe
- Read the conflict and the case timeline. Run verification. Resolve to "created" when a verified lookup supports it.
- Leave a plain mismatch held and escalate it: it is a defect in the destination or in Harbor's payload, not
  something to retry.

### Prohibited
- Choosing the outcome, editing the command, entering a receipt, or minting a key (ADR 0028).
- Treating absence as proof that no order exists.
- Expecting a resolution to resume dispatch, reopen, carry forward, release the PO or lift a pause: it does none of
  these.

## Stale catalog

### What is known
- Approval needs facts at most 300 s old (`VALIDATION_STALE` otherwise). The approval preview shows
  `facts_expire_at`.
- A price or stock change after review shows as `PRICE_MISMATCH` or `INSUFFICIENT_STOCK` on revalidation. An ERP that
  cannot be read gives an incomplete report, which is never approvable.
- If the destination rejects a create with a no-create answer (`PRICE_CHANGED`, `INSUFFICIENT_STOCK`,
  `DISCONTINUED_SKU`, ...), one transaction does all of this:
  - the intent becomes `rejected_no_create` with its proof;
  - the approval is invalidated;
  - the case reopens to `draft_ready` (AT-25, ADR 0022).
- An open conflict keeps the case `submission_rejected` (`REOPEN_BLOCKED_BY_CONFLICT`).
- The dataset gate refuses facts from another dataset: `DATASET_MISMATCH`, `DATASET_RETIRED`, `DATASET_UNBOUND`.
  A change made to the sandbox outside Harbor shows as `SANDBOX_DIVERGED` in `GET /api/admin/dataset` (ADR 0031).

### Safe
- `POST /api/cases/{id}/revalidate {revision}` (reviewer or approver), then review the new report.
- After a no-create rejection: `POST /api/cases/{id}/carry-forward {revision, reason}`, review, and approve again.
- Reset the dataset through `POST /api/admin/dataset-reset` (administrator), acknowledging a divergence explicitly.

### Prohibited
- Approving on facts older than the limit. The server refuses it.
- Marking an intent rejected, or a case reopened, without a REJECTED answer that carries all three guarantees.
- Changing sandbox prices or stock directly to make a held case pass.

## Failed deployment

### What is known
- Migrations are forward-only: `python -m harbor.db` applies pending files in order, each in its own transaction,
  recorded in `schema_migrations`. The image does not run them at start, and there are no down migrations.
- Jobs carry no schema version (RC1-791, NF-09). A worker from older code does not refuse newer work. It may fail on
  it, or misread it.
- Startup refusals that catch bad configuration:
  - the worker exits without `HARBOR_ERP_URL` or `HARBOR_ERP_TOKEN`, or if the destination lacks the four required
    capabilities;
  - the API refuses `dev-local` on Fly, incomplete Okta settings, a session secret under 32 characters, and
    non-https origins.
- Concurrent migrators serialize on a session advisory lock held for the whole run (Harbor RC1-816, sandbox
  RC1-862): the second waits, then re-reads the applied set and applies only what is still pending. A failed
  migration is rolled back and stays unrecorded; rerunning the migrator after a fix applies only what is pending.
  The migrator's connection must be direct (session-preserving); a transaction pooler silently breaks session
  advisory locks.
- Probes (RC1-863): `/healthz` is liveness and never touches a dependency; an idle queue or a dead ERP must never
  restart a worker or the API. `/readyz` checks the database, the object store and the schema, each bounded
  (connect 3 s, statement 2 s, object store 2 s with no retries), and answers 503 with booleans only. A database
  migrated further than the build stays ready (that is the rollback window); a build whose own migrations are not
  all applied does not become ready.
- Stopping (RC1-863): SIGTERM lets the in-flight step settle and prevents any further claim. The platform's
  termination grace must be at least `SHUTDOWN_GRACE_SECONDS` (420 s, derived and pinned in
  `tests/test_worker_shutdown.py`). Fly caps `kill_timeout` at 300 s, so on Fly a second extraction attempt can
  still be cut short; the lease reclaim and WORKER_LOST hold cover that, as for any abrupt loss.
- A rollback cannot undo an ERP order. A restore is never a rollback tool.

### Safe
- Before a deploy that changes job or submission data, pause dispatch. Lookups keep reconciling.
- Run migrations before starting the new code. One process is enough; a second migrator waits and applies nothing
  already applied.
- Roll back only to code that reads the current schema, which is any release at or after the last migration. Then
  resume dispatch.
- Check the image before deploying (`scripts/check_image.py`).

### Prohibited
- Rolling the schema back by hand, or restoring a backup to undo a deploy.
- Rolling back to code older than the applied migrations while workers run.
- Running the migrator through a transaction-pooled connection (the session lock does not survive it).
- Expecting a rollback to cancel or change an order already created at the destination.

## Worker lost with unsent cost telemetry

Design: ADR 0033 (RC1-754, RC1-884). The cost emission is an outbox row, written inside the outcome transaction;
the send to Datadog happens after commit, off the job path. A worker lost between the two - a Kubernetes Pod kill
is the usual way - loses nothing: the row waits, and nothing about the case depends on it.

### What is known

- `cost_emissions` holds every recorded case; `cost_emission_sends` holds each send attempt's result (`sent`,
  `failed`, `disabled`). A case with no `sent` row is unsent; `disabled` and `failed` rows do not block a later
  flush.
- Without `DD_API_KEY` the app records every send as `disabled` and sends nothing; `flush` refuses to run.

### Safe

- `python -m harbor.cost_telemetry flush` from any environment that carries `HARBOR_DATABASE_URL` and the
  Datadog variables. On Kubernetes, the worker Pod already does (chart `datadog.*` values):

      kubectl -n <namespace> exec deploy/<release>-order-intake-desk-worker -c worker -- \
        /app/.venv/bin/python -m harbor.cost_telemetry flush

  It prints a count per result and is safe to rerun: a case with a `sent` row is never sent again.
- Running flush while workers are up: the sender and flush both go through the same send-once record.

### Prohibited

- Flushing emissions older than a database restore (they may already have been sent in the window, RC1-793; the
  restore procedure below covers this).
- Setting `DD_ENV` to a population Fly or dev already uses: the RC1-754 views and the over-budget monitor group
  by `env`/`service`, and a mixed population cannot be ungrouped afterward.

## Harbor's database restored from a backup

Design: [ADR 0035](adr/0035-restoring-harbor-from-backup.md). Drill: `tests/integration/test_restore_drill.py`
(AT-34). Use this only when Harbor's database is lost or corrupt. A restore is never a way to roll back a decision or
a deployment. A restore of the sandbox (destination) is a different procedure, ADR 0031 section 11, and the two are
never done together.

### What is known

- **The window.** Every Harbor row written between the backup and the restore is gone, and every row updated in it is
  back to its value at the backup. That covers intake, model calls, revisions and corrections, approvals and intents,
  every send, answer and lookup, conflicts and resolutions, pauses and resets, case events and original-access
  records, and cost outbox sends. The abandoned database is the only copy of what happened in the window.
- **The destination keeps what it did.** An order the sandbox created in the window stays created. Harbor has no
  cancel or delete call, the sandbox is a separate system with its own database, and model spend and telemetry that
  were sent stay sent. A restore brings back Harbor's view of the world at the backup and nothing else.
- **Suspects.** Every intent that was `pending`, `dispatching` or `outcome_unknown` in the restored database may have
  been sent and created in the window. `harbor.restore record` lists them. Their restored status is what Harbor knew
  at the backup, never proof of anything.
- **Terminal intents keep their evidence.** A `confirmed` intent has its receipt. A `rejected_no_create` intent has
  its REJECTED answer.
- **Originals are all still in S3.** A restore does not touch the bucket. Objects uploaded in the window are referenced
  by no row. They are harmless and stay.
- **Lost entirely.** A case received or approved in the window is unknown to Harbor. An order sent for it exists at
  the destination, and Harbor cannot list it (RC1-792). If the same PO is approved again, the sandbox refuses the new
  key under the same external reference (`EXTERNAL_REFERENCE_EXISTS`). The case holds, and ADR 0028 verification can
  prove the order.
- **A pause or reset made in the window is forgotten.** If a reset was lost, `GET /api/admin/dataset` shows the
  bound and observed datasets diverged. Approval refuses `DATASET_MISMATCH`, and recovery is ADR 0031's acknowledging
  reset.

### Procedure

1. **Stop every Harbor process:** API, extraction worker, submit worker, and any `python -m harbor.cost_telemetry
   flush`. Locally, stop the processes. On Fly (RC1-757), scale the app and worker to zero. Do not rely on a Harbor
   pause: it lives in the database being replaced. Leave the sandbox running.
2. **Restore into a new database.** Keep the old one, read-only, until every suspect is decided.
   - Local (compose), with client and server both 17:
     ```
     docker compose exec -T postgres pg_dump -U harbor -Fc harbor > harbor.dump      # taking a backup
     docker compose exec -T postgres pg_restore -l < harbor.dump | grep 'Archive created at'
     docker compose exec -T postgres createdb -U harbor harbor_restored
     docker compose exec -T postgres pg_restore -U harbor --exit-on-error -d harbor_restored < harbor.dump
     ```
     Never use `--disable-triggers`.
   - Neon (do not run as part of a drill): restore the branch to a timestamp or LSN, which keeps the old head as a
     backup branch, or create a branch at a timestamp and point the app at it.
3. **Migrate:** `HARBOR_DATABASE_URL=<restored> python -m harbor.db`.
4. **Record the restore.** With nothing else connected:
   ```
   HARBOR_DATABASE_URL=<restored> python -m harbor.restore record --backup-label <label> \
       --backup-taken-at <archive created at, ISO 8601 with offset> --method pg_restore \
       --reason "<why>" --actor <you>
   ```
   It refuses `RESTORE_NOT_ISOLATED` while another session is connected, `RESTORE_SCHEMA_AHEAD` for a backup from
   newer code, `RESTORE_NOT_MIGRATED` before step 3, and `LABEL_REUSED` for a label recorded with other details. It
   ends every session, so everyone signs in again. It moves job fencing tokens and row ids past anything issued in the
   window, and lists the suspects.
5. **Optionally pause dispatch** (ADR 0030). Suspects are still looked up while paused.
6. **Point Harbor at the restored database and start it.** Each suspect is looked up before any POST. A verified
   FOUND confirms it. Anything else proves nothing, and the same key and stored bytes follow.
7. **Watch** `python -m harbor.restore status <restore id>` until every suspect is decided or held.
   - Held `SUBMISSION_BUDGET_EXHAUSTED` with no lookup since the restore: its restored budget window had closed. Resume
     it (`POST /api/submissions/{intent}/resume`). It goes to `outcome_unknown`, and its first claim looks up.
   - Held on a receipt mismatch or conflict: ADR 0028 verification and resolution.
8. **Before deleting the abandoned database,** read it to list what the window held for each case, and tell the
   reviewers whose work must be redone.

### Safe

- Everything in the procedure above.
- Resuming an exhausted suspect. A resume never builds a payload or mints a key.
- ADR 0028 conflict verification and resolution.
- Reading the abandoned database.
- Re-running `harbor.restore record` with the same label and details: it returns the same record.

### Prohibited

- Creating a new key, a new approval or a new intent to retry a suspect.
- Treating a restored `pending` or `outcome_unknown` status, or a lookup that found nothing, as proof that no order
  was created.
- Marking an intent rejected, or a case reopened, without a REJECTED answer that carries all three guarantees.
- Running any Harbor process against either database while restoring, or before `harbor.restore record` commits.
- Treating a Harbor pause as isolation.
- `cost_telemetry flush` for emissions older than the backup. They may already have been sent in the window
  (RC1-793).
- Deleting the abandoned database before every suspect is decided.
- Restoring the sandbox in the same procedure, or deleting or editing sandbox orders to "match" Harbor.
