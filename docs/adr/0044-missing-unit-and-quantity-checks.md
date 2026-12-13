# 44. Lines with no unit written, and when the quantity is checked

Status: Accepted (RC1-812, 2026-12-13; Q1-Q8 decided as recommended, deferred to the builder by Reid before the
build). Implemented in `harbor/resolution.py` (`check_quantity`, `pack_count_unit`, `resolve_unit`, `resolve-0.4`) and
`harbor/validation.py` (`validate-1.8`); tests in `tests/test_missing_units.py`; replay in `docs/rc1-812-replay.md`.
Amends Gate 0 section 2; keeps PRD 3.1 and AT-07 as they are.

## Context
R3 (`docs/heldout-3-report.md`) raised UNKNOWN_UNIT where another reading applies, and missed INVALID_QUANTITY twice.
The [inventory](../rc1-812-inventory.md) traces each case to the code:
- **DG-212 (E3), false block.** "Patient bibs, 500 ct, ×6": no unit is written, but "500 ct" names MED-9202's case of
  500. The resolver has no rule that reads it.
- **DG-239 (E1), recall miss.** "x12" of medium gloves, no unit. The answer reads 12 boxes and expects
  INSUFFICIENT_STOCK (4 on hand). R3 raised UNKNOWN_UNIT and the stock check waited for the unit.
- **DG-286 (F2), recall miss.** "2 x 500", no unit. The resolver judges the unit before it parses the quantity.
- **DG-264 (F4), recall miss.** "8.5 x 11" on an ambiguous line. The quantity is never checked without a product.
- **DG-293, extra.** "1 refill of foaming hand soap": the model left the unit out of the draft.
- **DG-207, 215, 221, 268, 277, extras.** An informal name written with a unit. The resolver's candidates include
  products without that unit, so AT-07's rule fires.

Gate 0 has no missing-unit rule (heldout-3 annotation pack, Q-B). The PRD has one: "Missing or ambiguous customer
identity, PO number, delivery address, SKU, quantity, or order unit prevents approval" (3.1), and EX-06: "Do not assume
a universal meaning of 'case' or 'box'." This ADR writes the rule into Gate 0 without loosening either.

## Decision

### 1. Q1: a written pack count names the unit (DG-212)
When no unit is written and the product is resolved, a pack count in the line's description selects the unit: "N ct",
"N count" or "N-count", where N equals the base units of exactly one of the product's packaging rows. "Patient bibs,
500 ct" on MED-9202 (bib 1, case 500) is a case. A count that matches no row, or more than one, is UNKNOWN_UNIT, with
the count named in the message. The count is read only from the description the model returned, never from the
quantity cell: "2 x 500" stays a quantity that is not a count (Q-E stands). When a unit is written, the count is not
consulted.

### 2. Q2: otherwise, a missing unit blocks (DG-239, DG-293)
No default: not the base unit, not the price unit, not a product's only packaging row. The customer's item mapping
still supplies a unit (unchanged). This follows PRD 3.1. It means Q-B's reading of E1 ("with no unit, the box is
GLV-7102's base and price unit") is not the app's rule; Q-B already noted the case is blocked under either reading.
heldout-3's answers are frozen and are not edited.

DG-293 keeps UNKNOWN_UNIT: the draft has no unit, and the rules read draft fields, not evidence quotes. The model's
drop is already counted as a field-extraction miss. No backstop reads units out of evidence.

### 3. Q3: stock is checked at its floor when only the unit is missing (DG-239)
For a resolved line with a valid count and no unit, the line needs at least count × the smallest packaging row's base
units (1 for every v1 product). The floor is summed with the other lines of the SKU. If it exceeds available stock,
`stock.available` fails with INSUFFICIENT_STOCK ("at least 12 box needed; 4 available"); otherwise it stays UNKNOWN as
today. The floor applies only to a missing unit, whose readings are the product's own packaging. A written unit the
catalog lacks ("3 gloves" of a product sold by the box) may be smaller than the base unit, so it gets no floor.

### 4. Q4: the quantity is checked first, with or without a product (DG-264, DG-286)
Before the unit and before the product, a quantity that is not `present` (ambiguous or missing), does not parse, or is
not positive is INVALID_QUANTITY, on any line. A `contradictory` quantity stays SOURCE_CONFLICT (validator, unchanged).
Fractional packs, whole base units and the line limit still need the product and unit (`harbor/units.py`). The message
for a non-present quantity says so ("No single quantity given") in place of "Quantity None is not a number".

### 5. Q5: both blockers when both fail (DG-286)
A line whose quantity is not a count and whose unit is missing raises INVALID_QUANTITY and UNKNOWN_UNIT, so the
reviewer can settle both with one customer question. The validator's `line.quantity` rule emits one check per
resolver code on the line, keyed by field (`quantity`, `unit`), instead of choosing UNKNOWN_UNIT over
INVALID_QUANTITY. The rule name is unchanged, so exception history (`harbor/exception_history.py`) reads the same
inputs for both.

### 6. Q6: abstained lines keep AT-07 (DG-207, 215, 221, 268, 277)
On an unresolved line, a unit that some candidate lacks stays UNKNOWN_UNIT (PRD 5.2, AT-07, dev case DG-02). The five
extras are that rule applied to the resolver's text-search candidates; the answers (X1) judged the unit against the
products a person could mean. The extras are on blocked cases and clear when the reviewer picks a product that has the
unit. The ticket's line "an abstained line's unit is not judged against a product it lacks" is revised to match.

### 7. Q7: versions
`RESOLVER_VERSION` `resolve-0.3` to `resolve-0.4`; `RULESET_VERSION` `validate-1.7` to `validate-1.8` (new checks,
stock floor). `TERMS_VERSION` stays `terms-4`. Revisions already written keep their resolution (ADR 0014, ADR 0038
Q3); the next revision on a case picks up the rule. As with every ruleset bump, open drafts revalidate before approval.

### 8. Q8: replay and exposure
`scripts/replay_rc1_812.py` replays all 200 of R3's drafts through the new resolver and validator (no model call) and
writes `docs/rc1-812-replay.md`: every changed blocker, and every case with gold outcome `ready`. The 46 `ready` cases
must reach review clean (45 that R3 left clean, plus DG-212). The Gate 0 change log records all 200 as exposed for the
unit and quantity rule. heldout-3 is not rescored, and G4 still needs a fresh held-out run.

## Consequences
- DG-212's form ("500 ct, ×6") is no longer a false block.
- Replay of all 200 R3 drafts (`docs/rc1-812-replay.md`, resolver and validator, against the same replay on main):
  5 cases change, DG-212, 239, 264, 286 and 290. Expected blockers raised, all codes: 165 of 173 on main, 168 on this
  branch (DG-239's INSUFFICIENT_STOCK, DG-264's and DG-286's INVALID_QUANTITY). One new extra: DG-290 (E2, quantity
  read `ambiguous`), on a blocked case. 45 of the 46 `ready` cases reach review clean; DG-206 is held on main too,
  by the `date-cues-1` cue R3 stored at extraction (RC1-811's replay re-parses for `date-cues-2`).
- DG-293 and the five informal-name extras stay. This ADR judges them right under the PRD; the unnecessary-exception
  count reports them.
- RC1-813's generator defect (DG-215, DG-268 repeat a product) is separate: neither extra comes from the repeat.

## Questions (decided as recommended)
- **Q1. Pack count (decision 1).** Recommended: yes, the three forms only ("N ct", "N count", "N-count"), description
  only, exactly one matching row. Alternative: block DG-212's form too (UNKNOWN_UNIT), keeping the clean false block.
- **Q2. No default unit (decision 2).** Recommended: yes, per PRD 3.1. Alternatives: the base unit when it is also the
  price unit (Q-B's E1 reading), or a product's only packaging row (16 of 116 products).
- **Q3. Stock floor (decision 3).** Recommended: yes, for a missing unit only. Alternative: leave stock UNKNOWN until
  the unit is set, so DG-239's stock shortfall shows only after the customer answers the unit question.
- **Q4. Quantity first, on every line (decision 4).** Recommended: yes. It adds DG-290's extra.
- **Q5. Both blockers (decision 5).** Recommended: both. Alternative: INVALID_QUANTITY only, the unit judged on the
  next revision (one fewer validator change, two rounds with the customer).
- **Q6. AT-07 on abstained lines (decision 6).** Recommended: keep AT-07 and revise the ticket line. Alternative: drop
  the unit check on unresolved lines, which amends PRD AT-07 and dev DG-02's answer and loses DG-281's caught blocker.
  Narrowing the resolver's text-search candidates would remove the extras at their cause; that is a separate ticket,
  not filed.
- **Q7. Versions (decision 7).** Recommended: as stated.
- **Q8. Exposure (decision 8).** Recommended: replay and expose all 200. Alternative: replay only the 46 `ready` cases
  and the cases named in the inventory (section 5), as RC1-811 did.
