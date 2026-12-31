# vCluster Platform: self-service evaluation environments (RC1-882)

How to run the Phase 2 evaluation environments through vCluster Platform instead of the CLI: the
unchanged Phase 1 charts wrapped as platform **Apps**, composed by a **virtual cluster template**, so an
environment is one create call (or one UI form) instead of a scripted sequence. The decisions - free-tier
licensing, what the platform owns versus what `deploy.sh` owns, and why the standalone path stays -
are [ADR 0051](../adr/0051-vcluster-platform-free-tier.md). The standalone path
([vcluster.md](vcluster.md)) remains the base: eval-a/eval-b stay CLI-provisioned and are **not**
imported into the platform, so the two provisioning paths never share a writer.

Versions (pinned in `scripts/k8s/platform.sh` and `config/vcluster/platform*`): platform chart
**5.0.1** (`https://charts.loft.sh`, release name `loft`, namespace `vcluster-platform`), CLI 0.38.1,
virtual clusters at chart 0.38.1 with the platform's default distro image and virtual Kubernetes
v1.36.8, vcluster telemetry off. The OSS control-plane image pin in ADR 0050 governs the standalone
path only.

**License.** The platform runs under the vendor's free tier ("vCluster Free": no payment method,
unlimited virtual clusters up to the published resource caps, one platform instance). It runs in online
license mode: the platform Pod fetches its license from `admin.loft.sh` and sends usage snapshots - the
first component in this repo with standing vendor egress, accepted and recorded in ADR 0051. A fresh
install is **unactivated** and blocks virtual-cluster create/update/delete with
`request is blocked because license limits are exceeded`; the License object
(`GET /apis/management.loft.sh/v1/licenses/license` through the management kubeconfig) names the real
reason (`Instance not activated`). Activation is a one-time operator step in the UI (sign in at the
vendor portal from the activation banner); there is no CLI for it.

## Installing the platform

```sh
vcluster platform start --context kind-oid --namespace vcluster-platform --version 5.0.1 \
  --no-tunnel --email admin@example.com --local-port 59000 \
  --values config/vcluster/platform-values.yaml
```

`--no-tunnel` keeps the instance off the vendor's `loft.host` DNS: the UI and API exist only on the
forwarded local port. With no tunnel the CLI does not set the required `config.loftHost`, and the Pod
crash-loops without it - that is what `config/vcluster/platform-values.yaml` fixes (and on a rerun the
CLI has been seen not to pass `--values` through; apply the file with
`helm upgrade loft loft/vcluster-platform -n vcluster-platform --reuse-values -f ...` if the deploy
shows the loftHost error again). The admin identity is deliberately generic (`admin@example.com`); the
initial password is the `vcluster-platform` namespace UID
(`kubectl get ns vcluster-platform -o jsonpath='{.metadata.uid}'`). It is stored plainly in the Helm
values on a localhost-only instance - a known gap, recorded in ADR 0051 with the chart's
`admin.passwordSecretRef` as the production remedy. The `vcluster platform start` process holds the
port-forward; keep it running (rerunning it later just reconnects).

## What the platform serves

| Piece | Name | Source |
|---|---|---|
| Chart repository (in-cluster) | `oid-charts` (`http://oid-charts.vcluster-platform.svc:8080`) | [chart-repo.yaml](../../config/vcluster/platform/chart-repo.yaml); charts packaged from the working tree by `platform.sh charts` |
| Credentials App | `oid-env-secrets` | [apps.yaml](../../config/vcluster/platform/apps.yaml) |
| Dependency / ERP / application Apps | `oid-demo-dependencies`, `oid-sandbox-erp`, `oid-order-intake-desk` | [apps.yaml](../../config/vcluster/platform/apps.yaml) |
| Virtual cluster template | `oid-eval-env` | [template.yaml](../../config/vcluster/platform/template.yaml) |

The three chart Apps install the **unchanged** Phase 1 charts from the in-cluster repository (nothing is
published outside the cluster) with the same release names as every other environment (`demo`, `erp`,
`orders`), because the charts' Service DNS names (`demo-harbor-db`, `erp-sandbox-erp`, ...) are wired
into the values. `oid-env-secrets` replaces `vcluster.sh secrets`: a manifests-only App whose template
generates the five application Secrets as one coherent set on first install, **re-emits the existing
values unchanged on every later render** (it looks the Secrets up at render time), and refuses - with a
message naming the namespace and which Secrets exist - to proceed over a partial set or a broken ERP
token pair rather than generate a half-matching one. It does not emit the namespace: the platform
installs every App with `--create-namespace`, and a manifest Namespace races that and fails
("already exists" - found live, fixed, and kept as a comment in the template).

Template parameters (the UI form and `--set-parameters`): `envName` (required, DNS-label pattern),
`publicPort` (default 8092), `s3PublicPort` (default 58643), `workerReplicas` (default 1, 0-2). Workers
start at 1 and idle until a dataset is bound - nothing is claimable before `bind`, so there is no
scale-up step and the platform stays the release's only Helm writer (`deploy.sh enable-workers` is
**never** run against a platform-owned release; ADR 0051).

## Provisioning an environment

```sh
scripts/k8s/platform.sh provision --context kind-oid --env eval-c
```

runs `create` (template instantiation in project `default`; the platform deploys the four Apps in
order) and `bootstrap` (wait for the application rollout, write `.vcluster/eval-c.kubeconfig` and the
`.vcluster/eval-c-app.yaml` overlay, then the unchanged `deploy.sh bucket` / `bind` / `smoke`). First
run the one-time setup: `platform.sh preflight`, `charts` (package + serve the working tree's charts),
`apply` (create/update the Apps and template). All subcommands are rerunnable; `charts` is how a chart
change reaches the platform (bump, repackage, reapply).

Day-1 operations stay the operator's, exactly as on every other path: the platform converges the Helm
releases, `deploy.sh` performs bucket CORS, dataset bind and smoke through the environment's
kubeconfig. The kubeconfig from `vcluster platform connect ... --print` routes through the platform's
own proxy on `localhost:59000` - no per-environment background proxy, one more thing the platform path
does not need.

Access for people: the platform UI at `https://localhost:59000` (self-signed certificate) shows every
platform environment, its Apps and their status; the application UI is the environment's origin through
`deploy.sh`-style port-forwards, as in the [operator handbook](kubernetes.md).

## Reconciliation and data

The platform re-renders and upgrades an environment's App releases when the App or the instance
changes (`kubectl annotate virtualclusterinstance <env> -n p-default <key>=<value> --overwrite` through
the management kubeconfig forces a pass). Verified live on eval-c (2026-12-30): after a secrets-App
spec change forced a re-render and upgrade (release revision 1 → 2), all five Secret contents hashed
identical, a marker row written to the Harbor database beforehand survived, zero Pod restarts, and
`deploy.sh smoke` passed with the **same dataset identity** bound. Generated credential values exist
only inside the environment's Secrets - never in the App, the template, platform values, or any file in
this repository.

## When a dependency fails

The instance's conditions name the failing release and the real error - read them before anything else:

```sh
vcluster platform connect management --print > "$KC"
kubectl --kubeconfig "$KC" get virtualclusterinstance eval-c -n p-default \
  -o jsonpath='{range .status.conditions[*]}{.type}{"\t"}{.status}{"\t"}{.message}{"\n"}{end}'
```

`VirtualClusterAppsAndObjectsSynced: False` carries the exact Helm error (release, chart, message); the
same error appears in the platform Pod's log (`kubectl -n vcluster-platform logs deploy/loft`). The
platform keeps retrying on its own: in the live incident above (the namespace race), fixing the App and
re-running `platform.sh apply` was the only intervention - the blocked ERP seed job, a Helm release
stuck `pending-upgrade`, and the application install all recovered on the platform's retries, with the
condition reporting the current failing step the whole way. For anything inside the environment,
`platform.sh status --env eval-c` and the handbook's `diagnose.sh` apply unchanged.

## Verification

The Phase 1 acceptance suite runs against a platform environment with the same two vCluster adaptations
as the standalone path (synced data-plane forwards, the environment's overlay on every deploy.sh the
tests run) - only the names differ: the platform's host namespace is `loft-default-v-<env>` and the
context is the platform-proxied one:

```sh
HARBOR_KUBERNETES=1 KUBECONFIG=".vcluster/eval-c.kubeconfig:$HOME/.kube/config" \
K8S_CONTEXT=vcluster-platform-vcluster_eval-c_default K8S_NAMESPACE=orders \
K8S_PUBLIC_ORIGIN=http://localhost:8092 K8S_S3_PORT=58643 \
K8S_SYNCED_FORWARDS=kind-oid:loft-default-v-eval-c:eval-c \
K8S_EXTRA_APP_VALUES=.vcluster/eval-c-app.yaml \
uv run pytest tests/kubernetes -q
```

## Measured (2026-12-30, eval-c on the one-node kind host)

| What | Measured |
|---|---|
| Fresh environment, end to end (`provision` on a clean eval-c: template create, virtual cluster Ready, four Apps converged, bucket, bind, smoke; images already on the node) | **55 s** (standalone path: 303 s) |
| Template create alone to virtual cluster Ready | 36 s |
| Secrets-App re-render (forced reconcile) against live data | Secrets byte-identical, marker row intact, 0 Pod restarts, same dataset bound |
| Phase 1 acceptance suite against a freshly provisioned platform environment (suite record shows the virtual Kubernetes v1.36.8) | **18 passed** in 484 s |

Capacity is the standalone page's note, unchanged: environments fit in host memory or they do not
(~1.4 Gi of requests each; the platform itself requests 1 Gi more than the standalone path needed).
Idle standalone environments can be scaled to zero to make room - that is how eval-c fit next to
eval-a/eval-b on this host. The acceptance suite needs real slack beyond the resident environments
(its second-installation scenario adds another ~1.3 Gi and its outage scenarios need Pods to
reschedule): at 99% requested memory the suite fails exactly as the standalone page's capacity note
predicts (Pending Pods, rollouts timing out), with no application error anywhere.

## Cleanup

```sh
scripts/k8s/platform.sh cleanup --context kind-oid --env eval-c
```

deletes **that platform environment only** (the virtual cluster instance and, with it, every synced
resource and PVC: both databases and the object store of that environment are gone permanently) plus
the local kubeconfig and overlay files. eval-a/eval-b are not platform objects and cannot be touched by
it. Removing the platform itself is `helm -n vcluster-platform uninstall loft` after the last platform
environment is deleted - never while one exists, or the instances lose their manager.
