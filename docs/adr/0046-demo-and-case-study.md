# 46. The demo and the case study

Status: Accepted (RC1-757, 2026-12-13). Reid deferred Q1-Q8 to the recommendations; see "Decisions" below. Two steps
still need his explicit OK when they come up: the deploy's cost, and making the repo public after the history scan.
Evidence: `docs/rc1-757-inventory.md`.

## Context
RC1-757 closes the epic: a developer or portfolio reviewer can reproduce the workflow from the repo and watch it
survive a lost response. Its four criteria are setup and deployment docs with a section 16 runbook, a restore drill,
three recorded demos, and a synthetic-labeled case study whose headline is the fault-injection result.

The inventory finds:
- **Local setup is complete; deployment does not exist.** No Fly config, Neon project, AWS bucket or deploy workflow.
  Gate 0 section 4 names Fly + Neon + S3 + Okta, and ADRs 0012, 0020, 0025, 0031 and 0035 defer their deploy steps
  here. S3 has only ever been VersityGW: ADR 0025's presigned-URL and CORS checks have never run on AWS.
- **The runbook has one of ten entries.** RC1-794 owes the other nine.
- **The restore drill exists and passes** as an automated test (AT-34). RC1-795 (Neon rehearsal) needs a deploy;
  RC1-792, 793 and 791 are restore and rollback gaps, not blockers.
- **No recordings, no destination view, a 12-character hash on screen,** and a clean order needs a model key.
- **The headline's N has no recorded run.** The 9 in ADR 0021 is pinned in a test and copied into a doc.
- **The repo is private,** and there is no portfolio lead for this project.

Settled and not reopened: G4 is closed as not met (ADR 0045, quoted exactly wherever it appears); the headline is
fault injection; model quality is a limitation and a supporting figure; no other held-out run is proposed. Everything
is synthetic. Nothing deploys or spends without Reid's OK.

## Decision
Phase 2 builds what the answers below choose, in this order: the docs and runbook, the recorded fault run, the demo
scripts and recordings, the case study, then the portfolio card in `reid_basic` as its own PR. A deploy, if chosen,
comes after the docs and before the recordings, and only after Reid approves its cost.

## Open questions for review

**Q1. Where it runs.**
- (a) **Local compose only.** Anyone with the repo, Docker and a model key reproduces everything. Cost: model spend
  only, about $0.002 per order. Okta works locally against the real tenant (checked 2026-12-09). S3 stays VersityGW,
  so the case study could say "S3-compatible storage", not S3.
- (b) **Deploy per Gate 0 section 4:** Fly (API, worker, sandbox ERP as its own app), two Neon databases, one AWS S3
  bucket with a bucket-scoped IAM policy, Okta redirect URIs for the deployed origin. Reviewers cannot sign in (Okta,
  named users), so they watch recordings, and reproduce through (a). Estimated cost while running: a few dollars a
  month per always-on Fly machine, Neon free plan if its current limits fit two small databases, cents for S3, about
  $0.002 per order. To confirm against current pricing before approval.
- **Recommended: both.** (a) is the reproduction path the criterion asks for. (b) makes "S3" and "Okta" true claims
  in the technologies list, runs ADR 0025's AWS checks and ADR 0031's reset against a deployed sandbox, and is where
  RC1-795 runs. After the recordings and RC1-795, scale every machine to zero, so the standing cost is storage only.
  Line edits stay off in the deploy (`HARBOR_LINE_EDITS` unset). Faults are enabled only on the deployed sandbox.

**Q2. Repo visibility and the keyless path.**
"From the repo" needs a reader who can see the repo.
- **Recommended:** make `snacksnack/order-intake-desk` public at the end of Phase 2, after a secret scan of the full
  history (gitleaks or trufflehog) and your read of the result. Document `ANTHROPIC_API_KEY` as the one credential the
  clean order needs: PRD section 19 forbids undocumented credentials, not documented ones. The fault run itself
  (Q5) needs no key: it stubs extraction.
- Alternatives: keep it private and say "reproducible by request"; or add a keyless replay extractor for demo fixtures
  only. The replay needs frozen extractions outside `eval/` (ADR 0008 forbids the app reading `eval/`), which is new
  application code for a demo convenience. Not recommended.

**Q3. RC1-794 and RC1-795.**
- **Recommended: fold RC1-794 into this story** (close it as done by RC1-757's PR). Its nine entries are exactly this
  story's runbook criterion. The failed-deployment entry states today's limit (no per-job schema version: pause
  first, keep reconciliation, roll back only to code that reads the current schema, a rollback cannot undo an ERP
  order) and names RC1-791, which updates it later.
- **Keep RC1-795 separate**, run right after the deploy (if Q1 is (b)), by a person, with its own runbook notes. AC 2 is
  met by the automated AT-34 drill; RC1-795 is the Neon rehearsal on top.
- RC1-791, 792 and 793 stay separate and appear as limitations.

**Q4. How the demos are recorded.**
- **Tool:** Python Playwright, already in the repo (`tests/browser/`), scripted end to end with `record_video`. A
  script, not a hand recording, so anyone can re-record and the run doubles as AT-01's single end-to-end test.
- **What viewers see:** the full approval hash on the approval panel and in the confirmation (today: 12 characters),
  and a read-only destination page in the sandbox ERP (order id, external reference, idempotency key, accepted payload
  hash, lines, reservation) behind its admin token. A terminal with `curl` output is the cheaper alternative, but
  viewers then read JSON instead of a record.
- **Four recordings:** clean (law-firm PDF), exception (dental-group ambiguous product with a "case" unit, unit
  resolution, a stale approval refused, final approval), lost response (`drop_response_after_commit` armed, the
  lookup confirms, one order), and declining (a scanned PDF refused before any spend). On-screen captions, no voice.
- **Format and storage:** MP4 (H.264), each under about 10 MB, committed under `docs/demo/` with a transcript per
  video (case id, payload hash, order id, key, commit). If they come out larger, GitHub release assets instead of the
  repo.
- **Where:** recorded against the deploy if Q1 is (b), else local.

**Q5. Which fault-injection run supplies N.**
- **Recommended:** a recorded run. Phase 2 adds a recorder that runs the RC1-749 measurement suite once at a pinned
  commit on `main` and writes `eval/results/faults/run-<id>.json`: commit, time, environment, each scenario's counts,
  and the three headline counts, all read from the sandbox's tables and Harbor's evidence rows. The case study and the
  card quote that file. If a later run differs, the file is kept and the next one added, as with held-out results.
- **Size:** the CI test keeps 3 repeats (21 cases, 9 lost responses expected). The recorded run uses 10 repeats
  (70 cases); N is whatever it records. It needs no model spend (stubbed extraction), so a larger run costs minutes
  only. Alternative: record the 3-repeat suite as is.
- The demo's own lost response is shown, not added to N.

**Q6. Where the case study lives.**
- **Recommended: both.** `docs/case-study.md` in the repo is the full one: the fictional business, what was built,
  why model judgment and deterministic rules are separate, which failures changed the implementation, the fault run,
  the held-out evaluation, versions, sample sizes, cost, observed failures, the supported envelope and the
  limitations (PRD section 19). The portfolio card in `reid_basic` (a separate PR) is the short version.
- **Card lead:** there is no lead for this project in `portfolio-project-one-liners`, so none can be used verbatim.
  Phase 2 drafts one for your approval, in the register of the other leads (outcome first, plain words, one
  sentence), and the memory gets it only after you approve it. Draft to react to:
  "Turns messy customer purchase orders into confirmed orders a human approves, and keeps them correct when the
  order system's answer is lost: N lost responses injected, 0 duplicate orders, 0 unconfirmed orders shown as done."
- Technologies list names S3 and Okta (and, if deployed, Fly and Neon), plus Postgres, FastAPI, React/TypeScript,
  Claude Haiku 5.5 and Datadog.

**Q7. Which limitations, in what words.** Proposed for the case study, in this order:
1. "Everything here is synthetic. Harbor Office Supply, its customers and their orders are fictional, and the
   destination is a sandbox ERP built for this project, not a real one."
2. G4, quoted exactly from ADR 0045's Result: "G4 closes as not met. On R4 (`heldout-4`, run once),
   blocking-exception recall was 289 of 300 (96.3%), bounds 94.0% to 97.9%; 95% was not established. This was the
   last attempt (ADR 0045); no further held-out set will be built for G4, and no earlier set is rescored. The edge
   phrasings came from a separate agent, not a person. The builder wrote the answers and ran and scored R4. A
   separate agent decided the annotation pack, independent of the builder session but not of Claude. Reid has not
   reviewed the results independently."
3. "Spreadsheet (.xlsx) and uploaded email (.eml) orders are not accepted yet, so the school district's template
   and forwarded emails were not exercised."
4. "Instructions written inside a purchase order are treated as data, but that rule (DOCUMENT_INSTRUCTION) is not
   scored."
5. "There is no review inbox, clarification workflow or keyboard-only review; reviewers open a case by its link."
6. "The audit record is enforced by the application, not by separate database roles, and retry scheduling is not yet
   a durable event."
7. "After a database restore, an order created in the lost window for a case the restore also lost cannot be listed,
   and cost records from that window could be sent twice."
8. "Jobs carry no schema version, so a rollback depends on pausing dispatch first."
9. "Exactly-once delivery is not claimed. The claim is one order per approved intent, read at the destination after
   every fault settled."
10. "Latency figures are machine time on synthetic documents, not time saved by a person."
Alternative: a shorter list of 1-5 on the card's page, with the full list in the repo.

**Q8. Supporting figures.** Recommended, in the case study after the headline and never above it: the G4 quote (Q7
item 2); R4's other four targets met; 4 orders that would have reached approval without a hold; 7 of 69 clean
cases held; cost per intake $0.0019 p50 (P1) and $0.6293 for R4's 300 cases; 13 of 13 must-pass scenarios. The card
carries the headline only.

## Decisions (2026-12-13)
Reid took every recommendation:
- **Q1:** both. Local compose is the reproduction path; a Fly + Neon + AWS S3 + Okta deploy for the recordings and
  RC1-795, scaled to zero afterwards. The deploy waits for Reid's OK on a priced estimate.
- **Q2:** the repo goes public at the end of Phase 2, after a full-history secret scan that Reid reads and approves.
  `ANTHROPIC_API_KEY` is documented as the one credential a clean order needs. No keyless replay extractor.
- **Q3:** RC1-794 folds into this story and closes with it. RC1-795 stays separate and runs after the deploy.
  RC1-791, 792 and 793 stay separate and are listed as limitations.
- **Q4:** scripted Python Playwright recordings, MP4 under `docs/demo/` with a transcript each (release assets if
  large); the full approval hash on screen; a read-only destination page in the sandbox ERP; four paths: clean,
  exception, lost response, declining.
- **Q5:** a recorder writes `eval/results/faults/run-<id>.json` from one run at a pinned commit on `main`, 10 repeats.
  N is what that file records. CI keeps 3 repeats.
- **Q6:** `docs/case-study.md` in the repo, then the portfolio card in `reid_basic` as its own PR. The card lead is
  drafted for Reid's approval; nothing is used verbatim until he approves it.
- **Q7:** the ten limitations as worded above, G4 quoted exactly from ADR 0045.
- **Q8:** the supporting figures above, below the headline; the card carries the headline only.

## Consequences
- Phase 2 changes docs, scripts, tests and two small screens (full hash, destination page). Model judgment, approval
  and submission code do not change.
- A deploy adds three Fly apps, two Neon databases, an S3 bucket and IAM policy, and Okta redirect URIs; it needs your
  OK on cost first.
- Making the repo public is outward-facing and needs your OK after the history scan.
- RC1-794 closes with this story if Q3 is accepted; RC1-795 follows the deploy.

## Implementation notes
- **Q5, what counts as a lost response.** The measurement used to count losses from its own scenario design (each
  loss scenario added 1). It now also reads them from evidence: the destination holds the order and Harbor never
  recorded a first-hand CREATED answer for it. The headline counts an injected loss only when the evidence confirms
  it, and the test asserts every injected loss is confirmed. The first recorded try found one more such case outside
  the loss scenarios: with `replay_concurrently`, the sandbox sometimes answers with the replayed copy, so Harbor's
  only answer is a replay. That is a race, not an injected loss. It is reported apart as `replayed_answer_only` and
  is never added to N.
- **Q1, deploy checks (2026-12-14).** Bind and reset ran on the deployed apps, signed in through Okta as an
  administrator: bind returned 201 (epoch 1 bound to the sandbox's seeded dataset). Reset returned 201: the reset was
  recorded as epoch 2, the sandbox seeded on the first call, and the epoch opened. The same request sent again
  returned 200 as an exact replay, with no second call to the sandbox. ADR 0025's link checks passed on the real
  bucket (recorded there).
- **Q1, cold start.** An idle API machine takes about 10 s to start, longer than Fly's proxy waits, so the first
  request after idle can fail once. During recordings the API machine is kept running; it stops when idle after.
- **Found at deploy:** the default access log prints the Okta callback's query string (code and state): RC1-817.
- **Q7, limitation 5 narrowed.** RC1-818 added a review inbox list (ADR 0047), so the case study's limitation 5 reads
  "There is a review inbox, but no clarification workflow and no keyboard-only review (RC1-756)." The other nine are
  as decided. The case study also adds two notes: line edits are off in every deployment, and RC1-795 (the Neon
  restore rehearsal) has not run.
- **Q4, re-recording.** Reid (2026-12-14): the recordings will be redone after the screens are restyled. The case
  study points at `docs/demo/` and is updated with the new set.
- **The deployment stays up, at its own domain.** Reid (2026-12-14, RC1-822): the desk is linked from
  hihelloreid.com/work, so it runs indefinitely (about 5-10 USD a month: the worker and the sandbox stay on, the API
  scales to zero) at `https://orders.hihelloreid.com`. The fly.dev name answers 308 to it (`HARBOR_REDIRECT_HOSTS`),
  the bucket's CORS names only the new origin, and both Neon passwords are rotated after the move. Re-recorded
  (2026-12-14, PR #100) on the restyled screens, with WebVTT subtitles.
