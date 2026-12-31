# 51. vCluster Platform on the free tier for environment templates

Status: Accepted (RC1-882, 2026-12-28). Reid delegated the design decisions for this program ("I would defer
to you. I just want this to be production worthy."), so this records them as accepted. Vendor facts were read
from vcluster.com/pricing, vcluster.com/free and the platform documentation on 2026-12-28, and verified live
against a platform 5.0.1 install the same day; they are point-in-time.

## Context

RC1-882 asks for a self-service path: an environment consumer requests a ready-to-use evaluation environment
through vCluster Platform, when the selected license supports it. ADR 0050 pinned the base provisioning path
to pure OSS (no license, no platform connection) and left the Platform question to this story, with an explicit
deferral path if licensing did not permit it.

Checked 2026-12-28: the vendor now offers a **Free plan** ("$0", "no credit card") covering a self-hosted
vCluster Platform install - unlimited tenant clusters on up to 64 CPUs or 32 GPUs, one platform instance.
Templates and Apps, the two platform objects this story needs, are documented as core platform features with
no enterprise gating (enterprise-only examples: SSO, quotas, auto-sleep, air-gapped installs, external backing
stores). The license gate RC1-882 anticipated is therefore passable without a purchase, and the deferral path
is not taken.

## Decision

### 1. Free tier, online license mode, egress recorded honestly

The platform (chart `loft/vcluster-platform` 5.0.1, the pairing documented for vCluster 0.38.x) is installed
on the existing kind host under the Free plan in its default **online license mode**: the platform Pod fetches
its license from `https://admin.loft.sh/license/v2` (refreshed every 6h) and sends usage snapshots and
analytics to vendor endpoints. **This is the first component in the cluster profile with standing vendor
egress**, and we record it rather than hide it: acceptable for a local evaluation host, a named decision point
before any production use (the documented alternative is an offline `LICENSE_KEY`, which is a sales
conversation). A fresh install starts **unactivated**: the Free plan is active but the license blocks
`virtual-cluster-instance` create/update/delete until the instance is activated once through the platform UI
(a vendor-portal sign-in; no credit card). Activation is an operator step in docs/deployment/vcluster-platform.md.

### 2. The platform manages lifecycle; it does not replace the base path

`scripts/k8s/vcluster.sh` (ADR 0050) remains the base provisioning path and is unchanged; eval-a and eval-b
stay CLI-provisioned OSS virtual clusters, never imported into the platform. The platform adds a second,
self-service path: `VirtualClusterTemplate` `oid-eval-env` plus four `App` objects
(config/vcluster/platform/), instantiated from the UI or `scripts/k8s/platform.sh`. Platform-created
environments use the platform's default vCluster distribution at the same pinned chart version 0.38.1 (the
Free plan licenses it; the OSS-image pin in ADR 0050 governs only the standalone path) and the same pinned
virtual Kubernetes v1.36.8.

### 3. Charts are served from inside the cluster, not published

Platform Apps install charts by repository URL, resolved by the platform Pod. The project's charts are not
published to any external registry for this: a minimal in-cluster nginx (`oid-charts`) serves
helm-packaged copies from a ConfigMap at `http://oid-charts.vcluster-platform.svc:8080`, rebuilt by
`platform.sh charts` from the working tree. Nothing leaves the cluster, and the platform path cannot drift
from the repository's charts unnoticed - republishing is explicit.

### 4. Credentials are generated declaratively, once

The `oid-env-secrets` App replaces the imperative `vcluster.sh secrets` step: helm `lookup` re-emits existing
Secrets unchanged on every reconcile, so reconciliation never rotates credentials under a running environment;
a partial credential set fails the deploy with remediation instructions instead of silently mixing
generations (the same invariant vcluster.sh enforces, moved into the template). Generated values exist only
inside the environment's virtual cluster. The App does not emit the application Namespace: the platform
installs every App with `--create-namespace`, and emitting it too races that install and fails the release
("already exists") - found live on the first eval-c provision, fixed in the template with the reason kept
as a comment.

### 5. Division of labor with deploy.sh, and one writer per release

The platform owns the helm releases it deploys (secrets, demo-dependencies, sandbox-erp, order-intake-desk);
nothing else helm-upgrades them, so there is exactly one writer per release and reconciliation stays
meaningful. Day-1 operations that are not chart installs - object store CORS, the epoch-1 dataset bind,
smoke - remain `deploy.sh` subcommands, driven by `platform.sh bootstrap` against the environment's platform
kubeconfig. Consequence: template-created environments install with workers enabled (a template parameter,
default 1) instead of Phase 1's workers-at-zero-until-bind sequence; the window between install and bind
contains no intake (nothing is claimable), and `deploy.sh enable-workers` is not used on platform-owned
releases because it would be a second helm writer.

### 6. Admin identity and access

The platform admin account is local (`admin@example.com` - deliberately generic; nothing identifying is sent
to the vendor's license server by us), the UI is reached only through the CLI's localhost port-forward
(`--no-tunnel`: no loft.host tunnel, no ingress), and the admin password is the chart-generated default,
retrievable from the helm values - stored plaintext by the vendor's own `start` flow and flagged deprecated by
the chart. Acceptable for a localhost-only evaluation instance; a production install would use
`admin.passwordSecretRef` with a bcrypt hash and real identity, recorded here as the known gap.

## Consequences

- RC1-882's "confirm license access" gate is answered affirmatively and the implementation proceeds; the
  ticket's deferral path is not used.
- The evaluation host now has standing vendor egress (license, usage, analytics) from the platform Pod only;
  application Pods and OSS environments send nothing.
- Two provisioning paths exist and both are exercised: vcluster.sh (base, OSS) and platform.sh (self-service,
  platform-managed). RC1-883's demo can show either or both.
- The 64-CPU Free cap is far above the 10-CPU kind node; the binding local constraint remains node memory,
  managed by scaling idle environments down (the demo/demo2 namespaces) before creating new ones.
