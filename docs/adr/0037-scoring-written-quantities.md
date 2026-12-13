# 37. Scoring written quantities: the number, not the text

Status: Accepted (RC1-804; Q1-Q5 decided as recommended, deferred to the builder by Reid, 2026-12-12).
Implemented in `scripts/spike.py` (`_qty`, `SCORER_VERSION = "score-fields-2"`) and `scripts/heldout_score.py`
(the score file names its scorer); test in `tests/test_spike_scoring.py`. The R2 rescore is in
`docs/heldout-2-report.md` ("Rescore, 2026-12-12"). The product fault is RC1-806.

## Context
R2 (`docs/heldout-2-report.md`, RC1-800) scored 1997 of 2003 fields. Five of the six misses are line quantities
the email wrote as "x3" or "x2" (DG-114, 115, 116, 118, 120). The model copied them verbatim, as the prompt says
to (`harbor/extraction/prompt.py`: "quantity, unit, unit_price and amount are as written"). The gold says "3" or
"2". The scorer's `_qty` (`scripts/spike.py`) folds case and maps number words ("two" to "2") but keeps the "x",
so "x3" != "3".

The extraction contract is already split: the model reports text, code normalizes. The gold convention
(`scripts/gen_extraction_gold.py`) is "the expected verbatim value, compared after normalization for its field
type", and the quantity matcher already accepts "two" for "2" (`tests/test_spike_scoring.py`).

**A correction to the R2 report.** The report says "the app normalized every one correctly downstream". Read from
the R2 run record, that is not true:
- All five lines are lines whose SKU was ambiguous (AMBIGUOUS_PRODUCT, expected). With no SKU, the app never parses
  the quantity: `order_qty` is null on all five. The "1555 of 1555 quantity, unit and price values" figure counts
  only lines with the right SKU, so it never saw them.
- The app's `parse_quantity` (`harbor/resolution.py`) returns None for "x3", "x2", "3x" and "×3".
- Replayed locally from the stored drafts (no model calls): pick any offered SKU (or override, for DG-115 line 2)
  and UNKNOWN_UNIT fires first, since none of the five wrote a unit. Supply a valid unit, as a reviewer
  correction would, and every candidate on every case raises blocking INVALID_QUANTITY ("Quantity 'x3' is not a
  number"): 130 of 130 replays.

So the model read the quantity right, and the app would block a correct "x3" line once its SKU and unit are
settled. A reviewer can clear it by correcting the quantity to "3"; corrections accept that. On an order whose
lines all resolve, "PAP-1001 x3" would be a false blocker.

## Decision (proposed)
1. **Field gold scores the quantity the text denotes, not the characters.** Field accuracy measures whether the
   model read the document. "x3" read from "chair paper x3" is a correct read of quantity 3, as "two" is of 2.
   Gold files do not change; the gold value stays "3".
2. **The matcher's quantity rule accepts a multiplication marker.** `_qty` strips one "x" or "×" directly before
   or after the number, with optional space ("x3", "x 3", "3x", "×3"). It does not touch "3x5" or other
   dimensions, and nothing else about quantity matching changes.
3. **The app fault is a product finding, not a scoring one.** A new ticket covers `parse_quantity` accepting the
   same forms. It is not in RC1-804 (no product code changes here). Until it ships, the field metric will say
   "right" on a quantity the app blocks. That is the correct split: the extraction metric and the outcome metric
   measure different things, and the outcome metric is where this fault belongs. R2 did not see it there only
   because the SKU was ambiguous first.
4. **The R2 rescore keeps the first-published figure.** The report gains a dated rescore section: 1997 of 2003
   (99.7%) as first published, and the rescored figure beside it, with the scorer change named. The report's
   "the app normalized every one" sentence is struck through and corrected in that section, not silently edited.
   No target verdict can change: field extraction was already met (>= 98%).

## Consequences
- R2 rescored from its stored record: 2002 of 2003 (99.95%), the remaining miss LF-135 line 1 item_code. Only
  the five quantity fields changed; every other total is identical.
- R1 (`run-rc1-751-r1-seed`) has no non-numeric quantities, so its score cannot move.
- The scorer becomes slightly more lenient than the app on quantity until the product ticket lands. Section 3 is
  the reason that is acceptable; Q2 is the alternative.

## Questions (decided as recommended)
- **Q1. Decision 1: normalized quantity, not text as written?** Recommended: yes. The alternative (gold "x3")
  would mean editing closed held-out gold and would score an exact-character copy, which no other numeric field
  does.
- **Q2. Should the scorer reuse the app's `parse_quantity` instead of its own rule?** Then "x3" stays a field miss
  until the product fix ships, and the scorer and app can never disagree. Recommended: no. That would score the
  app's parser under the extraction metric, which is the conflation this ADR is avoiding.
- **Q3. Forms to accept.** Recommended: leading or trailing "x" or "×", optional space, integers and decimals.
  Only "x3" and "x2" occurred. Wider ("qty 3", "3 ea") is out unless you want it.
- **Q4. Product ticket.** Done: RC1-806. Recommended: open it now as a Story under the order-intake epic ("parse_quantity accepts
  x3"), linked to RC1-804, with the replay above as its evidence. It changes `harbor/resolution.py` and so needs
  its own decision on the ruleset/resolver version bump.
- **Q5. Scorer version label.** There is no scorer version today. Recommended: add one (`score-fields-2`) to the
  rescore output so a figure always names the rule that produced it.
