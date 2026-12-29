# vCluster environment independence: evidence and limits (RC1-881, RC1-885)

What was verified on 2026-12-28 against the two evaluation environments of
[vcluster.md](vcluster.md) (vCluster OSS 0.38.1, virtual Kubernetes v1.36.8, on the Phase 1 kind host,
node v1.37.0), what the numbers were, and - the part that matters when reading any of it - which claims
these environments can honestly make and which they cannot.

## The distinction this page exists to keep

**Independent control planes are proven. Hostile-tenant isolation is not claimed.** Each environment has
its own API server, authenticator, DNS, admission and storage horizon - every test below. But both
environments' Pods run on the shared host node under one kubelet (the vCluster OSS shared-nodes model;
the vendor is explicit that this is not a security boundary), and the host CNI (kindnet) enforces no
NetworkPolicy, so nothing here stops a deliberately hostile workload at L3. The recorded reachability
test keeps that limit visible instead of letting it hide behind the control-plane results. ADR 0050
carries the model decision; a NetworkPolicy-enforcing CNI or dedicated nodes are the upgrade paths if a
real tenancy claim is ever needed.

## Phase 1 acceptance inside the virtual clusters

| What | Result |
|---|---|
| Full Phase 1 kubernetes suite (18 scenarios) inside eval-a | **18 passed, 412 s**; suite record: kubernetes v1.36.8 (the virtual API) |
| Acceptance scenarios (install pipeline + document access) inside eval-b | **3 passed, 16 s**; same virtual-version record |

The suite record shows the VIRTUAL Kubernetes version (v1.36.8), proving which API served the run. Two
harness adaptations were needed and are themselves part of the evidence (both documented where read):
data-plane forwards must bypass the virtual-API tunnel (`K8S_SYNCED_FORWARDS`; a kubectl tunnel dies on
its first broken stream, measured repeatedly before the background proxy + synced-Service route), and the
operator tooling the tests drive must keep the environment's overlay (`K8S_EXTRA_APP_VALUES`; found live
when an upgrade test stripped eval-a's origin and every later request failed the app's Origin check -
the right failure, loudly, from the Phase 1 CROSS_SITE check).

## Control-plane boundaries (tests/vcluster/test_control_plane_boundaries.py)

| Check | Result |
|---|---|
| Each environment's API sees no host-only namespace; the sibling's existence does not resolve (NotFound) | pass |
| A ServiceAccount token minted in eval-a: known identity at home, 401 at eval-b's API and at the host's | pass |
| A ClusterRole created in eval-a exists there and never on the host or in eval-b | pass |
| Application Pods mount no token for ANY control plane (automountServiceAccountToken false, Phase 1) | pass |

## Data-plane boundaries and limits (tests/vcluster/test_data_plane_boundaries.py)

| Check | Result |
|---|---|
| The same service name (erp-sandbox-erp.orders) answers with a different, own service in each environment | pass |
| RECORDED LIMIT: a Pod in eval-a CAN open TCP to eval-b's database (shared node, no NetworkPolicy) | confirmed open |
| ...and eval-b's Postgres refuses eval-a's credentials on that same socket (generated per environment) | pass (Pod-to-Pod; a port-forward cannot test this - it arrives as trusted loopback in the Pod) |
| PVCs sync only to their own host namespace (plus the control plane's own claim); sets disjoint, Bound | pass |
| A ResourceQuota written in eval-a is enforced by eval-a's admission and exists nowhere else | pass |

## Lifecycle independence (tests/vcluster/test_lifecycle_independence.py)

eval-a is destroyed (control plane and all storage) and reprovisioned from scratch while eval-b runs a
complete intake-to-submitted workflow; eval-b's dataset identity and ledger are unchanged after, and
eval-a returns as a genuinely fresh environment (new dataset identity).

| Measure | Result |
|---|---|
| eval-b workflow, quiet host (baseline) | 9.3 s (first measured run: 7.2 s) |
| eval-b workflow DURING eval-a's reprovisioning (contention) | 9.1 s (first measured run: 9.1 s) - no measurable contention on this host |
| eval-a destroy + fresh reprovision, end to end (images already seeded on the node) | ~80 s inside the suite run; a cold first provision measured 303 s (RC1-880) |

Found live by this test and fixed in it: the vCluster CLI names a background proxy container after the
CURRENT kubeconfig context, so a proxy restored under one context name survived a removal that guessed
another - and the stale proxy held eval-a's API port, which `vcluster.sh provision` then rightly refused.
The test now removes proxies by name prefix. The refusal itself is Phase 1's busy-port stance doing its
job at the environment level.

## Telemetry separation (RC1-885)

Setup per [vcluster.md](vcluster.md): per-environment `datadog-credentials` Secret and `DD_ENV`
(`eval-a`/`eval-b`), agentless (ADR 0033), key ownership per ADR 0050.

| Check | Result |
|---|---|
| Cost metric points under env:eval-a and env:eval-b are disjoint populations | pass: `sum:order_intake.intake.cost_usd{*} by {env}` over the session shows env:eval-a (17 points, $0.0399) and env:eval-b (6 points, $0.0128), nothing double-tagged |
| Operating (destroying, reprovisioning) eval-a attributed nothing to env:eval-b | pass: eval-b's points over the churn window are exactly its own workflows' |
| RC1-754 over-budget monitor | scoped deliberately: its query pins `env:prod`, so evaluation environments cannot trip it; no datadog/ change needed |
| Datadog cost added by per-environment telemetry | none beyond existing volume: same agentless metrics/spans, only the `env` tag value differs (no Agent, no new billable hosts, ADR 0033) |

Operational notes: the runner's stubbed extractions record their sends as pending (the runner holds no
key), so the points reach Datadog through the RC1-884 in-Pod flush; the flushes also reported failed rows
(6 in eval-a, 3 in eval-b), all from provisioning day five days earlier - Datadog's metrics intake rejects
points that old (HTTP 400), checked against the rows' timestamps. Failed rows never block later sends
(RC1-884 runbook). A reprovisioned environment comes back without telemetry until
the operator re-applies the overlay (vcluster.md): no key material lives in provisioning.

## Test configuration

The exact commands, variables and ports are in [vcluster.md](vcluster.md) (Verification section); the
environments' contracts are config/vcluster/*.yaml. Suites are gated (HARBOR_KUBERNETES / HARBOR_VCLUSTER)
and fail rather than skip when the target is missing.
