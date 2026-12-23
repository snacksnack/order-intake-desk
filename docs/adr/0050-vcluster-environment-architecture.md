# 50. vCluster evaluation environment architecture and licensing

Status: Accepted (RC1-879, 2026-12-23). Reid delegated the design decisions for this program ("I would defer
to you. I just want this to be production worthy."), so this records them as accepted. Vendor facts below were
revalidated against vcluster.com documentation and the published chart on 2026-12-23, as the story requires;
they are point-in-time and the provisioning story (RC1-880) re-verifies them live.

## Context

Phase 1 (RC1-854, ADR 0049) made the application deployable as three namespace-scoped Helm releases with
external Secret references, configurable endpoints, release-derived names, and no host-cluster API access from
application Pods - the render test in `tests/kubernetes/test_independent_installations.py` enforces exactly the
properties a virtual cluster needs. Phase 1 proved two installations independent in **naming and data** and
deliberately did not claim isolation. Phase 2 (RC1-855) adds separate control planes: two evaluation
environments, each a virtual cluster, running the Phase 1 charts unchanged. This ADR fixes the topology,
versions and licensing posture before anything is provisioned (RC1-880) or verified (RC1-881).

The environments model **trusted** synthetic evaluation tenants. Nothing here claims hostile-tenant isolation;
what a separate control plane does and does not add is exactly what RC1-881 must demonstrate.

## Decision

### 1. Worker-node model: shared nodes, named as such

Open-source vCluster provides one worker-node model and we use it: **shared nodes**. Each environment's control
plane (API server, controller manager, data store) runs as a StatefulSet Pod in its own host namespace; its
workload Pods are synced to that same host namespace with rewritten names
(`<pod>-x-<virtual-namespace>-x-<vcluster>`) and run on the host's nodes. Consequences we accept and record:

- The host kubelet schedules and runs every Pod and pulls every image. Both environments share the single kind
  node's kernel, CPU, memory and container runtime.
- The vendor states shared nodes are **not a security boundary for untrusted tenants**. We repeat that: the
  boundary added by Phase 2 is a separate Kubernetes API surface (own API server, RBAC, CRDs, resource names)
  per environment, not containment of an adversarial workload.
- Required controls on the host, per environment: one host namespace per virtual cluster with a ResourceQuota
  and LimitRange (contention bounds are part of RC1-881's checks), no ingress sync (`sync.toHost.ingresses`
  stays `false`), and no application Secret ever created in the host namespace.
- **Network control limitation, recorded honestly:** kind's default CNI (kindnet) does not enforce
  NetworkPolicy. On this host, policies can be declared but are not enforced; network separation between the
  environments is therefore organizational, not enforced, and we say so wherever independence is claimed. A
  conformant CNI would be required to enforce them; that is out of scope for Phase 2 on kind.
- Private Nodes, Auto Nodes and Standalone - the vendor's dedicated-node models - are not in open source
  (see §3) and are not used.

### 2. Versions and the base install path

| What | Pinned |
|---|---|
| vCluster chart | `vcluster` **0.38.1** from `https://charts.loft.sh` |
| Control plane image | `ghcr.io/loft-sh/vcluster-oss` (the chart defaults to `loft-sh/vcluster-pro`; we pin the pure OSS build explicitly) |
| Virtual Kubernetes | `ghcr.io/loft-sh/kubernetes` **v1.36.8** (chart 0.38.1's default; the k8s distro is the only distro the chart offers) |
| Usage telemetry | `telemetry.enabled: false` (chart default is `true`; the vendor's usage telemetry stays off, consistent with this repo's no-phone-home posture) |
| Host | kind v0.33.0, node image v1.37.0 - the Phase 1 pins, unchanged |
| CLI (interactive only) | vcluster CLI 0.38.1 (Homebrew) |

Why 0.38 and not the 0.37 "LTS": the vendor's LTS dates for v0.37 (EOS 2027-10-15) apply only when paired with
the commercial Platform v4.12. **Standalone v0.37 follows the standard lifecycle and is already past its
end-of-support date (EOS 2026-12-08, EOL 2027-03-08)** - pinning it for a new OSS deployment would adopt a
release in its critical-fixes-only window. v0.38 (released 2026-11-18, EOS 2027-05-18) is the current stable
release, which the vendor recommends for new deployments; its banner calls it "limited availability" for
*existing* Platform-managed fleets, which we are not.

Host-version caveat, recorded: the vendor's tested compatibility matrix covers host Kubernetes v1.34-v1.36
(prerequisite "v1.28+"); our Phase 1 host pin is v1.37.0, one minor newer than the tested diagonal. We keep the
Phase 1 pin rather than fork the toolchain, and RC1-880's provisioning plus RC1-881's acceptance runs are the
evidence that the real pair works; if they fail on version skew, the recorded fallback is a kind node image
from the tested row, not an application change.

**Helm is the base path.** Each environment is `helm upgrade --install <env> vcluster --repo
https://charts.loft.sh --version 0.38.1 -n <host-namespace> -f <env>.yaml` - scriptable, pinnable, no CLI
dependency, same shape as every Phase 1 release. The CLI (`vcluster create/connect`) is kept for interactive
use (and `vcluster connect` for obtaining a kubeconfig), never as the thing automation depends on.

### 3. Licensing posture

- **Open source (what we use): Apache 2.0.** No license, no Platform connection, no external validation;
  operates completely independently. Everything RC1-880 and RC1-881 need is in this tier.
- **Free tier:** requires connecting the cluster to the commercial vCluster Platform for license validation
  (control plane contacts the vendor; an access-key Secret lands in the cluster). It adds embedded etcd,
  Private Nodes, custom resource syncing, sync patches and HostPath Mapper. No credit card, but it is a
  vendor-connected mode, not OSS.
- **Enterprise:** adds sleep mode, external databases, SSO, audit logging, FIPS and air-gapped deployment.
- **RC1-882 (Platform Apps/templates) is license-gated by design.** The available path is the Free tier's
  Platform connection; whether to take it or record a scoped deferral is RC1-882's own decision, made after the
  base deployment works. Nothing in RC1-880/881 may depend on a Platform connection, so that choice stays free.

### 4. Per-environment ownership

Environments are `eval-a` and `eval-b`, in host namespaces `vcluster-eval-a` and `vcluster-eval-b`. Everything
the application touches lives **inside** the virtual cluster, per environment, using the Phase 1 charts and
secret names unchanged:

- Each environment installs its own `demo-dependencies` (two Postgres, VersityGW), `sandbox-erp` and
  `order-intake-desk` releases: separate databases, separate buckets, separate ERP seed datasets.
- Secrets are created inside each virtual cluster by the operator (same generated-per-environment model as the
  Phase 1 CI namespaces: independent credentials, independent session secret, the one shared value per
  environment being its own ERP token pair). The host namespaces hold only the vCluster control plane and its
  synced resources - never an application Secret created directly.
- Public origins are separate local port-forward origins (distinct ports per environment), matching
  `HARBOR_PUBLIC_ORIGIN` exactly as Phase 1 requires.
- Datadog (decides RC1-885's ownership question): the same Datadog account API key is stored **separately in
  each environment** as that environment's own Secret, so either can be rotated or revoked without touching the
  other, with `DD_ENV` `eval-a` / `eval-b` - distinct populations, same account, no shared Secret object.

### 5. Registry, storage, DNS and host prerequisites

- **Registry reachability:** none required. Synced Pods are host Pods, so `kind load docker-image` onto the
  `oid` node serves both environments; images are pulled (or found cached) by the host container runtime
  exactly as in Phase 1.
- **Storage:** PVC sync to the host is on by default and stays on; claims land on kind's default local-path
  StorageClass. Cleanup: uninstalling a vCluster release and deleting its host namespace removes the control
  plane, its data PVC and every synced resource - RC1-880 records the measured provisioning and cleanup times.
- **DNS/ingress:** each environment runs its own CoreDNS inside the virtual cluster; no host ingress exists or
  is synced. All access is port-forwarding, as in Phase 1.
- **Host RBAC:** the chart creates a namespace-scoped Role (`rbac.role.enabled: true`) and sets
  `rbac.clusterRole.enabled: auto`, creating a ClusterRole only if an enabled feature needs one. The vendor
  states no cluster-admin is required to deploy. RC1-880 records what the render actually creates for our
  configuration; application Pods keep `automountServiceAccountToken: false` (Phase 1 contract) and in any case
  hold virtual-cluster credentials, not host credentials.

## Consequences

RC1-880 provisions `eval-a`/`eval-b` exactly as specified here and records versions, parameters, timings and
cleanup. RC1-881 verifies independence and boundaries against this model's stated limits - including that a
separate control plane is presented as a separate API surface, not as hostile-tenant isolation, and that the
kindnet NetworkPolicy gap is restated in its evidence. If the vendor's version or licensing facts drift from
what is recorded here, the implementing story updates this ADR rather than silently adapting.
