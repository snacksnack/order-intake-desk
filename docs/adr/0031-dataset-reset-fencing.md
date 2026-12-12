# 31. Resetting the demo dataset with job fencing

Status: Accepted (RC1-774, revision 4; accepted by Reid 2026-12-11). Implemented in PR #51, including the
publication fix in 0877183.

Amended by ADR 0035 (RC1-784): section 11's last bullet, on restoring Harbor's own database.

Revision 4 records what implementation settled. None of it changes approved behavior:
- one request table, `dataset_requests`, for bind, reset and completion, holding actor and reason (sections 2, 4.3);
- the sandbox's negative answer code is `RETIRED_FOREVER` (4.2);
- a completion request publishes from an already recorded positive answer without a new call, and its fingerprint
  includes the reason (4.3);
- the scope and dataset refusals apply as worded in section 6;
- an intake that loses a duplicate-artifact claim to a reset retries in the new epoch (section 5);
- the fence-hold columns are listed (section 7);
- local configuration lives in `.env.example`, not compose (section 11);
- the timeline kinds are named (section 12);
- the test fixtures are described (Tests);
- review of PR #51 found three concurrency defects, now fixed:
  - the sandbox serializes resets on one lock and refutes only a retired dataset (4.2);
  - completion requests for one reset are serialized (4.3);
  - a completion stores the reset it targets (4.3);
  - concurrent gate publishers both succeed with one gate (4.3).

Revision 3 adds the review corrections to revision 2: completion and supersession are serialized (4.3, 4.4), the
epoch rule is defined independently of sequence numbers (section 2), completion requests are idempotent and audited
(4.3), and the three revision-2 recommendations are accepted (pending-epoch intake, a 5 s busy limit, manual
completion).

Revision 2 followed review of the first draft. Approved there: epoch-scoped identity (Q1), a reset-only credential
(Q2), no pause prerequisite (Q3), lookups on retired datasets (Q4), evidence keeps deciding old intents (Q5),
extraction unfenced (Q7), and the late-evidence behavior. Q6 is accepted only with an enforced single-owner boundary
(section 1). This revision rewrites the bootstrap (section 3), the reset lifecycle and its recovery (section 4), the
lock sequences (section 9), epoch isolation (section 10) and the restore procedure (section 11).

## Context
PRD IN-08: "A reset creates a new isolated namespace and cannot cause old delayed jobs to write into the new one."
SU-09: "Dataset resets fence old jobs and use a new namespace so delayed callbacks cannot affect a fresh demo."
NF-08 ties uniqueness and tombstone records to the life of a dataset namespace. AT-32: dataset reset with a delayed
old job; namespace fencing prevents writes into the new dataset. AP-06 lists administrative reset among the audited
events. Only the administrator role may reset.

From the inventory (`docs/rc1-774-inventory.md`):
- The sandbox keeps every row per dataset. `seed_new_dataset` retires and seeds in one transaction. A create naming a
  retired dataset is refused, but that check runs **outside** the create transaction.
- Harbor has no record of a current dataset. An intent's dataset is whatever its validation's facts read said,
  frozen into its command bytes, so an old intent cannot address a new namespace. Harbor still cannot refuse an old
  intent's work, though, or tell whether the sandbox it reads is the one it means to use.
- Harbor's identity keys and cross-case relationships ignore the dataset.

## Decision

### 1. Ownership: one scope, one sandbox, one reset credential
In v1, one Harbor deployment owns one sandbox, through one scope. This is enforced, not just documented:
- **Harbor.** The dataset chain (section 2) is global, with one root. A trigger requires every event to carry the
  root's `scope` and `sandbox_id`. The reset, bind and complete endpoints refuse unless the session's scope equals
  `settings.scope` and the chain's owner scope (`403 NOT_DATASET_OWNER`). Readiness and the intent insert trigger
  refuse an approval in any other scope (`DATASET_NOT_OWNED`).
- **Sandbox identity.** A sandbox migration creates a singleton `sandbox_identity (sandbox_id uuid)`, set once and
  immutable by trigger (no update, delete, second insert or truncate).
  `/v1/capabilities` returns it. Bind records it. Before every seeding call, Harbor reads `/v1/capabilities` and
  refuses to send the reset credential to a sandbox whose `sandbox_id` differs (`SANDBOX_MISMATCH`). A database
  restore keeps the id, since it lives in the restored database.
- **Credential.** `SANDBOX_RESET_TOKEN` (sandbox) and `HARBOR_ERP_RESET_TOKEN` (Harbor) are accepted only by
  `POST /admin/datasets`. The request names an `owner` (`harbor:<scope>`), which must equal the sandbox's
  `SANDBOX_RESET_OWNER` (`403 NOT_OWNER`). The full sandbox admin token still never reaches Harbor (ADR 0012).
  Once the sandbox has an owner configured, its unconditional `POST /admin/reset` is refused (`409 OWNED_USE_CAS`).

### 2. What "current dataset" means, and where it lives
Harbor's single source of truth is the append-only chain `dataset_events` (one root, linear, like ADR 0030's chain):
`seq, kind ('bind' | 'reset'), epoch, follows, follows_seq, follows_epoch, scope, sandbox_id, dataset,
expect_current, observed_current, supersedes, divergence, legacy_intents, request, created_at`. `request` references
`dataset_requests (actor, client_request_id, action ('bind' | 'reset' | 'complete'), fingerprint, scope, reason,
request_id, target_event)`, unique on `(actor, client_request_id)`. Every request is stored there, including completion requests
that never become an event, so actor and reason live in one place.
- The **current epoch** is the head's `epoch`. Each event opens exactly one epoch, numbered independently of `seq`:
  a root `bind` opens epoch 1, a root `reset` opens epoch 2, and every later event is a `reset` opening its
  predecessor's epoch + 1. A `bind` is only ever the root. The database enforces this: `(follows, follows_epoch)`
  references the predecessor's `(id, epoch)`, `follows_seq = seq - 1`, and a CHECK ties `kind`, root-ness and `epoch`
  together.
- An epoch is **bound** to the event's `dataset` and **open for approval** only once a committed
  `dataset_seedings` row exists for that event. For a bind, that row is written in the same transaction from the
  observation it records.
- With no events, the current epoch is 1, unbound and closed for approval (`DATASET_UNBOUND`).

The sandbox's `datasets` table is the destination's own, independent fence. Harbor never infers "current" from a
facts read. A divergence fails closed (approval needs facts naming the bound dataset) and is recovered explicitly
(section 4.4).

### 3. Bootstrap: binding epoch 1
Every row that exists today belongs to epoch 1 (`dataset_epoch` default 1, section 5). Every existing intent keeps the
dataset it stored. Nothing historical is inferred or rewritten.

`POST /api/admin/dataset-bind {reason, client_request_id}` (`admin.operate`, owner scope) is allowed only while the
chain is empty. Harbor reads `/v1/capabilities` (`sandbox_id`, current dataset `D`). Then, in one transaction under
the dataset lock (exclusive, section 9), it checks that every **non-terminal** epoch-1 intent names `D`.
- Consistent: insert the root `bind` event (epoch 1, `dataset = D`, `sandbox_id`) and its `dataset_seedings` row.
  Epoch 1 then opens for approval of facts naming `D`.
- Inconsistent: refuse `409 LEGACY_DATASET_INCONSISTENT`, list the intents and the datasets they name, and write
  nothing. Approval stays closed. The explicit reconciliation is a **root reset** (section 4 with
  `acknowledge_current = D`): it retires epoch 1 unbound, fences those intents like any old work, and opens epoch 2
  once seeded. Terminal intents naming other datasets are history and do not block a bind.

### 4. The reset lifecycle
#### 4.1 Request
`POST /api/admin/dataset-reset {reason, client_request_id, acknowledge_current?, supersedes?}` (`admin.operate`,
owner scope). Replaying the same `(actor, client_request_id)` with the same body returns the original event and
then runs completion (4.3). The same id with any other body is refused `409 REQUEST_ID_REUSED`.

Before the transaction, Harbor reads `/v1/capabilities` (`sandbox_id` must match; observed current `O`). In one
transaction holding the dataset lock exclusively:
1. **One pending reset.** If the head is a reset without a seeding row, it is pending. A new reset is refused
   `409 RESET_PENDING` unless it supersedes the head (4.4).
2. **The expectation.** `expect_current` is the head's bound dataset. If `O` differs from it (an out-of-band
   change), refuse `409 SANDBOX_DIVERGED {bound, observed: O}` unless `acknowledge_current = O`. In that case
   `expect_current = O` and `divergence = {bound, observed}` is stored. For a root reset, `expect_current = O` and the
   acknowledgement is required.
3. Insert the `reset` event. Harbor generates `dataset` (`harbor-v1-<date>-<random>`), unique across the chain.
   `expect_current` is stored here once. Completion only ever reads it and never recomputes it.

The commit opens the new epoch for intake, retires the previous epoch for every write (section 7), and opens nothing
for approval.

#### 4.2 The sandbox side: compare-and-set, never reactivate
`POST /admin/datasets {dataset, expect_current, owner}`, in one transaction. It first takes one transaction-scoped
advisory lock that every reset in the sandbox takes, then holds the `datasets` current row `FOR UPDATE`. Two resets
therefore never interleave, and each statement of the second sees the first's commit whole: never the retirement
without the row it seeded. Only a row whose `retired_at` is set is `RETIRED_FOREVER`. The repeat of an identical
reset answers `ALREADY_CURRENT`:
| Sandbox state | Answer | Writes |
|---|---|---|
| current = `expect_current` and `dataset` unknown | `201 SEEDED` | retire current, seed `dataset` |
| current = `dataset` | `200 ALREADY_CURRENT` | nothing |
| `dataset` exists and is retired | `409 RETIRED_FOREVER` | nothing |
| otherwise | `409 STALE_RESET {current}` | nothing |
Every answer names the sandbox's `sandbox_id` and its current dataset; Harbor records `STALE_RESET` as `STALE`.
A trigger makes `retired_at` immutable once set. Seeding only ever creates new ids. So a retired dataset is never
current again, through this endpoint, the CLI, or a replay. The CLI's `--reset` calls the same function with
`--dataset` and `--expect-current`.

#### 4.3 Completion, its requests, and crash recovery
**Calls and answers.** Each seeding HTTP call is recorded like a dispatch. A `dataset_seed_calls` row (event, call
number, the request that authorized it) commits **before** the request is sent. Its classified answer (`SEEDED`,
`ALREADY_CURRENT`, `STALE`, `RETIRED_FOREVER`, `UNKNOWN`) is appended to `dataset_seed_answers`, at most one per call.
Every answer is recorded, including late ones and answers for an event that has since been superseded. Unanswered
call rows stay as they are. All of these tables are append-only. A call always sends the event's stored `dataset` and
`expect_current`, never recomputed. An event allows at most 8 calls (`SEED_CALLS_EXHAUSTED` after that).

**Requests.** A call is authorized only by a request, and each request authorizes at most one call:
- the reset request itself authorizes call 1;
- `POST /api/admin/dataset-reset/{event_id}/complete {reason, client_request_id}` (`admin.operate`, owner scope) is a
  `dataset_requests` row with action `complete` and a fingerprint binding action, scope, event and reason. If the
  event is still the head, still pending, has no negative answer, and has no positive answer recorded yet, the
  request authorizes the next call. If a positive answer is already recorded (a crash before the gate), the request
  publishes the gate from it and authorizes no call.
- Completion requests for one reset run one at a time, under a transaction-scoped advisory lock keyed by the event.
  The checks, the budget count and the call number are read after it, so two requests never choose one call number.
  This lock is not the dataset lock, and no reset or bind takes it.
- A completion request stores its target event (`target_event`, required exactly for `complete`, a foreign key).
  Its replay reads the event from there, even if another request made the call or published the gate.
- Publishers hold the dataset lock shared, so two of them (a reset's answer, a completion, an exact retry) can pass
  every gate check at once. The gate's unique keys let one insert win. The other's insert runs in a savepoint: on
  the unique violation it re-reads, finds this event's gate, and reports the epoch open. Any other violation is
  raised. Neither publisher calls the sandbox.

An exact retry of either request (same actor, client id and fingerprint) never authorizes another call, even if the
earlier answer was lost. It returns the recorded answer, or `pending` with the unanswered call number. The same
client id with another fingerprint is refused `409 REQUEST_ID_REUSED`. A distinct completion request is how an
operator asks for the next call.

**Publishing the gate.** A `dataset_seedings` row opens the epoch for approval, so writing one is a state change. It
is written only in a transaction that:
- holds the dataset lock **shared**;
- re-checks that the event is still the head;
- finds a recorded `SEEDED` or `ALREADY_CURRENT` answer naming the event's dataset and the owner `sandbox_id`;
- finds **no** recorded `STALE` or `RETIRED_FOREVER` answer for the event, in any order.

A negative answer is permanent proof. `STALE` means `expect_current` was already retired, so no later call can seed
the dataset. `RETIRED_FOREVER` means the dataset was retired. So an earlier `SEEDED` answer never overrides a negative
one, whichever arrives last, and an event with a negative answer can only be superseded. A BEFORE INSERT trigger
repeats these checks and takes the shared lock itself.

| Crash point | State left | Recovery |
|---|---|---|
| before the reset commits | nothing | the request is retried as new |
| after commit, before call 1 is sent | pending, call 1 unanswered (its row commits with the event) | as the next row |
| after a call row, before HTTP | pending, an unanswered call | an exact retry reports it pending; a new completion request authorizes the next call, and the sandbox answers `SEEDED` |
| after the sandbox commits, before Harbor records the answer | pending, an unanswered call | a new completion request: `ALREADY_CURRENT`, then the gate |
| after the answer, before the gate | pending, answer recorded | an exact retry or a new completion request publishes the gate from the recorded answer without a new call |
| a delayed answer to an old call | recorded on its call | it publishes only under the rules above |

#### 4.4 Out-of-band changes and supersession
If a completion call answers `STALE` or `RETIRED_FOREVER`, something outside this flow changed the sandbox. The
reset stays pending and is never retried with a different expectation. Recovery is an explicit, audited
**superseding reset**: `supersedes = <pending event>` and `acknowledge_current = O` (freshly observed). It is allowed
only if the pending event has a recorded `STALE` or `RETIRED_FOREVER` answer and no gate. Both are checked under the
exclusive lock, so supersession and publishing are serialized: whichever commits first, the other sees it and stops.
`UNKNOWN` answers alone never allow supersession. The operator settles them with another completion request.

The superseding reset opens a new epoch with `expect_current = O`. The superseded epoch is never bound or opened for
approval. A late, delayed call for the superseded dataset cannot seed it: its `expect_current` was retired when the
`STALE` answer was given, and retirement is permanent.

An out-of-band change while nothing is pending shows as `SANDBOX_DIVERGED` (4.1). Approvals stay refused
(`DATASET_MISMATCH`, section 6). `GET /api/admin/dataset` reports the bound and observed datasets side by side.

### 5. Each case, intent and job records its epoch, once
`cases.dataset_epoch`, `submission_intents.dataset_epoch` and `jobs.dataset_epoch` are NOT NULL, default 1 for
existing rows, and immutable by trigger. Intake stamps cases under the shared dataset lock, taken before the epoch
is chosen (section 9). Jobs and intents must equal their case's epoch (insert triggers). The intent insert trigger
also requires the epoch to be the current one, open for approval and in the owner scope, and requires the intent's
`dataset` to be the epoch's bound dataset. It takes the shared lock itself. No case, intent or job ever moves to
another epoch.

Intake's duplicate-artifact check runs once without locks, as before, and again under the lock in the chosen epoch.
If the unlocked check found a case but the locked one does not (that case's epoch was retired in between), intake
starts its transaction again and creates the case in the current epoch. It tries at most three times and has no new
refusal code. The intake answer and the case view report `dataset: {epoch, status}`, where status is `open`,
`pending`, `unbound`, `retired` or `superseded`.

### 6. Approval gate
Under the existing locks plus the shared dataset lock, readiness refuses, in this order:
1. `DATASET_NOT_OWNED`: the chain is bound and the case is not in its owner scope.
2. `DATASET_UNBOUND`: the chain is empty.
3. `DATASET_RETIRED`: the case's epoch is not current. This is final for the case.
4. `DATASET_SEEDING_PENDING`: the current epoch has no committed `dataset_seedings` row.
5. `DATASET_MISMATCH`: the latest report's facts name a dataset other than the epoch's bound dataset. Revalidate.
   Facts that name no dataset are not ERP facts and are already refused when the report is built.

The intent insert trigger repeats checks 1-5 as the database guard.

### 7. Fencing by work kind
| Work in a retired epoch | Rule |
|---|---|
| `submit`, intent pending or every attempt proven not created | No attempt row. Job `held`/`DATASET_RETIRED`, case `submission_hold` (`_hold_before_dispatch`). Not resumable. Reservations kept inside the epoch. |
| `submit`, an uncertain send | No attempt row. Lookup-only reconciliation (`retry_scheduled`/`DATASET_RETIRED_LOOKUP_ONLY`) on the pause's lookup-only schedule, within the existing lookup budget and window. Then the existing exhaustion hold. |
| `conflict_verify` | Unchanged. Lookup-only, against `intent.dataset`, recorded on the old intent. |
| `extract`, `validate` | Unfenced. Neither writes to the destination. Facts are judged at approval. |
| Sandbox create | The dataset check moves inside the create transaction: `SELECT ... FROM datasets WHERE id = $1 FOR SHARE`, refused if retired. Seeding locks the same row `FOR UPDATE`. |

"Retired" means "not the head's epoch", so the fence applies from the moment the reset commits, even while its
seeding is still pending. A database trigger on `submission_attempts` refuses an attempt for a retired-epoch intent.
It takes the shared lock itself. Each fenced claim appends one `dataset_fence_holds` row (`job_id`,
`fencing_token`, `window_started_at`, `intent_id`, `case_id`, `scope`, `dataset_epoch`, `event_id` (the event that
retired the epoch), `disposition` (`held` or `lookup_scheduled`), `intent_status`, `not_before`). The row is
trigger-matched to its job and append-only.

**A job claimed at the moment of reset.** Authorization holds the shared lock until it commits, so either the
attempt commits first or the reset does. If the attempt commits first, the POST may still reach the sandbox after
the reset. Its bytes name the old dataset. The sandbox either creates the order in the old namespace before seeding
retires it, or answers `DATASET_RETIRED` (`CONFLICT` class: held, intent `outcome_unknown`, never a no-create proof).
The promise is **no new authorization after the reset commits**, not "no network send".

### 8. Late evidence (unchanged from revision 1, approved)
Receipts, lookup answers and conflicts are recorded on the old intent by the existing writers, under the intent lock.
The 0011 triggers already require them to name the intent's own dataset. The owning claim decides as today, so a
verified receipt confirms the old intent. A lost claim takes the stale fallback (`applied=false`, `_late_evidence`).
Nothing is dropped, and nothing is evaluated against the new dataset.

### 9. Locks: exact sequences
New lock: the **dataset lock**, `pg_advisory_xact_lock_shared(7740001, 0)` (one owner, so one key).
- **Exclusive holders:** bind, reset (including a superseding reset), and nothing else. They acquire it with
  `pg_try_advisory_xact_lock`, retrying for up to 5 s, then refuse `409 RESET_BUSY` having written nothing. While
  they hold it they take no other lock. A try-lock never joins the wait queue, so shared requesters never queue
  behind a waiting reset. With no exclusive waiter and shared locks compatible with each other, the dataset lock can
  only make a transaction wait for a reset that is itself waiting on nothing. No cycle can form, wherever a
  transaction takes the shared lock.
- **Completion** records calls, answers and completion requests without the dataset lock (they are evidence).
  Publishing the gate takes the shared lock and re-checks the head (4.3), so it serializes with supersession.
- **The busy limit** is a monotonic deadline (`time.monotonic()`), 5 s, then `RESET_BUSY` with no event written.
- **The exclusive holder takes nothing else.** Try-locking only keeps an exclusive waiter out of the queue. The
  deadlock argument also needs the successful holder to take no other domain lock (no job, intent, case, identity or
  control lock, and no row lock on another domain's table). The bind, reset and supersede transactions read only
  `dataset_events`, the seeding tables, and intents (plain reads, for the bind's legacy check), and insert only into
  the dataset tables. The race tests check this by holding the exclusive lock at a hook while the other transactions
  hold their row locks.

Acquisition and check order on each path:
| Path | Sequence |
|---|---|
| POST authorization (`_start_attempt`) | job row (fence) -> intent row -> hash check -> case row -> identity key -> conflict check -> **dataset (shared) -> retirement check** -> control (shared) -> pause check -> attempt insert (its trigger re-takes the shared lock, already held) |
| Approval | case row -> identity keys and readiness checks -> **dataset (shared) -> section 6 checks** -> intent insert (trigger) -> job insert |
| Intake | intake-request replay (no lock; a replay returns the original case whatever the epoch) -> **dataset (shared) -> read head, choose epoch** -> artifact duplicate lookup within that epoch -> case, artifact, identity rows -> extract job |
| Reset / bind / supersede | **dataset (exclusive, try, 5 s monotonic)** -> head, pending, negative-answer and divergence checks -> event insert (+ call 1 row) |
| Publishing the gate | completion request / answer rows (no lock) -> **dataset (shared)** -> head and answer checks -> seeding insert (trigger) |
| Pause / resume | control (exclusive), unchanged |
| Lookups, conflict writers, resolution (`_lock`: jobs, intent, case, identity), verification | unchanged, no dataset lock |

This replaces revision 1's "control then dataset". Dataset comes before control because the retirement check comes
before the pause check. A permanently retired job is fenced, not parked. ADR 0030's rule that the pause check runs
after every other pre-dispatch hold still holds. **This addition to the authorization transaction is named for
approval. Pause semantics do not change.**

### 10. Epoch isolation for readers and relationships (approved: Q1)
The business identity key becomes `(scope, dataset_epoch, customer_id, po_normalized)` wherever it is compared.
The advisory identity lock stays keyed without the epoch (coarser, so it stays safe). Nothing is released: every
reservation an old case or intent holds stays inside its epoch. A retired-epoch case never links to, promotes,
amends, grants to, blocks, or is discovered as a replacement for a new-epoch case:
| Relationship / reader | Rule | Enforced by |
|---|---|---|
| Artifact duplicates (`artifact_identities`) | same bytes -> same case only within an epoch | key gains epoch |
| Logical case per PO (`case_identities_one_logical`), `identity._classify` / `reconcile` | owner looked up within the epoch | key and queries |
| `case_links`, `case_link_decisions`, `collision_precedents` | both cases in one epoch | insert triggers and queries |
| Amendment application (`link_decisions.apply_amendment`) | source and logical case in one epoch | follows from links; trigger on the amendment revision's source set |
| Inherited-source grants (`case_inherited_sources`) | grantee and source case in one epoch; the artifact bytes themselves stay shared | insert trigger |
| Promotion (`identity._promote`, `release`, `_recompare_linked`, rejection) | candidates within the epoch | queries |
| Replacement discovery (`approval._prior_external_ref`, `_open_intent_elsewhere`), one open intent per PO, the 0012 replacement trigger | within the epoch | index, trigger, queries |
| Conflicts: `open_submission_conflicts`, `submit_worker.open_conflicts`, the `_record_conflict` alert query, the 0012/0014 trigger readers | a conflict blocks its PO only within its intent's epoch | function signature gains epoch; queries |
| Resolution: `evaluate` candidates, `conflict_verify_episodes` key, the `resolve` conflict manifest, `state` | within the epoch; a manifest naming another epoch's conflict is refused | key, queries, 0018 bind triggers |
| Screen data and timeline cross-case sections | follow the relationships above | follows from them |

Intake idempotency is unchanged: replaying an upload request returns its original case, in its original epoch.

### 11. Seeding locally and in deployment; restore
- **Local and CI:** compose runs only the databases and object store. `.env.example` sets the sandbox's
  `SANDBOX_RESET_TOKEN` and `SANDBOX_RESET_OWNER` and Harbor's `HARBOR_ERP_RESET_TOKEN`. First run: seed the sandbox
  (`python -m sandbox_erp.seed`), then bind (section 3). Harbor's dataset endpoints answer `503 SANDBOX_NOT_CONFIGURED`
  without the ERP URL, token and reset token.
- **Deployment (RC1-757):** the same flow against the Fly sandbox. Variable names only appear in the notes.
- **Neon branch restore is a separate procedure and never replaces fencing.** An already-authorized request can reach
  a restored sandbox before the Harbor reset that follows the restore, and a Harbor pause cannot recall it. So the
  procedure requires **destination-side write isolation for the whole restore and reseed**. The sandbox's order
  writes are closed at the process or network level: the app scaled to zero, or the order API's service token
  revoked. A flag in the database being restored doesn't count. Writes stay closed from before the restore starts
  until the Harbor reset that follows it has a committed seeding row. That reset acknowledges whatever the restore
  made current (4.4), and the sandbox never reactivates a retired id (4.2).
- **Restoring Harbor's own database** (amended by ADR 0035, RC1-784): it discards the evidence written after the
  backup. It is a recovery from a lost or corrupt database, never a rollback tool, and it follows ADR 0035. A restore
  of the sandbox and of Harbor together is out of scope.

### 12. Pause, conflicts and the timeline
- **Pause (ADR 0030):** a reset is allowed paused or not and never changes a pause record. Parked old-epoch jobs are
  fenced at their first claim after resume.
- **Conflicts and resolutions (ADR 0028):** unchanged apart from the epoch scope in section 10.
- **Timeline (ADR 0029):** bind and reset events (`dataset.bound`, `dataset.reset`) appear on cases of the epoch they
  opened or retired (`case_epoch: opened | retired`). Seed call and answer counts and the seeding time are details
  of their event. `dataset_fence_holds` rows appear on their case as `submission.dataset_fenced`.

This is an application-enforced audit record. It is not a complete audit log: RC1-778 (role separation) and
RC1-779 (retry events) are outstanding.

## Tests

`tests/integration/test_dataset_reset.py` covers the chain, requests, completion, races and database guards on
per-test databases with a stand-in sandbox. `tests/integration/test_dataset_fencing.py` covers fencing against the
real sandbox. `tests/integration/test_sandbox_erp.py` covers the sandbox side. The list:
- AT-32 end to end.
- A job claimed at reset, in both lock orders, with test seams.
- Intake/reset races and approval/reset races, in both orders.
- A late receipt kept and decided on the old intent (owning and stale claims).
- A late lookup and a `conflict_verify` claim on the old dataset.
- Replayed and reused request ids.
- Role and scope refusals, and `NOT_DATASET_OWNER` / `NOT_OWNER` / `SANDBOX_MISMATCH`.
- Reset while paused, then resume.
- One pending reset; every row of the crash-recovery table (fault seams between commit, call row, HTTP and answer).
- Completion versus supersession in both orders, with hooks, including a delayed `SEEDED` answer after a `STALE` one
  and after supersession: recorded, and never a gate.
- Exact completion retries authorize no call; distinct completion requests do, up to the bound.
- Epoch numbering: root bind 1, root reset 2, predecessor + 1, refused otherwise by the database.
- The exclusive holder takes no other domain lock: the races hold it while other transactions hold job, intent,
  case and identity locks.
- `STALE` and `RETIRED_FOREVER`, then supersession; a delayed call for a superseded dataset.
- Bind consistent and `LEGACY_DATASET_INCONSISTENT` -> root reset.
- Each approval refusal in section 6.
- A twin fixture in both epochs: no link, promotion, amendment, grant, replacement discovery, conflict block or
  manifest crosses epochs; intake replay returns the original case.
- The sandbox create race; the sandbox CAS table; `retired_at` immutability.
- Database guards: chain shape, single owner, epoch immutability, the intent, attempt, link and grant triggers, the
  seeding-row trigger, fence-hold matching.

Fixtures (xdist-safe):
- Each session's Harbor database binds epoch 1 through a stand-in sandbox.
- Each session migrates one sandbox template, and every module's sandbox database is cloned from it, so they share
  one identity, as a restore would. The session's chain therefore has one sandbox owner.
- Modules that submit to the real sandbox use an autouse `fresh_dataset` fixture. It runs a Harbor reset, seeded by
  the sandbox's compare-and-set, before each test's cases exist. Harbor tests no longer call `/admin/reset`, and no
  Harbor test changes the sandbox outside the chain.
- The reset tests use per-test databases cloned from a migrated template. Their lock assertions read `pg_locks` for
  the current database only.

## Consequences
- A reset makes the old epoch's cases permanently unapprovable, and so does a superseded epoch's.
- Approval needs a one-time bind on every existing installation.
- One more shared lock in the authorization, approval and intake transactions. A reset can be refused as busy under
  heavy load.
- Old held jobs accumulate as history until retention (RC1-776) handles them.

## Decided in review (revision 2 questions)
1. **Pending-epoch intake is allowed.** The intake answer states the case's epoch and whether that epoch is pending.
   If the reset is superseded, the case stays readable and its readiness explains why. A re-upload needs a new
   intake idempotency key, and replaying the old key still returns the old case.
2. **Busy limit:** 5 s on a monotonic deadline, then `RESET_BUSY`, with no event written.
3. **Manual completion,** with no background retries.
