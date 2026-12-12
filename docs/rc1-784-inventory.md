# RC1-784 restore drill: inventory

Inspected before drafting ADR 0035. Base: `9f42f7b` (`origin/main`), 2026-12-12. No implementation changes, no model
calls, no Neon calls. Line numbers are at that commit. Sources: the RC1-784 ticket text, PRD v1.0 (attachment on
RC1-738: NF-01, NF-07, NF-09, section 16, AT-34), ADRs 0019-0021, 0028, 0030, 0031 and 0034.

## 1. What the PRD asks

- **NF-01:** "A backup/restore drill must demonstrate recovery of one approved pending intent without a second remote
  create." Database-backed state and object references are the recovery source of truth.
- **AT-34 (must-pass, NF-01/09):** "Backup restore with an approved/uncertain intent: reconcile remote truth without a
  second order."
- **NF-09:** in-flight jobs record a schema version and an incompatible worker refuses. Document what rollback can
  restore locally and why it cannot undo an ERP order.
- **Section 16 runbook:** for each failure, what is known, what is safe, what is prohibited. "Create a new key and
  retry" is prohibited for an uncertain prior outcome. **The repository has no runbook today** (no `runbook` file or
  heading anywhere).

## 2. ADR 0031 section 11

`docs/adr/0031-dataset-reset-fencing.md:318-325` covers a restore of the **sandbox** (destination) database and
requires destination-side write isolation for it. Its last sentence, "Restoring Harbor's own database is out of
scope: it would discard evidence" (`:324-325`), is why `docs/rc1-751-inventory.md:53` found no owner for AT-34. The
reason is still true: a Harbor restore discards evidence. ADR 0035 amends the sentence (section 1 there). It does
not change the sandbox procedure.

## 3. What a restore loses

A restore puts back every Harbor row as of the backup. **Every row written after the backup is gone**, and every row
updated after it reverts. By table family (migrations 0001-0020):

| Family | Tables | Lost after the backup | Consequence |
|---|---|---|---|
| Intake | `cases`, `artifacts`, `case_artifacts`, `intake_requests`, `deliveries`, `artifact_identities` | cases received in the window; their intake idempotency records | A replayed upload makes a new case. The original is still in S3 (section 4). |
| Model work | `jobs` (extract), `parsed_documents`, `model_calls`, `extraction_results` | calls and results in the window | Spend that happened is not in `model_calls`. Re-extraction spends again. Cost totals undercount. |
| Revisions and review | `revisions`, `validation_reports`, `validation_exceptions`, `revalidation_requests`, `case_identities`, `case_links`, `case_link_decisions`, `case_inherited_sources`, `exception_history_*` | corrections, revalidations, link decisions | Reviewer work must be redone. Its decisions no longer exist. |
| Approval | `approvals`, `approval_requests`, `approval_invalidations`, `case_reopenings`, `case_rejections` | approvals and intents made in the window | An intent created and submitted in the window is unknown to Harbor. Its order exists at the destination (section 6, "orphans"). |
| Submission evidence | `submission_intents` (status reverts), `submission_attempts`, `submission_attempt_outcomes`, `submission_lookups`, `submission_lookup_outcomes`, `submission_resumes`, `dispatch_pause_holds`, `dataset_fence_holds` | every send, answer and lookup in the window | Intents revert to `pending` or `outcome_unknown`. **The restored state is not proof that nothing happened.** |
| Conflicts | `submission_conflicts`, `conflict_verify_episodes`, `submission_conflict_resolutions(_items)`, `submission_resolution_evidence`, `conflict_requests` | conflicts recorded and resolved in the window | A PO blocked in the window is unblocked by the restore. Only answers the destination gives again can re-raise it. |
| Controls | `dispatch_control_events`, `dataset_requests`, `dataset_events`, `dataset_seed_calls`, `dataset_seed_answers`, `dataset_seedings` | pauses, resumes and resets in the window | A pause set in the window is lifted. A reset in the window is forgotten: the restored head names a dataset the sandbox has retired (section 7). |
| Audit and timeline | `case_events`, `artifact_access`, `timeline_snapshots(_entries)` | the audit trail of the window | Not recoverable from Harbor. Datadog logs and spans hold ids and codes for the window (ADR 0032), never content. |
| Outbox | `cost_emissions`, `cost_emission_sends` | sends in the window revert to unsent | `flush` would send them again: duplicate cost spans in Datadog (follow-up F3). |
| Sessions | `sessions` | sign-outs (`ended_at`) in the window | **A session ended after the backup is valid again** (`harbor/api/auth.py:84` reads `ended_at IS NULL`). |
| Counters | `jobs.fencing_token`, every identity sequence | claims and ids issued in the window | **Tokens and ids are issued again.** See section 5.4. |

The audit record is application-enforced and not complete (RC1-778, RC1-779). A restore makes it less complete.

## 4. The object store

`harbor/storage.py:1-9`: originals are keyed by their own SHA-256, written once, and never deleted (no delete call
in `harbor/`). A Harbor restore does not touch S3. So:
- **Everything the restored database references still exists.** The restore cannot leave a row pointing at a missing
  object. Only a loss or rollback of the bucket itself could, and that is not this procedure.
- **Objects uploaded in the window are dangling:** in S3, referenced by no row. They are harmless (content-addressed,
  private bucket, no URL without a row to authorize it). A re-upload of the same bytes writes the same key.
- The destination side dangles too: an order created in the window for an intent the restore lost exists at the
  sandbox with an external reference no restored intent claims (section 6).

## 5. What stops a second create

### 5.1 The guards, at file:line

| Guard | Where | What it does |
|---|---|---|
| Intent id fixes the key | `harbor/approval.py:302` | `idempotency_key = harbor-intent-<intent_id>`, stored on the intent at approval. A restored intent has the same id and therefore the same key. |
| Stored bytes, never rebuilt | `harbor/submit_worker.py:587-592` | `_start_attempt` sends `canonical_bytes(intent.command)` and holds on a hash mismatch. |
| Stable external reference | `harbor/submission.py:59-62`, `:165` | One reference per (scope, customer, normalized PO). A replacement intent reuses it. |
| Sandbox: same key replays | `sandbox_erp/orders.py:156-165`, `:173-174`, `:190-191`; `idempotency_records` PK `(dataset, key)` (`sandbox_erp/migrations/0001_sandbox.sql:121`), immutable (`:158`) | The same key and bytes return the original result with `replayed: true` and create nothing. Records never expire. |
| Sandbox: one order per reference | `sandbox_erp/orders.py:198-203`; `UNIQUE (dataset, external_ref)` (`0001_sandbox.sql:81`) | A different key for an existing reference gets `409 EXTERNAL_REFERENCE_EXISTS` and nothing is created. Harbor classifies it `CONFLICT`: hold, `outcome_unknown`, never a no-create proof (`submit_worker.py:718-729`). |
| Lookup before any POST | `harbor/submit_worker.py:640-644` with `_uncertain` (`:246-251`) | **Only for an intent with an attempt that has no answer or an UNKNOWN one.** |
| Epoch fencing | `harbor/datasets.py:218`, called at `submit_worker.py:597-599` | Refuses authorization for a retired dataset epoch. Not triggered by a Harbor restore (section 7). |
| Job fencing token | `harbor/submission_jobs.py:47` (issue), `:69-74` (check) | Each claim bumps `jobs.fencing_token`; every write re-checks it. |

### 5.2 Restored state 1: an intent that looks approved-pending again

The backup holds intent A `pending`, its job `queued`, case `approved`. After the backup A was sent and created.
After the restore, the first claim runs `begin` (`submit_worker.py:619-647`): status `pending`, so it goes straight
to `_start_attempt` (`:635-639`). **No lookup happens first.** `_uncertain` is false because the restored database
has no attempt row. The POST carries the same key and bytes. The sandbox replays the stored receipt (200,
`replayed: true`), `verify_receipt` checks it against the stored command, hash and dataset, and `_decide` confirms A
(`:388-397`). No second order exists. One more request reached the destination.

What makes this safe today is the key replay, backed by the external-reference uniqueness. Against a destination
whose keys expire (common for real ERPs, not this sandbox), the same-key POST would reach the reference check and be
held `CONFLICT`, still with no second order. A destination with neither guard would create a second order. This is
the ticket's "lookup before any create", and **it does not exist for a pending intent.** ADR 0035 Q1 proposes it
for restored intents.

A lookup for a pending intent cannot be added without new edges. `after_lookup` refuses an intent that is not
`dispatching` or `outcome_unknown` (`submit_worker.py:660-661`). The intent edge list has no `pending -> confirmed`
(`migrations/0011_recovery.sql:150-154`). The case trigger allows `submitted` only with a confirmed latest intent,
and `approved` has no edge to `submitted` (`0011_recovery.sql:274-283`).

### 5.3 Restored state 2: an outcome-unknown intent that a worker would retry

The backup holds intent B `outcome_unknown`: attempt 1 has an `UNKNOWN` answer (`transient_5xx`, nothing created),
and its job is `retry_scheduled`. After the backup, the retry created the order. After the restore, `begin` reads the
verdict (open), then `_uncertain` is true, so it authorizes a lookup (`:640-644`) before any POST. `FOUND` with a
verifying receipt confirms B by lookup (`:384-397`). `NOT_FOUND` proves nothing and leads to the same key and bytes
(`:666-669`), which the sandbox replays. Neither path mints a key.

One limit: the budget window (`harbor/retry_policy.py:29`, 30 minutes from the first claim) is restored too. If the
restore lands after the window closed, `begin` exhausts B before the lookup (`:633-634`): case `submission_hold`, no
request sent. The existing manual resume (`harbor/submission_resume.py:19-22`) sends an uncertain intent to
`outcome_unknown`, so its first claim looks up before any POST. Safe, but it needs an operator.

### 5.4 Two hazards the restore itself creates

- **Fencing-token reuse.** `claim` issues `fencing_token + 1` (`submission_jobs.py:47`). After a restore the token
  reverts, so a new claim can be issued a token that a pre-restore worker still holds. If that worker is still
  running, `fence` (`:69-74`) accepts its writes. Process-level isolation (section 8) prevents this. Nothing in the
  data does.
- **Id reuse.** Identity sequences revert. A pre-restore worker's stale-claim path records an answer by attempt id
  without a fence (`submit_worker.py:740-746`). After the restore that id can name another intent's attempt. Section
  8 prevents this too. Telemetry from the window also names ids that will be issued again.

## 6. Reconciliation after a restore (ADR 0028)

Outcomes are `created` or unresolved. Absence is never proof:
- **Only destination answers decide.** A restored `pending` or `outcome_unknown` status says what Harbor knew at the
  backup, not what happened. The restored state is never evidence of no create, and nothing marks a restored intent
  `rejected_no_create` without a REJECTED answer carrying the three guarantees.
- **A lookup that finds nothing proves nothing.** The next step is the same key and bytes (`submit_worker.py:654-669`).
- **Lost conflicts come back only through new answers.** If the window held a conflict, the restore unblocks the PO.
  A same-key replay returns the same answer, so a lost REJECTED answer comes back on replay. A lost lookup does not.
- **Orphans.** An intent created and sent in the window is unknown to Harbor. If the PO is intaken and approved
  again, the new intent reuses the external reference with a new key, and the sandbox refuses it with
  `EXTERNAL_REFERENCE_EXISTS` (AT-26's guard). The case holds, and ADR 0028 verification can prove the order by
  lookup. Harbor cannot list orders it does not know about: the contract has no listing (F2).

## 7. Epoch, dataset chain and restore marker

- A Harbor restore does not change the destination namespace, so **it needs no epoch bump.** A bump would retire the
  restored epoch. Restored pending intent A would then be held `DATASET_RETIRED` and never reconciled (it has no
  uncertain attempt, `submit_worker.py:554-556`). That defeats NF-01.
- If the window held a reset, the restored head names a dataset the sandbox has retired. ADR 0031 already handles
  this: `GET /api/admin/dataset` shows the divergence, approval refuses `DATASET_MISMATCH`, a POST of an old intent
  gets `DATASET_RETIRED` (`CONFLICT`, never no-create), and lookups on the retired dataset still work. Recovery is
  ADR 0031's acknowledging reset.
- **A restore marker is needed.** Without one, nothing in Harbor records that a restore happened, which intents were
  in flight, or which window was lost. ADR 0035 section 3 proposes it.

## 8. Write isolation

PRD and ADR 0031 section 11: isolation at the process or network level, never a flag in the database being
restored. A Harbor pause (ADR 0030) lives in Harbor's database, so the restore overwrites it.
- **Harbor writers:** the API, the extraction worker, the submit worker (and its verification claims) and the cost
  sender. Locally they are host processes: stop them. On Fly (RC1-757): scale the app and worker to zero.
- **Proof of isolation:** before the restore and before the marker, `pg_stat_activity` shows no other connection to
  the target database. The marker command checks this and refuses otherwise.
- **The sandbox is not restored and keeps running.** It is the destination truth reconciliation reads. Its order API
  stays open, because Harbor is the only client and Harbor is stopped.

## 9. Backups

- **Local (compose):** `pg_dump -Fc` and `pg_restore` run inside the compose container (`docker compose exec -T
  postgres`), so the client matches the server (`postgres:17-alpine`). The host's client may not match: this machine
  has libpq 18, and the CI runner's packaged client is older than 17, which pg_dump refuses. Restore into a new
  database, then point Harbor at it. **Keep the abandoned database read-only:** it is the only copy of the window's
  evidence. Triggers are post-data in a custom-format dump, so loading rows does not fire the insert guards, and
  `--disable-triggers` is neither needed nor allowed.
- **Neon (described only, never run):** branch restore to a timestamp or LSN (the old head is kept as a backup
  branch, preserving the window's evidence), or create a branch at a timestamp and point the app at it. Isolation
  and the marker apply the same way. No Neon operation is part of this story.

## 10. Job schema versions (NF-09)

- `jobs` has no schema-version column (`migrations/0001_intake.sql:40-51` plus later ALTERs). No worker checks one.
- What exists: the command carries `schema_version: "order-1.0"` (`harbor/submission.py:24`, `:168`), and the
  sandbox accepts only that (`sandbox_erp/contract.py:79`). Extraction records its schema version per attempt
  (`harbor/worker.py:198-204`). `schema_migrations` records applied migrations (`harbor/db/__init__.py:24-34`).
- A restore can bring back an older migration level. `migrate` moves it forward. A backup from a **newer** level than
  the code cannot be detected today. The marker command refuses it (ADR 0035 section 5). Per-job versions and worker
  refusal are F1.

## 11. Tests and isolation

- Integration tests use per-session databases (`tests/integration/conftest.py:164-178`) and per-module sandbox
  databases cloned from a session template (`:134-161`). Serial tests restart services. The drill does not, so it
  can run under xdist.
- Destination-truth helpers exist: `exactly_one_order` (`tests/integration/test_submit_recovery.py:134-141`) reads
  orders, reservations and `received_requests` (simulator ground truth, `sandbox_erp/migrations/0002_received_requests.sql`).
- Fault kinds for state 2: `transient_5xx` (before create, `sandbox_erp/faults.py:18`).

## 12. Acceptance map

| AT | Today | This story |
|---|---|---|
| AT-34 must-pass | none, no owner (`tests/acceptance_map.yaml:233-239`) | the drill becomes the owner; coverage `covered` |
| AT-19, AT-20, AT-24, AT-26 | covered | unchanged; the drill relies on their guards (same key, lookup, no new key, reference uniqueness) |
| AT-22 two workers after lease expiry | covered | unchanged; section 5.4's token reuse is the restore-specific version, closed by isolation and the marker |
| AT-31 pause, AT-32 reset | covered | unchanged; the marker never pauses or resets |

`tests/test_acceptance_map.py:17-18` already lists AT-34 as must-pass. `docs/acceptance.md:7` reads "12 of 13"
until a full run regenerates it.
