# Gate 0 extraction spike (RC1-742, 2026-12-08)

The spike applies ADR 0009's decision rule: which model and effort extract order drafts, and what token caps
the cost guard uses. Generated tables: [gate0-extraction-results.md](gate0-extraction-results.md) (run 2, the
result) and [gate0-extraction-results-v1.md](gate0-extraction-results-v1.md) (run 1, superseded). Raw records:
`eval/results/spike/`.

## Protocol
- 12 development cases (4 PDF, 4 .xlsx, 4 email; DG-04 is two deliveries, so 13 intakes), 3 repeats each, for
  Sonnet 5.5 and Haiku 5.5 at effort low and medium: 156 intakes per run. SD-03 is rejected by the parser
  (formula), so it never reaches a model.
- Scored against hand-checked extraction gold (`eval/extraction/`): what each document says, not the resolved
  order. Held-out cases were not run and did not inform any change.
- Every call ran through the pre-call guard and the spend ledger ($10 total, $2 per invocation). Calls ran one at a
  time so latency is not inflated by our own contention.

## Run 1 was superseded, and why
Two defects in the harness, not in the models, made run 1 unable to decide anything:
1. **Ship-to names were treated as ambiguous with one reading.** Both models reported "for Harbor Street" as an
   ambiguous ship-to with a single candidate. The contract requires two readings for "ambiguous", so those
   drafts were rejected as malformed, and a retry without feedback repeated the mistake. 16 of 72 Sonnet intakes
   and 1 of 72 Haiku intakes ended in technical hold, which drove Sonnet's 88% field accuracy.
2. **Sonnet ran without thinking.** Thinking was not set explicitly and Sonnet used no thinking tokens, so its
   low and medium cells were identical and the effort comparison measured nothing.

Fixes (prompt `d50038b8` to the current version): a stated site or office name is a present ship-to (code maps it
to an address later); "ambiguous" needs two or more readings; thinking is requested explicitly (adaptive); a
retry sees its rejected answer and the rule it broke. The full matrix was rerun so both models are compared on
the same prompt. Changing the prompt on development results is what the dev split is for; run 1 is kept.

## Result (run 2)
| | Haiku low | Haiku medium | Sonnet low | Sonnet medium |
|---|---|---|---|---|
| Must-pass checks, every repeat | pass | pass | pass | pass |
| Field accuracy | 99.7% | 100% | 100% | 100% |
| Evidence verified | 99.7% | 100% | 100% | 100% |
| False fills | 0 | 0 | 3 | 3 |
| Correct abstentions | 100% | 100% | 98.9% | 98.9% |
| Latency p95 | 13.6 s | 16.5 s | 16.3 s | 16.1 s |
| Cost per intake p95 / max | $0.0019 / $0.0023 | $0.0026 / $0.0027 | $0.038 / $0.038 | $0.038 / $0.038 |

- **Decision rule:** Sonnet low passes criteria 1-6 against Sonnet medium, so Sonnet low is the baseline. Haiku
  low fails criteria 2 and 5. Haiku medium passes all seven. **Extractor: Haiku 5.5 at effort medium.**
- **Haiku low's miss:** on LF-03 it wrote the bill-to as "Attn: Accounts Payable"; the document says "Accounts
  Payable". The evidence check caught it and raised EVIDENCE_UNVERIFIED (2 of 3 repeats); scoring counts the
  field wrong. During the spike the flagged value still sat in the returned draft. Review found that, and the
  draft now withholds any value whose evidence fails (status unverified), keeping the raw output separately.
- **Sonnet's false fills:** on DG-04's resend it filled buyer_name with the sender, "Dana Whitfield", a person,
  on all three repeats. The prompt asks for the ordering organization.
- **Retry with feedback works:** the one malformed Sonnet answer (a present value without evidence) was fixed on
  the retry.
- **Sonnet does not think on this task.** With thinking explicitly on, it used 0-132 thinking tokens; effort
  makes no measurable difference. Haiku thinks on most calls (up to 1,614 tokens at medium).

## Calibrated caps
The rule is measured p99 + 20%. The dev cases are one page and at most five lines, smaller than the reference
intake (5 pages, 10 lines), so applying p99 literally would cap input at 1,988 tokens and output at 6,003, and
would truncate or refuse an ordinary 10-line, multi-page order. The caps are calibrated per unit, projected, +20%
and rounded up to 100 tokens; `scripts/spike.py report` computes them from the run records:

| Cap | Measured | Projection | Cap |
|---|---|---|---|
| Prefix (system prompt + schema) | 3,090 every call | fixed | 3,800 |
| Input | p99 1,656 per page | x 5 pages, +20% | 10,000 |
| Output (thinking included) | 1,326 + 559 per line (fit), max residual 1,047 | 10 lines + residual, +20% | 9,600 |

Worst case for a reference intake is now $0.0063 per extraction attempt (was $0.15 for Sonnet). The allocation
invariant holds with a 30x margin, and still holds if extraction reverts to Sonnet (`tests/test_cost.py`). This
projection is a departure from the literal rule; ADR 0009 records it for acceptance.

## Cost and billing
- Cost per intake is about 1% of the $0.25 ceiling (Haiku medium p95 $0.0026). The ceiling stays $0.25: it is
  the PRD target, and lowering it after seeing results is a separate decision. A tighter efficiency alert for
  RC1-754 is worth considering.
- The prompt cache works: the 3,090-token prefix is written once and read on later calls.
- Thinking tokens are reported inside `output_tokens` (each call's output count exceeds its thinking count), and
  the ledger bills them at the output rate. Reid checked the Anthropic Console's billed amount against the
  ledger ($3.43 including both runs and smoke tests) on 2026-12-08: it matches.
- Prices were verified against Anthropic's pricing page on 2026-12-08, the spike date.

## Limits
Twelve small synthetic cases choose the development default; they do not show that any release target is met.
That is decided on the held-out corpus at G4 (RC1-751). Larger documents (the 25-page envelope), the Haiku
100K-token tier, and image-only PDFs were not exercised.

## Changes after review (2026-12-08)
These change the application code, not the measured results; the run records predate them.
- **Unverified values are withheld.** The draft marks a field `unverified` and clears its value when its evidence
  fails; a failed candidate is dropped and its field withheld. The raw model output is stored separately
  (`extraction` in the run records; `draft` is the usable draft).
- **The guard counts the whole request.** Before every attempt the request (system prompt, schema, document,
  and on a retry the rejected answer and feedback) is counted with the token-counting endpoint, and that count
  sets the worst case. The character-based estimate is gone. No spike call was refused by the guard, so the
  results are unaffected.
- **Calibration is reproducible.** `scripts/spike.py report` computes the projected caps; a test keeps
  `config/model_budget.yaml` equal to them. Output is 9,600 tokens (the hand-rounded 10,000 was replaced).
