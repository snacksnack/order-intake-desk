# 45. `heldout-4` and run R4: the final G4 verdict

Status: Accepted (RC1-815, 2026-12-13). Reid deferred Q1-Q9 to the recommendations; see "Decisions" below. R4 ran
on 2026-12-14; G4 closes as not met (see "Result"). Evidence and the full plan: `docs/rc1-815-inventory.md`.

## Context
R3 left blocking-exception recall not established: 163 of 173 (94.2%), lower bound 90.4% (ADR 0041). G4 stays open
(ADR 0040's rule). RC1-810..813 have since fixed what R3 found, each written from R3's cases, so `heldout-3` can no
longer measure them (Gate 0 change log).

Fix and retest with no stopping rule turns every held-out set into tuning data. So, under Reid's delegation
(2026-12-13), R4 is the last G4 attempt:
- If recall is established on R4, G4 passes.
- If not, G4 closes as not met, the number is published, and the case study (RC1-757) quotes it.
- There is no R5, and `heldout-2` and `heldout-3` are not rescored.

That decision is settled. This ADR decides how R4 is built and run, so the verdict it gives is a fair one.

## Decision
1. **A new split, `heldout-4`,** built with the `heldout-3` machinery (inventory sections 1-2). Answers first from
   `reference/v1`; a new generator, `scripts/gen_heldout_4.py`, whose `build()` calls `assert_distinct_products` on
   every case (RC1-813). Nothing under `harbor/` changes. Every existing manifest, score and report stays
   byte-identical.
2. **The same floor method as ADR 0041** (exact one-sided 95% bound, at most 2 blockers per case, case-level recall
   shown beside). The size is Q1.
3. **Authored behind the RC1-809 firewall, widened** to ADRs 0042-0044, the RC1-811/812 replays, R3's miss
   details and every closed split's gold (inventory section 5). This session's prior reading is disclosed there.
   The builder writes no edge phrasing.
4. **R4 runs once** under the versions current at its config commit, with every R3 target scored again. A harness
   failure resumes the same run; it never restarts it (inventory section 7).
5. **Phases:** Phase 2 authors, diagnoses and writes the annotation pack; review decides the pack; freeze pins the
   hash with a Gate 0 entry; Phase 3 runs R4 after the cap is approved.

## Open questions for review
- **Q1. Size.** Recommended: **300 cases, 285 planned expected blockers, floor 260** (7 misses still establish
  95%). R4 is final, so the set should give a pipeline that clears the target a fair chance to show it: at a true
  98% recall, 260 blockers establish the target 85 times in 100, against 63 with `heldout-3`'s floor of 153. At
  exactly 95%, both stay at or under 5%, so the larger set does not make a weak pipeline pass. Alternative: 200
  cases, floor 153, the `heldout-3` shape unchanged (less to author and review).
- **Q2. Case mix.** Recommended: the inventory section 4 table. Every type at least 20; the areas R3 missed
  weighted like the others, not above them; 60 clean (24 near misses), 9 adversarial, 30 reference-size.
  Alternative: `heldout-3`'s mix scaled by 1.5.
- **Q3. Formats.** Recommended: the same two held-out layouts (`po-compact` PDF uploaded, `reply-thread` email
  pasted). Spreadsheet and uploaded .eml stay a recorded gap until RC1-755, and the verdict names that envelope.
  A new layout needs renderer work and measures layout familiarity, which is not the open target.
- **Q4. Seed, IDs, generator.** Recommended: seed 815; IDs `LF-401..550` and `DG-401..550`; a new
  `gen_heldout_4.py` that adds every special line's product and every ambiguous line's candidates to the taken set
  before drawing regular lines, and calls `assert_distinct_products` in `build()`. Shared helpers move to a common
  module only if the `heldout-2` and `heldout-3` `--check` runs stay byte-identical; otherwise they are copied.
- **Q5. Who writes the edge phrasings.** Recommended: **a separate agent with no tools and no repository access**,
  from a rules-only brief (Gate 0 sections 1-2 without the change log's examples, PRD section 3, the sites, the
  catalog names, the counts), not shown `heldout-3`'s phrases. About 90 phrasings, near misses included, committed
  unedited. Disclosed as **not an independent human source**. Alternative: you write them, which makes R4's
  phrases independent of Claude.
- **Q6. Who decides the annotation pack.** Recommended: **you decide the diagnostic disagreements** (R3 had 19;
  expect about 30 here). This is the last verdict, and the pack is where a builder's reading of a rule could
  decide what counts as a blocker. Lighter: a separate no-repo agent decides each disagreement from the business
  rule and the case text alone, disclosed as independent of the builder session but not of Claude. Delegated to
  the builder again: disclosed as not independent, as in R2 and R3.
- **Q7. Spend cap.** Recommended: **$4.50** for 300 cases (worst case $3.77, expected about $0.65). For 200 cases,
  $3.00 as R3.
- **Q8. Single-run procedure.** Recommended: inventory section 7. One config, `code_commit` pinned, predictions
  recorded first, no code commit on main until R4 is recorded. A harness failure resumes with
  `HARBOR_HELDOUT_RESUME=1`. A case sent but not recorded, or stopped by the cap, is never resent, and its expected
  blockers count as misses.
- **Q9. Recording the verdict.** Recommended: the two outcomes below, fixed now. "Passes" means recall established
  and the other four R3 targets met again (fields, SKU top candidate, SKU precision, the reference-size latency and
  cost profile), as every earlier run scored them. A target that fails on R4 is recorded as not met the same way,
  with no rerun. Either way, ADR 0045's Result section, `docs/heldout-4-report.md`, a Gate 0 entry and a comment on
  RC1-757 carry the same figure, its bounds and the independence disclosures; RC1-815 closes; no later fix changes
  the figure.

## Decisions (2026-12-13)
Reid took every recommendation:
- **Q1:** 300 cases, 285 planned expected blockers, floor 260.
- **Q2:** the inventory section 4 mix; every type at least 20; R3's missed areas weighted like the others.
- **Q3:** the same two held-out layouts.
- **Q4:** seed 815, `LF-401..550` and `DG-401..550`, `gen_heldout_4.py` calling `assert_distinct_products`.
- **Q5:** a separate agent with no repository access writes the edge phrasings from a rules-only brief; disclosed as
  not an independent human source.
- **Q6:** Reid decides the diagnostic disagreements in the annotation pack. If he defers them at pack time, a
  separate no-repo agent decides each from the rule and the case text, not the builder, and the report says so.
- **Q7:** cap $4.50.
- **Q8:** the inventory section 7 procedure.
- **Q9:** the two outcomes below; "passes" needs recall established and the other four targets met on R4.

## Outcomes, written before the run
- **Established:** "G4's model-quality targets pass on R4 (`heldout-4`, run once): blocking-exception recall
  K of N, lower bound L. [Independence disclosures.] G4's other evidence is decided separately."
- **Not established:** "G4 closes as not met. On R4 (`heldout-4`, run once), blocking-exception recall was K of N
  (P%), bounds L to U; 95% was not established. This was the last attempt (ADR 0045); no further held-out set will
  be built for G4, and no earlier set is rescored. [Independence disclosures.]"

`config/targets.yaml` does not change in either case.

## Result: R4 (2026-12-14)
"G4 closes as not met. On R4 (`heldout-4`, run once), blocking-exception recall was 289 of 300 (96.3%), bounds
94.0% to 97.9%; 95% was not established. This was the last attempt (ADR 0045); no further held-out set will be built
for G4, and no earlier set is rescored. The edge phrasings came from a separate agent, not a person. The builder
wrote the answers and ran and scored R4. A separate agent decided the annotation pack, independent of the builder
session but not of Claude. Reid has not reviewed the results independently."

The run: config `eval/heldout/config-rc1-815-r4-heldout-4.json` (code `64342b3`). 300 of 300 cases were recorded,
for $0.6293 of $4.50.
- **Other targets.** Field extraction, SKU top candidate, SKU precision and the reference-size profile met their
  targets again.
- **Misses.** The 11 misses were 5 vague timing phrases read as no date, 4 split requests not held, and the 2 unit
  misses predicted before the run.
- **Approvable when they needed review.** 4 orders (DG-404, DG-507, LF-449, LF-543) would have reached approval
  without a hold.
- **Clean cases held.** 7 of 69.

Details: `docs/heldout-4-report.md`.

## Consequences
- Phase 2 touches only scripts, tests, fixtures and docs. It needs no model spend and does not change the app.
- Phase 2 waits on the phrase list (Q5). The generator, renderer and checks can be built first with placeholder
  phrases that never reach the frozen set.
- After R4, a finding is a ticket and an exposure note. It is never a reason for another held-out run for G4.
