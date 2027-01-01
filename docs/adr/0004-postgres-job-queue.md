# 4. Job queue in the application database

Status: Accepted (Reid, 2026-12-08, RC1-738 decision log).

## Decision
A jobs table in the application's Postgres database, claimed with `FOR UPDATE SKIP LOCKED`, with a lease expiry,
a fencing token and an attempt count. No Celery, SQS or Redis.

## Reason
Approval and its submission job must commit in one transaction (PRD SU-01). Only a queue in the same database
gives that without an outbox relay.

## Consequences
- Call it atomic only once a failure-injection test kills the process between commit and claim (RC1-747).
- Workers poll as well as listen, so a missed wakeup cannot strand an approved order. (How they listen: ADR 0052.)
