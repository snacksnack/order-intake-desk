## What R1 establishes, and what it does not

R1 is the 3-case seed set, run once under the frozen config above. Through the application path it produced:
- **one** scored case in the totals (LF-05, a clean PDF in the held-out `po-compact` layout);
- one refusal (SD-05);
- one exposed case on its own row (DG-05).

**It establishes:**
- The runner, frozen config, ledger, scorer and report work end to end on documents the prompt never saw.
- One clean held-out PDF reached review with the customer, all 4 SKUs, all 20 quantity, unit and price values, and
  the outcome correct, at $0.0021, and 12.4 s from intake to the first validation report.
- The spreadsheet path cannot be evaluated today. SD-05 was refused at intake with `UNSUPPORTED_FORMAT`, which is
  counted as a failure, not dropped.

**It does not establish** any PRD 2.1 quality target. Every verdict above is "not established": 31 fields, 4
resolvable lines and 0 expected blockers fall far short of the floors (149, 59, 59 and 299 observations with none
missed). Read every figure as a count.

**Profile limits:**
- The intake-to-review times (12.4 s and 15.6 s) and costs ($0.0021 and $0.0023) are for one-page documents. They do
  not measure the reference-size profile (10 lines, 5 pages; p95 < 60 s and <= $0.25 proposed).
- That profile needs the 10 reference-size cases in `heldout-2` (RC1-783, run R2).

## Findings (follow-up tickets, not reruns)

| Finding | Evidence | Ticket |
|---|---|---|
| **Closed (RC1-790): a gold defect, not a miss.** `bill_to` "missed" on the `po-compact` layout | LF-05 first published as 31 of 32 fields, with `header.bill_to` missing. The layout prints no bill-to block, so "missing" was correct | RC1-790 fixed the gold, not the model: no prompt or parser change, so LF-05 stays held out. See "Rescored" below |
| Pasted email loses the sender, so the dental group's customer stays unresolved | DG-05: customer unresolved (expected CUS-1003). Ship-to and the prices of the resolved SKUs follow from the customer, so they could not be derived. One extra CUSTOMER_UNRESOLVED blocker | RC1-755 (comment): .eml intake with the sender |
| Spreadsheet orders cannot enter the app | SD-05 refused, 415 | RC1-755 |

### Rescored (RC1-790, 2026-12-12)

- **As first published:** 31 of 32 fields; 0 of 0 abstentions. The one "miss" was LF-05 `header.bill_to`, which
  came back missing.
- **Corrected:** 31 of 31 fields; 1 of 1 expected abstention honored (`header.bill_to`). Every other figure is
  unchanged.
- **Why:** `po-compact` never prints a bill-to block. LF-05's PDF contains no "Bill" and no "Accounts Payable".
  `pdf_gold` still expected the bill-to address from the source, so the model's "missing" was right and the gold
  was wrong.
- **How:** `pdf_gold` now decides by layout (ADR 0034 revision 5). `tests/test_bill_to_gold.py` checks the rule
  against every rendered PDF. The report was regenerated from the stored run record
  (`eval/results/heldout/run-rc1-751-r1-seed.json`) by `scripts/heldout_score.py`. R1 was not rerun and no model
  was called.
- The verdict is still "not established": 31 fields are far below the floor of 149.

DG-05's "6 of 10" quantity, unit and price values is the customer finding seen downstream. Prices need a resolved
customer (`header.customer` blocks `line.price`). It is not a pricing defect. The two SKUs were right, and so was the
one expected blocker (SOURCE_CONFLICT).

## Exposure

- DG-05 is reported apart from the totals (ADR 0034 Q2). Its reply-thread `.eml` has been the fixture of
  `tests/test_parsing.py::test_eml_headers_and_body_offsets` since `7dd4481` (2026-12-08). RC1-754's P1 sent it to
  the model once on 2026-12-12, before this run.
- R1 is its second model call; this one is scored.
- No answer was read before scoring. No prompt, threshold or code changed between the frozen config
  (`faa91315`) and the run.

## Acceptance scenarios and limits

- AT-01..36 owners and results: `docs/acceptance.md`.
- G3 is no longer open on AT-34: RC1-784 owns it (`tests/integration/test_restore_drill.py`), and every
  must-pass scenario with an owner passes. AT-19 is still partial (RC1-785).
- G4 is open until R2 runs on `heldout-2` (RC1-783).
- The audit log is not described as complete; RC1-778 and RC1-779 are outstanding.
- No source content went to any span, tag, metric or log. The run records are evaluation artifacts in
  `eval/results/heldout/`, outside the application image.
