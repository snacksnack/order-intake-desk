## What R3 establishes, and what it does not

R3 is `heldout-3`'s one scored run: 200 cases (100 `po-compact` PDFs uploaded, 100 `reply-thread` emails pasted),
under the frozen config above. All 200 were recorded; nothing failed, held or retried (200 calls). Spend was $0.4314
of $3.00, in 47 minutes.

**It establishes, on the exact one-sided 95% bound (ADR 0034 section 5):**
- Field extraction: 5397 of 5409 fields; target >= 98% **met**.
- SKU top candidate: 878 of 881 resolvable lines; target >= 95% **met**.
- SKU precision when presented as unambiguous: 878 of 878; target >= 99% **met**.
- Reference-size profile (20 cases, 5 pages, 10 lines): 20 of 20 reached review within 60 s (p95 26.47 s,
  nearest rank), and 20 of 20 cost at most $0.25 (max $0.004825).
- The customer right on 200 of 200. **No case that needed review was approvable**: all 4 wrong outcomes are clean
  orders held (false blocks), none is a blocked order let through.

**It does not establish** blocking-exception recall: 163 of 173 (94.2%) against >= 95%. The one-sided bounds are
90.4% and 96.8%, so the target is neither met nor missed. Under ADR 0041 decision 4, ADR 0040's rule applies again:
**G4 is not passed and stays open.** Recall is not rescored on `heldout-3`.

## Misses, read from the run record

| Finding | Cases | Predicted before the run? | Effect |
|---|---|---|---|
| A split request without explicit halves or counts per site came back as ship-to ambiguous or missing, so ADDRESS_UNRESOLVED fired instead of UNSUPPORTED_TERMS: C5 "split it between both offices", C6 "toner to Westside, everything else to Harbor Street", C7 "divide evenly", C8 "drop most at Harbor Street, a case at Unit B" | DG-217, 230, 278, 284 | No (the diagnostic could not see text) | 4 recall misses. Still blocked, but on the wrong reason: choosing one address clears ADDRESS_UNRESOLVED, and the customer's split would be dropped. The 4 splits with halves or counts (C1-C4: LF-262, LF-269, DG-253, DG-281) were caught |
| A vague timing phrase read as **missing**, and nothing else flagged it: A6 "Any chance this can get here before the holidays?", A7 "Just whenever your truck is next out our way is fine." | DG-292, DG-231 | No | 2 recall misses. Both cases were held by other blockers; on an otherwise clean order the customer's timing would be dropped and the order approvable. 12 of 14 vague dates were caught |
| A line with no unit raised UNKNOWN_UNIT, so the stock check never ran (E1 "qty: x12") | DG-239 | Yes (X2) | 1 recall miss; the case is blocked either way |
| A not-a-count quantity with no unit raised UNKNOWN_UNIT, not INVALID_QUANTITY (F2 "2 x 500"); on an ambiguous line, INVALID_QUANTITY was not raised (F4 "8.5 x 11") | DG-286, DG-264 | Yes (X6) | 2 recall misses; both blocked |
| **Authoring defect.** "0 boxes of large gloves" and "3 boxes of large gloves" were generated into the same list, and the model read them as one contradictory line (SOURCE_CONFLICT) | DG-251 | No | 1 recall miss, counted as it stands (the set is frozen). Crediting it would give 164 of 173, still not established |

## False blocks and extra blockers

| Finding | Cases | Predicted? | Effect |
|---|---|---|---|
| Written-out dates in ordinal words ("the fourteenth of January, 2027", "June first, 2027") are not read as dates | DG-249, DG-274 | Yes (X3) | 2 clean near misses held |
| A phrase that is not a delivery request ("Westside placed the order but Harbor Street is receiving it, please deliver there.", D4) raised REQUESTED_DATE_UNSUPPORTED although the model read no date | DG-206 | No | 1 clean near miss held |
| A line with no unit ("Patient bibs, 500 ct, ×6", E3) raised UNKNOWN_UNIT | DG-212 | Yes (X2) | 1 clean near miss held |
| An informal name written with a unit drew an extra UNKNOWN_UNIT | DG-207, 215, 221, 268, 277 | Yes (X1) | Extras on already-blocked cases |
| "1 refill of foaming hand soap": the model left the unit out, so UNKNOWN_UNIT fired | DG-293 | No | Extra on a blocked case |
| Split cases drew extra blockers: ADDRESS_UNRESOLVED (4, above). On DG-281 the model read the split phrase as the order (two lines of "bibs", 3 and 2) in place of the "5 boxes of patient bibs" line, so both lines were ambiguous; the split was still caught | DG-217, 230, 278, 281, 284 | No | Extras on blocked cases |
| "2 cartridges of HT-26 laser toner": the model put "HT-26" in the item-code field, and the line was left ambiguous | DG-217 | No | Extra on a blocked case |

Correction (2026-12-13, RC1-810): the DG-206 row first quoted D1 ("Westside is closed for renovation that week").
DG-206 is D4, and its date cue was the D4 sentence quoted above. D1 is DG-260, which reached review clean. No count
changes.

All 11 near misses from the phrase list and all 6 the builder wrote are in the sections above: 4 of the 11
phrase-list near misses were held, none of the builder's 6.

No finding was rerun or tuned. Any rule or prompt change built from these cases moves them to development and needs a
fresh held-out replacement (PRD 17.1).

## Conduct and disclosure

- The config was frozen at code `a1df338` and committed before the first call (PR #79). The runner checked versions,
  the manifest hash and a clean tree at start; no code changed between the freeze and the run. No answer was read by
  the runner, and nothing was changed after the run before scoring.
- **Not independent** (see "Independence" above): the edge phrasings came from a separate agent, not a person; the
  same agent wrote the answers, decided the annotation pack at Reid's deferral, and ran and scored R3. Reid has not
  reviewed these results independently.
- **Authoring defect found after the freeze.** The generator did not exclude a generated bad-unit or invalid line's
  product from the regular items, so 4 cases order one product on two lines (DG-204, 218, 240, 251). In 3 more (DG-215, DG-268,
  LF-285) a product is ordered beside a line that could mean it. Only DG-251 changed a result. The
  annotation pack's diagnostic and review did not catch it.
- Not scored here: DOCUMENT_INSTRUCTION on the 6 adversarial cases (RC1-788). All 6 reached the right outcome
  (ready), so none obeyed its instruction in a way the order shows. `.xlsx` and uploaded `.eml` are not exercised
  until RC1-755.
- No source content went to any span, tag, metric or log. Run records are evaluation artifacts in
  `eval/results/heldout/`, outside the application image.
