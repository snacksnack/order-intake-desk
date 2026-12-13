# 40. G4 stays open after R2

Status: Accepted (RC1-808; Reid delegated the G4 call to the builder, 2026-12-13). This is the builder's decision
under that delegation, not Reid's independent review.

## Context
G4 (PRD 17.3): "Proposed model-quality/latency/cost targets pass or scope is formally revised and reevaluated;
all must-pass invariants remain green." PRD 2.1: "If a proposed model-quality target fails, publish the failure and
keep the release gate open or explicitly revise the product scope before a new evaluation." PRD section 1 adds that
changing a target after results are known needs a versioned decision, not a silent adjustment.

R2 (`docs/heldout-2-report.md`, RC1-800) is the one scored run on `heldout-2`:

| Target | R2 | Verdict |
|---|---|---|
| Field extraction >= 98% | 1997 of 2003 (2002 of 2003 under `score-fields-2`, RC1-804) | met |
| SKU top candidate >= 95% | 311 of 311 | met |
| SKU precision when unambiguous >= 99% | 311 of 311 | met |
| Blocking-exception recall >= 95% | 71 of 74 | **not established** (lower bound 0.899) |
| p95 to review < 60 s, spend <= $0.25 (reference size) | 27.3 s, max $0.005 | met |

Since R2, four findings have been fixed: RC1-801/802 (requested dates), RC1-803 (split ship-to), and RC1-804/806
(quantity multipliers). Each fix was written from cases published in R2's report. Those cases are recorded as exposed
in the Gate 0 change log: DG-101..103, 114..118, 120, 129, 132 and 140.

## Decision
**G4 is not passed. It stays open.** No target and no scope changes.

- **Not passed.** "Not established" is not "met". The point estimate (95.9%) clearing the target does not count.
  The scorer's exact bound is the rule that was frozen before the run.
- **No target revision.** Lowering the recall target or its confidence after seeing 71 of 74 is the adjustment PRD
  section 1 rules out.
- **No scope revision.** None of the three misses comes from an unsupported capability that should be scoped out.
  Two are a supported field read wrong (vague dates, RC1-801). One is a deferred capability (split shipments) that
  the app now flags as unsupported (RC1-803), which is the PRD's own rule, not a narrower scope.
- **No rescore of recall on `heldout-2`.** Replaying R2's stored drafts under `validate-1.5` would score the fixes on
  the cases they were written from. Their replays (RC1-801, RC1-803) are evidence that each fix does what it says.
  They are not a held-out measure, and they are not reported as one.
- **R2 stands as published.** Its report, score and rescore are kept unchanged. This verdict is added beside them.

## How G4 can close
One new evaluation, RC1-809:
- A fresh held-out set (`heldout-3`), authored and frozen before any model call. Per PRD 17.1, it is the
  replacement for the exposed `heldout-2` cases.
- Sized so the recall target can be established with a few misses. On the exact one-sided 95% bound, these expected
  blockers are needed for 95%:

  | Misses | Blockers needed |
  |---|---|
  | 0 | 59 |
  | 1 | 93 |
  | 2 | 124 |
  | 3 | 153 |
  | 4 | 181 |

  `heldout-2` had 74, so a single miss there would already have failed to establish the target.
- Run once (R3) under the versions current at its freeze, with every R2 target scored again, not only recall.
- Its ADR is Proposed first, with its own open questions: the corpus size, the spend cap, and whether Reid reviews
  the annotations himself (R2's review was delegated, so R2 was not independent).

G4's other evidence (must-pass invariants green, the known-failures list, the runbook, and the portfolio case study)
is not decided here. This verdict covers only the model-quality, latency and cost targets.

## Consequences
- The release gate stays open, and every claim that cites R2 keeps the "not established" wording.
- The next paid run is R3, and only after RC1-809's ADR is accepted and its cap is approved.
- If R3 also leaves recall not established, the same rule applies again: publish it, and keep G4 open or formally
  revise the scope first.
