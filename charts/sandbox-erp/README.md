# sandbox-erp chart

The sandbox ERP on Kubernetes (RC1-868, ADR 0005): its own service from its own image (`sandbox.Dockerfile`)
against its own Postgres server — never a schema in the application's database. Fictional data only. Installable
and removable independently of the application chart.

- **Seed hook** (`pre-install,pre-upgrade`): `python -m sandbox_erp.seed` migrates the database and seeds a
  dataset **only when none is current** — redeploys are repeatable and an existing dataset is never reset during
  deployment. With `config.resetOwner` set (the default), the tool refuses `--reset` outright (ADR 0031);
  retiring a dataset is a deliberate operator action through the owner's reset credential, not a deploy side
  effect. Concurrent migrators serialize on the session advisory lock (RC1-862), so the database URL must be a
  direct endpoint, not a transaction pooler.
- **Secrets**: one operator-owned Secret (`existingSecret`) holding the database URL and the three tokens
  (service, admin, reset). The chart never creates a Secret.
- **Probes**: liveness on dependency-free `/healthz`, readiness on the bounded `/readyz` (RC1-863), which also
  refuses a Pod whose build expects migrations the database does not have.
- Same baseline as the application chart: release-derived names, release-scoped selectors, nonroot uid 10001,
  no privilege escalation, all capabilities dropped, no Kubernetes API token, emptyDir scratch at /tmp.

```sh
helm install erp charts/sandbox-erp -f charts/sandbox-erp/examples/local-kind.yaml
# ERP URL for the application's values: http://erp-sandbox-erp:8100
```

Validation: `helm lint charts/sandbox-erp -f charts/sandbox-erp/examples/local-kind.yaml`, then
`helm template ... | kubeconform -strict`. Cluster-level checks are RC1-869.
