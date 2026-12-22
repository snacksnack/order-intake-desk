# order-intake-desk chart

The Order Intake & Exception Desk on Kubernetes (RC1-867, ADR 0049): the API (which also serves the review
screen; no separate frontend) and the queue worker, from the one application image, plus a pre-install/
pre-upgrade migration Job. The queue stays in Postgres: no message broker, no new infrastructure.

What this chart deliberately does **not** contain:

- **Databases and storage.** Postgres, the object store and the ERP are external services, named by URL. For a
  local demo they come from the `demo-dependencies` and `sandbox-erp` charts; deployed environments use managed
  services. The database URL must be a direct (session-preserving) endpoint, not a transaction pooler: the
  migrator's advisory lock is session-level (RC1-816).
- **Secrets.** Every credential is a reference into an operator-owned Secret (`*.existingSecret` plus a
  `secretKeys` mapping). The chart never creates, reads or deletes one; no secret value passes as a Helm value.
- **Cluster privileges.** Release-derived names, release-scoped selectors, the release namespace only. No CRDs,
  no cluster roles, no hostPath or host networking, and no Kubernetes API token in any Pod
  (`automountServiceAccountToken: false` everywhere).

## Install

```sh
# The operator creates the credentials first (see examples/local-kind.yaml for the keys), then:
helm install orders charts/order-intake-desk -f charts/order-intake-desk/examples/local-kind.yaml
helm test orders       # /readyz through the Service: database, object store, schema
```

`examples/local-kind.yaml` is the kind profile (commit-tagged image via `kind load docker-image`, in-cluster
demo services, dev-local through a port-forward); `examples/external-services.yaml` is the deployed shape
(digest-pinned image, managed Postgres, AWS S3, Okta, HTTPS ingress). The required references fail at render
with a named error (`helm lint` needs one of the example files for exactly that reason).

## Contract notes

- **Image**: exactly one of `image.digest` (deployed: immutable) or `image.tag` (local kind). Setting both, or
  neither, fails at render.
- **Probes**: liveness is dependency-free `/healthz`; readiness is the bounded `/readyz` (RC1-863), which also
  refuses a Pod whose build expects migrations the database does not have. A newer database is tolerated: that
  is the rollback window.
- **Shutdown**: the worker finishes its in-flight job on SIGTERM; `worker.terminationGracePeriodSeconds`
  defaults to the measured budget (420 s). The worker has no liveness probe initially and no HTTP Service
  (ADR 0049).
- **Upgrades**: the worker uses `Recreate` so one generation runs at a time; the migration hook runs before new
  Pods start and serializes with any concurrent migrator on the session lock. Lifecycle policy (deploy script,
  maintenance windows, rollback) is RC1-859.
- **Security defaults**: nonroot uid 10001, no privilege escalation, all capabilities dropped, seccomp
  RuntimeDefault, scratch at /tmp (emptyDir). `readOnlyRootFilesystem` ships off until validated (RC1-869).
- **Sign-in**: `config.publicOrigin` must be the exact origin the browser uses (port-forward or ingress), and in
  okta mode `<origin>/auth/callback` must be among the Okta app's redirect URIs — see the repository README,
  "Kubernetes interactive access". If the browser reaches the object store at a different address than the app,
  set `config.s3.publicEndpointUrl` (RC1-865).

## Validation

```sh
helm lint charts/order-intake-desk -f charts/order-intake-desk/examples/local-kind.yaml
helm lint charts/order-intake-desk -f charts/order-intake-desk/examples/external-services.yaml
helm template orders charts/order-intake-desk -f charts/order-intake-desk/examples/local-kind.yaml \
  | kubeconform -strict -summary
```

Cluster-level validation (kind install, two-release collision check, memory against the Fly 512 MiB baseline)
is RC1-869.
