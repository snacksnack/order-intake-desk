# 38. Quantities written with a multiplier ("x3")

Status: Accepted (RC1-806; Q1-Q5 decided as recommended, deferred to the builder by Reid, 2026-12-12).
Implemented in `harbor/resolution.py` (`parse_quantity`, `resolve-0.3`) and `harbor/validation.py`
(`validate-1.4`); tests in `tests/test_resolution.py`, `tests/test_validation.py`, `tests/test_corrections.py` and
`tests/test_quantity_parity.py`. Exposure of DG-114, 115, 116, 118 and 120 for this rule is recorded in the Gate 0
change log.

## Context
ADR 0037 (RC1-804) found that `parse_quantity` (`harbor/resolution.py`) returns None for "x3", "x2", "3x" and
"×3". The extraction prompt has the model copy quantities as written, so an email line "headrest covers x3" reaches
the resolver as "x3". Once the line's SKU and unit are settled, the resolver raises blocking INVALID_QUANTITY
("Quantity 'x3' is not a number") on a correct order. Replaying R2's five such lines gave 130 of 130. R2's outcome
figures did not show it because all five SKUs were ambiguous, and the resolver stops before the quantity.

`parse_quantity` has three callers, so one change reaches all three:
- **Resolver** (`resolve_unit`): sets `order_qty`, or raises INVALID_QUANTITY.
- **Validator** (`harbor/validation.py`, lines 388 and 548): reads the source quantity for price and amount
  arithmetic. A None there today means the stated amount is not checked against quantity times price, and the
  line counts as quantity 0 with no quote in the document-total arithmetic.
- **Corrections** (`_check_value`): refuses a reviewer's quantity unless it parses as a positive number. Today a
  reviewer clears the false blocker by correcting "x3" to "3".

Identity (`harbor/identity.py`, terms-3) takes the resolver's `order_qty` and falls back to its own `_qty` only for
an unresolved line, which is already a gap ("product or unit unresolved").

Validation reads the revision's stored resolution; it does not re-resolve. A new revision (a correction, a
selection, an added line) re-resolves with the current resolver code.

No dev case writes a quantity this way (dev canonical answers checked; `SD-03` "=2*5" is a formula, out of scope),
so dev results cannot move.

## Decision (proposed)
1. **`parse_quantity` accepts one multiplication marker.** One "x" or "×" directly before or after the number,
   with optional space, case-folded: "x3", "X3", "x 3", "3x", "3 x", "×3", "x2.5". Not "3x5", "x3x", "xx3" or "x".
   These are exactly the forms the scorer accepts (`score-fields-2`, ADR 0037). Everything after parsing is
   unchanged: zero, negative, fractional-where-whole and over-limit quantities still raise INVALID_QUANTITY from
   `harbor/units.py`.
2. **The source text is never rewritten.** The draft keeps "x3" with its evidence; only the parsed number is 3.
   The review screen shows what the document says, as it does for "two".
3. **All three callers take the change.** The resolver sets `order_qty` 3. The validator checks the stated
   amount against 3 times the price. Corrections accept "x3" too, since the resolver will read it the same way
   (Q2: this reverses the RC1-806 ticket line "corrections keep their current check").
4. **Version bumps.**
   - `RESOLVER_VERSION` `resolve-0.2` to `resolve-0.3` (ADR 0014: a rule change that changes resolution output).
     Revisions already written keep the version they were resolved under.
   - `RULESET_VERSION` `validate-1.3` to `validate-1.4` (ADR 0015: the validator's arithmetic reads quantities
     through this function). As with every bump, a draft whose latest report is `validate-1.3` must be revalidated
     before approval ("Revalidate, then approve"). No bulk revalidation, as in ADR 0036: there is no deployed
     install.
   - `TERMS_VERSION` stays `terms-3`. Identity compares the resolver's `order_qty`; the comparison rule is unchanged.
5. **Existing revisions are not re-resolved.** A revision written under `resolve-0.2` keeps its INVALID_QUANTITY
   (revisions are immutable, ADR 0014). Revalidating it does not clear the blocker, because validation reads the
   stored resolution. The next revision on that case does clear it, and correcting the quantity still works.
6. **Scorer and app stay in step by test, not by import.** ADR 0008 keeps `scripts` out of the app, and ADR 0037
   Q2 keeps the app out of the field scorer. A test asserts the scorer's `_qty` and `parse_quantity` agree on a
   fixed list of accepted and rejected forms, so one cannot widen without the other failing.

## Consequences
- A correct "SKU x3" email line is no longer falsely blocked.
- A typo such as "x" alone, or a dimension such as "3x5" in the quantity cell, still blocks for review.
- One new blocked-to-clear path: a draft revision from before the change keeps its blocker until its next
  revision. Acceptable with no deployed install; Q3 is the alternative.
- RC1-806 changes no prompt, threshold, config, gold or scorer rule, and needs no model spend. R2 is not re-run: its
  outcome figures never reached these quantities.

## Questions (decided as recommended)
- **Q1. Accepted forms (decision 1).** Recommended: exactly the scorer's forms, nothing wider ("qty 3", "3 ea"
  and "3 pcs" stay out).
- **Q2. Corrections accept "x3" (decision 3).** Recommended: yes, one rule in one function. The alternative is a
  stricter corrections-only check, which is harmless but is a second rule to keep in step.
- **Q3. Existing revisions (decision 5).** Recommended: leave them; the next revision fixes it. The alternative is
  re-resolving on Revalidate, which would change what Revalidate means for every rule, not just this one.
- **Q4. Ruleset bump (decision 4).** Recommended: bump to `validate-1.4`, since the validator's arithmetic changes.
  The cost is the usual "Revalidate, then approve" on open drafts.
- **Q5. Parity test (decision 6).** Recommended: yes, in `tests/test_quantity_parity.py`, importing both (tests may
  import from `scripts`; the app may not).
