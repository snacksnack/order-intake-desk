# 5. Sandbox ERP as its own service and database

Status: Accepted (Reid, 2026-12-08, RC1-738 decision log).

## Decision
The sandbox ERP is a separate FastAPI service on its own Fly app with its own Neon database. Uniqueness on the
idempotency key and on the external order reference are database constraints, with lookup by either. Reset
restores a seeded Neon branch. Fault injection (commit then drop the response, delay, 5xx, throttle) sits behind an
admin-only control that is off by default.

## Consequences
- Network loss and remote-commit faults are real, so recovery is tested against destination truth.
- The sandbox reads the same versioned reference data (`reference/v1/`) as the application.
