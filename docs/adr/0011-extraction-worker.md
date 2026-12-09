# 11. Extraction worker: fenced claims, reserved spend, resumable holds

Status: Accepted (RC1-742, 2026-12-08; PR #6, merged 0193cfd).

## Context
A queued case (ADR 0010) must become a draft whose facts trace to the original, or a typed hold, without ever
exceeding its case budget (ADR 0009) and without losing work when a worker or the provider fails.

## Decision
1. **Claim** with `FOR UPDATE SKIP LOCKED`, a 300 s lease and a fencing token. An expired lease is reclaimed with a
   new token; the old worker is refused at its next spend reservation and at its result write. A job claimed three
   times without an outcome is held as WORKER_LOST.
2. **Parse once.** The parsed document is stored with its parser version and input hash. Resumes reuse it, so the
   model sees exactly what it saw before.
3. **Reserve, then settle.** Before a paid call, its worst case is inserted into `model_calls` under a lock on the
   case, only if the case's spend plus that worst case fits the case cap. After the call the row is settled once
   with the actual cost. Unsettled reservations count at their worst case, so a crash can only overstate spend. A
   timeout or dropped connection is charged at its worst case, since it may have been billed. Spend rows are
   settled once and never changed (trigger).
4. **One outcome transaction.** Draft, technical hold, over budget or refused is written with model, effort,
   prompt, schema, parser and budget versions, input hash, usable draft, raw output and exceptions, together with
   the job and case state.
5. **Holds.** Provider errors, malformed output after retries and lost workers are technical holds, resumable up to
   three times through `POST /api/cases/{id}/resume`; a resume continues the same run on the same budget.
   Over-budget and refused go to a person (`needs_manual`).
6. **No SDK retries.** Every request sent is one the guard priced and recorded.
7. **Isolation.** No tools, one case's document per call. Instruction-like text becomes a DOCUMENT_INSTRUCTION
   exception.

Tests (`tests/integration/test_worker.py`) SIGKILL a worker process between reserving and settling, and before the
outcome commits; in both, spend is never understated and a reclaiming worker completes the case with one result.

## Consequences
- A provider outage holds cases until someone resumes them. Automatic resume with backoff can come later if holds
  prove routine.
- Resume is open to any authenticated user until roles land with Okta (RC1-747).
- Runs for new evidence or clarifications (`max_runs_per_case`) arrive with the stories that create them.
