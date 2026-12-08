# 1. Stack and hosting

Status: Accepted (Reid, 2026-12-08, RC1-738 decision log).

## Context
The PRD (section 14) recommends one repository with a React/TypeScript review client, a Python API and worker, a
Postgres system of record, object storage for originals, and a separate sandbox ERP.

## Decision
React/TypeScript (Vite) for the review desk; Python, FastAPI and Pydantic for the API and a durable worker from the
same codebase; Postgres on Neon; hosted on Fly.io. Claude API for extraction and bounded ranking. Datadog LLM
Observability and the existing agent-evals harness for traces, cost and evaluation, behind interfaces so the app
runs without them (local structured logs and evaluation artifacts).

## Consequences
- Deterministic domain logic (`harbor/`) runs without a web server, database or model provider.
- Fly + Neon matches the earlier FDE builds, so deploy and reset patterns carry over.
