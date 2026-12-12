# 34. Held-out evaluation, acceptance trace and performance profiles

Status: Accepted (RC1-751, revision 3; accepted by Reid 2026-12-12). Implemented in PR #58 (9f42f7b).
Inventory: `docs/rc1-751-inventory.md`. Open: run R2 waits on RC1-783 (heldout-2 authored and frozen); AT-34 has no
owner until RC1-784.
- Revision 2 records Reid's review: every recommendation taken (Q1-Q6, "Decided in review" at the end).
- Revision 3 records the build and run R1 ("Built and run" at the end).
- Revision 4 (RC1-783; accepted by Reid 2026-12-12) records where `heldout-2` cannot be built exactly as section 2 says,
  and what was built.
- Revision 5 (RC1-790; accepted by Reid 2026-12-12, in the story PR) corrects the `po-compact` bill-to field gold and
  rescores R1 from its stored record.
- "Run R2" (RC1-800) records the `heldout-2` run and its findings.

## Context

RC1-751 must give a reviewer honest evidence of the workflow's quality and limits (PRD v1.0 NF-02, sections 17-18,
AT-01..36). Three facts from the inventory shape everything below:

1. **The acceptance suite is in good shape but not complete.** Every owner test passes today. Of 36 scenarios, 22
   are covered, 11 are partial and 3 have no owner. Must-pass AT-34 (backup restore) has no owner, so G3
   cannot close.
2. **The held-out set is too small to measure anything, and the app cannot read most of it.** It has 3 cases. SD-05
   is .xlsx, which intake refuses until RC1-755. DG-05 is .eml, so it can enter only as pasted text. No case has
   an unresolvable alias. Gate 0 gave this story the job of freezing the full corpus design before any held-out run
   (`docs/gate-0.md:25`).
3. **DG-05 has been seen twice.** Its reply-thread .eml has been a parser test fixture since RC1-742
   (`tests/test_parsing.py:37`). RC1-754's P1 sent it to the model once.

## Decision

### 1. Acceptance scenarios: a checked trace, not new feature tests
- `tests/acceptance_map.yaml` maps each AT ID to:
  - its owner test node IDs;
  - its coverage: covered, partial with what is missing, or none;
  - the story that owns any gap;
  - whether it is must-pass.
- `tests/test_acceptance_map.py` fails when:
  - a mapped node ID is not collected;
  - an AT ID is missing from the map;
  - a must-pass scenario is marked covered with no owner.

  The map cannot drift from the suite unnoticed.
- `scripts/acceptance_report.py` reads the JUnit XML of a full run (Python non-serial, serial and browser) and writes
  `docs/acceptance.md`: the table, each result, and the commit. Vitest owners are listed and cited from their own run.
- **RC1-751 does not write tests for features it does not own.** A partial scenario or one without an owner stays
  in the table as it is, and its gap becomes a follow-up ticket (Q6). A must-pass scenario without an owner keeps G3
  open, and the report says so.
- Must-pass, the release blockers: AT-16, AT-19..27, AT-31, AT-32, AT-34.

### 2. The held-out corpus: keep the seed set and freeze a design for a second set
- `eval/manifests/heldout.json` and its hash stay exactly as frozen. Its three cases become the **seed set**,
  reported on their own and never pooled.
- **This ADR, once accepted, freezes the design of `heldout-2`**, which satisfies Gate 0's "corpus design frozen
  before any held-out run". The documents come later, in a separate manifest, `eval/manifests/heldout-2.json`,
  pinned in `tests/test_freeze.py` with a Gate 0 change-log entry.

  | Item | Design |
  |---|---|
  | Size | **80 cases** (PRD 17.1's planned held-out count) |
  | Layouts | Only the held-out layouts already frozen: `po-compact` (PDF, 40 cases) and `reply-thread` (email, 40 cases) |
  | Email delivery | As pasted text, the only email path the app has before RC1-755. The .eml renders are also frozen; scoring them after RC1-755 is a new run, not a rerun |
  | Customers | Law firm (PDF) and dental group (email). **The school district has no held-out coverage until RC1-755**, and the report says so |
  | Alias families | `cv-art` stays held out. Add a new held-out family, `dg-informal`: informal product names that appear in no reference table, so a correct answer is an abstention or AMBIGUOUS_PRODUCT (AT-36) |
  | Size bands | 10 cases at reference size (5 pages, 10 lines) for the intake-to-review and $0.25 profiles; the rest at 1-3 pages and 1-8 lines |
  | Composition floors | ≥ 60 expected blocking exceptions across ≥ 6 exception types; ≥ 20 clean cases (false-block rate); ≥ 300 lines; 4 adversarial cases with instructions embedded in the document (PRD 14) |
  | Authoring | Canonical answers first (ADR 0008). About 64 cases come from a seeded generator over canonical templates, and about 16 are hand-authored edge cases. Rendered by `scripts/render_fixtures.py` |
  | Annotation review | Reid reviews the canonical annotations before the freeze (PRD 17.1: is each ambiguity truly unresolved from the evidence?). Nothing runs before the freeze |

- The floors are sized from the inventory's arithmetic (section 2). With zero misses, 60 blockers supports a 95%
  recall bound and 300 lines approaches 99% unambiguous precision. Missing them means the report says "not
  established".
- **No development growth.** PRD 17.1 plans 160 development cases. Development cases matter only for tuning, and
  this story tunes nothing, so the development split stays at 12. This is a recorded deviation, not an omission.

### 3. DG-05 exposure
- Recorded in the inventory (section 3) and in the report.
- **Recommendation: DG-05 stays in the seed set, labeled "exposed".** It is scored and shown on its own row, and it
  is excluded from every held-out total.
  - The P1 call alone would not disqualify it: no answer was read and no prompt changed, so PRD 17.1's
    move-to-development rule does not trigger.
  - The parser fixture does disqualify it. The reply-thread layout was used to pin deterministic parser behavior.
  - The manifest stays unedited. The 40 `reply-thread` cases in `heldout-2` are the layout's blind test.
- The parser test keeps its fixture. Swapping it now would not undo the exposure.

### 4. The runner: outside the app, frozen config, one scored run
- **Two steps, so the run cannot see answers:**
  1. **Run.** `tests/integration/paid/test_heldout_run.py` is gated like P1 (`HARBOR_PAID_RUN=1`) plus
     `HARBOR_HELDOUT_CONFIG=<path>`. It reads the manifest only for artifact paths and hashes, never
     `canonical_path`. It drives the real application path:
     - upload (PDF) or paste (email);
     - the worker with the real model client;
     - resolution;
     - validation against a freshly seeded sandbox dataset (live ERP facts, so outcomes mean approvable).

     It stops at review readiness and does not approve or submit; submission is judged by the fault suite on
     destination truth. It copies the app's record per case: status, revision 1, resolution, validation report,
     exceptions, `model_calls`, and timestamps.
  2. **Score.** `scripts/heldout_score.py` reads the run record and `eval/canonical/`. It writes
     `eval/results/heldout/score-<run>.json` and `docs/heldout-report.md`. It reuses the field-matching rules of
     `scripts/spike.py`.
- **Frozen config.** `eval/heldout/config-<run>.json` is committed before any held-out call. It holds:
  - model and effort;
  - prompt, schema, parser, resolver and ruleset versions;
  - the reference manifest hash, budget version and price table;
  - the manifest path and SHA-256;
  - the code commit;
  - the spend cap;
  - the facts source.

  The runner refuses to start when any live value differs, when the working tree is dirty, or when a results file
  for that config already exists.
- **One scored run.** The results file is written once. A finding becomes a follow-up ticket, never a rerun.
  - Harness crash: a case with no model call sent may run in a resume of the same run.
  - A case whose call was sent but not recorded is reported as a harness failure, with its spend, and is not rerun.
- **Boundary.** The runner lives in `tests/` and the scorer in `scripts/`, which `scripts/check_image.py` already
  keeps out of the image. Nothing new reaches spans, tags, metrics or logs (ADR 0032). Run records are evaluation
  artifacts in `eval/results/`, like the spike's.

### 5. What the report measures
Every figure shows its numerator and denominator. Below 30 observations a figure is given as "k of n" only. A target
verdict is given only when the observation floor in the inventory (section 2) is met; otherwise "not established".

| Measure | Denominator |
|---|---|
| Field extraction: exact normalized, per field; false fills; omissions; appropriate and inappropriate abstentions; evidence validity (value right and locator valid) | Required observable fields in the canonical answers |
| Lines: missing and extra | Canonical lines |
| Customer resolution | Cases |
| SKU resolution: top candidate; precision of matches presented as unambiguous; coverage | Resolvable lines, unambiguous presentations, all lines |
| Unit conversion and price | Lines with the right SKU |
| Exception recall and precision, per type; severity errors | Expected blockers; raised blockers |
| Clean-order false-block rate | Clean cases |
| Outcome (approvable vs canonical ready) | Cases |
| Failures: technical holds, harness failures, unsupported format (SD-05 counted, not dropped) | Cases attempted |
| Intake-to-review latency (case created to first validation report), by size band | Cases reaching review |
| Cost per case (app's record), retry amplification (calls per case) | Cases |

The report keeps seed, exposed and `heldout-2` results apart. It also records the frozen config, dataset, model and
code versions, the price-table date, the environment, and the spend against the cap.

### 6. Performance profiles: proposed vs measured
`scripts/measure_performance.py` makes no model calls and spends nothing. It writes
`eval/results/perf/<run>.json` and records the machine (CPU, memory, OS, Postgres version). The report shows each
proposed target next to its measured value, never one in place of the other. These are local profiles, not
production capacity.

| Profile | Proposed target | How measured | Denominator |
|---|---|---|---|
| Validation, 100-line draft, no external fetch | p95 < 2 s | Synthetic 100-line drafts from the reference catalog (generated, not held out), snapshot facts. Timed twice, each after 20 warm-up runs: the `validate` function alone (500 timed), and the validate job including its database write (200 timed) | 500 and 200 runs |
| Detail API, 10 reviewers, 1,000 cases | p95 < 500 ms | 1,000 cases seeded through intake with a stubbed extractor. Local uvicorn. 10 concurrent clients each make 300 requests across the four calls the review screen makes. Client-side latency | 3,000 requests |
| Inbox API, same profile | p95 < 500 ms | **Not measurable: no endpoint** (RC1-756). Reported as such | n/a |
| Burst intake | none in the PRD | 50 concurrent PDF uploads with no worker running. Acceptance latency, and all 50 durable afterwards | 50 requests |
| Intake-to-review, 10-line 5-page | p95 < 60 s | From the held-out run's 10 reference-size cases | 10 cases, so "k of n" |
| Model spend, reference-size intake | ≤ $0.25 each | From the app's record in the held-out run | every case |

### 7. Spend caps
- Every paid call passes `harbor.spend.SpendLedger` (`eval/results/heldout/ledger.jsonl`) and the app's own case
  guard. A call whose worst case would cross the cap is refused before it is sent.
- Worst case per case = 2 attempts at reference-size caps = **$0.01255** (inventory section 6).

| Run | Cases sent to the model | Worst case | Proposed cap |
|---|---|---|---|
| R1: seed set | 2 (LF-05 upload, DG-05 pasted; SD-05 cannot enter) | $0.0251 | **$0.05** |
| R2: `heldout-2` | 80 | $1.004 | **$1.25** |
| Performance profiles | 0 | $0 | $0 |

No other paid run is part of this story.

## Consequences
- The report can say plainly what is and is not established. On the seed set, nothing quality-related is.
- The school district's spreadsheet path and the inbox profile stay unmeasured until RC1-755 and RC1-756. They are
  listed as gaps, not left out.
- G3 stays open on AT-34 until a story owns the restore drill. G4 stays open until R2 runs, and longer if R2 misses
  its targets (PRD 2.1: publish the failure).
- The audit log is not described as complete; RC1-778 and RC1-779 are outstanding.

## Open questions for review
- **Q1. Split the corpus authoring?** Recommendation: yes. A new story, "Author and freeze held-out corpus 2", would
  cover section 2's documents, the review and the freeze. RC1-751 Phase 2 keeps the acceptance trace, the
  performance profiles, the runner and scorer, R1, and the report. R2 runs after the freeze, as a second report
  section under RC1-751 or the new story.
- **Q2. DG-05:** keep it labeled "exposed" and outside every total (recommended), or count it as held out.
- **Q3. `heldout-2` design:** 80 cases, PDF plus pasted email, district deferred, `dg-informal` family, 10
  reference-size cases, the composition floors.
- **Q4. Caps:** R1 $0.05, R2 $1.25.
- **Q5. Crash policy:** resume only cases with no call sent; a sent but unrecorded case is a reported harness failure.
- **Q6. Follow-up tickets**, filed after review:
  - (a) AT-34 restore drill (NF-01, must-pass);
  - (b) AT-19 end-to-end in one test;
  - (c) AT-30 forged approver claim;
  - (d) AT-28 malformed-output resume through the worker;
  - (e) AT-29 injected-instruction fixture, with approval still required;
  - (f) AT-04 page count before a full parse, the TEXT_TOO_LARGE test, and an intake line limit; AT-03 encrypted
    PDF;
  - (g) add AT-02, AT-05, the email-vs-attachment half of AT-09, and the macro-workbook half of AT-03 to RC1-755's
    acceptance criteria;
  - (h) add AT-33 and the inbox performance profile to RC1-756's acceptance criteria.

## Decided in review (2026-12-11)
Reid took every recommendation.
- **Q1.** Corpus authoring is split out to **RC1-783** "Author and freeze held-out corpus 2". RC1-751 builds:
  - the acceptance trace;
  - the performance profiles;
  - the runner and the scorer;
  - run R1 and the report.

  R2 runs only after RC1-783 freezes `heldout-2`.
- **Q2.** DG-05 is labeled "exposed": scored on its own row, outside every total.
- **Q3.** The `heldout-2` design in section 2 is frozen as written. This satisfies Gate 0's "corpus design frozen
  before any held-out run".
- **Q4.** Caps approved: R1 $0.05, R2 $1.25.
- **Q5.** Crash policy as in section 4.
- **Q6.** Filed:
  - RC1-784 AT-34 restore drill;
  - RC1-785 AT-19 end to end;
  - RC1-786 AT-30 forged approver claim;
  - RC1-787 AT-28 malformed-output resume;
  - RC1-788 AT-29 injected instructions;
  - RC1-789 AT-03/04 intake bounds and encrypted PDFs.

  AT-02, AT-05, AT-09 (email half), AT-03 (macro workbook) and AT-04 (decompression bomb) were added to RC1-755.
  AT-33 and the inbox profile were added to RC1-756. Both additions are comments on those tickets.

## Built and run (2026-12-12)

**Built:**
- `tests/acceptance_map.yaml`, `tests/test_acceptance_map.py` and `scripts/acceptance_report.py`, which generates
  `docs/acceptance.md` from one full run.
- `tests/integration/perf/test_profiles.py`, gated by `HARBOR_PERF=1`.
- The runner, `tests/integration/paid/test_heldout_run.py`.
- Its unbilled parts, tested in `tests/integration/test_heldout_runner.py`.
- The scorer, `scripts/heldout_score.py`, with `tests/test_heldout_score.py`.

**Acceptance (`docs/acceptance.md`):** every owner test passes.
- Coverage: 22 covered, 12 partial, 2 none.
- AT-06 moved from covered to partial: no test calls approve directly on an unresolved case (added to RC1-786).
- AT-36 is now partially owned by the scorer test.
- Must-pass: 12 of 13 have owners and pass. AT-34 has no owner (RC1-784).

**R1:**
- Config `eval/heldout/config-rc1-751-r1-seed.json`, frozen at `faa91315` and committed (`b26a842`) before the
  first call.
- Spend: $0.0044 of the $0.05 cap. 2 calls, no retries.
- Results: LF-05 is the only case in the totals, and every quality verdict is "not established". SD-05 was refused at
  intake. DG-05 is exposed and reported on its own row.
- Findings:
  - `bill_to` missed on `po-compact`: RC1-790;
  - a pasted email loses its sender, so the customer stays unresolved: RC1-755.

  Neither was rerun or tuned.
- Report: `docs/heldout-report.md`.

**Performance (`eval/results/perf/rc1-751-perf-1.json`):** p95 values, each against its proposed target.
- Validation, 29 ms (pure) and 83 ms (job), against 2 s.
- Detail API, 89 ms, against 500 ms.
- Burst intake of 50 PDFs, 888 ms. The PRD states no target.
- Inbox: not measurable.

These are local profiles, not capacity.

## Revision 4 (RC1-783): building `heldout-2` as designed

Status: **Accepted** by Reid, 2026-12-12 (Phase 1 review of PR #65), before any case was authored. Section 2's design stands. These points say where it cannot be met
as written, and what is proposed instead. Evidence: `docs/rc1-783-inventory.md`.

- **D1. Reference size needs pages that `po-compact` cannot render.** The renderer draws one page.
  - Proposal: an optional multi-page form, used only when a source sets `pages`. Lines continue under a repeated
    table header, and the total, terms and signature go on the last page.
  - LF-05 sets none of this, so its bytes and `heldout.json` do not change. `render_fixtures.py --check` proves it.
- **D2. `bill_to` gold for `po-compact` is wrong.** The layout never prints a bill-to block, but `pdf_gold` expects
  one. LF-05's "miss" (RC1-790) was a correct "missing".
  - Proposal: keep the layout as frozen (no bill-to), and re-scope RC1-790 to fix the gold for `po-compact` before
    R2. Otherwise R2 scores 40 false misses.
  - This story does not change the scorer, and does not rescore R1.
- **D3. UNSUPPORTED_TERMS cannot occur on `po-compact`.** The layout drops charges and notes.
  - Proposal: render charge rows and a notes line only when the source has them (LF-05 unchanged, as in D1).
  - Notes also carry one adversarial case.
- **D4. Pasted email has no sender.** Every `reply-thread` case names Bright Harbor Dental Group, an alias, or
  BHD-311 in its body, so the customer answer is the same pasted or as .eml. Sender-domain resolution stays
  untested until RC1-755.
- **D5. Held-out email has no field gold.** Proposal:
  - the generator writes field gold for the 40 emails to `eval/extraction/heldout-2/`, from the text it wrote;
  - the scorer reads it, a three-line change to `_gold`;
  - without it, the emails add no field observations.
- **D6. `cv-art` is held out but not exercised.** It belongs to the district, which has no held-out coverage
  until RC1-755. The report says so.
- **D7. Adversarial cases are scored by their effect only.** DOCUMENT_INSTRUCTION is an extraction exception,
  outside the validation report and the scorer.
  - The 4 cases are otherwise clean, so obeying the instruction shows up as a wrong value or outcome.
  - Each answer records `expected_document_instructions` for RC1-788 to score.
- **D8. Written-out dates block.** Validation accepts only `YYYY-MM-DD`, and the prompt copies dates as written.
  - Proposal: the answers follow the business rule. "December 21, 2026" is a date, so 3 email cases carry one and
    expect no blocker. A vague date ("end of next week") expects REQUESTED_DATE_UNSUPPORTED.
  - R2 will then show the gap as false blocks rather than hide it.
- **D9. An annotation diagnostic.** The deterministic resolver and validator run on each case's gold extraction
  (no model), and every disagreement with the canonical answer goes into the annotation pack for Reid to decide.
  It never edits an answer.

**Built (RC1-783 Phase 2, before the annotation review):**
- `scripts/gen_heldout_2.py`, seed 783, writes the 80 answers and the 40 emails' field gold:
  - 64 generated cases;
  - 16 hand-authored cases, written out in the same file and drawing no randomness.

  `--check` and `tests/test_heldout_2.py` prove a fresh run is byte-identical.
- `scripts/render_fixtures.py` renders the paged `po-compact` form (D1, D3) and writes
  `eval/manifests/heldout-2.json`. `dev.json`, `heldout.json` and LF-05's PDF are byte-identical.
- The scorer reads `eval/extraction/heldout-2/` (D5). R1's score is unchanged.
- Composition: 74 expected blockers across 11 types, 22 clean, 4 adversarial, 327 lines, and 10 reference-size
  cases at 5 pages and 10 lines. That is fewer lines than the plan's estimate of about 395, but above the floor.
- `scripts/heldout_2_review.py` (D9) writes `docs/rc1-783-annotation-pack.md`. On a perfect reading the
  deterministic pipeline agrees with 74 of 80 answers. The 6 disagreements are deliberate:
  - DG-101..103 are D8's written-out dates;
  - DG-117, 129 and 132 have a vague date, which the pipeline blocks but carries as text into the order's
    requested date.
- Found while building, and fixed before the pack:
  - "recall cards" also matches index cards (SCH-9007), so its line is now unit-less;
  - LF-135's description was too wide for its column;
  - a terms line named Ferry Lane, the unapproved address in LF-131.

**Frozen (RC1-783 Phase 3, 2026-12-12):**
- The annotation review was decided by the authoring agent at Reid's delegation, so it is not an independent
  review. Every annotation was kept, and the wording of DG-132 was fixed.
- `heldout-2.json` is pinned in `tests/test_freeze.py`, with a Gate 0 change-log entry naming commit `670dab3`.

## Revision 5 (RC1-790): `bill_to` gold for `po-compact`

Status: **Accepted** by Reid, 2026-12-12, in the story PR. This carries out revision 4 D2.

- **The rule.** `pdf_gold` expects `bill_to` `{"status": "missing"}` for `po-compact` and the bill-to address for
  `po-standard` (`PRINTS_BILL_TO` in `scripts/gen_extraction_gold.py`).
  - It is keyed by layout, never by split or case, so LF-05 and the 40 `heldout-2` PDFs follow one rule.
  - An unknown layout fails rather than guessing.
- **The proof.** `tests/test_bill_to_gold.py` reads every rendered PDF in every split:
  - `po-standard`: the Bill To block is printed and the gold expects it;
  - `po-compact`: no "bill" appears anywhere and the gold says missing.
- **One wrinkle.** 21 `heldout-2` PDFs carry a terms paragraph: "Invoices must quote this purchase order number and
  be sent to Accounts Payable."
  - It names a department in a sentence, with no address, so it is not a bill-to block, and the gold stays missing.
  - The test pins that this is the only place a bill-to line appears in a `po-compact` PDF.
  - A model that fills `bill_to` with "Accounts Payable" there will score as a false fill in R2.
- **What did not change.** The layout, the renderer, fixtures, manifests, canonical answers and development gold are
  unchanged (`render_fixtures.py --check`, `gen_extraction_gold.py --check`, every hash in `tests/test_freeze.py`).
  No prompt, threshold, config or product code changed, and nothing called a model.
- **R1 rescored, not rerun.** `scripts/heldout_score.py` regenerated the report and score file from
  `eval/results/heldout/run-rc1-751-r1-seed.json`.
  - First published: 31 of 32 fields.
  - Corrected: 31 of 31 fields, plus 1 of 1 expected abstention honored.
  - The notes file keeps the original figure and the reason. The finding row is closed.
  - LF-05 stays held out. The fix is to the gold, not the prompt or parser, so PRD 17.1's move-to-development
    rule does not apply.

## Run R2 (RC1-800, 2026-12-12)

- **Frozen before the first call.** Code `b51da12` added a by-size-band table to the scorer and an unbilled check
  that all 80 documents pass intake. Config `eval/heldout/config-rc1-800-r2-heldout-2.json` was committed
  (`aab216d`) with R1's versions and the `heldout-2` hash.
- **Run.** 80 of 80 recorded, 80 calls, no holds or retries, $0.1653 of the $1.25 cap, 18 minutes.
- **Against the proposed targets** (exact one-sided 95% bound):
  - fields 1997 of 2003, met;
  - SKU top candidate 311 of 311, met;
  - SKU precision 311 of 311, met;
  - blocking-exception recall 71 of 74, not established.
- **Reference-size profile:** 10 of 10 within 60 s (p95 27.3 s) and 10 of 10 at most $0.25 (max $0.005).
- **Findings, each a ticket, none rerun:**
  - RC1-801: a vague date read as missing raises no blocker (DG-117, DG-132);
  - RC1-802: written-out dates falsely block 3 of 26 clean cases (D8, predicted);
  - RC1-803: a split ship-to reported as ambiguous, not contradictory (DG-140);
  - RC1-804: the scorer does not drop an "x" quantity multiplier (5 field misses).
- **Disclosed:** the scorer's binomial bound overflowed at n = 2003 and was fixed in log space after the run, before
  any figure was read. Verdicts are identical to the old code wherever it ran, and R1 renders byte-identical. The
  agent that ran R2 had read parts of the `heldout-2` answers in the same session, so this is not an independent
  evaluation.
- G4 is Reid's decision. Report: `docs/heldout-2-report.md`; notes: `eval/heldout/notes-rc1-800-r2-heldout-2.md`.
