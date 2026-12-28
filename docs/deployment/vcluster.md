# vCluster evaluation environments (RC1-880)

How to provision, inspect and remove the Phase 2 evaluation environments: each environment is a virtual
cluster (vCluster, [ADR 0050](../adr/0050-vcluster-environment-architecture.md)) on the existing host
cluster, running the unchanged Phase 1 charts through the unchanged
[deploy.sh](../../scripts/k8s/deploy.sh) procedures. The [operator handbook](kubernetes.md) still governs
everything inside an environment; this page only adds the virtual-cluster layer around it.

Versions (pinned in `scripts/k8s/vcluster.sh` and `config/vcluster/*.yaml`; bump deliberately, with ADR 0050):
vCluster chart **0.38.1** (`https://charts.loft.sh`), control plane image `ghcr.io/loft-sh/vcluster-oss`,
virtual Kubernetes `ghcr.io/loft-sh/kubernetes:v1.36.8`, vendor usage telemetry off. Host: the Phase 1 pins
(kind v0.33.0, node v1.37.0, Helm v4.3.3). The host runs one minor ahead of the vendor's tested host matrix
(v1.34-v1.36); the live provisioning and acceptance runs are the working evidence, and the recorded fallback
is a tested-row kind node image, never an application change.

## Environments

| Environment | Host namespace | Virtual API (local) | App origin | Public S3 endpoint |
|---|---|---|---|---|
| `eval-a` | `vcluster-eval-a` | `https://localhost:58440` | `http://localhost:8090` | `http://localhost:58443` |
| `eval-b` | `vcluster-eval-b` | `https://localhost:58540` | `http://localhost:8091` | `http://localhost:58543` |

Inside **both** environments the application namespace is `orders` and the releases are `demo`/`erp`/`orders`
with the same Secret names as every Phase 1 environment. The names can collide-free repeat because each
environment has its own API server - that is the Phase 2 boundary
([architecture.md](architecture.md)).

## Provisioning

```sh
scripts/k8s/vcluster.sh provision --context kind-oid --env eval-a
scripts/k8s/vcluster.sh provision --context kind-oid --env eval-b
```

`provision` runs, in order: `preflight` (tools, context, values, app images on the node), `images`
(pre-seed the two pinned control plane images onto the kind node via host Docker - the node's own registry
access has proven flaky where the host's is fine; plain `kind load docker-image` fails under Docker's
containerd image store, so the script does a single-platform `docker save` + `kind load image-archive`),
`create` (Helm install of the pinned vCluster chart, wait for Ready and for the generated kubeconfig
Secret `vc-<env>`), `kubeconfig` (write `.vcluster/<env>.kubeconfig`, mode 0600, gitignored), `secrets`
(create the application Secrets **inside** the virtual cluster if missing; generated values go only to
kubectl; reruns keep existing Secrets and verify the ERP token pair still agrees), and `app` (the full
`deploy.sh install` fresh-install path against the virtual cluster: deps, bucket+CORS, erp, app, bind,
enable-workers, smoke).

Reruns are safe: every step is idempotent (`helm upgrade --install`, kept Secrets, deploy.sh's documented
rerun behavior - the dataset identity survives, workers are never scaled down by a rerun).

Access for people: `export KUBECONFIG=.vcluster/eval-a.kubeconfig` plus
`kubectl --context kind-oid -n vcluster-eval-a port-forward svc/eval-a 58440:443` held in another shell -
or interactively, `vcluster connect eval-a -n vcluster-eval-a` (CLI 0.38.1; convenience only, nothing in
the scripts depends on it). The application UI is the environment's origin through `deploy.sh`-style
port-forwards, exactly as in the handbook.

## Where things actually run

Workload Pods are synced to the host namespace and run on the host node with rewritten names
(`demo-harbor-db-0-x-orders-x-eval-a`); the host kubelet pulls the images, so `kind load docker-image
order-intake-desk:ci --name oid` serves every environment. PVCs sync to the host and land on kind's
default local-path storage class. Each environment runs its own CoreDNS. No ingress exists or is synced.

**Capacity note (measured):** one kind node hosting several full environments runs out of schedulable
memory before anything else - the symptom is a Pending Pod with `Insufficient memory` and, under pressure,
a restarting vCluster control plane. Remove environments you are not using (the recorder and CI-B
namespaces are recreated by their tooling on demand) before provisioning new ones.

## Measured (2026-12-23, both environments on the one-node kind host)

| What | Measured |
|---|---|
| Fresh environment, end to end (`provision` on a clean `eval-b`: chart install + control plane ready 244 s, then kubeconfig, Secrets, full `deploy.sh install` with bind and smoke) | **303 s** |
| Idempotent `app` rerun on a provisioned environment | 24 s |
| Phase 1 acceptance scenarios run against each environment (install pipeline end to end + document access, 3 scenarios; suite record shows the **virtual** Kubernetes v1.36.8) | 3 passed in each, 12-20 s |
| `cleanup` of eval-b then fresh reprovision, with eval-a's workflow and dataset identity verified unchanged after | pass |

Failures found while provisioning, and what each changed: the kind node could not pull from ghcr.io
(flaky local registry egress) - the `images` pre-seed step exists because of it; `kind load docker-image`
failed under Docker's containerd image store - the step uses a single-platform save instead; a killed
`deploy.sh` left a `pending-install` Helm release inside the environment - documented above with its
remedy; and the node ran out of schedulable memory with six environments resident - the capacity note
above.

## Status and diagnosis

```sh
scripts/k8s/vcluster.sh status --context kind-oid --env eval-a
```

shows the host release, the control plane Pod, and the application releases and Pods inside the
environment. For anything deeper, run the handbook's `diagnose.sh` against the virtual cluster
(`KUBECONFIG=.vcluster/eval-a.kubeconfig scripts/k8s/diagnose.sh report --context eval-a --namespace orders`);
host-side, `kubectl -n vcluster-eval-a get pods` shows the synced reality.

A killed `deploy.sh` can leave a Helm release inside the environment in `pending-install`; clear it with
`helm -n orders uninstall <release>` through the environment's kubeconfig and rerun
`vcluster.sh app` (every step is rerunnable).

## Cleanup

```sh
scripts/k8s/vcluster.sh cleanup --context kind-oid --env eval-a
```

removes **that environment only**: the vCluster release, the host namespace `vcluster-eval-a`, and the
local kubeconfig file. This permanently deletes the environment's control plane state and every synced
PVC - both Postgres databases and the object store volume of that environment. It never touches another
environment, and the other environment's workflow keeps running through it (verified in RC1-881).
