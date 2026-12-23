# Demo 8: A maintenance-window upgrade; a second installation unmoved throughout

Video: [08-k8s-upgrade.mp4](08-k8s-upgrade.mp4). Recorded 2026-12-22 by scripts/demo/record_k8s.py against a kind cluster (context kind-oid, namespaces demo-k8s and demo-k8s-b); every command shown was run during the recording. Synthetic data only; no paid model or Datadog credential exists in these namespaces.

## Captions

- **0:00** Two installations of the same charts share this cluster: different namespaces, credentials, databases and datasets. First, B's identity - we will read it again after operating on A.
- **0:10** Now A is upgraded through the default maintenance window: record the previous state, pause dispatch, drain the workers, migrate under the advisory lock, roll out, verify, resume.
- **0:32** The window closed, dispatch resumed, and the data came across: the case approved on camera earlier is still submitted. Same databases, same dataset, nothing reseeded.
- **0:41** And B never moved: same dataset identity, same counts, reachable throughout. Independent in naming and data - which is NOT a hostile-tenant isolation claim. Separate control planes are Phase 2: vCluster.

## Facts read during the recording

- `curl -s http://localhost:8081/api/admin/dataset   # B, through its own forward` exit 0: {"bound":true,"current_epoch":1,"open":{"epoch":1,"dataset":"harbor-v1-20261223-1ebe66"},"head":{"id":1,"seq":1,"kind":"bind","epoch":1,"dataset":"harbor-v1-20261223-1ebe66","sandbox_id":"65dd6d25-6fc7-412e-9f93-5cd31651a2f6","expect_current":null,"supersedes":null,"divergence":null,"legacy_intents":0,"status":"open","actor":"dev:local","reason":"initial deployment bind (demo-k8s-b/orders)","client_request_id":"deploy-initial-bind-demo-k8s-b-orders","created_at":"2026-12-23T00:43:51.356556+00:00","opened_at":"2026-12-23T00:43:51.357544+00:00","calls":[]},"sandbox":{"sandbox_id":"65dd6d25-6fc7-412e-9f93-5cd31651a2f6","current":"harbor-v1-20261223-1ebe66"}}
- B's order and request counts, before (`psql` in demo-k8s-b):

```
+--------+----------+
| orders | received |
+--------+----------+
|      0 |        0 |
+--------+----------+
(1 row)
```

- `/Users/reidcollins/programming/personal/order-intake-desk/scripts/k8s/deploy.sh upgrade --context kind-oid --namespace demo-k8s --deps-values charts/demo-dependencies/examples/local-kind.yaml --erp-values charts/sandbox-erp/examples/local-kind.yaml --erp-values tests/kubernetes/values/erp-ci.yaml --app-values charts/order-intake-desk/examples/local-kind.yaml --app-values .demo/k8s-overlay-a.yaml` exit 0: >>> upgrade (maintenance): complete - revision 3, dispatch resumed
- Case 688064db-404e-4a2e-9d69-814d5e53499d after the upgrade window: submitted
- `curl -s http://localhost:8081/api/admin/dataset   # B, again` exit 0: {"bound":true,"current_epoch":1,"open":{"epoch":1,"dataset":"harbor-v1-20261223-1ebe66"},"head":{"id":1,"seq":1,"kind":"bind","epoch":1,"dataset":"harbor-v1-20261223-1ebe66","sandbox_id":"65dd6d25-6fc7-412e-9f93-5cd31651a2f6","expect_current":null,"supersedes":null,"divergence":null,"legacy_intents":0,"status":"open","actor":"dev:local","reason":"initial deployment bind (demo-k8s-b/orders)","client_request_id":"deploy-initial-bind-demo-k8s-b-orders","created_at":"2026-12-23T00:43:51.356556+00:00","opened_at":"2026-12-23T00:43:51.357544+00:00","calls":[]},"sandbox":{"sandbox_id":"65dd6d25-6fc7-412e-9f93-5cd31651a2f6","current":"harbor-v1-20261223-1ebe66"}}
- B's order and request counts, after (`psql` in demo-k8s-b):

```
+--------+----------+
| orders | received |
+--------+----------+
|      0 |        0 |
+--------+----------+
(1 row)
```

- B unmoved (dataset identity and counts byte-identical before/after): True
