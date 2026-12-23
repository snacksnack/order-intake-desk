# Deployment architecture - Phase 1 baseline and Phase 2 (vCluster)

The Phase 1 (RC1-854) deployment as it was built, drawn so the Phase 2 change (vCluster, RC1-855) can be
compared against it. Three views: the anatomy of one environment (unchanged by Phase 2), what environments
shared in Phase 1, and what the Phase 2 virtual clusters change (added by RC1-880). The contrast to watch is
between the last two.

Companion pages: the [operator handbook](kubernetes.md) (procedures), [ADR 0049](../adr/0049-kubernetes-deployment-boundaries.md)
(Phase 1 boundaries), [ADR 0050](../adr/0050-vcluster-environment-architecture.md) (Phase 2 architecture),
[phase 1 acceptance evidence](phase1-acceptance.md).

## One environment (one namespace, three Helm releases)

Every environment is one namespace holding the same three releases. Secrets are operator-created before
install; no chart creates a Secret (ADR 0049). The ingress template exists but is disabled in every profile we
run - all access is port-forwarding.

```mermaid
flowchart TB
    operator(["Operator<br/>deploy.sh / diagnose.sh<br/>(helm + kubectl)"])
    browser(["Browser<br/>(reviewer / approver)"])
    anthropic(["Anthropic API<br/>(extraction, ADR 0009<br/>$0.25/case cap)"])
    datadog(["Datadog<br/>(optional, DD_ENV per env)"])

    subgraph ns ["Namespace: one environment"]
        secrets[("Secrets (operator-created):<br/>harbor-credentials, sandbox-credentials,<br/>demo-harbor-db, demo-sandbox-db,<br/>demo-versitygw, datadog-credentials?")]

        subgraph demo ["Release: demo (demo-dependencies)"]
            harbordb[("demo-harbor-db<br/>Postgres, StatefulSet + PVC")]
            sandboxdb[("demo-sandbox-db<br/>Postgres, StatefulSet + PVC")]
            vgw[("demo-versitygw<br/>S3, StatefulSet + PVC")]
        end

        subgraph erp ["Release: erp (sandbox-erp)"]
            erpapp["erp-sandbox-erp<br/>Deployment + Service :8100"]
            erpseed["seed hook Job<br/>(migrate + seed if none current)"]
        end

        subgraph orders ["Release: orders (order-intake-desk)"]
            api["API<br/>Deployment + Service :8080<br/>(serves the UI)"]
            worker["Worker<br/>Deployment, no Service<br/>(claims leased jobs)"]
            migrate["migration hook Job<br/>(python -m harbor.db,<br/>session advisory lock)"]
        end
    end

    operator -- "helm install/upgrade,<br/>Secret create/rotate" --> ns
    browser -- "port-forward<br/>HARBOR_PUBLIC_ORIGIN" --> api
    browser -- "presigned GET<br/>(public S3 endpoint,<br/>separate port-forward)" --> vgw

    api --> harbordb
    api -- "presign only" --> vgw
    worker -- "claim / lease / fencing<br/>(FOR UPDATE SKIP LOCKED)" --> harbordb
    worker -- "fetch originals,<br/>store artifacts" --> vgw
    worker -- "validate facts,<br/>submit orders (HTTP)" --> erpapp
    worker --> anthropic
    api -. "cost telemetry<br/>(when enabled)" .-> datadog
    worker -. telemetry .-> datadog
    erpapp --> sandboxdb
    erpseed --> sandboxdb
    migrate --> harbordb
```

Reading notes:

- The worker is the only thing that talks to the ERP or to Anthropic; the API never does either. The sandbox
  ERP is reached over HTTP only - nothing in the application release touches its database (ADR 0005/0049).
- The browser reaches object storage directly with presigned URLs on the public S3 endpoint
  (`HARBOR_S3_PUBLIC_ENDPOINT_URL`); the API only signs.
- Both hook Jobs run at `pre-install`/`pre-upgrade` with session advisory locks, so concurrent migrators
  serialize (RC1-816/862).
- No Pod mounts a ServiceAccount token (`automountServiceAccountToken: false` everywhere); no workload has
  Kubernetes API access.

## Environments today: shared control plane, separate namespaces

This is the view Phase 2 changes. Every environment is complete and its data disjoint (proven in
`test_independent_installations.py`), but they all live on **one Kubernetes control plane**: one API server,
one RBAC surface, one set of CRDs, one cluster DNS, one node.

```mermaid
flowchart TB
    subgraph host ["kind cluster: oid (one node)"]
        cp["One shared control plane:<br/>API server · RBAC · CRDs · cluster DNS<br/>· scheduler · one node kernel/runtime"]
        subgraph nsa ["Namespace: demo"]
            a["3 releases + Secrets + PVCs"]
        end
        subgraph nsb ["Namespace: demo2"]
            b["3 releases + Secrets + PVCs"]
        end
        subgraph nsc ["Namespace: ci / ci-b"]
            c["3 releases + Secrets + PVCs"]
        end
    end
    cp --- nsa
    cp --- nsb
    cp --- nsc
```

What Phase 1 proves, and what it deliberately does not (from the
[acceptance evidence](phase1-acceptance.md)):

| | Phase 1 (namespaces) | Phase 2 target (vCluster, ADR 0050) |
|---|---|---|
| Data and naming independence | Proven (disjoint datasets; operating on A never moves B) | Kept, re-verified (RC1-881) |
| Kubernetes API surface | One shared API server; a credential scoped wrongly could see every environment | One API server **per environment**, own RBAC and CRDs |
| Version/CRD freedom | All environments share the cluster's version and CRDs | Each virtual cluster pins its own Kubernetes version (v1.36.8) |
| Node, kernel, runtime | Shared (one kind node) | Still shared - vCluster's shared-nodes model; **not** hostile-tenant isolation |
| Network separation | Namespaces only; kindnet does not enforce NetworkPolicy | Unchanged on this host - recorded limit, not solved by vCluster |
| Security boundary claim | None claimed from namespaces | None claimed from a separate control plane either; the added boundary is the API surface |

The honest-claims language carries over: a separate control plane per environment adds a real, testable
boundary (its own API server and RBAC), and Phase 2 will not present it as more than that.

## Phase 2: one control plane per environment (RC1-880)

The provisioned reality ([vcluster.md](vcluster.md), `scripts/k8s/vcluster.sh`): each evaluation
environment is a vCluster in its own host namespace. The operator holding `eval-a`'s kubeconfig talks to
`eval-a`'s API server and can see nothing else; inside, the application namespace is `orders` in **both**
environments - a name collision Phase 1 could never allow, which is the boundary made visible. The
workload Pods still run on the host node (shared-nodes model), synced into the environment's host
namespace with rewritten names.

```mermaid
flowchart TB
    opa(["Operator with eval-a kubeconfig<br/>(sees only eval-a's API)"])
    opb(["Operator with eval-b kubeconfig"])
    subgraph host ["kind cluster: oid - one node: kernel, runtime, scheduler still shared"]
        subgraph hnsa ["Host namespace: vcluster-eval-a"]
            cpa["eval-a control plane Pod<br/>own API server · RBAC · CRDs · CoreDNS<br/>virtual Kubernetes v1.36.8 (vcluster-oss 0.38.1)"]
            sa["synced workload Pods + PVCs<br/>demo-harbor-db-0-x-orders-x-eval-a, ...<br/>(3 releases, Secrets inside the virtual cluster)"]
        end
        subgraph hnsb ["Host namespace: vcluster-eval-b"]
            cpb["eval-b control plane Pod<br/>own API server · RBAC · CRDs · CoreDNS"]
            sb["synced workload Pods + PVCs<br/>...-x-orders-x-eval-b"]
        end
    end
    opa -- "port-forward :58440" --> cpa
    opb -- "port-forward :58540" --> cpb
    cpa -- syncs --> sa
    cpb -- syncs --> sb
```

What changed against the Phase 1 view above: the per-environment API surface (and with it RBAC, CRDs and
Kubernetes version) moved inside the environment. What did not change: the node, kernel, container runtime
and image cache stay shared (vCluster's shared-nodes model - still not hostile-tenant isolation), kindnet
still does not enforce NetworkPolicy, and the application charts, Secrets model and deploy.sh procedures
are byte-identical to Phase 1 - the environment's anatomy is exactly the first diagram, now behind its own
API server.
