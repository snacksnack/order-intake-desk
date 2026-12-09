# 8. Expected answers live outside the application

Status: Accepted (RC1-740, 2026-12-08; Gate 0a, baseline ad9e8da).

## Decision
Canonical expected orders and exception annotations are written by hand in `eval/canonical/` before any document
exists. `scripts/render_fixtures.py` renders only the customer-facing documents into `fixtures/` and writes
dev/held-out manifests in `eval/manifests/` with SHA-256 for every case and artifact. Rendering is byte-for-byte
deterministic and CI fails on any drift.

## Enforcement
Two layers, both in place since RC1-741:

1. **Source guard (now).** `tests/test_boundary.py` scans every Python file outside the excluded folders. It fails
   on imports from `eval`, `scripts` or `tests` and on string literals naming `eval/`, `canonical/` or
   `manifests/`. This is a regression guard against accidental coupling. It is not proof: it cannot see paths
   built at runtime, and it says nothing about what a running process can open.
2. **Packaging requirement (enforced since RC1-741).** Application and worker images and their runtime mounts must
   exclude `eval/` and the answer-bearing generation script `scripts/render_fixtures.py` (which reads `eval/`).
   The image is built from an allow-list (`.dockerignore`, explicit `COPY`), and `scripts/check_image.py`, run in
   CI on every build, lists the image's files and fails on eval/, scripts/, tests/, fixtures/ or a declared
   volume. A deliberately bad image (eval/ copied in) fails the check. The evaluation runner, outside the application, is the only
   process that reads `eval/`; it passes the application fixture documents only.

## Consequences
- With both layers in place, the application has no route to the answers: no source refers to them and the
  image does not contain them. Deployment config (RC1-757) must not mount the repository into the container;
  the image declares no volumes, and the check enforces that.
- The held-out split stays clean: held-out layouts and alias families are checked absent from development cases.
