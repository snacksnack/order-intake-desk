# 16. Live ERP facts and revalidation

Status: Accepted (RC1-759, 2026-12-09; PR #17 merged bb1dd07).

## Context
ADR 0015 put prices and stock behind `FactsSource` and shipped only `SnapshotFacts`, which is never fresh. Every report
the worker wrote was VALIDATION_STALE, so nothing could be approved. RC1-759 adds live facts from the ERP, a way to
refresh them on the same revision, and 744's part of AT-25: a price or stock change made in the ERP after review is
picked up and blocks. The design was agreed on RC1-759 on 2026-12-09.

What the code showed before building: the sandbox's `change_price` and `change_stock` faults fire only inside order
creation, never on a read, and neither bumps a version. `/v1/prices/{customer}` and `/v1/inventory` carry the dataset,
`catalog_version`, `price_version` and the ERP's own `as_of` (whole seconds). Harbor had no ERP settings, and the
worker silently fell back to snapshot facts.

## Decision
1. **`ErpFacts`** (`harbor/erp_facts.py`): two reads per validation, the customer's prices and the inventory (filtered
   to the order's SKUs), through the existing adapter. No product reads: the catalog version is the drift signal.
   - *Versions.* `price_list` and `catalog` are compared with the revision's reference by the existing
     `facts.versions` check. Inventory has no version: live stock is the thing being checked.
   - *A changed price is a fact, not a new price list.* A live price or stock change bumps no version, so it shows as
     PRICE_MISMATCH or INSUFFICIENT_STOCK, not VALIDATION_STALE. The contract (v1.1) now says that any catalog change
     bumps `catalog_version`.
   - *One dataset.* Both reads must name the same dataset; a reset between them leaves no facts. The dataset is kept
     in the facts metadata so the submission (RC1-748) can name the dataset that was validated.
2. **observed_at is Harbor's clock when the first read was sent.** That overstates the age slightly, which is the
   safe direction, and it is the clock `validated_at` and the approval window use. The ERP's `as_of` is recorded with
   its skew from Harbor's send/receive window (one second of slack for whole-second stamps). Skew over 60 s is logged.
   It never blocks, because no decision reads the ERP's clock.
3. **Failures stay unknown.** Timeouts, connection loss, 5xx and 429 are retried 3 times (0.5, 1, 2 s; `Retry-After`
   capped at 5 s; 5 s read timeout), inside the 60 s lease. 4xx and malformed bodies are not retried. A read that
   still fails supplies no facts and an error: its checks are unknown, `facts.versions` is unknown (a failed read
   cannot vouch for its version), and the report is `complete = false` and never approvable. When nothing was
   observed, `observed_at` is null and the freshness check is unknown. A failed fetch is not retried as a job: the
   reviewer sees the incomplete report at once, and revalidate is the recovery. The ruleset stays `validate-1.0`:
   no rule changed, and the new outcomes arise only from inputs snapshot facts never produce.
4. **Revalidate** (`POST /api/cases/{id}/revalidate {revision}`): a new capability `case.revalidate` for reviewers and
   approvers (approvers are the ones racing the 300 s window; it changes no draft). It queues a validate job and
   returns 202; a job already pending for that revision is returned instead; a revision that is not current is 409
   STALE_REVISION. Queued, not synchronous, so the worker stays the only writer of reports, under its fencing token.
5. **Migration 0006.** One *pending* validate job per revision (`state IN ('queued','running')`) replaces one per
   revision. `jobs.requested_by` records who asked. `facts_observed_at` is nullable, with a check that a report with
   no observation is never approvable.
6. **Fail closed.** `HARBOR_ERP_URL` and `HARBOR_ERP_TOKEN` are required: the worker refuses to start without them,
   without a network call at startup. `work_one` takes facts as a required argument; tests pass `SnapshotFacts`
   explicitly, and nothing falls back to it.
7. **Fact changes in the sandbox.** `POST /admin/facts` changes a price or a stock level at once, behind the same gate
   as the faults (admin token, faults enabled), and logs a `set_price` or `set_stock` event with before and after.
   Tests use it as a black box, and the demo (RC1-750, RC1-757) can use it where a database write is not possible.

## Measured, no model spend
- `tests/test_erp_facts.py` (mock ERP): fresh facts on a clean order are approvable; a changed price and lower stock
  block as PRICE_MISMATCH and INSUFFICIENT_STOCK with versions passing; transient failures are retried with the
  backoff above; an ERP that stays down (503 or timeout) gives every price, stock and facts check unknown, an
  incomplete report and only VALIDATION_STALE; one failed read leaves the other's facts but the report incomplete;
  401 is not retried; a reset between reads leaves no facts; a missing version is an error; a different price list
  is stale; ten minutes of ERP clock skew is recorded and does not block; with a fake clock, facts 300 s old pass
  and 301 s old are stale.
- `tests/integration/test_erp_facts.py` (Harbor + sandbox ERP + Postgres): the worker's report on live facts is
  approvable; AT-25 for price and for stock: change in the ERP, revalidate, the new report blocks and the first is
  untouched; an unreachable ERP writes an incomplete report with a null observation time; one pending job per
  revision; a stale revision is refused; a viewer cannot revalidate; fact changes are admin-only and logged.
- `tests/test_validation.py`, the canonical measurement (372/372, 21/21, 36/36), is unchanged and green.

## Consequences
- A report can now be approvable. RC1-747 still has to enforce the approval predicate, including
  `facts_observed_at` within 300 s, so an approver revalidates shortly before approving.
- The full AT-25 needs the submission (RC1-748): the ERP's own check at create time still refuses a price that
  changed after approval (already covered by the `change_price` fault tests).
- Revalidation writes a report each time. Reports are small and immutable; one pending job per revision bounds the
  rate. If this becomes noisy, rate limiting belongs in the endpoint, not in deleting reports.
- An ERP without dataset or version fields cannot produce a complete report. A real connector must state them or
  get its own design review, as for the order capabilities (ADR 0012).
