# 8. Expected answers live outside the application

Status: Proposed (RC1-740, 2026-12-08).

## Decision
Canonical expected orders and exception annotations are written by hand in `eval/canonical/` before any document
exists. `scripts/render_fixtures.py` renders only the customer-facing documents into `fixtures/` and freezes
dev/held-out manifests in `eval/manifests/` with SHA-256 for every case and artifact. Application packages may read
`fixtures/` but never `eval/`, enforced by `tests/test_boundary.py`. Rendering is byte-for-byte deterministic and CI
fails on any drift.

## Consequences
- Scoring can trust that the application did not see the answer.
- The held-out split stays clean: held-out layouts and alias families are checked absent from development cases.
