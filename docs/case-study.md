# Order Intake & Exception Desk: a case study

**This is a simulation.** Harbor Office Supply, its customers, their people and their orders are fictional, and the
destination is a sandbox ERP built for this project, not a real one. No real order was taken. Every figure below
comes from a recorded run or report in this repository, named where it is quoted.

## The headline

**30 lost responses injected, 0 duplicate orders, 0 unconfirmed orders shown as done.**

Source: `eval/results/faults/run-rc1-757-20261214T112715Z-r10.json`, one recorded run of the fault-injection suite
(`tests/integration/test_recovery_measurement.py`) at commit `bd36fdf` on `main`, 2026-12-14, local environment,
10 repeats. 70 approved orders went through the production submission path with the extraction model stubbed (the
run tests submission, not extraction, and costs nothing). Every count was read afterwards from the sandbox ERP's own
tables (orders, reservations, received requests) and from Harbor's evidence rows (attempts, outcomes, lookups), not
from Harbor's opinion of itself.

What the three words mean, as measured:

- **Lost response injected:** the destination committed the order and Harbor did not get that answer. Each one is
  counted only when the evidence confirms it: the order exists at the destination, and Harbor never recorded a
  first-hand "created" answer for it. 30 injected, 30 confirmed.
- **Duplicate order:** orders at the destination minus logical orders. 70 orders for 70 approvals.
- **Unconfirmed order shown as done:** a case shown `submitted` whose confirmation does not name a verified receipt
  of its own submission. None of the 70.

| Scenario (10 each) | Lost responses | Orders | Create requests received |
|---|---|---|---|
| Reply dropped after the destination committed | 10 | 10 | 10 |
| Reply lost in transit, lookups lagging | 10 | 10 | 20 |
| Worker killed after the answer arrived | 10 | 10 | 10 |
| Throttled (three 429s with Retry-After) | 0 | 10 | 40 |
| Destination outage (two 503s) | 0 | 10 | 30 |
| A stalled worker's lease taken over by another | 0 | 10 | 20 |
| The same request replayed concurrently | 0 | 10 | 10 |

Requests above one per order were refused (429, 503) or answered from the destination's stored result for the same
idempotency key: none created a second order. One case in the last scenario is reported apart as `replayed_answer_only`: the sandbox answered
Harbor's own request with the replayed copy, so Harbor's only answer was a replay. That is a race, not an injected
loss, and it is not counted in the 30.

What this does not claim: exactly-once delivery. The claim is one order per approved submission, read at the
destination after every fault settled.

## The business (fictional)

Harbor Office Supply is a B2B office-supplies distributor with one warehouse, USD pricing and three customers, each
with its own way of ordering and its own way of getting it wrong:

| Customer | How they order | What goes wrong |
|---|---|---|
| Whitlock & Marsh LLP (law firm) | text PDF purchase orders on Harbor's SKUs | stale quoted prices, charges Harbor cannot take |
| Calder Valley Unified School District | an `.xlsx` template with its own item codes | leading-zero POs, a ship-to per school, discontinued codes |
| Bright Harbor Dental Group | informal email | "the usual blue pens", "two cases", no PO, forwards and resends |

The job: turn each of these into an order in the ERP, without anyone retyping it, without guessing, and without a
second order when something fails halfway.

## What was built

One case per delivered order, through these steps:

1. **Intake.** A text PDF upload or pasted text. The original is stored first (S3), then one database transaction
   records the case, so a crash leaves either nothing or a complete case. Identical bytes are a repeat delivery, not a
   new order. Scanned PDFs are refused before anything is stored or spent.
2. **Extraction.** A model (Claude Haiku 5.5) reads the document and reports each field as written, with a quote and
   the segment it came from. Code checks that every quote is really there. A value whose quote fails the check is
   withheld and the field marked unverified, so it reaches review as a gap, never as a value.
3. **Resolution.** Code, not the model, turns text into catalog records: the customer, the ship-to address, each
   product and unit. It never picks for the reviewer. Five pens that could match stay five candidates.
4. **Validation.** Code checks prices, stock, units, dates and terms against live facts from the ERP, and writes an
   immutable report. A blocking exception stops approval; a warning is shown.
5. **Review.** A reviewer opens the case from the inbox and sees the source, the order as written and as
   interpreted, and the blockers side by side. Corrections need a reason and evidence, and each saved batch is a new
   revision, validated again.
6. **Approval.** The approver confirms an exact revision, validation report and payload hash. If anything moved in
   between (a colleague saved a correction, the facts went stale), the approval is refused and nothing is written.
7. **Submission.** A worker sends the approved order once with an idempotency key. If the answer is lost, the case
   shows `outcome_unknown`, and the worker looks the order up by its external reference before sending anything again.
   It confirms only from evidence: a verified receipt or a verified lookup.

Around these: an append-only case timeline, a dispatch pause, a dataset reset for the demo with job fencing, a
restore procedure for Harbor's database with an automated drill, and cost per intake sent to Datadog.

The stack: Python and FastAPI, React and TypeScript, Postgres (Neon when deployed), S3, Okta sign-in, Fly.io, and a
job queue in the application database. The sandbox ERP is a separate service with its own database.

## Model judgment and deterministic rules

The model does one thing: read a messy document and report what it says, with evidence. Everything that decides
anything is code: which product, which unit, whether the price is right, whether the order may be approved, whether
the ERP created it.

That split is why the headline can be measured without a model. Submission and recovery never ask a model anything,
so the fault-injection run stubs extraction and measures the part that must never be wrong. It is also why a model
mistake shows up as a held case rather than a wrong order: a field the model misreads either fails its evidence
check, or fails a deterministic rule, or reaches a reviewer who sees the quote next to the value.

It does not make the model's mistakes free. The supporting figures below show where a model miss still reached an
approvable order.

## What failed, and what changed because of it

**Held-out evaluation.** Quality was measured on held-out sets of synthetic orders, each run once, and each run's
misses became the next rules. R2 missed written-out dates (blocked as unsupported), vague dates ("end of next week")
read as no date, quantities written "x3", and a split shipment read as an address question. That gave ADRs 0036 to
0039. R3, on a fresh set, missed splits worded without halves or counts, vague timing with no delivery word, dates
in ordinal words, and units implied by a pack count ("500 ct"). That gave ADRs 0042 to 0044. R4 was the final
attempt. Its result is quoted under "Supporting figures".

**Deployment.** Deploying for the demo (Fly, Neon, AWS S3, Okta) found things local runs could not:

- Presigned links and CORS had only been checked against an S3 stand-in. All 14 checks were run on the real bucket
  and pass (ADR 0025).
- The migration runner's advisory lock was released by the first commit inside it, so two runners could interleave.
  The deploy runs migrations once, in Fly's release step, and the bug is filed (RC1-816, since fixed: the lock is
  now session-level and held across the run).
- The default access log printed the Okta callback's code and state. Filed (RC1-817).
- An idle API machine takes about 10 seconds to start, longer than Fly's proxy waits.

**The demo itself.** Recording the demo against the deployed system found:

- Pasted email carries no trusted sender, so an email that names no customer needs a reviewer to choose one.
- The landing page was only an "open a case by ID" box. A review inbox was added (ADR 0047).
- The confirm step hashes the approved payload, while the ERP holds the hash of the command sent (the payload plus
  traceability). The approval panel now shows both, and the recorded videos check the command hash against the
  ERP's record.

## Supporting figures

These support the headline and do not replace it. Model quality is the project's open limitation.

**G4, the model-quality gate,** quoted exactly from ADR 0045's Result:

> "G4 closes as not met. On R4 (`heldout-4`, run once), blocking-exception recall was 289 of 300 (96.3%), bounds
> 94.0% to 97.9%; 95% was not established. This was the last attempt (ADR 0045); no further held-out set will be built
> for G4, and no earlier set is rescored. The edge phrasings came from a separate agent, not a person. The builder
> wrote the answers and ran and scored R4. A separate agent decided the annotation pack, independent of the builder
> session but not of Claude. Reid has not reviewed the results independently."

Also from R4 (`docs/heldout-4-report.md`):

- Field extraction, SKU top candidate, SKU precision and the reference-size profile met their targets.
- 4 orders (DG-404, DG-507, LF-449, LF-543) would have reached approval without a hold.
- 7 of 69 clean cases were held.
- The 300 cases cost $0.6293 in model spend.

**Cost per intake,** paid run P1 (`docs/cost-report.md`, 12 intakes through the full application path): $0.0019 p50,
$0.0030 max, and none above the $0.25 ceiling.

**Acceptance** (`docs/acceptance.md`, one full run at `4f413cc`): 13 of 13 must-pass scenarios pass. Coverage
against the PRD's wording: 23 covered, 12 partial, 1 none.

## The infrastructure engagement: one deployment, then disposable copies of it

The desk's first deployment was a hosted one (Fly and Neon). The engagement's second act answered the
question a real prospect's platform team would ask next: *can we run this ourselves, and can we give
every evaluating team its own copy?* Same fiction, same rules - synthetic data, figures only from
recorded runs in this repository.

**Phase 1 (Kubernetes).** The application was packaged as three Helm charts with a scripted, bounded
operator procedure: preflight that checks Secrets by name and never prints a value, installs and
maintenance-window upgrades that pause dispatch and drain workers before migrating, rollbacks refused
when the database has moved past them, and diagnostics that redact credentials from everything they
collect. 18 acceptance scenarios run against real Pods on every push - worker loss with a real 120 s
lease waited out, dependency outages that fail readiness without restart storms, upgrade and rollback
lifecycles, two installations proven independent. Evidence:
[docs/deployment/phase1-acceptance.md](deployment/phase1-acceptance.md); install measured at 32 s,
abrupt-kill recovery ~130 s including the full lease.

**Phase 2 (vCluster evaluation environments).** Each evaluating team gets a complete, disposable copy -
its own API server, databases, object store, dataset and credentials - as a virtual cluster on shared
hardware, provisioned by script in 303 s cold, or from a **vCluster Platform template in 55-77 s**
(free tier, activated instance; the same charts wrapped as platform Apps, generated credentials that
reconciliation provably never rotates, one Helm writer per release). The full Phase 1 acceptance bar
runs unchanged inside an environment: 18/18 on both provisioning paths. Destroying and reprovisioning
one environment while another served requests moved the survivor not at all (9.1 s workflow during vs
9.3 s baseline). Per-environment cost telemetry stayed disjoint in Datadog ($0.0399 and $0.0128 for the
two environments' measured runs). Evidence:
[docs/deployment/phase2-acceptance.md](deployment/phase2-acceptance.md); recordings 9-12 in
[docs/demo/](demo/) show the environments, an outage named and recovered, an upgrade with a bystander
measured, and the platform delete-and-reprovision on camera.

What is **not** claimed, in both phases: exactly-once delivery (one order per approved intent, read at
the destination), and security isolation between environments (independent control planes and disjoint
data; the demo host enforces no NetworkPolicy). The recurring infrastructure cost of the whole second
act was $0: a local kind cluster, a free-tier platform license, and CI that adds no billable hosts.

## Versions and sample sizes

| What | Value |
|---|---|
| Headline run | `run-rc1-757-20261214T112715Z-r10`, commit `bd36fdf`, 70 cases (7 scenarios x 10), stubbed model |
| Extraction model | `claude-haiku-5-5`, effort low |
| Extraction schema / parser | `extraction-0.1` / `0.1.0` |
| Resolver / validation ruleset | `resolve-0.4` / `validate-1.8` |
| Order contract / reference data | `order-1.0` / `v1` |
| G4 run | R4 on `heldout-4`, 300 cases, run once, code `64342b3` |
| Cost run | P1, 12 intakes |
| Acceptance run | `4f413cc`, 36 scenarios |

## See it and reproduce it

**Recordings.** `docs/demo/` holds twelve screen recordings with transcripts, in three sets: the product
(1-4: a clean PDF order, an emailed order with four blockers and a stale approval refused, the lost
response, and what the desk declines), the Kubernetes operator procedure (5-8), and the vCluster
evaluation environments (9-12). The product set is being re-recorded after the screens are restyled, and
the links here will point at the new takes.

**The deployment** (Fly, Neon, AWS S3, Okta) exists for the recordings. Reviewers cannot sign in to it: sign-in is
Okta, for named users.

**Locally**, with Docker and the repository, following the README's commands:

- The headline run needs no credentials:
  `uv run python scripts/record_fault_run.py --repeats 1 --scratch` runs it once and writes a record to a scratch
  folder. Writing a record under `eval/results/faults/` requires `main` and a clean tree.
- A clean order needs one credential, `ANTHROPIC_API_KEY`, for extraction: about $0.002 an order.

## What it accepts

Supported: one customer per order; USD; text PDFs and pasted text; a single ship-to; the merchandise subtotal.

Refused with a reason, never simplified to fit:

- Refused at intake: scanned PDFs, spreadsheets and uploaded email files.
- Blocked from approval: split shipments, freight and other charges, and anything the catalog cannot resolve
  without a guess. A requested date in the past is a warning for the reviewer.

## Limitations

1. Everything here is synthetic. Harbor Office Supply, its customers and their orders are fictional, and the
   destination is a sandbox ERP built for this project, not a real one.
2. G4, quoted exactly from ADR 0045's Result: "G4 closes as not met. On R4 (`heldout-4`, run once),
   blocking-exception recall was 289 of 300 (96.3%), bounds 94.0% to 97.9%; 95% was not established. This was the
   last attempt (ADR 0045); no further held-out set will be built for G4, and no earlier set is rescored. The edge
   phrasings came from a separate agent, not a person. The builder wrote the answers and ran and scored R4. A
   separate agent decided the annotation pack, independent of the builder session but not of Claude. Reid has not
   reviewed the results independently."
3. Spreadsheet (.xlsx) and uploaded email (.eml) orders are not accepted yet, so the school district's template and
   forwarded emails were not exercised (RC1-755).
4. Instructions written inside a purchase order are treated as data, but that rule (DOCUMENT_INSTRUCTION) is not
   scored (RC1-788).
5. There is a review inbox, but no clarification workflow and no keyboard-only review (RC1-756).
6. The audit record is enforced by the application, not by separate database roles, and retry scheduling is not yet
   a durable event (RC1-778, RC1-779).
7. After a database restore, an order created in the lost window for a case the restore also lost cannot be listed,
   and cost records from that window could be sent twice (RC1-792, RC1-793).
8. Jobs carry no schema version, so a rollback depends on pausing dispatch first (RC1-791).
9. Exactly-once delivery is not claimed. The claim is one order per approved intent, read at the destination after
   every fault settled.
10. Latency figures are machine time on synthetic documents, not time saved by a person.

Also: adding and removing whole lines is built but switched off in every deployment, and the restore procedure has
been drilled automatically against local Postgres but not yet rehearsed on Neon (RC1-795).
