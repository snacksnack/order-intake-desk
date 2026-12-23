# Phase 1 acceptance evidence - Kubernetes deployment (RC1-861 / RC1-878)

What was demonstrated, measured and found while taking the Order Intake Desk through Kubernetes (epic RC1-854),
with the failures as well as the successes. Claims here are limited to the recorded scenarios; the last section
says what is deliberately not claimed.

## Identity and versions

| What | Value |
|---|---|
| Repository state | main through PR #119 (`c73042c`); application code unchanged since PR #114 |
| Images | `order-intake-desk:ci`, `sandbox-erp:ci` - both built from the tested commit by the workflow; contents gated by `scripts/check_image.py` (no tests, stubs or fixtures, ADR 0008) |
| Chart | `order-intake-desk-0.1.0` (and `sandbox-erp-0.1.0`, `demo-dependencies-0.1.0`) |
| Kubernetes | v1.37.0 on kind v0.33.0 (pinned node image digest) |
| Tools | Helm v4.3.3, kubectl v1.34.1 (both checksum-pinned in `.github/workflows/kubernetes.yml`) |

## Automated acceptance: 18 scenarios against real Pods

`tests/kubernetes` runs on every push on a throwaway kind cluster with **no paid and no Datadog credentials**;
extraction is stubbed by the external runner, never inside a Pod, and the suite fails if any extraction work
reaches one. Denominators: 18 scenarios, all required (the session fails if any is skipped or none pass).

| File | Scenarios | Proves |
|---|---|---|
| `test_cost_telemetry.py` | 3 | keyless profile records sends `disabled`; render wires Datadog only when enabled; Pod flush refuses without a key |
| `test_document_access.py` | 2 | presigned fetch on the exact public origin, Range, CORS, CSP, tampered-host 403, cross-site write refusal |
| `test_independent_installations.py` | 3 | chart renders are namespace-portable; two installations complete the workflow with disjoint data; operating on A (upgrade, full uninstall/reinstall) never moves B |
| `test_install_pipeline.py` | 1 | a synthetic case end to end through deployed Pods, live-ERP validation, one destination order |
| `test_persistence_outage.py` | 2 | restarting the API and every stateful Pod loses nothing; dependency outages fail readiness with zero API restarts, then full recovery |
| `test_upgrade_lifecycle.py` | 4 | maintenance upgrade carries data; compatible rollback; incompatible rollback refused by name; failed migration leaves the running release serving |
| `test_worker_recovery.py` | 3 | graceful drain finishes in-flight work and claims nothing; abrupt kill after ERP commit recovers by lookup after the real 120s lease, one order; two workers compete without duplication |

Latest full runs: locally `18 passed in 393s`; in CI the kubernetes job (cluster create, image builds, install,
suite) completes in **10-11 minutes** per push.

## Measured times

| What | Measured |
|---|---|
| Fresh install, empty namespace (`deploy.sh install`: deps, bucket+CORS, seed, migrate, bind, workers, smoke) | **32 s** (operator-handbook walkthrough) |
| Worker loss after destination commit → recovered and confirmed | **~130 s** wall, of which 120 s is the deliberate, unshortened submission lease (the runbook forbids editing leases) |
| Graceful worker drain (SIGTERM, in-flight job finished first) | < 30 s |
| Full upgrade lifecycle (maintenance window incl. drain + migrate + verify + resume; rollback; two refusals) | 61 s for all four scenarios |
| Live-model intake (below) | 22.7 s to draft, 24.8 s to destination order |

## Bounded live-model check (manual, separate from CI)

One real intake through the deployed Pods on kind (namespace `demo2`), no stubbing anywhere. The paid key was
rotated in with the handbook's documented Secret-rotation procedure, and rotated out again immediately after.

- PDF intake → the worker Pod extracted with `claude-haiku-5-5` under the ADR 0009 guard ($0.25 reference
  ceiling): **draft in 22.7 s, one model call, $0.00169**.
- Approval against live-ERP facts → destination order `SO-10002`, **one order, one received request**, 24.8 s
  intake-to-order.
- Cost telemetry flowed on-path from the Pod (`DD_ENV=k8s-demo`): the send recorded `sent` without any flush,
  and the metric point is visible in Datadog under `env:k8s-demo` - its own population, grouped cleanly apart
  from the Fly deployment (the RC1-754 over-budget monitor stays scoped to `env:prod`).

## Failures found on the way (and what each changed)

1. **CI runner missing reportlab** (first #114 run): `uv sync` without groups skips the fixtures group the PDF
   builder needs; fixed to `uv sync --locked --all-groups`.
2. **Recovery protocol corrected by the cluster** (#115): the first abrupt-loss test expected a second
   submission attempt after reclaim; the real deployment confirms by *lookup* (same attempt row, no outcome,
   `submission_lookups` FOUND with a higher fencing token). The test now asserts the protocol the system
   actually has.
3. **Stale port-forward tunnel** (#117): a leaked forward on the target port let `deploy.sh` talk through
   another process's listener while its own forward died silently. `deploy.sh` now refuses a busy local port.
4. **Demo dataset stock exhaustion** (during #118): a reused namespace eventually reserves all stock
   (reservations never release; the dataset never resets, ADR 0031) and validation correctly refuses approval -
   it looked like 10 unrelated failures. Documented in the harness with the facts-API remedy; fresh CI clusters
   never see it.
5. **Walkthrough correction** (#119): the local-kind examples pin `image.tag: local`; loading images under
   another tag needs a per-chart override. Recorded in the operator handbook.

## Operator-performed checks

- **Real Okta sign-in through a port-forward** (README "Kubernetes interactive access"): sign-in, `/api/me`
  roles, a write, `POST /auth/logout`, all through the forwarded origin. Manual by design - CI seeds synthetic
  sessions and never signs in interactively. **Done 2026-12-22** (demo2, okta profile on `localhost:8001`):
  mapped roles shown, a case approved through the real session and submitted by the deployed worker, logout
  ended the Harbor session; the Okta org session's silent SSO re-sign-in is expected. The namespace was
  reverted to dev-local and the real secrets rotated out afterward.
- **Recorded demonstration**: the four Kubernetes demos in [docs/demo](../demo/README.md#kubernetes-operator-demos-rc1-878)
  (05 install, 06 review and approval, 07 worker kill and lookup recovery with the lease waited out on camera,
  08 upgrade with the second installation unmoved), each with a transcript carrying the commands run and the
  evidence tables read during the recording, and the identity table on the title card. Made by
  `scripts/demo/record_k8s.py` on fresh `demo-k8s` namespaces; every command shown was run during the take.

## What is claimed, and what is not

**Claimed, for the recorded scenarios only:** one destination order per approved intent - under worker loss,
duplicate delivery, competing workers and upgrade windows - with the evidence rows (intents, attempts, lookups,
fencing tokens) to show for it.

**Not claimed:** exactly-once processing (the guarantee is fenced at-least-once work with verified-once
submission evidence); production high availability (single replicas of the stateful dependencies; one node);
any security boundary from namespaces alone. Two installations are proven independent in **naming and data**;
hostile-tenant isolation - separate control planes, API-server isolation, containment under an adversarial
tenant - is exactly the Phase 2 handoff (vCluster, RC1-855, verification in RC1-881).
