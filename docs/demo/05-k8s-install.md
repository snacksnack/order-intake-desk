# Demo 5: A fresh Kubernetes install, from an empty namespace to ready

Video: [05-k8s-install.mp4](05-k8s-install.mp4). Recorded 2026-12-22 by scripts/demo/record_k8s.py against a kind cluster (context kind-oid, namespaces demo-k8s and demo-k8s-b); every command shown was run during the recording. Synthetic data only; no paid model or Datadog credential exists in these namespaces.

## Captions

- **0:00** Order Intake Desk, deployed to Kubernetes. One commit, two images, three Helm releases - and an operator procedure that is scripted, bounded and never destructive.
- **0:09** The namespace is empty. The only thing that exists is the operator's Secrets - created outside the charts, referenced by name, never carried as Helm values.
- **0:16** One command installs everything in order: preflight, databases and object store, bucket and CORS, the sandbox ERP and its seed, migrations, the app, the one-time dataset bind, workers, smoke.
- **0:57** Installed and verified in 34 seconds: migrations applied under the advisory lock, dataset bound exactly once, smoke checks green.
- **1:03** Preflight checked the Secrets by key NAME only; nothing in this procedure can print a secret, reset a dataset, or delete storage.

## Facts read during the recording

- `kubectl --context kind-oid -n demo-k8s get pods` exit 0: No resources found in demo-k8s namespace.
- `kubectl --context kind-oid -n demo-k8s get secrets` exit 0: sandbox-credentials   Opaque   4      60s
- `/Users/reidcollins/programming/personal/order-intake-desk/scripts/k8s/deploy.sh install --context kind-oid --namespace demo-k8s --deps-values charts/demo-dependencies/examples/local-kind.yaml --erp-values charts/sandbox-erp/examples/local-kind.yaml --erp-values tests/kubernetes/values/erp-ci.yaml --app-values charts/order-intake-desk/examples/local-kind.yaml --app-values .demo/k8s-overlay-a.yaml` exit 0: >>> install: complete
- deploy.sh install wall time: 33.8s
- `kubectl --context kind-oid -n demo-k8s get pods` exit 0: orders-order-intake-desk-worker-5d6ffd8496-nmjl2   1/1     Running   0          10s
