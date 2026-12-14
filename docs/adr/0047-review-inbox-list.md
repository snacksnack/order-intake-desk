# 47. The review inbox list

Status: Accepted (RC1-818, 2026-12-14). Reid chose the scope: the inbox list only, split from RC1-756, built before
the RC1-757 case study. The design below is the implementer's, open to review on the PR.

## Context
The landing page offered only "Open a case by ID", so a reviewer needed a link for every case. PRD 6.1 asks for a
filterable inbox. RC1-756 bundles that inbox with clarifications, a waiting state, rejection from the list and
keyboard-only review. Only the list is built here; the rest stays in RC1-756.

## Decision
1. **One read endpoint, `GET /api/cases`,** scoped like every other read (a case in another scope is not listed),
   open to any signed-in role. No new write paths: every action stays on the case screen.
2. **Columns:** case ID, customer (name, or Unresolved), PO as written (or Missing), received time, age, state,
   blocker count, last activity. Before extraction a case has no revision, and the screen says "Not extracted yet"
   rather than Unresolved or Missing. There is no reviewer column: assignment does not exist (RC1-756).
3. **The blocker count is the case screen's own:** the blocking exceptions of the current revision's latest
   validation report, plus `harbor.identity.blockers` once an identity row exists, which is exactly what `get_case`
   shows. Reusing the identity function costs a few queries per row (at most 100 rows a page), and that cost is
   accepted over a second, cheaper definition that could drift from the screen.
4. **Business age is time since receipt,** and the default order is oldest first: the case that has waited longest
   comes first. The PRD does not define business hours, so none are assumed. "Newest first" is the other order.
5. **Keyset paging on (received_at, id),** with an opaque, versioned cursor; limit 1..100, default 50. Pages never
   skip or repeat a case when new cases arrive.
6. **Search** matches a case ID prefix (4 or more hex characters) or part of the PO as written, case-insensitively,
   with `%` and `_` taken literally. **Filters:** one state, and "include retired datasets".
7. **Retired datasets are hidden by default.** A reset retires an epoch's cases from approval but keeps them readable
   (ADR 0031); listing them by default would bury the cases a reviewer can act on. Shown on request, labeled with the
   epoch's status.
8. **Last activity** is the latest of: receipt, a status change, a revision, a validation report.

## Consequences
- NF-02 (inbox p95 < 500 ms for 10 reviewers and 1,000 cases) now has an endpoint but is **still not measured**. The
  per-row identity read (decision 3) is the first suspect if it misses.
- AT-33 stays partial: keyboard-only review and live announcements are RC1-756.
- ADR 0046 limitation 5 narrows: there is now an inbox list, but still no clarification workflow or keyboard-only
  review. The case study states it that way.
- Tests: `tests/integration/test_inbox.py` (blocker count equals the screen's, search, state filter, keyset pages in
  both orders, retired epochs, scope, refusals and sign-in) and `web/src/inbox/Inbox.test.tsx`.
