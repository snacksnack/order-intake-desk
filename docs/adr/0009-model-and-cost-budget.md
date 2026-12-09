# 9. Model choice and cost budget

Status: Accepted (Reid, 2026-12-08, after review of PR #2, merged 9b45ca9). Proposed on RC1-740; the Gate 0 spike
applied the decision rule (RC1-742, result below).
Values: `config/model_budget.yaml`; prices: `config/model_prices/2026-12-08.yaml`; details in docs/gate-0.md
section 5.

## Decision
Sonnet 5.5 is the default extractor and Haiku 5.5 ranks bounded candidates. The ceiling is $0.25 per
reference-size intake, PRD 2.1 unchanged: one case budget shared by every run, attempt and retry for the case,
scaled for larger intakes. Cost per call is computed from token usage and a versioned price table
(`harbor/cost.py`); Datadog mirrors it (RC1-754).

## Spike decision rule: Haiku 5.5 as extractor
Run all 12 development cases 3 times each with Sonnet 5.5 and Haiku 5.5 at each candidate effort. Haiku replaces
Sonnet only if it passes every criterion; any failure keeps Sonnet.

1. **Must-pass behavior:** every annotated blocking exception is raised on every repeat (100% recall).
2. **Evidence validity:** every cited span verifies at its locator, at a rate no lower than Sonnet's.
3. **False fills:** no unsupported filled value on any must-pass field, and no more false fills than Sonnet overall.
4. **Appropriate abstention:** missing, ambiguous and contradictory fields are reported as such, at a rate no
   lower than Sonnet's.
5. **Field accuracy:** exact normalized accuracy on required observable fields at or above 98%, and no worse than
   Sonnet beyond one field across the run.
6. **Latency:** p95 intake-to-review within the 60 s budget.
7. **Cost:** lower p95 cost per intake than Sonnet.

The same rule chooses the effort level: the cheaper effort wins only if it also passes criteria 1-6. Twelve
cases decide the development default only. They do not show that a release target is met; that is decided on the
held-out corpus at G4.

## Spike result (2026-12-08, RC1-742)
Report: docs/spike/gate0-extraction-spike.md. Baseline Sonnet 5.5 at effort low (it passed criteria 1-6 against
medium). Haiku 5.5 at effort low failed criteria 2 and 5 (an invented "Attn:" in a bill-to, caught by the evidence
check). Haiku 5.5 at effort medium passed all seven. **Extractor: Haiku 5.5 at effort medium.** Sonnet stays the
fallback if a later corpus overturns this; the allocation invariant holds for both.

Amendment to the calibration rule: the dev cases are smaller than the reference intake, so input is calibrated
per page and output per line, projected to 5 pages and 10 lines, then +20% and rounded up to 100 tokens. Caps:
prefix 3,800, input 10,000, output 9,600 tokens, computed by `scripts/spike.py report` and kept equal to
`config/model_budget.yaml` by a test.

## Caps and allocation
Each call has input and output token caps; together with the price table they define a worst-case cost. A call is
sent only if its worst case fits in the remaining case budget. The ranking pass is reserved at its worst case, and
a retry's output cap shrinks to fit or the case goes to technical hold. A worst-case first attempt plus the
reserve plus a minimum useful retry must fit under the ceiling (`tests/test_cost.py`). The spike recalibrates each
cap to measured p99 + 20%. If that breaks the invariant, the ceiling or the scope changes by an amendment here;
the caps are never raised silently.

## Consequences
- Later runs (new evidence, answered clarifications) draw on what the first run left. A case whose remaining
  budget cannot cover another extraction goes to manual review instead of spending past the ceiling; the spike
  measures how often a second run would be blocked. A per-run cap would have allowed up to 3x the PRD target per
  case and was rejected for that reason.
- The ceiling is not lowered before measurement; tightening after seeing results would be the silent adjustment
  the PRD rules out.
- No refusal fallback inside an evaluation run: the model stays constant, and a refusal is a typed result.
- The price table is complete before any measurement: base input, 5-minute and 1-hour cache writes, cache reads,
  output, and Haiku's over-100K-token tier.
