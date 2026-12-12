# Runbook

PRD v1.0 section 16: for each failure, what is known, which actions are safe and which are prohibited. "Create a new
key and retry" is prohibited for an uncertain prior outcome, everywhere in this document.

Entries so far: Harbor's database restored from a backup (RC1-784). The other section 16 entries (provider outage,
object storage failure, database outage, queue and lease problems, ERP rate limiting, remote response loss, mismatched
receipt, stale catalog, failed deployment) are RC1-794.

Audit caveat: Harbor's audit record is application-enforced and not complete (RC1-778 role separation, RC1-779 retry
events). A restore makes it less complete, as below.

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
