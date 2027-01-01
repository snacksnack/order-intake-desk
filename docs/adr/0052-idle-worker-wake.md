# 52. Let an idle worker stop polling, and wake it from the API

Status: Proposed (RC1-887, 2027-01-01).

## Context

The worker polled Postgres every 2 seconds. Neon suspends a database after 5 minutes without activity, so the deployed
one never suspended: 0.25 CU all day is 6 CU-hours a day, 186 in a 31-day month, against a free allowance of 100.
December's ran out. When it does, Neon suspends the database until the next month.

## Decision

1. **Idle.** After 30 seconds with no job and no signal, the worker stops querying. It polls again on the first of: a
   signal, the next scheduled retry or lease expiry, or 30 minutes.
2. **Signal.** After any write under `/api`, the API sends `POST /wake` to the worker over Fly's private network, in the
   background, with three attempts. It is one middleware, so a new endpoint that queues work is covered without a change.
3. **Only a hint.** The jobs table stays the queue (ADR 0004). The signal carries no data and needs no credential: the
   port has no public service, and the most a caller can cause is one poll.
4. **Opt-in.** Without `HARBOR_WORKER_WAKE_URL` and `HARBOR_WORKER_WAKE_PORT` the worker polls every 2 seconds as
   before. Local, CI and Kubernetes are unchanged.
5. **Fly checks `/healthz`**, not `/readyz`, which queries the database every 30 seconds while the web machine is up.

## Consequences

- If a signal is lost, work can wait up to 30 minutes, past the PRD's five-minute warning for an approved order. This
  needs the worker to be unreachable for all three attempts, or the API to die between the commit and the signal.
- Fly no longer takes the web machine out of service, or fails a deploy, when the database is unreachable. Check
  `/readyz` after a deploy. A failed migration still stops one.
- The safety poll costs at most about 1 CU-hour a day.
- The first request after a quiet period waits for the database to resume.
- With several workers, one signal reaches one of them. Fly runs one.

## Rejected

- **Postgres `LISTEN`:** Neon drops listeners when it suspends.
- **Polling less often:** the gap must exceed 5 minutes to help, and every job would wait for it.
- **Paying for Neon Launch:** about $20 a month, mostly for an idle database.
