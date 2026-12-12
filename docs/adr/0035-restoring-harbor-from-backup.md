# 35. Restoring Harbor's database from a backup

Status: Accepted (RC1-784, revision 2; accepted by Reid 2026-12-12). Amends ADR 0031 section 11. Q1-Q5 approved by Reid as recommended
(2026-12-12). Implemented in migration 0021, `harbor/restore.py`, `harbor/submit_worker.py` and
`tests/integration/test_restore_drill.py`; runbook entry in `docs/runbook.md`.

Revision 2 records what implementation settled:
- `id_floors` stores each sequence's value right after the gap. "After the restore" means an id above that floor, not
  a timestamp, so a clock jump cannot move a lookup across the restore (NF-08).
- A suspect counts as looked up once a lookup authorized after its latest restore has any recorded answer. FOUND,
  NOT_VISIBLE and UNKNOWN all count: after any answer, the existing rules apply (a lookup that proves nothing leads to
  the same key and bytes, ADR 0021). A lookup authorized with no answer (worker died) does not count.
- A pending suspect whose lookup finds an order that does not verify moves `pending -> outcome_unknown` and holds
  (`RECEIPT_MISMATCH` or `RECEIPT_CONFLICT`). That is the second guarded edge. It needs a FOUND lookup after the
  restore.
- The record also refuses `RESTORE_NOT_MIGRATED` (run step 3 first) and `LABEL_REUSED`. An exact replay returns the
  original record.
- Cancelled jobs keep their token: the 0013 guard refuses any change to them, and they are never claimed.

## Context
PRD NF-01: database-backed state and object references are the recovery source of truth, and "a backup/restore drill
must demonstrate recovery of one approved pending intent without a second remote create." AT-34 (must-pass, NF-01
and NF-09): "Backup restore with an approved/uncertain intent: reconcile remote truth without a second order." G3
needs every submission invariant to hold under restore. NF-09 asks what a rollback can restore locally and why it
cannot undo an ERP order. PRD section 16 asks for a runbook entry: what is known, what is safe, what is prohibited.

The [inventory](../rc1-784-inventory.md) found:
- A restore discards every Harbor row written after the backup: evidence, audit, model calls, revisions, outbox
  sends and sign-outs (inventory section 3). The object store is untouched (section 4).
- **A restored pending intent POSTs without a lookup first** (`submit_worker.py:635-639`). The same key makes the
  sandbox replay, and the external reference's uniqueness backs it, so no second order is created. But the lookup
  before any create, which ADR 0021 gives an uncertain intent, does not apply (inventory 5.2).
- A restored outcome-unknown intent looks up before any POST (`submit_worker.py:640-644`), within its restored budget
  window (inventory 5.3).
- The restore re-issues fencing tokens and row ids that were issued in the lost window (inventory 5.4).
- Nothing records that a restore happened.

**Destination truth decides what happened remotely. A restored record is never proof that something did not
happen.**

## Decision

### 1. Amending ADR 0031 section 11
The sentence "Restoring Harbor's own database is out of scope: it would discard evidence." becomes:

> Restoring Harbor's own database discards the evidence written after the backup. It is a recovery from a lost or
> corrupt database, never a rollback tool, and it follows ADR 0035. A restore of the sandbox and of Harbor together
> is out of scope.

The rest of section 11 (the sandbox restore, destination-side isolation) is unchanged.

### 2. Procedure
1. **Isolate at the process level.** Stop every Harbor writer: API, extraction worker, submit worker (including
   verification claims) and any `cost_telemetry flush`. Locally, stop the processes. On Fly, scale the app and
   worker to zero. A Harbor pause does not count: it lives in the database being replaced. The sandbox keeps running.
   It is the destination truth, and Harbor is its only client.
2. **Restore into a new database.** Locally: `pg_restore` of a `pg_dump -Fc` archive, both run in the compose
   container. Neon: branch restore or a branch at a timestamp (section 6). Keep the abandoned database read-only. It
   holds the only copy of the window's evidence.
3. **Migrate** the restored database forward (`python -m harbor.db`).
4. **Record the restore** (section 3): `python -m harbor.restore record --backup-label ... --backup-taken-at ...
   --reason ...`. The command refuses if any other session is connected to the database.
5. **Point Harbor at the restored database and start it.** Reconciliation runs through the normal worker (section 4).
   An operator may pause dispatch first (ADR 0030). Lookups still run while paused.
6. **Read the restore's status** (`python -m harbor.restore status <id>`) until every suspect intent is decided or
   held. Holds go through the existing resume and conflict paths.

### 3. The restore record
Migration 0021 adds two append-only tables (no UPDATE, DELETE or TRUNCATE):
- `harbor_restores`: id, backup label, backup taken at (operator-supplied, from the archive's `Archive created at` or
  the Neon restore point), restored at (database clock), actor, reason (3-500 characters), method (`pg_restore`,
  `neon_branch_restore`, `neon_branch_at_time`), the migration level found, the restored dataset head
  (epoch, dataset) and the sandbox's observed current dataset, and the token and id gap applied. At most one
  per backup label.
- `harbor_restore_suspects`: one row per intent that was non-terminal in the restored database (`pending`,
  `dispatching`, `outcome_unknown`): intent, case, job, status at restore, case status at restore. Terminal intents
  are not suspects. Their receipts and no-create proofs are evidence and stay decided.

In the same transaction, the command:
- **Moves every counter past the window** (Q2). Every job's `fencing_token` grows by 1,000,000 and every identity
  sequence by 10^9. Claims are bounded per window (`MAX_CLAIMS_BEFORE_DISPATCH`, `MAX_DISPATCHES`, `MAX_LOOKUPS`), so
  no token issued after the restore can equal one issued before it. Ids get the same guarantee for any window below
  10^9 rows. This is in addition to process isolation, not instead of it.
- **Ends every open session** (`ended_at = restored_at`). Sign-outs in the window were lost (Q3).
- Writes nothing else. It changes no intent, case, job state, pause or dataset event.

What the record can and cannot say: it names the **window** (backup taken at to restored at) and the **intents at
risk**. It cannot list the rows lost: only the abandoned database can, and the runbook says how to read it. The status
command derives the reconciliation from the suspects and the evidence written after `restored_at`. For each suspect
it reports the status at restore, the current status, and the proof (the lookup or create answer authorized after the
restore, with `replayed` where present) or the hold reason. That is what destination truth supplied.

The timeline (ADR 0029) shows `restore.recorded` on each suspect's case (restore id, status at restore, window), plus
the existing submission entries. Ids, codes and counts only (ADR 0032).

### 4. Reconciliation: lookup before any POST for a restored intent (Q1)
A suspect intent with no lookup authorized after its restore counts as **uncertain**. `_uncertain` returns true for
it, so the existing paths apply unchanged:
- `begin`: an uncertain intent gets a lookup before any POST. For a `pending` suspect this is new. Today pending
  goes straight to `_start_attempt`.
- `_withhold` (paused) and `_fence` (retired epoch): an uncertain intent is scheduled lookup-only, not parked or
  held. So reconciliation also runs under a pause.
- `after_lookup`: `FOUND` with a verifying receipt confirms. `NOT_FOUND` proves nothing and falls through to the same
  key and stored bytes. It never mints a key.

To confirm a pending suspect by lookup, two guarded edges are added:
- intent `pending -> confirmed`, allowed only with `confirmed_lookup_id` naming a verified FOUND lookup of this
  intent, authorized after a restore that lists the intent as a suspect (trigger);
- case `approved -> submitted`, which the existing case trigger already allows only with a confirmed latest intent.

`after_lookup` accepts a `pending` intent only when it is an unlooked suspect. Nothing else changes: no new
authorization path, no change to fencing, budgets, the pause check, the dataset fence or ADR 0028's rules.

A suspect whose restored budget window has closed is exhausted before its lookup (`submit_worker.py:633-634`). That is
safe: nothing is sent and the case holds. The existing manual resume sends an uncertain intent to `outcome_unknown`,
so its next claim looks up first. The runbook covers it.

### 5. Schema versions (NF-09)
`harbor.restore record` refuses (`RESTORE_SCHEMA_AHEAD`) when `schema_migrations` lists a migration the code does not
have: a backup from newer code. An older level is migrated forward in step 3. Per-job schema versions, with a worker
that refuses an incompatible job, are not built here (F1).

### 6. Backups
- **Local and CI:** `docker compose exec -T postgres pg_dump -Fc` and `pg_restore`, so client and server are both 17.
  Restore into a new database and keep the old one. Triggers are post-data in a custom-format archive, so loading rows
  fires no insert guard. `--disable-triggers` is not used.
- **Neon (described, never run in this story):** branch restore to a timestamp or LSN keeps the pre-restore head as a
  backup branch. A branch created at a timestamp leaves the original untouched. Either way: isolate first, migrate,
  record, then repoint the app. A rehearsal on a throwaway branch is F5.

### 7. What a restore cannot do (NF-09)
A restore brings back Harbor's view of the world at the backup: cases, revisions, approvals, intents, jobs, evidence
and audit rows up to that moment. It cannot undo anything that left Harbor. An order the sandbox created stays
created: the destination is a separate system with its own database (ADR 0005), and Harbor has no delete or cancel
call (ADR 0012). Model spend, Datadog telemetry and emails already sent stay sent. After a restore, Harbor learns
what happened only by asking the destination again, under the same key and external reference.

### 8. Runbook
New `docs/runbook.md` with the PRD section 16 shape. This story writes one entry, "Harbor database restored from a
backup":
- **Known:** the window; the suspect intents; that every suspect may have been sent and created; that terminal
  intents keep their evidence; that sessions were ended.
- **Safe:** isolating at the process level; restoring into a new database; keeping the old one read-only; recording
  the restore; pausing dispatch; letting suspects look up; manual resume of an exhausted suspect (it reconciles
  first); ADR 0028 verification and resolution; reading the abandoned database to list what was lost.
- **Prohibited:** creating a new key, or a new approval, to retry a suspect intent; treating a restored `pending` or
  `outcome_unknown` status as proof of no create; marking an intent rejected without a REJECTED answer; running the
  workers or the API during the restore; relying on a pause as isolation; `cost_telemetry flush` for emissions older
  than the backup (F3); deleting the abandoned database before the suspects are decided; restoring the sandbox in the
  same procedure.

The other section 16 entries are F4.

### 9. The drill (AT-34 owner)
`tests/integration/test_restore_drill.py::test_at34_a_restore_reconciles_a_pending_and_an_unknown_intent_without_a_second_order`:
1. Own databases: a Harbor database per test, cloned from a migrated template and bound like a session database, on
   the module's sandbox database, then a Harbor reset to a fresh dataset. Cases are built from fixtures (stubbed
   model, no spend).
2. Intent B approved, then one claim against a `transient_5xx` fault: `outcome_unknown`, nothing created. Intent A
   approved after it, job queued (pending).
3. **Backup** (`pg_dump -Fc`).
4. **The world moves on:** the worker sends A (created) and retries B (created). Exactly one order per reference.
5. **Isolation:** the test runs no worker from here, and `harbor.restore record` checks `pg_stat_activity`.
6. **Restore** into a new database, migrate, record. Before any claim, A is `pending` and B `outcome_unknown`. The
   record lists both, and neither is decided by the restored data.
7. **Reconcile:** run the worker until idle.
8. **Assert against destination truth:** one order per reference (`exactly_one_order`). Every request since step 5
   is a lookup: `received_requests` gains no create request for either reference. Both intents are confirmed by a
   lookup above the restore's lookup floor, and A's case is `submitted`. The status command reports both, with
   lookup proof and no POST. Every job token is above its value in the abandoned database. The abandoned database
   still holds the window's attempts, and the restored one does not: the loss the runbook describes. A's timeline shows
   `restore.recorded`.

With the lookup-first branch disabled, this test and two others fail (checked once while building).

Further tests in the same module: a pending suspect never sent is looked up (NOT_VISIBLE) and then sent once under
its own key; a suspect past its budget window is held, sends nothing, and its manual resume looks up first; while
paused, suspects are looked up and confirmed, never parked; `RESTORE_NOT_ISOLATED`, `RESTORE_SCHEMA_AHEAD`, the exact
replay and `LABEL_REUSED`; sessions are ended, every sequence moves past its gap, and the record refuses UPDATE,
DELETE and TRUNCATE; the new edges are refused for an intent no restore lists and for a suspect with no lookup since
its restore.

Isolation: not `serial`. Each test creates uniquely named Harbor and sandbox databases and drops them, and restarts no
service. `pg_dump` and `pg_restore` run through `docker compose exec`, which xdist workers can call concurrently.
Without Docker the module skips locally and fails under `HARBOR_REQUIRE_INTEGRATION=1`, like the other integration
tests.

`tests/acceptance_map.yaml`: AT-34 `covered`, `must_pass`, owner above. `docs/acceptance.md` is regenerated from one
full run.

## Consequences
- AT-34 gets an owner, and G3's last must-pass gap closes if the drill passes.
- A restored pending intent costs one lookup before its POST. Nothing else on the normal path changes.
- Migration 0021 and a new CLI module. The worker change is confined to `_uncertain`, the pending branch of `begin`,
  `after_lookup`'s status check, `_decide` accepting a pending suspect, and two guarded intent edges plus the case
  edge `approved -> submitted`.
- Everyone signs in again after a restore.
- Restores leave gaps in the audit record that only the abandoned database can fill. The audit record is still
  application-enforced and not complete (RC1-778, RC1-779).

## Follow-ups (filed 2026-12-12)
- **F1** (RC1-791) NF-09: per-job schema version and worker refusal, plus the rollback runbook entry.
- **F2** (RC1-792) Orphans: orders created at the destination for intents a restore lost. Needs a destination listing or a
  reconciliation by reference from re-intake.
- **F3** (RC1-793) Cost outbox after a restore: emissions sent in the window are unsent again. Decide between skip-with-record
  and send-with-dedupe.
- **F4** (RC1-794) The other PRD section 16 runbook entries (provider outage, object storage failure, database outage,
  queue/lease problems, ERP rate limiting, remote response loss, mismatched receipt, stale catalog, failed
  deployment).
- **F5** (RC1-795) A Neon restore rehearsal on a throwaway branch, run by a person, after RC1-757.

## Questions (approved 2026-12-12, as recommended)
- **Q1. Lookup before POST for restored pending intents (section 4).** Approved. Without it, A's restored POST would
  be replayed by the sandbox rather than create a second order, which relies on two destination behaviors a real ERP
  may not have (keys that never expire, one order per reference). The drill asserts no create request after the
  restore, so it checks this rule.
- **Q2. Counter gap.** Recommended: tokens +10^6, sequences +10^9, recorded on the restore. The alternative is to rely
  on process isolation alone.
- **Q3. End all sessions at restore.** Recommended. The alternative: leave them, and accept that sign-outs in the window
  are undone until each session expires.
- **Q4. Scope of NF-09 here.** Recommended: only the `RESTORE_SCHEMA_AHEAD` refusal, with per-job versions as F1.
- **Q5. AT-34 wording.** The PRD says "approved/uncertain". One owner test covers both in one run; AT-34 is marked
  covered.
