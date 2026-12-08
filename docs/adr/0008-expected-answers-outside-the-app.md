# 8. Expected answers live outside the application

Status: Accepted (RC1-740, 2026-12-08; Gate 0a, baseline ad9e8da).

## Decision
Canonical expected orders and exception annotations are written by hand in `eval/canonical/` before any document
exists. `scripts/render_fixtures.py` renders only the customer-facing documents into `fixtures/` and writes
dev/held-out manifests in `eval/manifests/` with SHA-256 for every case and artifact. Rendering is byte-for-byte
deterministic and CI fails on any drift.

## Enforcement
Two layers, and only the first exists today:

1. **Source guard (now).** `tests/test_boundary.py` scans every Python file outside the excluded folders. It fails
   on imports from `eval`, `scripts` or `tests` and on string literals naming `eval/`, `canonical/` or
   `manifests/`. This is a regression guard against accidental coupling. It is not proof: it cannot see paths
   built at runtime, and it says nothing about what a running process can open.
2. **Packaging requirement (when images arrive).** Application and worker images and their runtime mounts must
   exclude `eval/` and the answer-bearing generation script `scripts/render_fixtures.py` (which reads `eval/`).
   The story that first builds an application or worker image adds a check that inspects the built image and
   fails if either is present (tracked on RC1-741). The evaluation runner, outside the application, is the only
   process that reads `eval/`; it passes the application fixture documents only.

## Consequences
- Scoring can trust that the application had no route to the answer once both layers are in place. Until then,
  the claim is limited to "no application source refers to the answers".
- The held-out split stays clean: held-out layouts and alias families are checked absent from development cases.
