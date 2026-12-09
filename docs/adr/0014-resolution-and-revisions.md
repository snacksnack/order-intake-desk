# 14. Customer and product resolution, and immutable draft revisions

Status: Accepted (RC1-743, 2026-12-09; PR #13 merged bb6c14b).

## Context
RC1-742 produces a draft that reports what a document says, with evidence. It does not say who the customer is or
which catalog items are meant. PRD EX-04 to EX-06 and AT-06 to AT-08 require that the customer comes from the
document, not the sender address; that products are found by a fixed lookup order with visible reasons; that
discontinued items are never substituted; that no unit has a universal meaning; that a model can choose only IDs
the catalog supplied; and that a reviewer's choice applies to one case and never becomes an alias. AP-01 requires
every draft change to become a new immutable revision.

Two decisions were agreed on the ticket on 2026-12-09: RC1-743 adds a minimal revisions table, with the resolved
draft as revision 1; and before any model-ranking code, we measure how many dev lines stay ambiguous after
deterministic matching.

## Decision
1. **Deterministic resolution, no model call** (`harbor/resolution.py`, `resolve-0.1`).
   - *Customer:* an account number or a configured name/alias in the document identifies the customer. A sender
     domain only narrows. It resolves a customer only when the document also names that customer's ship-to
     address. Conflicting identifiers, or none, raise CUSTOMER_UNRESOLVED. Customer item codes and customer
     aliases are then unavailable.
   - *Product:* the first lookup that answers wins: exact catalog SKU, the customer's item code (string equality,
     so leading zeros count), the customer's alias, a catalog alias, then a bounded text search over the catalog
     (at most 8 candidates). The text search resolves on its own only when all of the following hold: every word
     matches, exactly one active product matches, the description has at least two content words, no discontinued
     item also matches, and no unrecognized item code was written. Every other result is AMBIGUOUS_PRODUCT, with
     the candidate list and the reason for each candidate.
   - *Discontinued items* are shown with their catalog replacement as AMBIGUOUS_PRODUCT (reason `discontinued`)
     and are never selected or substituted.
   - *Units* mean only what the selected product's packaging says. If the product is unresolved and any
     candidate lacks the written unit, the line raises UNKNOWN_UNIT. A unit is taken from the customer's
     item-code mapping only when the document gives none.
2. **No ranking call for now.** On the 36 frozen extractions from the accepted Gate 0 extractor (Haiku 5.5,
   effort medium, 12 dev cases x 3 repeats; SD-03 is rejected input and has no lines), `scripts/measure_resolution.py`
   scores 99 lines. 93 are correct, 6 stay ambiguous as the canonical answer requires (DG-02 "the usual blue pens",
   SD-04 discontinued), and 0 resolve to a wrong SKU. All 36 customers are correct, and all 9 expected exceptions
   of these codes are raised with none extra. No line is one a ranking call could fix: the two held lines are
   ambiguous by design and need a person. `tests/test_resolution.py` pins this result. The ranking budget entry
   and reserve in `config/model_budget.yaml` stay as they are, so a ranking pass can be added later without
   breaking the cost invariant. The trigger to revisit is RC1-751's held-out evaluation.
3. **Selections are checked, case-scoped and evidenced.** `check_selection` accepts only an active catalog SKU
   from the candidates supplied for that line. It refuses an invented SKU (AT-08), a SKU that was not offered,
   and a discontinued item. A customer selection must name a directory record. Every selection needs a reason
   and evidence. Selections are stored in the revision. Nothing writes reference data, so the next case with the
   same words is still ambiguous.
4. **Immutable revisions** (migration 0004). The worker writes revision 1 (`resolved_draft`) in the same
   transaction as the extraction result. A crash before commit leaves neither, and the crash test checks this.
   `harbor.revisions.select` appends the next revision (`selection`). The caller names the revision it looked at.
   A row lock on the case plus `UNIQUE (case_id, number)` make a stale writer fail with 409 and the current
   number. The payload holds the extraction draft with its evidence pointers, the sender addresses, the
   selections and the resolution. `payload_sha256` is the SHA-256 of its canonical JSON, with no timestamps.
   `rule_versions` records the resolver, every reference version and the extraction schema, prompt and parser.
   `source_set` records the input hash and artifact hashes. A trigger refuses UPDATE and DELETE.
5. **Scope boundaries.** The reviewer-facing correction endpoint and UI belong to RC1-746. RC1-743 provides the
   service function and its checks. Prices, stock and validation reports are RC1-744's. PDF and pasted intake
   carry no sender address, so today customer identity always rests on the document. RC1-755 (.eml) will pass
   the sender to `create_first`.

## Consequences
- With today's PDF/paste intake, the Bright Harbor Dental emails (no account number or name in the body) arrive as
  CUSTOMER_UNRESOLVED until .eml intake supplies the sender. Their SKUs still resolve. This is the conservative
  failure. `measure_resolution.py --no-sender` shows it: 12 extra CUSTOMER_UNRESOLVED and no wrong SKUs.
- Every Bright Harbor alias in v1 is also a unique catalog text match, so the dev data never isolates the alias
  step. A unit test adds a synthetic alias to cover it.
- The precision of the unique text match is measured only on the dev set. Gate 0's resolution target (>= 99%
  precision when presented as unambiguous) is checked on the held-out set in RC1-751. If it misses, the fix is
  stricter auto-resolution, not a ranking call.
- Changing a lookup rule changes resolution output. Bump `RESOLVER_VERSION`. Revisions already written keep the
  version they were resolved under.
