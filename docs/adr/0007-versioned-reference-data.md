# 7. Reference data as versioned files with an integrity gate

Status: Proposed (RC1-740, 2026-12-08).

## Context
Both the application and the sandbox ERP need the same catalog, customer directory, prices, packaging and stock.
The database schema arrives in later stories (RC1-741, RC1-748).

## Decision
Reference data lives in `reference/v1/` as YAML. Bulk files (catalog, prices, inventory) are generated
deterministically by `scripts/gen_reference.py`; the customer directory, item maps and rule profile are written by
hand. `harbor.reference.load_reference()` validates every record and refuses a set with dangling references,
unpriced or unstocked active products, conflicting aliases or a stale `MANIFEST.json`. Database seeds load from
these files.

## Consequences
- Every later validation, cost and evaluation result can cite the reference version and file hashes.
- A change is a new version or a regenerated manifest in a reviewed PR, never an edit in a running database.
