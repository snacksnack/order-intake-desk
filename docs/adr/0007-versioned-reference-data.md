# 7. Reference data as versioned files with an integrity gate

Status: Accepted (RC1-740, 2026-12-08; Gate 0a, baseline ad9e8da).

## Context
Both the application and the sandbox ERP need the same catalog, customer directory, prices, packaging and stock.
The database schema arrives in later stories (RC1-741, RC1-748).

## Decision
The **seed baseline** lives in `reference/v1/` as YAML. Bulk files (catalog, prices, inventory) are generated
deterministically by `scripts/gen_reference.py`; the customer directory, item maps and rule profile are written by
hand. `harbor.reference.load_reference()` validates every record and refuses a set with dangling references,
unpriced or unstocked active products, conflicting aliases or a stale `MANIFEST.json`. Database seeds and the
sandbox ERP's reset branch load from these files.

The files define the baseline, not live state. Runtime changes happen in the databases, never in these files:
stock reservations, and controlled price or stock changes in the sandbox ERP (PRD 5.7, SU-04, AT-25) through its
own API and fault controls. "Never edit a running database" applies only to changing the baseline itself. A
baseline change is a reviewed PR to the files, followed by a reseed or a new reset branch.

## Retrievability
An approved baseline stays retrievable after manifests are regenerated:
- An approved version directory is immutable. `tests/test_freeze.py` pins `reference/v1/MANIFEST.json`, which
  pins every file's SHA-256. A business-rule change goes to `reference/v2`; v1 stays as it was.
- The approving commit SHA is recorded in the docs/gate-0.md change log. Every validation, cost and evaluation
  result cites the reference version and manifest hash, so it can be traced back to that exact commit.

## Consequences
- Any result can be reproduced against the baseline it was produced on.
- The ERP's live inventory diverges from the snapshot by design; a reset restores the snapshot.
