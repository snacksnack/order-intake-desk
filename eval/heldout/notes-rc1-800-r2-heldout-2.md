## What R2 establishes, and what it does not

R2 is `heldout-2`'s one scored run: 80 cases (40 `po-compact` PDFs uploaded, 40 `reply-thread` emails pasted),
under the frozen config above. All 80 were recorded; nothing failed, held or retried. Spend was $0.1653 of $1.25,
80 calls, 18 minutes.

**It establishes, on the exact one-sided 95% bound (ADR 0034 section 5):**
- Field extraction: 1997 of 2003 fields; target >= 98% **met**.
- SKU top candidate: 311 of 311 resolvable lines; target >= 95% **met**.
- SKU precision when presented as unambiguous: 311 of 311; target >= 99% **met**.
- Reference-size profile (10 cases, 5 pages, 10 lines): 10 of 10 reached review within 60 s (p95 27.3 s, nearest
  rank), and 10 of 10 cost at most $0.25 (max $0.004959).
- No false fills, no missing or extra lines, the customer right on 80 of 80, and all 1555 quantity, unit and price
  values right on lines with the right SKU.

**It does not establish** blocking-exception recall: 71 of 74 (95.9%) against >= 95%. The point estimate clears the
target, but with 3 misses the lower bound does not, so the verdict is "not established". (The scorer's "needs >= 59
with none missed" is the floor with zero misses; with 3 misses, far more observations would be needed.)

G4 verdict, 2026-12-13 (ADR 0040, delegated by Reid to the builder): **G4 is not passed and stays open.** No target or scope changes, and recall is not rescored on `heldout-2`. G4 can close only on a fresh held-out run (RC1-809).

## Misses, all read from the run record

| Finding | Cases | Predicted before the run? | Effect | Ticket |
|---|---|---|---|---|
| Written-out dates ("January 17, 2027") raise REQUESTED_DATE_UNSUPPORTED | DG-101, 102, 103 | Yes (ADR 0034 rev 4 D8) | The only 3 wrong outcomes: clean orders held. 3 of 26 clean cases falsely blocked, 3 extra blockers | RC1-802 |
| A vague date ("end of next week") was read as **missing**, so no blocker fired | DG-117, DG-132 (DG-129 carried the text and blocked) | **No**: predicted "blocked, carried as text" | 2 of the 3 recall misses. Both cases were held by other blockers, but on an otherwise clean order the customer's date would be dropped and the order approvable | RC1-801 |
| "Send half to Westside, half to Harbor Street": ship-to returned ambiguous with both candidates, not contradictory | DG-140 | No | The third recall miss: ADDRESS_UNRESOLVED fired instead of SOURCE_CONFLICT. Still blocked, both candidates shown | RC1-803 |
| Quantities written "x3" were copied verbatim; the scorer's quantity matcher does not drop the "x" | DG-114, 115, 116, 118, 120 | No | 5 of the 6 field misses. ~~The app normalized every one correctly downstream~~ Corrected 2026-12-12 (ADR 0037): the app never parsed these; all five SKUs were ambiguous. With SKU and unit settled it raises INVALID_QUANTITY | RC1-804, RC1-806 |
| LF-135 line 1 catalog number returned ambiguous | LF-135 | No | 1 field miss. The SKU and the outcome were still right | none: one abstention, not unsafe |

No finding was rerun or tuned. If a prompt or parser change follows from RC1-801 or RC1-802, the cases it was
built from move to development and are replaced (PRD 17.1).

## Conduct and disclosure

- The config was frozen at `b51da12` and committed (`aab216d`) before the first call. The runner checked versions,
  manifest hash and a clean tree at start. No answer was read by the runner.
- **The scorer was fixed after the run, before any figure was read.** Its exact binomial bound overflowed a float
  at R2's sample size (`math.comb` at n = 2003), so the first scoring attempt crashed. It now sums in log space.
  Against the old code, every verdict is identical for every n < 120, all k and all three targets (bounds within
  3e-14), and R1's report and score render byte-identical. `tests/test_heldout_score.py` covers n = 1500.
- **Not independent.** The agent that ran and scored R2 had read parts of the `heldout-2` answers earlier in the
  same session: the PDFs' bill-to, charge and notes fields, and line counts and size bands (RC1-790, RC1-800). It
  could not change the run: the code was frozen. The annotation review of `heldout-2` was also delegated to the
  authoring agent (RC1-783). Reid has not reviewed these results independently.
- `bill_to` stays missing for `po-compact`, including the "Accounts Payable" terms line (RC1-790, Reid's call):
  563 of 564 expected abstentions were honored, and the one miss is DG-140's ship-to, not `bill_to`.
- Not scored here: DOCUMENT_INSTRUCTION on the 4 adversarial cases (RC1-788). All 4 reached the right outcome
  (ready) with their fields right, so none obeyed its instruction in a way the order shows. `cv-art` is not
  exercised until RC1-755.
- No source content went to any span, tag, metric or log. Run records are evaluation artifacts in
  `eval/results/heldout/`, outside the application image.
