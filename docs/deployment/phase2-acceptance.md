# Phase 2 acceptance evidence - vCluster evaluation environments (RC1-855 / RC1-883)

What Phase 2 set out to prove, what was measured proving it, and where each claim's evidence lives.
Phase 1 ([phase1-acceptance.md](phase1-acceptance.md)) delivered the charts, the operator procedures and
18 acceptance scenarios against one installation; Phase 2 put that unchanged installation into virtual
clusters - several at once, independently provisioned, verified and destroyed - and then made
provisioning self-service through vCluster Platform. Everything here ran on the one-node kind host;
every number is from a live run, dated.

## Identity and versions

| Layer | Version |
|---|---|
| vCluster chart (both paths) | 0.38.1 (`https://charts.loft.sh`) |
| Control plane image, standalone path | `ghcr.io/loft-sh/vcluster-oss` (ADR 0050; chart default is `-pro`) |
| Control plane, platform path | platform default distro at chart 0.38.1 (ADR 0051) |
| Virtual Kubernetes | v1.36.8 (`ghcr.io/loft-sh/kubernetes`) |
| vCluster Platform | chart 5.0.1, free tier, online license mode |
| vcluster CLI | 0.38.1 |
| Host | kind v0.33.0, node v1.37.0, Helm v4.3.3 (Phase 1 pins) |
| Application | the unchanged Phase 1 charts (`order-intake-desk`, `sandbox-erp`, `demo-dependencies` 0.1.0) |

Vendor telemetry is off in every virtual cluster. The platform Pod is the one component with standing
vendor egress (license fetch + usage to `admin.loft.sh`) - accepted and recorded in ADR 0051.

## The environments

| Environment | Provisioned by | App origin | Public S3 | Dataset identity |
|---|---|---|---|---|
| eval-a | `vcluster.sh` (CLI path) | localhost:8090 | localhost:58443 | own |
| eval-b | `vcluster.sh` (CLI path) | localhost:8091 | localhost:58543 | own |
| eval-c | platform template `oid-eval-env` | localhost:8092 | localhost:58643 | own |

Same charts, same release names (`demo`/`erp`/`orders`), same Secret names, same namespace (`orders`) in
every environment - colliding on nothing, because each has its own API server. That is the Phase 2
boundary, stated precisely in [vcluster-evidence.md](vcluster-evidence.md): independent control planes
and disjoint data, **not** hostile-tenant isolation (kindnet enforces no NetworkPolicy; shared nodes).

## Acceptance results (all live, all recorded in the PRs that merged them)

| Claim | Evidence | Result |
|---|---|---|
| The unchanged Phase 1 suite passes inside a virtual cluster | tests/kubernetes vs eval-a, 12-28 (#125) | **18/18**, 412 s, suite record shows virtual v1.36.8 |
| The same suite passes inside a **platform-provisioned** environment | tests/kubernetes vs fresh eval-c, 12-30 (#126) | **18/18**, 484 s |
| Control-plane and data-plane boundaries, lifecycle independence | tests/vcluster (gate `HARBOR_VCLUSTER=1`), 12-28 | **9/9**; destroy-and-reprovision A while B serves: B 9.1 s during vs 9.3 s baseline |
| Telemetry separates per environment | Datadog, `DD_ENV` eval-a/eval-b, 12-28 | disjoint populations; RC1-754 monitor pinned `env:prod`, eval envs cannot trip it |
| Platform reconciliation preserves data | forced re-render on live eval-c, 12-30 | Secrets byte-identical (rev 1→2), marker row intact, 0 Pod restarts, same dataset bound |
| A failed dependency gives actionable status | live incident on eval-c, 12-30 | `VirtualClusterAppsAndObjectsSynced: False` named the failing release and Helm error; platform retries recovered everything after the one-line template fix |

## Measured times and costs

| What | Measured |
|---|---|
| Fresh environment, CLI path (`vcluster.sh provision`, cold) | 303 s (control plane 244 s) |
| Reprovision, warm images | ~80 s |
| Fresh environment, **platform path** (`platform.sh provision`: create, 4 Apps, bucket, bind, smoke) | **55 s** (12-30); 77 s on camera in demo 12 |
| Phase 1 suite inside an environment | 412-484 s |
| Boundary/lifecycle suite (tests/vcluster) | 9/9, minutes (includes a real reprovision) |
| Datadog cost telemetry measured per environment (12-28) | eval-a 17 points / $0.0399; eval-b 6 points / $0.0128 |
| Recurring cost of the whole exercise | $0: kind is local, the platform tier is free, CI adds no committers, no model key exists in any environment |

## The Platform App / template outcome (RC1-882): demonstrated, not deferred

The license gate was passed on the free tier (one-time instance activation; an unactivated instance
blocks virtual-cluster create - diagnosis and step in
[vcluster-platform.md](vcluster-platform.md)). The charts are wrapped as four platform Apps behind the
`oid-eval-env` template; eval-c above is the standing proof, and the 55 s fresh-provision and 18/18
suite rows are its measurements. The deferral path written into the ticket was not needed.

## Failures found on the way (and what each changed)

Phase 2's standalone-path findings (image pre-seeding, the background proxy, synced forwards, port
hygiene, memory ceiling) are recorded in [vcluster.md](vcluster.md) and
[vcluster-evidence.md](vcluster-evidence.md). The platform path added three:

- **An App that emits the application Namespace fails its own install**: the platform installs every
  App with `--create-namespace`, and Helm will not adopt the object the App then tries to create. Found
  on eval-c's first provision; the secrets App no longer emits the Namespace (comment in
  `config/vcluster/platform/apps.yaml`, ADR 0051).
- **At 99% requested node memory the acceptance suite fails as a pure capacity cascade** (Pending
  database Pod, worker 0/1, rollouts timing out; no application error anywhere) - exactly the standalone
  page's capacity note. Scaling idle environments' workloads to zero is the standing remedy.
- **A reused environment fails the suite on its own leftovers** (queued extract jobs, submit backlog
  from an aborted run). The suite's own header says it: fresh environment per run. The 18/18 platform
  row above is from a freshly provisioned eval-c.

## Runbook map (where each operator topic is authoritative)

| Topic | Page |
|---|---|
| Provisioning (CLI path) | [vcluster.md](vcluster.md) |
| Provisioning (platform path), activation, Apps/template | [vcluster-platform.md](vcluster-platform.md) |
| Access (kubeconfigs, background proxy vs platform proxy, UI origins) | [vcluster.md](vcluster.md), [vcluster-platform.md](vcluster-platform.md) |
| Upgrades, rollback, maintenance windows | [kubernetes.md](kubernetes.md) (unchanged inside an environment) |
| Diagnostics | `platform.sh status`, `vcluster.sh status`, then [kubernetes.md](kubernetes.md)'s `diagnose.sh` |
| Cleanup and what it destroys | [vcluster.md](vcluster.md), [vcluster-platform.md](vcluster-platform.md) (PVCs and datasets die with an environment) |
| Secret boundaries | generated values live only inside their environment's API server; the operator Secret table is [kubernetes.md](kubernetes.md); per-env Datadog keys are the operator's, never provisioning's ([vcluster.md](vcluster.md)) |
| Persistence | PVCs sync to the host's local-path storage; environment delete is permanent ([vcluster.md](vcluster.md)); in-environment persistence claims are Phase 1's, proven again inside eval-a/eval-c |

## What is claimed, and what is not

Claimed: several complete, independently provisioned and destroyed installations of the unchanged
application on one host; the full Phase 1 acceptance bar inside a virtual cluster on both provisioning
paths; per-environment telemetry; self-service provisioning through a platform template on a free
license, with reconciliation that preserves data and failures that name themselves.

Not claimed: security isolation between environments (no NetworkPolicy enforcement on kindnet, shared
nodes, vendor's own position on shared nodes); production multi-tenancy; anything about clusters larger
than this one-node host. The demo recordings (docs/demo, 09-12) show the claims above being exercised,
not more.
