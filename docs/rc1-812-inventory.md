# RC1-812 inventory: lines with no unit written, and quantity checks (R3 findings)

Phase 1, 2026-12-13. Q1-Q8 decided as recommended (Reid deferred); built in the same PR. Read: the ticket, `eval/heldout/notes-rc1-809-r3-heldout-3.md`, Q-B, Q-E, X1, X2 and X6 in
`docs/rc1-809-annotation-pack.md`, ADRs 0037 and 0038, `harbor/resolution.py` (`resolve_unit`, `parse_quantity`),
`harbor/units.py`, `harbor/validation.py` (line quantity and stock checks), Gate 0 sections 1-2, the PRD (sections 3.1,
5.2, EX-06, the exception table, AT-07), and the R3 run record and canonical answers for the ten named cases. No code
changed. Design and questions: ADR 0044.

The figures below come from a scratch replay: R3's stored drafts were resolved again with the current resolver, which
reproduced R3's resolution on all 200 cases (no resolver change since the freeze at `a1df338`), and then with the
candidate rules patched in. The scratch code is not committed; Phase 2 builds the real replay
(`scripts/replay_rc1_812.py`, as RC1-811 did).

## 1. What R3 recorded

| Case | Phrase | Draft line (model) | Resolver | Gold | Effect |
|---|---|---|---|---|---|
| DG-212 (E3) | "Patient bibs, 500 ct, ×6" | desc "Patient bibs, 500 ct", qty "×6", unit missing | MED-9202, UNKNOWN_UNIT "No unit given" | 6 cases (case = 500 bibs), ready | False block, clean near miss |
| DG-239 (E1) | "Nitrile exam gloves, medium, qty: x12" | qty "x12", unit missing | GLV-7102, UNKNOWN_UNIT | 12 boxes, INSUFFICIENT_STOCK (4 on hand) | Recall miss: stock never checked |
| DG-286 (F2) | "Patient bibs, qty: 2 x 500" | qty "2 x 500", unit missing | MED-9202, UNKNOWN_UNIT | INVALID_QUANTITY | Recall miss: unit judged before quantity |
| DG-264 (F4) | "Copy paper, qty: 8.5 x 11" | qty "8.5 x 11", unit missing | ambiguous (8 candidates), no quantity check | AMBIGUOUS_PRODUCT + INVALID_QUANTITY | Recall miss: quantity needs the product first |
| DG-293 | "1 refill of foaming hand soap" | qty "1", unit **missing** (evidence quotes "1 refill") | BRK-7008, UNKNOWN_UNIT | 1 refill | Extra on a blocked case; the model dropped the unit |
| DG-207 (G16), 215 (G13), 221 (G3), 268 (G2), 277 (G1) | informal name with a unit | unit present | ambiguous, UNKNOWN_UNIT: some candidate lacks the unit | AMBIGUOUS_PRODUCT only | Extras on blocked cases |

## 2. Causes, from the code

1. **No rule for a missing unit beyond the customer's item mapping.** `resolve_unit` takes the unit from the draft, or
   from the customer's item code mapping, else raises UNKNOWN_UNIT "No unit given". Nothing reads a pack count
   ("500 ct") in the line. Gate 0 has no missing-unit rule (Q-B). The PRD does: "Missing or ambiguous ... quantity, or
   order unit prevents approval" (PRD 3.1), and the resolver follows it.
2. **The unit is judged before the quantity.** On a resolved line `resolve_unit` returns UNKNOWN_UNIT before it parses
   the quantity, so "2 x 500" never reaches `parse_quantity`. The validator's `line.quantity` check repeats the order:
   `res_exception("UNKNOWN_UNIT") or res_exception("INVALID_QUANTITY")`.
3. **The quantity is never checked on an unresolved line.** With no SKU, `resolve_unit` judges only the unit, and the
   validator shows "Quantity needs the product first". Whether "8.5 x 11" is a count does not depend on the product.
4. **Stock waits for every unit.** `stock.available` is UNKNOWN when any line of the SKU lacks `base_qty`. With "x12"
   and no unit, 12 is still a floor: every v1 product has a packaging row of 1 base unit, so 12 of anything the catalog
   sells is at least 12 boxes of GLV-7102, against 4 on hand.
5. **The abstained-line unit rule is AT-07, not a defect.** On an unresolved line, a unit that some candidate lacks is
   UNKNOWN_UNIT. That is PRD 5.2 / AT-07 ("two cases of the usual blue pens": only PEN-2001 has a case), tested in
   `tests/test_resolution.py::test_ambiguous_product_with_a_case_unit_is_not_converted` and expected by dev case
   DG-02. The five extras are this rule on the resolver's candidate list. The heldout-3 answers (X1) judged the unit
   against the products a person could mean, which all have it; the resolver's text search also offers products that
   do not (DG-268: a paint brush set for "purple gloves, size S"; DG-277: patient bibs and a paper product for "the
   blue gloves"). The gap is between the two candidate lists, not in the unit rule.

## 3. The ticket's wording, checked against the PRD

The ticket asks that "an abstained line's unit is not judged against a product it lacks". Taken literally, that removes
AT-07's UNKNOWN_UNIT, changes dev case DG-02's answer, and loses one R3 recall hit: DG-281 line 1 ("boxes", sole
candidate MED-9202, which comes by the bib or the case) was expected and caught. A narrower form, "only when no
candidate has the unit", still fails AT-07 (PEN-2001 has a case) and still leaves DG-215's extra (its only candidate,
a hot cup, has no box). ADR 0044 Q6 recommends keeping AT-07 and revising the ticket line.

## 4. Replay of the candidate rules over R3's drafts (resolver only)

Recommended set (ADR 0044 Q1, Q2, Q4, Q5, Q6): pack count selects the unit, no other default, quantity checked first
and on every line, both blockers raised, AT-07 unchanged.

| Case | Gold outcome | R3 resolver | Replayed | Gold expects |
|---|---|---|---|---|
| DG-212 | ready | UNKNOWN_UNIT 1 | none | none |
| DG-264 | needs_review | none | INVALID_QUANTITY 2 | INVALID_QUANTITY 2 |
| DG-286 | needs_review | UNKNOWN_UNIT 2 | INVALID_QUANTITY 2, UNKNOWN_UNIT 2 | INVALID_QUANTITY 2 |
| DG-290 | needs_review | none | INVALID_QUANTITY 4 | none |

No other case changes. Of the 24 UNKNOWN_UNIT and INVALID_QUANTITY blockers the answers expect, the resolver raises 22
in R3 and 24 replayed. None of the 46 cases with gold outcome `ready` raises either code replayed. The ticket-literal
form (section 3) also clears DG-207, 215, 221, 268 and 277, and drops DG-281's expected blocker (23 of 24).

- **DG-290** is a side effect. "Copy paper, letter, 10 reams: 10x" (E2) was read with quantity `ambiguous`; on a
  resolved line that is INVALID_QUANTITY today (DG-237, expected). The answer reads 10. The case is blocked either way.
- **DG-239** needs the stock floor (ADR 0044 Q3) to raise INSUFFICIENT_STOCK; the resolver alone keeps UNKNOWN_UNIT.
  Over every R3 line that is resolved with an unknown unit (13 lines), the floor exceeds stock only on DG-239.
- **DG-293** keeps UNKNOWN_UNIT under every option: the draft has no unit. It is already counted as a field miss.

Phase 2 replays the validator too, so approvability, prices and stock are checked, not only resolver blockers.

## 5. Cases this rule touches

- **Must stay clean:** the 46 cases with gold outcome `ready`, the 17 near misses among them included. DG-212 moves
  from held to clean.
- **Named in the ticket:** DG-212, 239, 264, 286, 293, and DG-207, 215, 221, 268, 277.
- **Also read for this rule:** DG-281 (the AT-07 hit), DG-290 (side effect), DG-237 and DG-251 (ambiguous and
  contradictory quantities on resolved lines), and the 14 lines in R3's drafts with no unit (10 on ambiguous lines).
- **RC1-813, kept apart.** DG-215 lists "K-cups" beside a coffee-pods line, and DG-268 lists "purple gloves, size S"
  beside small gloves: the generator repeated a product. Neither extra UNKNOWN_UNIT comes from that. DG-215's comes
  from the resolver offering a hot cup for "K-cups"; DG-268's from a paint brush set among the glove candidates. Each
  would occur with the repeated line removed. The unit finding reports them under section 2.5 only.

## 6. Development data

No dev case has a resolved line without a unit, so the missing-unit rules cannot move a dev result. Dev case DG-02 is
AT-07 (UNKNOWN_UNIT on an ambiguous line) and stays as it is under the recommended set. No dev case writes a quantity
that fails to parse on an unresolved line.

## 7. Where the change lands

- `harbor/resolution.py` (`resolve_unit`): pack count, quantity first and on unresolved lines, both blockers;
  `RESOLVER_VERSION` `resolve-0.4`.
- `harbor/validation.py`: one `line.quantity` check per resolver code on a line (fields quantity and unit), the stock
  floor;
  `RULESET_VERSION` `validate-1.8`.
- `harbor/identity.py`: unchanged (`terms-4`). Identity compares the resolver's `order_qty`; the rule is unchanged.
- Tests: the ten named cases verbatim from R3's drafts, AT-07 unchanged, synthetic negatives for the pack count.
- `scripts/replay_rc1_812.py` writing `docs/rc1-812-replay.md`; Gate 0 section 2 and its change log; web fixtures
  regenerate on the ruleset bump (`gen_web_fixtures`).
- Revisions already written keep their resolution (ADR 0014); only the next revision on a case picks up the rule.
