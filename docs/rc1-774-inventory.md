# RC1-774 dataset reset inventory

Inspected before drafting ADR 0031. Base: `dcccd5b` (current `origin/main`, includes `56c3a04`), 2026-12-11.
No implementation changes. Read: RC1-774 through Jira REST (`seed.jira_cli get`), the PRD v1.0 attached to RC1-738
(IN-08, SU-09, AT-32, AP-06, NF-08), ADRs 0012, 0019, 0021, 0022, 0028, 0029, 0030, migrations 0012-0018, and
the Harbor and sandbox code listed below. Jira status was not changed (RC1-774 is still Idea).

## What exists today

- **The sandbox already has datasets** (ADR 0012 section 4, sandbox migration 0001). Every business row is keyed by
  dataset; `datasets_one_current` allows one current row; `POST /admin/reset` (sandbox admin token) retires the
  current dataset and seeds a new one with a sandbox-generated id; `python -m sandbox_erp.seed --reset` does the
  same locally. A create naming a retired dataset gets `409 DATASET_RETIRED`, `no_order_created: true`.
- **Harbor has no notion of a current dataset.** The dataset an intent names comes from the ERP facts the
  validation read (`erp_facts` -> `report.facts.detail.dataset` -> `submission.build_business` -> intent). Nothing
  in Harbor records which dataset is current, so nothing in Harbor can refuse work for a retired one.
- **An intent's dataset is already frozen.** `submission_intents.dataset` and the command bytes (which embed it) are
  immutable (0009/0011 guard). Every outbound call names the intent's dataset, never "the current one". So an old
  intent cannot address a new sandbox namespace today: the gaps are Harbor-side fencing, a race in the sandbox, and
  identity keys that ignore the dataset.
- `DATASET_RETIRED` classifies as `CONFLICT` (`erp.classify`: 409 with `no_order_created`). `finish` holds the
  case and sets the intent `outcome_unknown`; it is never treated as a no-create proof. Correct, and unchanged.

## Job kinds

| Kind | Touches the destination | Dataset it uses | Fenced today | Proposed (ADR 0031) |
|---|---|---|---|---|
| `extract` | No (model call only) | None | n/a | Unfenced. Records its case's epoch. Its output cannot reach the destination without a new approval, which a retired epoch refuses. |
| `validate` | Reads only: prices, inventory | Sandbox's current at read time | `erp_facts` refuses two reads naming different datasets | Unfenced read. Approval refuses a report whose facts dataset is not the case epoch's dataset (`DATASET_MISMATCH`) or whose case belongs to a retired epoch (`DATASET_RETIRED`). |
| `submit` | POST and lookups | `intent.dataset` | Only the sandbox's `DATASET_RETIRED`, which is racy (below) | POST authorization refused for a retired epoch, under the new dataset lock, plus a database trigger. Lookups continue, lookup-only, within existing budgets. |
| `conflict_verify` | Lookups only | `intent.dataset` | n/a (cannot POST) | Unfenced: it reads the old namespace and records evidence on the old intent. It never reaches `_start_attempt`. |

## Writers that touch the destination or record its evidence

| Writer | Where | Locks held | Dataset today | Proposed fence |
|---|---|---|---|---|
| POST authorization: `INSERT submission_attempts` | `submit_worker._start_attempt` (all dispatch paths, ADR 0030 table) | job, intent, case, identity, control (shared) | intent's | New check after the conflict check, before the pause check: the intent's epoch must be current, under the scope's dataset lock (shared). Retired: no attempt row; `DATASET_RETIRED` hold or lookup-only. New BEFORE INSERT trigger refuses an attempt for a retired-epoch intent (it takes the same shared lock). |
| POST send | `dispatch` -> `ErpAdapter.send_order` | none | the stored bytes name the intent's dataset | Unchanged. An authorized-before-reset POST may still arrive. The sandbox lands it in the old namespace or refuses it. It can never land in the new one. |
| Sandbox create | `sandbox_erp.orders.create_order` | sandbox advisory locks | `p.dataset != current_dataset()` is checked **outside** the create transaction | Fix the race: inside the create transaction, read the named dataset row `FOR SHARE` and refuse if retired. The sandbox reset retires by `UPDATE ... FOR UPDATE` on the same row. |
| Lookup authorization: `INSERT submission_lookups` | `_authorize_lookup` (submit `begin`; verify `begin`) | job, intent (verify also case, identity) | intent's (0011 trigger checks it) | Unfenced by design: it reads the old namespace. Budgets unchanged. |
| Lookup send | `look_up` -> `lookup_by_external_reference(intent.dataset, ...)` | none | intent's | Unchanged. The sandbox answers lookups for retired datasets (truth about the old namespace). |
| Attempt outcome (receipt) | `record_outcome` from `finish`, and its stale fallback | intent (and job when owned) | `checked_dataset` must equal the intent's (0011 trigger) | Unchanged. A late receipt is stored on its own attempt and intent, `applied` true or false. |
| Lookup outcome | `_record_lookup` from `after_lookup` (both workers) and stale fallbacks | intent (and job when owned) | via its lookup row | Unchanged. |
| Conflict | `_record_conflict` (begin, after_lookup, finish, `_late_evidence`, verify `_record`) | intent, case, identity | n/a | Unchanged writer. Which conflicts block which PO is Q1 (needs approval). |
| Decisions | `_decide` confirm / reject (and `submission_record_rejection`, 0012) | job, intent, case, identity | n/a | Unchanged: evidence decides an old-epoch intent exactly as before (Q5). |
| Resolution | `conflict_resolution.resolve` (proof: lookup of intent's dataset, 0018 trigger) | `_lock`: the intent's jobs (id order), intent, case, identity | intent's | Unchanged. |
| Manual resume | `submission_resume` | job, intent, case | n/a | Unchanged: `DATASET_RETIRED` is not in `RESUMABLE`. A resumed old-epoch job may reconcile by lookup; its POST is still refused at authorization. |
| Sandbox reset | `POST /admin/reset`, `seed --reset` -> `seed_new_dataset` | one transaction: retire the current row, insert the new dataset and its seed rows | generates its own id | Takes a named dataset id and an expected current dataset (compare-and-set), so a replayed or stale reset cannot retire a newer dataset. See ADR 0031 section 9. |
| Sandbox fault `change_fact` | `/admin/facts` | n/a | current | Unchanged (test control, current dataset only). |

## Readers and places that assume the active dataset

| Reader | Assumes | Proposed |
|---|---|---|
| `erp_facts.ErpFacts.fetch` | Whatever the sandbox serves | Unchanged. The dataset it saw is in the report. |
| `submission.build_business` | Facts dataset becomes the command's dataset | Unchanged. |
| `approval._approve_locked` | Facts dataset, with no check against anything | Readiness adds `DATASET_RETIRED` / `DATASET_MISMATCH`. The intent records the case's epoch. A trigger checks it is current (shared lock). |
| `readiness.approval_readiness` | Freshness only (`VALIDATION_STALE`) | Adds the two dataset refusals. |
| `submit_worker` dispatch, lookups, `_outcome_row` | `intent.dataset` (never "current") | Unchanged. |
| `conflict_verify.process`, `conflict_resolution` proof | `intent.dataset` | Unchanged. |
| `timeline` | Shows intent and lookup datasets | Adds reset and fence rows (ADR 0031 section 10). |
| Sandbox reference reads, `/v1/capabilities` | Current | Unchanged. Harbor uses `/v1/capabilities` to confirm seeding. |
| Sandbox lookups | The named dataset, retired included | Unchanged, intentionally. |

## Identity and reservations that ignore the dataset

These decide what happens to old cases after a reset (ADR 0031 section 8, Q1):

| Key | Table / function | Dataset-scoped |
|---|---|---|
| Same bytes -> same case | `artifact_identities (scope, artifact_sha256)` | No |
| One logical case per PO | `case_identities_one_logical (scope, customer_id, po_normalized)` | No |
| One open intent per PO | `submission_intents_one_open_per_po` | No |
| One open intent per reference | `submission_intents_one_open_per_ref (dataset, external_ref)` | **Yes** |
| One open intent per case | `submission_intents_one_open_per_case` | n/a |
| Replacement intent rules (ADR 0022) | `submission_intents_replacement` (0012) | No |
| Open conflicts, the 8 readers (ADR 0028) | `open_submission_conflicts(scope, customer, po)` (0018) | No |
| Identity lock | `identity_xact_lock(scope, customer, po)` | No (stays so: coarser is safe) |
| External reference | `submission.external_ref(scope, customer, po, version)` | No: the same PO gets the same reference in every dataset, which is fine because orders are unique per (dataset, reference) |

Without a change here, re-sending the demo fixtures after a reset lands each one as a repeat delivery of its old
case, and a PO whose old intent was confirmed can never be approved again. The reset would fence correctly, but the
demo would not be fresh.

## Pause, conflicts, lock order

- Pause (ADR 0030): one shared advisory lock per scope, taken last by the authorizer. Pause and resume take only that
  lock (exclusive). Parked jobs are claimed again on resume and re-checked at authorization.
- Conflicts (ADR 0028): writers hold intent, case, identity. Readers go through `open_submission_conflicts`.
- Existing order: job row, intent row, case row, identity key, control lock (shared, authorization only).
  Late-evidence path: intent, case, identity. Approval: case, identity. Resolution (`conflict_resolution._lock`): the
  intent's jobs in id order, intent, case, identity. Intake takes no advisory lock.

## Corrections after review (2026-12-11)

- `seed_new_dataset()` already retires the current dataset and seeds the new one in one transaction. The only
  sandbox race is the create-side `DATASET_RETIRED` check, which runs outside the create transaction.
- `conflict_resolution._lock()` takes the intent's jobs, then the intent, case and identity. An earlier draft of this
  table said "case, identity, intents".
- Relationships that cross cases and ignore the dataset, beyond the unique indexes and conflict readers above:
  `case_links` and `identity._classify` / `reconcile` (comparison with the logical owner), `identity._promote` /
  `release` / `_recompare_linked`, `case_link_decisions` and `identity.collision_precedents`, `link_decisions`
  `apply_amendment` (amendment revision on the logical case), `case_inherited_sources` (grants read by
  `harbor.evidence` and `harbor.originals`), `approval._prior_external_ref` and `_open_intent_elsewhere`
  (replacement discovery), `conflict_resolution.evaluate` / `_episodes` / `resolve` (candidate intents, verification
  episodes keyed by identity, the client's conflict manifest), `submit_worker.open_conflicts` and the alert query in
  `_record_conflict` (direct SQL, not the 0018 function), and `rejection` release and promotion.
- Tests: each xdist session has its own Harbor and sandbox databases, but most submission tests call the sandbox's
  `/admin/reset` directly before approving (`tests/integration/test_submit_worker.py` `erp` fixture and others).

## Source map

`harbor/submit_worker.py`, `harbor/submission_jobs.py`, `harbor/conflict_verify.py`, `harbor/dispatch_control.py`,
`harbor/timeline.py`, `harbor/approval.py`, `harbor/readiness.py`, `harbor/erp.py`, `harbor/erp_facts.py`,
`harbor/submission.py`, `harbor/submission_resume.py`, `harbor/intake/service.py`, `harbor/identity.py`,
`sandbox_erp/app.py`, `sandbox_erp/orders.py`, `sandbox_erp/seed.py`, migrations 0007, 0009, 0011, 0012, 0017, 0018,
sandbox migration 0001.
