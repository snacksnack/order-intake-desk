# RC1-757 Phase 1: inventory for the demo and case study

Status: Phase 1 (2026-12-13), decided with ADR 0046 (Accepted; Reid deferred Q1-Q8 to the recommendations). Nothing
built, deployed, recorded or spent yet.

RC1-757's goal: a developer or portfolio reviewer can reproduce the workflow from the repo and watch it survive a lost
response. This file checks each acceptance criterion against what exists on `main` at `51db75d`, and names the
stories that already own part of it.

Settled, not reopened here: G4 is closed as not met on R4, the final attempt (ADR 0045). The case study headline is
the fault-injection result, and model quality is a limitation and a supporting figure.

## 1. Setup, deployment docs, migrations, secret names, runbook (AC 1)

### What exists

- **Local setup.** README "Commands" covers the whole local path: `uv sync`, `docker compose up -d --wait`
  (Postgres 17, a second Postgres for the sandbox, VersityGW as the S3 stand-in), `.env.example`, migrations, bucket
  creation, API, sandbox seed and server, the one-time `dataset-bind`, the worker, tests, image build and check.
  README "Sign-in" covers the Okta app setup, checked live against the real tenant on 2026-12-09 (RC1-758).
- **Migrations.** Harbor `migrations/0001-0021` (`python -m harbor.db`); sandbox `sandbox_erp/migrations/0001-0004`
  (`python -m sandbox_erp.seed`). Both are plain SQL, applied in order and recorded.
- **Image.** `Dockerfile` builds the web bundle and the Harbor API image. `scripts/check_image.py` refuses `eval/`,
  `scripts/`, `tests/` and `fixtures/` in it (ADR 0008). The worker runs from the same image with another command.
  The sandbox ERP is **not** in any image: `sandbox_erp/` is not copied.
- **Deployment: none.** No `fly.toml`, no deploy workflow (`.github/workflows/ci.yml` only), no Neon project, no AWS
  bucket or IAM policy. Gate 0 section 4 (ADRs 0001-0006) names Fly + Neon + S3 + Okta as the stack. Every ADR since
  0012 defers its deploy step to this story (0012, 0020, 0025, 0031, 0035).
- **Checks deferred to the deploy.** ADR 0025: presigned GETs, expiry, tampering and CORS have been verified only on
  VersityGW, never on AWS S3. ADR 0031: the dataset reset flow against a deployed sandbox. ADR 0008: the deploy must
  not mount the repository into the container. `auth.py` already refuses `dev-local` when `FLY_APP_NAME` is set.

### Secret and configuration names

`.env.example` lists names with local-only throwaway values. Names the code reads that it does **not** list:
`ANTHROPIC_API_KEY` (read by the SDK, needed by the worker), `DD_API_KEY`, `DD_SITE`, `DD_ENV`, `DD_SERVICE`,
`DD_VERSION` (cost telemetry, RC1-754), `HARBOR_SCOPE`, `HARBOR_WEB_DIR`. A deploy also needs the sandbox's own set
(`SANDBOX_DATABASE_URL`, `SANDBOX_API_TOKEN`, `SANDBOX_ADMIN_TOKEN`, `SANDBOX_RESET_OWNER`, `SANDBOX_RESET_TOKEN`,
`SANDBOX_FAULTS_ENABLED`) and AWS credentials scoped to one bucket. Phase 2 writes one table: name, process, secret
or not, where it lives (`.env` locally, Fly secret deployed), never a value.

### Runbook (PRD section 16)

`docs/runbook.md` has one entry: Harbor's database restored from a backup (RC1-784, ADR 0035). PRD section 16 asks for
nine more, each with what is known, safe actions and prohibited actions:

| Section 16 failure | Entry today | Mechanism it would describe (exists) |
|---|---|---|
| Provider (model) outage | none | technical hold, resume reuses the parse and budget (ADR 0011; AT-28 partial) |
| Object storage failure | none | S3 object first, then one Postgres transaction (ADR 0010); `/readyz` |
| Database outage | none | restart safety (NF-01, `test_restart.py`); restore entry for loss |
| Queue and lease problems | none | leases, fencing tokens, reclaim (ADR 0019-0021); pause (ADR 0030) |
| ERP rate limiting | none | Retry-After, backoff, dispatch budget, resume (ADR 0021; AT-23) |
| Remote response loss | none | lookup before any resend, same key and bytes (ADR 0021; AT-20/21/24) |
| Mismatched receipt | none | hold, conflict, verification and resolution (ADR 0020, 0028; AT-27) |
| Stale catalog | none | live facts, version compare, revalidate, no-create rejection (ADR 0016, 0022; AT-25) |
| Failed deployment | none | nothing per job yet: no schema version on jobs (RC1-791, NF-09) |

**RC1-794 owes exactly these nine.** It is the runbook half of this criterion. The failed-deployment entry overlaps
RC1-791, which owns the per-job schema version and "the rollback runbook entry". Without RC1-791 the honest entry is:
pause dispatch first, keep reconciliation running, roll back only to code that reads the current schema, and a
rollback cannot undo an ERP order (NF-09).

## 2. Rollback and restore drill (AC 2)

NF-01: "A backup/restore drill must demonstrate recovery of one approved pending intent without a second remote
create."

### What exists

- **The drill, automated.** `tests/integration/test_restore_drill.py` (RC1-784): a real `pg_dump -Fc` and
  `pg_restore` in the compose Postgres, `harbor.restore record`, then the workers. AT-34 restores a pending and an
  `outcome_unknown` intent and reads "one order" from the sandbox's own tables. It passes (`docs/acceptance.md`, run at
  `4f413cc`) and runs in CI. Six more tests cover a never-sent pending suspect, an exhausted window, a pause, the
  record's refusals, counters, and the database refusing edges without a post-restore lookup.
- **The procedure.** `docs/runbook.md` steps 1-8, local commands written out, Neon described but "do not run as part
  of a drill".

So AC 2 is met locally by an automated drill. What is not done:

| Story | ADR 0035 | What it owes | Needs a deploy |
|---|---|---|---|
| RC1-795 | F5 | One Neon restore rehearsal on a throwaway branch, by a person, with Fly scaled to zero; differences written into the runbook | yes |
| RC1-792 | F2 | Orders created in the lost window for intents the restore also lost: no way to list them. The contract looks up by external reference or key only (`GET /v1/orders?external_ref=`, `/v1/idempotency/{key}`) | no |
| RC1-793 | F3 | Cost outbox rows sent in the window are unsent again after a restore; the runbook prohibits flushing them until decided | no |
| RC1-791 | F1 | The deploy-rollback half of NF-09: per-job schema version, worker refusal, rollback entry | no |

RC1-792 and RC1-793 do not block AC 2: the drill's intents are known to the restored database, and the runbook already
prohibits the unsafe actions. They are limitations to list.

## 3. Recorded demos (AC 3)

PRD section 19: "The primary demo should take a messy PO through evidence inspection, ambiguous-unit resolution, a
stale-approval attempt, final approval, injected response loss, and successful reconciliation. Show the destination
record and approval hash ... A second short path should show the system declining an unsupported request."

### What exists

- **No recordings.** `docs/screens/rc1-769/` holds two PNGs from the line-edit screen story.
- **Scripted flows already drive the screen.** Python Playwright browser tests (`tests/browser/`, 9 tests) correct,
  revalidate, clear and approve on the built screen, including an approval whose answer is lost and retried. That is
  the approval API's answer, not the ERP's: no browser test injects an ERP fault.
- **Fault controls.** The sandbox arms faults by `POST /admin/faults` (admin token, only with
  `SANDBOX_FAULTS_ENABLED=1`): `drop_response_after_commit`, `delay_lookup_visibility`, `mismatched_receipt`,
  `temporary_429`, `transient_5xx`, and others (`sandbox_erp/faults.py`). `GET /admin/fault-events` lists what fired.
- **Approval hash on screen.** The approval panel shows the first 12 characters of `payload_sha256`
  (`ApprovalPanel.tsx:182`). The full hash is in `GET /approval` and the audit timeline.
- **Destination record: no view.** The sandbox has service-token JSON lookups by external reference and by key, and no
  page. A viewer cannot see the destination record without a terminal and a token.
- **A clean order needs a model key.** The worker calls Claude (Haiku 5.5) for extraction. There is no keyless mode,
  and the application may not read `eval/` (ADR 0008), so frozen extractions cannot be replayed through it as is.
  PRD section 19 asks that "a new developer should be able to reproduce a clean order and the lost-confirmation failure
  without undocumented credentials or manual database edits". A documented `ANTHROPIC_API_KEY` meets the letter; the
  cost is about $0.002 per order (P1, `docs/cost-report.md`).
- **AT-01** is partial with RC1-757 as gap owner (`tests/acceptance_map.yaml`): no single test goes PDF to evidence to
  approval to receipt. The clean demo script can be that test.

Candidate paths, all from fixtures already in the repo:

| Demo | Path | Shows |
|---|---|---|
| Clean | a law-firm text PDF on Harbor SKUs | evidence, validated draft, approval hash, destination order and receipt |
| Exception | a dental-group email with an ambiguous product and a "case" unit | evidence inspection, unit resolution as a revision, a stale approval refused (409), final approval |
| Lost response | the approved exception order with `drop_response_after_commit` armed | the worker's lookup finds the order, one order at the destination, receipt matches the approval hash |
| Declining | a scanned PDF (refused before storage, no spend) or nonzero freight (blocks approval) | an unsupported request refused with a reason |

## 4. The case study (AC 4)

### What exists

- **No case study** in the repo or on the portfolio. `reid_basic/src/data/` has no Order Intake entry, and the
  `portfolio-project-one-liners` memory has **no lead** for this project. Any portfolio copy needs a new lead that Reid
  approves; there is nothing to use verbatim yet.
- **The repo is private** (`snacksnack/order-intake-desk`). "A reviewer can reproduce from the repo" needs the repo
  public, or a public copy.

### Where the headline's N comes from

The headline is "N lost responses injected, 0 duplicate orders, 0 unconfirmed orders shown as done". The only source
today is `tests/integration/test_recovery_measurement.py` (RC1-749): 21 approved submissions through the production
path (stubbed model), 7 fault scenarios x 3, counted from the sandbox's tables. Its result is pinned in the test as
`EXPECTED = {"lost_responses_injected": 9, "duplicate_orders": 0, "submitted_without_own_verified_receipt": 0, ...}`
and copied into ADR 0021. CI asserts it on every run, but **no run writes a record**: there is no results file with a
commit, a time and the counts. The 9 is a number written into a test and a doc, so it is not quoted as the headline.

Mapping the headline's words to measured fields:
- **lost responses injected:** the destination committed and Harbor did not get that answer (dropped after commit,
  lost in transit with lookups lagging, worker killed after the answer arrived).
- **duplicate orders:** orders at the destination minus logical orders.
- **unconfirmed orders shown as done:** cases shown `submitted` whose confirmation does not name a verified receipt of
  their own intent.

### Supporting figures already recorded

- **G4 (quote exactly, ADR 0045 Result):** "G4 closes as not met. On R4 (`heldout-4`, run once), blocking-exception
  recall was 289 of 300 (96.3%), bounds 94.0% to 97.9%; 95% was not established. This was the last attempt (ADR 0045);
  no further held-out set will be built for G4, and no earlier set is rescored. The edge phrasings came from a separate
  agent, not a person. The builder wrote the answers and ran and scored R4. A separate agent decided the annotation
  pack, independent of the builder session but not of Claude. Reid has not reviewed the results independently."
- R4's other targets met (field extraction, SKU top candidate, SKU precision, reference-size profile); 4 orders would
  have reached approval without a hold (DG-404, DG-507, LF-449, LF-543); 7 of 69 clean cases held; $0.6293 for 300
  cases (`docs/heldout-4-report.md`).
- Cost per intake, P1: $0.0019 p50, $0.0030 max, 0 intakes above the $0.25 ceiling (`docs/cost-report.md`).
- Acceptance: 13 of 13 must-pass scenarios pass; coverage 23 covered, 12 partial, 1 none (`docs/acceptance.md`).

### Limitations on record

From the brief and the repo:
- Synthetic throughout: Harbor Office Supply, its customers, people, catalog and orders are fictional; the destination
  is a sandbox built for this project, not a real ERP.
- G4 not met (the quote above).
- Not exercised: `.xlsx` and uploaded `.eml` (RC1-755; intake refuses them, AT-02 none); `DOCUMENT_INSTRUCTION` not
  scored (RC1-788, AT-29 partial); no review inbox, clarifications or keyboard-only review (RC1-756, AT-33 partial).
- The audit record is application-enforced, not complete (RC1-778 role separation, RC1-779 retry events).
- After a restore: orphaned destination orders cannot be listed (RC1-792); cost outbox duplicates (RC1-793).
- No per-job schema version, so a rollback relies on pausing first (RC1-791).
- Adding and removing lines is built and off in every deployment (`HARBOR_LINE_EDITS`).
- "Exactly once" is not claimed (ADR 0021): one order per approved intent, read at the destination after every fault
  settled.
- Held-out edge phrasings came from an agent, not a person; no independent human review of the results.

## 5. What Phase 2 would build (depends on ADR 0046)

1. Docs: deployment section, configuration-name table, the nine runbook entries (RC1-794 if folded in).
2. A recorded fault-injection run: a script that runs the measurement at a pinned commit and writes
   `eval/results/faults/run-<id>.json` (commit, time, environment, per-scenario counts read from the destination).
3. Demo scripts (Playwright) for the four paths, a full approval hash on screen, a read-only destination view, and the
   recordings with a transcript of ids and hashes.
4. `docs/case-study.md`, then the portfolio card in `reid_basic` as its own PR.
5. If deploying: Fly config for three processes, Neon databases, an S3 bucket with a bucket-scoped policy, Okta
   redirect URIs, the ADR 0025 AWS checks and the ADR 0031 reset flow against the deployed sandbox. Only with Reid's OK
   on cost.
