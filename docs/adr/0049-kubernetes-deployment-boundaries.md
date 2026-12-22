# 49. Kubernetes deployment boundaries and toolchain

Status: Accepted (RC1-864, 2026-12-22). Reid deferred the design decisions in the RC1-856 proposal review
("I would defer to you. I just want this to be production worthy."), so this records them as accepted. The epic
(RC1-854) and its stories fix most of the scope; this ADR fixes the boundaries the charts and tests must not cross.

## Context

The application deploys on Fly today (ADR 0046) and keeps running there. RC1-854 adds a second, reproducible
deployment form: Kubernetes via Helm, exercised on kind locally and in CI, reusable unchanged inside a vCluster
in Phase 2 (RC1-855). The move must preserve the properties the epic was built around: one destination order per
approved intent, immutable submission evidence, recovery by lease reclaim, and the $0.25 hard per-case cost cap.

Facts this design rests on, established in RC1-816, RC1-862 and RC1-863:
- Both migration runners hold a session advisory lock across the whole run; a second migrator waits and re-reads.
  Session locks require direct, session-preserving connections (a transaction pooler silently breaks them).
- `/healthz` is dependency-free liveness on both services. `/readyz` is bounded (connect 3 s, statement 2 s,
  object store 2 s with no retries), sanitized to booleans, and includes a schema check.
- A worker's SIGTERM settles the in-flight step and claims nothing afterward. The measured termination budget is
  `SHUTDOWN_GRACE_SECONDS` (420 s), pinned against the real bounds by `tests/test_worker_shutdown.py`.
- Jobs carry no schema version (NF-09): queued-work compatibility is never assumed.

## Decision

### 1. Three release boundaries
Three Helm releases, separately installed, upgraded and removed; no chart depends on another chart's resources:
- **order-intake-desk**: the API and the worker from the one application image (as on Fly). The API serves the UI;
  the worker has no Service. Its pre-install/pre-upgrade Job runs `python -m harbor.db` from the candidate image.
- **sandbox-erp**: its own image (`sandbox.Dockerfile`), its own database, its own migrator and seed Job. It stands
  in for the customer's system, so nothing in the application release may reach into it except over HTTP.
- **demo-dependencies**: Postgres for Harbor, Postgres for the sandbox, and an S3 stand-in (VersityGW), demo-grade
  by declaration. Its PVCs survive application release removal. Production installs replace this release with real
  managed services; nothing in the other two charts may assume it exists.

### 2. The queue stays in the database
The job queue remains Postgres (`FOR UPDATE SKIP LOCKED`, leases, fencing tokens). Kubernetes adds no broker, no
sidecars on the job path, and no operator. The worker scales by replicas only; correctness under two workers is
proven by the existing fencing tests and re-proven in-cluster by RC1-860.

### 3. External services and the secret contract
The charts consume, and never create, the external world: Postgres URLs (the migrator's must be direct and
session-preserving), the object store (bucket, region, endpoint), Okta (issuer, client id, public origin),
the Anthropic API, and Datadog. Telemetry stays agentless and app-emitted per ADR 0033 and RC1-884: no Datadog
Agent, no DaemonSet, no new billable hosts; a distinct `DD_ENV` separates cluster runs from the Fly population.
All credentials arrive as references to pre-existing Secrets (`existingSecret` + key names), owned by the
operator, with separate references for API, worker and migrator. Charts never render secret material, CI gets no
paid-model and no Datadog credentials, and the application Pods mount no Kubernetes API token.

### 4. Lifecycle rules
- Liveness is `/healthz` only. An empty queue or an unreachable ERP must never restart anything; the worker has no
  HTTP server and gets no liveness probe at all in the initial profile — the platform's process restart policy
  covers exits, and restart counts are read from the platform (`kubectl get pods`, Fly checks), not reimplemented.
- Readiness is `/readyz` on both services, bounded and sanitized as above. A database migrated further than the
  build stays ready: that is the rollback window. A build whose own migrations are missing never becomes ready.
- `terminationGracePeriodSeconds` for the worker defaults to `SHUTDOWN_GRACE_SECONDS` (420 s). Fly's cap is 300 s
  (`kill_timeout = "5m"`), so on Fly an abrupt cut inside a second extraction attempt stays possible; lease
  reclaim and the WORKER_LOST hold cover it, as for any abrupt loss. Kubernetes gets the full budget.
- Migration Jobs use completion-waiting hooks, `backoffLimit: 0`, bounded deadlines, retained failure diagnostics.
  A failed migration stops the rollout; the failed file is unapplied and a corrected rerun applies only what is
  pending (RC1-862's battery proves both runners).

### 5. Upgrade policy: maintenance-first
The default release procedure is a maintenance window: pause dispatch through the application, stop API writes,
drain and stop all Harbor workers, migrate, start the new code, verify readiness and dataset identity, resume
dispatch. The destination stays up throughout for reconciliation. A rolling, no-window upgrade is permitted only
with explicit compatibility evidence, both halves:
- **Schema**: old and new code both read the schema that will exist while they overlap — any release at or after
  the last applied migration qualifies; anything older never runs against a newer schema while workers hold jobs.
- **Queued work**: jobs carry no schema version, so the release notes must state why in-flight and queued jobs are
  interpretable by both versions (no changed job kinds, no changed command or payload semantics).
Code rollback obeys the same window: only to a release at or after the last applied migration. Schema rollback
does not exist (forward-only migrations, runbook "Failed deployment").

### 6. Toolchain pin
The CI workflow (RC1-860) pins exact versions and never tracks latest: one kind release, one `kindest/node` image
by tag and digest, one Helm release. Initial selection, confirmed when the workflow first runs and recorded in an
appendix here:
- **Helm 4** (current 4.x at implementation time). Helm 3 reached its final feature release in September 2026 and
  leaves security support in February 2027; starting new charts on it would adopt a dying major. Chart features
  stay within what both majors render, so the choice costs nothing if a consumer still runs Helm 3.
- **kind v0.33 line**, with the `kindest/node` image for the newest Kubernetes minor that is also offered by the
  managed clouds' regular channels at implementation time (n or n-1), so the tested combination resembles a real
  target rather than only the bleeding edge.
- Runtime images are `python:3.12-slim` (+ node:24 build stage) as today, built from the checked-out commit:
  amd64 in CI, arm64 on the development Macs; kind consumes both via `kind load`. Deployed environments reference
  images by immutable digest; local kind uses commit tags. `scripts/check_image.py` keeps gating image contents.

### 7. Namespace-scoped portability (the Phase 2 contract)
Everything is namespace-scoped: release-derived names, release-scoped selectors, Service DNS, configurable
endpoints, storage class, ingress and origins; no fixed namespaces, hostPath, host networking, node pinning,
cloud-specific annotations, CRDs, cluster roles or bundled controllers. Application Pods need no host-cluster API
access. That is exactly the surface a vCluster virtualizes, so the same charts and the same acceptance tests must
run unchanged against a virtual-cluster kube-context; RC1-879 decides the vCluster topology, versions and
licensing, and nothing here pre-empts it beyond these prerequisites: a host cluster, a reachable registry, a
storage class, and DNS/ingress the operator owns.

### 8. Out of scope
HPA, service mesh, production database HA, GPU or model hosting, managed-cloud provisioning, and any claim of
exactly-once processing or of namespaces as a security boundary. The recorded result stays what the scenarios
show: one destination order per approved intent, with the case's own verified confirmation.

## Consequences
RC1-858's charts and RC1-859's procedures implement sections 1-5 as written; RC1-860's workflow freezes section 6
and appends the confirmed versions; RC1-855 relies on section 7. Changing any pinned bound (timeouts, grace,
lease) means re-deriving the budget test and this document together.
