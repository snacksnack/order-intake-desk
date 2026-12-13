# 41. `heldout-3` and run R3

Status: Accepted (RC1-809, 2026-12-13). Reid deferred Q1-Q6 to the recommendations; see "Decisions" below. No model
has been called. Evidence and the full plan: `docs/rc1-809-inventory.md`.

## Context
G4 stays open after R2 (ADR 0040). Blocking-exception recall was 71 of 74, which does not establish the 95% target
on the exact one-sided bound. The rules built from R2's cases (RC1-801..806) can be measured only on cases they were
not written from (PRD 17.1). So G4 needs a fresh held-out set, run once.

Two things R2 taught about the set itself:
- **74 expected blockers was too few.** With 74, a single miss already fails to establish 95%. Three misses need
  153.
- **R2 was not independent.** The same agent wrote the cases, decided the annotation review (delegated) and ran
  the evaluation. The rules R3 must test were also written in the session that wrote this plan.

## Decision
1. **A new split, `heldout-3`,** built with the `heldout-2` machinery: answers first from `reference/v1`, rendered
   and hashed, email field gold beside it, an annotation diagnostic that never edits an answer. The split-specific
   code paths in the renderer and scorer generalize to any `heldout-N`. Every existing manifest, score and report
   stays byte-identical. Nothing under `harbor/` changes.
2. **Sized for the bound:** 200 cases, 170 planned expected blockers across all 11 types (floor 153), at most 2
   per case, 40 clean (16 of them near misses), 6 adversarial, and 20 reference-size PDFs (inventory section 4).
3. **Authored in a fresh session behind a firewall** (inventory section 5). The authoring session does not open the
   date, split-delivery or quantity code, their tests, or ADRs 0036-0039 until the freeze. A mechanical check
   confirms no edge phrase appears verbatim in the code, tests, ADRs or the `heldout-2` sources. Diagnostic
   disagreements are decided against the business rule and kept in the pack. A case is never reworded to make
   the pipeline agree.
4. **R3 runs once** under the versions current at its freeze, with the same frozen-config runner and every R2
   target scored again. The report is `docs/heldout-3-report.md`, and it states its verdict whatever it is. If
   recall is still not established, ADR 0040's rule applies again.
5. **Phases:**
   - Phase 2 (fresh session): author, diagnose, write the annotation pack.
   - Review: the annotation decisions (Q3).
   - Freeze: pin the hash, add a Gate 0 change-log entry naming the approving commit.
   - Phase 3: R3, after the cap is approved.

## Open questions for review
- **Q1. Size.** Recommended: 200 cases with a floor of 153 expected blockers, so 3 misses still establish 95%. The
  alternative is 160 cases with a floor of 124, tolerating 2 misses. That is cheaper to review, but R2 missed 3.
- **Q2. Composition.** Recommended: every type at least 10, and the areas R2 missed (vague dates, split deliveries)
  weighted like the others, not above them (inventory section 4). Over-weighting a just-fixed rule would tilt the
  pooled recall that G4 reads, in whichever direction that rule goes. The per-type table shows each rule on its own.
  The alternative is R2's mix scaled up, which leaves several types with fewer than 10.
- **Q3. Independence.** This is the question that matters most. Recommended: **you write the edge phrasings**, about
  60 short phrases (vague and written-out dates, split and single-site deliveries, quantity forms, informal product
  names), and **you decide the annotation pack**. The generator places your phrases, and nothing the builder wrote
  decides what counts as a blocker.
  - Lighter: you decide only the annotation pack (every blocked case and every diagnostic disagreement).
  - Delegated again: R3 is reported as not independent, as R2 was.
- **Q4. Formats.** Recommended: the same two held-out layouts (`po-compact` PDF uploaded, `reply-thread` email
  pasted). Spreadsheet and uploaded .eml stay a recorded gap until RC1-755, and G4's report names that envelope. A
  new layout would need renderer work and measures layout familiarity, which is not the open target.
- **Q5. Spend cap.** Recommended: $3.00. The worst case is $2.51 (200 cases, 2 attempts at reference-size caps);
  the expected cost is about $0.40.
- **Q6. `heldout-2`'s unexposed cases.** Recommended: not rerun and not pooled with R3. They were already scored,
  and the agent that ran R2 had read parts of their answers.

## Decisions (2026-12-13)
Reid took every recommendation:
- **Q1:** 200 cases, floor 153 expected blockers.
- **Q2:** every type at least 10; the areas R2 missed weighted like the others.
- **Q3:** the full option, with one change. Reid declined to write the edge phrasings and asked the builder to. To
  keep the firewall, a separate agent with no tools and no repository access wrote 62 phrasings from a brief giving
  only the business rules, the customers' sites and the counts. They are committed unedited as
  `eval/heldout/phrases-heldout-3.md`, and the generator reads them from that file. They are **not an independent
  human source**, and R3's report must say so. Reid then deferred the annotation pack's decisions to the builder,
  so **the annotation review is not independent** either; R3's report says that too. Every annotation was kept
  (`docs/rc1-809-annotation-pack.md`).
- **Q4:** the same two held-out layouts.
- **Q5:** cap $3.00.
- **Q6:** `heldout-2` is not rerun and not pooled with R3.

## Result: R3 (2026-12-13)
R3 ran once on `heldout-3` (config `eval/heldout/config-rc1-809-r3-heldout-3.json`, code `a1df338`): 200 of 200
recorded, $0.4314 of $3.00. Fields, SKU accuracy, SKU precision and the reference-size profile met their targets.
**Blocking-exception recall is not established: 163 of 173 (94.2%), bounds 90.4% to 96.8%.** Under decision 4,
ADR 0040's rule applies again: G4 is not passed and stays open, and recall is not rescored on `heldout-3`. No case
that needed review was approvable; 4 of 46 clean cases were held. The misses, false blocks and one authoring defect
(DG-251) are in `docs/heldout-3-report.md`.

## Consequences
- G4 stays open until R3 is scored. The release claim cites R2 as "not established" until then.
- Phase 2 touches only scripts, tests, fixtures and docs. It needs no model spend and does not change the app.
- If Q3's full option is chosen, Phase 2 waits on your phrase list. The generator, renderer and checks can be built
  first, with placeholder phrases that never reach the frozen set.
