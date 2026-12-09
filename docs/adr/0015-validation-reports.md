# 15. Commercial validation and immutable validation reports

Status: Accepted (RC1-744, 2026-12-09; PR #15 merged cb49de1).

## Context
RC1-743 turns a draft into an immutable revision with a resolved customer, products and normalized quantities.
Before anyone can approve it, PRD 3.1, 9, 13 and SU-04 require a versioned report on that exact revision: prices
checked against the customer's authoritative price, the document's own arithmetic, unsupported charges, delivery
facts, and stock, with pass, fail or unknown on every check, where unknown is not pass (AT-10 to AT-13).

The design was agreed on RC1-744 on 2026-12-09. Stock and customer prices are facts, not rules. The reference
snapshot in `reference/v1` is static, so a five-minute freshness limit always fails against it. Live ERP reads were
split into RC1-759. The freshness limit is enforced at approval (RC1-747).

## Decision
1. **A pure validator** (`harbor/validation.py`, ruleset `validate-1.0`). It takes a revision payload, the
   reference set the revision was resolved with (rules), a `Facts` object (prices and available stock, stamped
   `observed_at`) and the validation time. Each check records rule ID, outcome, severity, exception code,
   observed and expected values, evidence and scope.
   - *Unknown is not pass.* A blocking check that did not pass makes the report not approvable. A check that
     cannot run because an earlier one failed (no price without a product) is unknown with `blocked_by`, and
     raises no exception of its own, because the earlier one already did.
   - *Pricing* (Gate 0 section 2). The order always carries the authoritative price, labeled `quoted`, `derived`
     (no quote: a pass plus a visible warning) or `authoritative` (after a PRICE_MISMATCH). The line amount is
     `round_half_up(price x base_qty / price_unit_size)` and the subtotal is the sum of rounded lines.
   - *Quote basis.* A quote is read per order unit, unless the line's stated amount only reconciles per the
     product's price unit, or (with no amount) only that reading equals the customer's price. The reading used is
     recorded in the check. "2 pens at $9.60 = $1.60" is $9.60 per box, not a mismatch.
   - *Document arithmetic* reuses `harbor.money.check_document_arithmetic`, with each line's quote basis supplying
     the unit sizes. A stated subtotal that cannot be verified is unknown.
   - *Charges.* A nonzero charge, a discount or a non-USD currency is UNSUPPORTED_TERMS. Zero charges pass and
     are kept as evidence. An unreadable amount is unknown.
   - *Stock* sums base units per SKU across repeated lines, and every source line stays distinct (AT-13).
   - *Header.* Customer, PO present, ship-to resolved to one of the customer's addresses (ADDRESS_UNRESOLVED),
     requested date ISO or absent. A past date is a warning, not a block. A contradictory field is SOURCE_CONFLICT.
     PO collisions stay with RC1-745.
   - *Facts.* VALIDATION_STALE when facts are older than the profile limit (300 s) at validation time, when their
     price or inventory version differs from the revision's reference, or when a needed fact is missing.
2. **Facts behind an interface.** `SnapshotFacts` reads the reference snapshot and stamps it with the snapshot's
   own `as_of`. It never presents it as fresh, so with the real clock every report on it is VALIDATION_STALE and
   nothing is approvable until RC1-759 adds `ErpFacts`. Offline measurement pins the clock to the snapshot.
3. **Immutable reports** (migration 0005). `validation_reports` links to one revision through a composite foreign
   key `(case_id, revision_id)`, so a report cannot point at another case's revision. It stores the ruleset and
   reference versions, the facts metadata, `facts_observed_at`, `complete`, `approvable`, the full report and
   its SHA-256. `validation_exceptions` are rows of the report that raised them. Their `exception_key` is a hash
   of code, rule and scope, so the same blocker keys the same across runs. Triggers refuse UPDATE and DELETE.
   A refresh writes a new report on the same revision and never touches the draft. The resolution and reopen
   history of exceptions is RC1-746's, appended elsewhere.
4. **One validate job per revision** on the existing jobs table (ADR 0004). Migration 0005 adds `revision_id` and
   replaces `UNIQUE (case_id, kind)` with partial unique indexes: one extract job per case, one validate job per
   revision. `create_first` and `select` enqueue it in the transaction that writes the revision. The worker takes
   an extraction first, else a validation. Facts are read outside any transaction. The report, its exceptions and
   the job's completion commit together under the job's fencing token.
5. **Resolver `resolve-0.2`.** Measuring validation showed that the law firm's ship-to never resolved: 743
   matched only ship-to codes and labels, and its measurement did not score addresses. An address now also
   matches when its street line and postal code both appear in the ship-to text, within an already-identified
   customer. Revisions already written keep `resolve-0.1`.
6. **Measured, no model spend.** `scripts/measure_validation.py` replays the 36 frozen dev extractions (Haiku 5.5,
   effort medium) through resolve and validate, with snapshot facts and the clock pinned. Against
   `eval/canonical`: 372 of 372 line values (unit price, price unit, line amount, price source) on correctly
   resolved lines, 108 of 108 header values (subtotal, ship-to, requested date), 21 of 21 expected exceptions with
   0 extra, and 36 of 36 approvable outcomes. `tests/test_validation.py` pins this. The corpus has no
   TOTAL_MISMATCH, INSUFFICIENT_STOCK, duplicate-SKU or stale case, so unit fixtures cover those. The frozen corpus
   is unchanged.

## Consequences
- Nothing is approvable on snapshot facts. RC1-759 (live ERP facts and a revalidate endpoint) and RC1-747 (the
  approval predicate: current revision, complete and approvable report, ruleset `validate-1.0`,
  `facts_observed_at` within 300 s) are both needed before an approval can succeed.
- Changing a rule changes reports: bump `RULESET_VERSION`. RC1-747 refuses a report under an old ruleset.
- The quote-basis reading is an interpretation the PRD does not spell out. It is recorded on every price check so
  a reviewer can see it. A quote that fits neither reading is a PRICE_MISMATCH, never a silent conversion.
- SOURCE_CONFLICT for a contradictory field is raised here. Conflicts across several documents (RC1-755) and
  amendments (RC1-745) add their own checks.
