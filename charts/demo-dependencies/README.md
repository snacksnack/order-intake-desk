# demo-dependencies chart

The demo's stand-in services (RC1-868): **two separate Postgres servers** — the application's and the sandbox
ERP's own, as in production (ADR 0005) — and **VersityGW** as the S3 stand-in (compose.yaml's pins: postgres
17-alpine, versitygw v1.12.0). Deployed environments use managed Postgres and AWS S3; this chart exists so a
kind cluster can run the whole demo.

**Deliberately non-HA, demo scope**: one replica of everything, no backups, no failover, no connection pooling.
Nothing here is a pattern for production databases.

- **Data outlives releases, not the cluster.** Each server owns a PVC via `volumeClaimTemplates`:
  - Uninstalling the application or sandbox-erp releases touches nothing here (separate releases).
  - `helm uninstall` of this release **keeps the PVCs** (Helm never deletes volumeClaimTemplates' claims);
    a reinstall with the same release name picks the data back up.
  - Deleting the **namespace** deletes the PVCs, and the default storage class then deletes the volumes.
  - Deleting the **kind cluster** destroys its local storage outright.
- **Credentials are operator-owned Secret references** (a password Secret per Postgres instance, a root
  credential pair for VersityGW). The chart creates no Secret, and VersityGW gets its credentials as
  environment variables, never as command-line flags (flags are readable in the Pod spec); the env form
  (`ROOT_ACCESS_KEY`/`ROOT_SECRET_KEY`) and nonroot operation were verified against v1.12.0.
- **Buckets are directories** in VersityGW's posix backend: an init container creates `versitygw.buckets`
  (default: the application's originals bucket) before the gateway starts.
- Release-derived names: `helm install demo ...` gives `demo-harbor-db`, `demo-sandbox-db`, `demo-versitygw`.

```sh
helm install demo charts/demo-dependencies -f charts/demo-dependencies/examples/local-kind.yaml
```

Validation: `helm lint` with the example profile, `helm template ... | kubeconform -strict`. Cluster-level
checks (kind install, data-across-uninstall) are RC1-869.
