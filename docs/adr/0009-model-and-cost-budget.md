# 9. Model choice and cost budget

Status: Proposed (RC1-740, 2026-12-08). Details and KPIs in docs/gate-0.md section 5.

## Decision
Sonnet 5.5 extracts; Haiku 5.5 ranks bounded candidates. The Gate 0 spike also measures Haiku 5.5 as the
extractor; if it meets the field-extraction target on the development cases, it replaces Sonnet by an amendment
here. The ceiling is $0.25 per intake, retries included. The application records cost per attempt from token usage
and a versioned price table (`config/model_prices/`); Datadog mirrors it (RC1-754).

## Consequences
- The ceiling is not lowered before measurement; tightening after seeing results would be the silent adjustment
  the PRD rules out.
- No refusal fallback inside an evaluation run: the model stays constant, and a refusal is a typed result.
