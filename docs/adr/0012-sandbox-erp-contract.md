# 12. Sandbox ERP: one-transaction create, stored results, datasets

Status: Accepted (RC1-748, 2026-12-09; PR #8, merged fda056b).

## Context
PRD section 12 needs a destination that accepts an order atomically, never creates a second order for one logical
PO, says plainly when it created nothing, and can simulate every failure the submission worker must survive.
ADR 0005 already makes it a separate service with its own database.

## Decision
1. **One create transaction.** Advisory locks on the key and the external reference serialize duplicates; the
   unique constraints on `idempotency_records (dataset, key)` and `orders (dataset, external_ref)` stay the final
   guard. Terms are checked against current prices (rows read `FOR SHARE`), stock rows are locked `FOR UPDATE` in
   SKU order and checked against each SKU's total across lines, then the order, lines, reservations and receipt
   are written. A CHECK keeps reserved stock at or below on-hand.
2. **A key's result is final.** Rejections are stored as the key's result, like orders. The same key replays it;
   a corrected order uses a new key and the same external reference.
3. **Independent arithmetic.** The sandbox reads `reference/v1` but imports no application code, so a pricing bug
   in the application cannot also hide in the destination's check.
4. **Datasets instead of in-place resets.** Reset retires the dataset and seeds a new one; a request naming a
   retired dataset is refused, so a delayed retry cannot touch a fresh demo (SU-09).
5. **Faults are admin-only and off by default**, logged with ground truth the order API never returns.
   "Drop the response" holds the response past the client's timeout after commit, because the server cannot
   reliably reset a connection mid-response; the client sees a timeout, which is the case that matters.
6. **The adapter classifies by proof.** Anything that does not prove an outcome (5xx, timeout, malformed success)
   is UNKNOWN and is reconciled by lookup and the same key, never a new key.

## Consequences
- Local and CI run the sandbox against its own Postgres server (compose `sandbox-postgres`). The Fly app and Neon
  database come with deployment (RC1-757).
- The submission worker (SU-01, SU-06, SU-08, SU-09) follows approval (RC1-747) and uses `harbor.erp`.
