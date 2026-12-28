# Kubernetes operator handbook

How to install, operate, upgrade, diagnose and remove the Order Intake Desk on Kubernetes (RC1-861, ADR 0049).
This page is the procedure; the contracts live next to the code and are linked, not repeated: each chart's
README, the headers of `scripts/k8s/deploy.sh` and `scripts/k8s/diagnose.sh`, and [the runbook](../runbook.md)
for incident decisions. Nothing here resets a dataset, deletes storage, prints a secret value, or edits queue
state by hand.

Tested combination (pinned in `.github/workflows/kubernetes.yml`; bump deliberately, with a green run):
Kubernetes v1.37 on kind v0.33.0, Helm **v4**.3.3, kubectl v1.34.1. The deployment is namespace-scoped: no
cluster-scoped resources, no RBAC, no Kubernetes API access from any Pod, nothing hardcoded to a namespace or
storage class (`tests/kubernetes/test_independent_installations.py` enforces this at render).

## What gets deployed

Diagrams of both views - one environment's anatomy, and what environments share - are in
[architecture.md](architecture.md); the vCluster evaluation environments that wrap this procedure in a
virtual cluster per environment are in [vcluster.md](vcluster.md). Three Helm releases per environment, in
one namespace (defaults in parentheses):

| Release | Chart | Holds |
|---|---|---|
| `demo` | `charts/demo-dependencies` | Postgres ×2 and VersityGW (S3) on PVCs - the state |
| `erp` | `charts/sandbox-erp` | the destination ERP; its seed hook migrates and seeds only if nothing is current |
| `orders` | `charts/order-intake-desk` | the API, the worker, and the migration hook Job |

Two images, built from one commit: `order-intake-desk` and `sandbox-erp` (separate service, image and database,
ADR 0005). Images exclude tests, stubs and fixtures (ADR 0008, `scripts/check_image.py` gates both profiles).

## Prerequisites

- The pinned tools above, a reachable kube-context, and an existing namespace.
- Images present in the cluster. On kind: `docker build` both, then
  `kind load docker-image order-intake-desk:<tag> sandbox-erp:<tag> --name <cluster>`.
  `ErrImageNeverPull`/`ImagePullBackOff` right after install almost always means this step was skipped.
- The operator Secrets below, created before anything else. `deploy.sh preflight` verifies tools, context,
  namespace, storage class, and that every required Secret exists with the right **key names** - it never reads
  a value.

## Secrets (operator-owned, always)

The charts never create or carry a Secret; every credential is a reference into a Secret you own in the release
namespace (`existingSecret` + `secretKeys` in each values file). The canonical set, as the CI workflow creates
it (`.github/workflows/kubernetes.yml`, "Create the operator Secrets"):

| Secret | Keys | Read by |
|---|---|---|
| `demo-harbor-db` | `password` | harbor Postgres |
| `demo-sandbox-db` | `password` | sandbox Postgres |
| `demo-versitygw` | `root-access-key`, `root-secret-key` | the object store |
| `sandbox-credentials` | `database-url`, `api-token`, `admin-token`, `reset-token` | sandbox ERP |
| `harbor-credentials` | `database-url`, `aws-access-key-id`, `aws-secret-access-key`, `oidc-client-secret`, `session-secret`, `erp-token`, `erp-reset-token`, `anthropic-api-key` | API, worker, migrator |
| `datadog-credentials` | `dd-api-key` | API and worker, only when `datadog.enabled` |

The database URLs embed the generated passwords and the in-cluster service names
(`postgresql://harbor:<pw>@demo-harbor-db:5432/harbor`). `ANTHROPIC_API_KEY` must be non-empty even where no
extraction will run (a worker with an empty key crashes at the SDK; a dummy value fails visibly as a
`PROVIDER_ERROR` technical hold instead).

**Rotation:** Pods read Secrets as env at start, so a rotated value is picked up only on
`kubectl rollout restart deployment/<name>`. Hook Jobs (migrate, seed) read at run time and need nothing.

## Configuration profiles

Both are example values files; overlay them (`--app-values` is repeatable; later files win):

- **`charts/order-intake-desk/examples/local-kind.yaml`** - dev profile. `authMode: dev-local` authenticates
  loopback only; a port-forward arrives in the Pod as loopback, which is why it works and why it is strictly a
  dev profile. `config.publicOrigin` must be the exact origin the browser will use.
- **`charts/order-intake-desk/examples/external-services.yaml`** - deployed profile: `authMode: okta`, pinned
  image digest, external S3/Postgres. Okta needs `<publicOrigin>/auth/callback` among the app's sign-in
  redirect URIs (README "Kubernetes interactive access"); the issuer is the org URL, never the `-admin` one.

Two origins matter and are checked end to end:

- `config.publicOrigin` - the browser's exact address for the app (Origin check, cookies, CSP).
- `config.s3.publicEndpointUrl` - the browser's address for the object store, when it differs from the app's
  in-cluster address (RC1-865). Presigned GETs are signed for this exact host and never rewritten; the CSP
  names it. Wrong or missing → the review screen's source-document pane cannot load (see troubleshooting).

Cost telemetry (RC1-884, ADR 0033) is off by default. To enable: `datadog.enabled=true`, `datadog.env` set to a
NEW population name (for example `k8s-demo` - the RC1-754 views and monitor group by `env`/`service`, and a
mixed population cannot be ungrouped), and `datadog.existingSecret` naming the Secret above. Agentless: no
Datadog Agent, no new billable hosts.

## Install

```sh
scripts/k8s/deploy.sh install --context <ctx> --namespace <ns> \
  --deps-values charts/demo-dependencies/examples/local-kind.yaml \
  --erp-values  charts/sandbox-erp/examples/local-kind.yaml \
  --app-values  charts/order-intake-desk/examples/local-kind.yaml \
  --app-values  <your overlay>.yaml
```

The script runs the ordered steps (preflight → deps → bucket+CORS → erp → app → bind → enable-workers → smoke)
and is idempotent: a rerun preserves the dataset and every order. Details that matter:

- The image tag in the values must be the tag you loaded. The local-kind examples pin `tag: local` for both
  app and sandbox images; building or loading under another tag needs an `image.tag` override in your overlay
  for **each** chart (walkthrough correction: this bit the first follow-through).

- The bucket step precedes the app because readiness does a `head_bucket`: the API never goes ready without it.
- A fresh install holds the worker at 0 replicas until the one-time dataset bind (stable `client_request_id`,
  so a rerun replays with a 200 and never binds twice). Binding needs the `administrator` role: in dev-local,
  include it in `config.devRoles`; in okta mode export `HARBOR_DEPLOY_COOKIE` (sent, never printed).
- `smoke` runs `helm test`, checks readiness and the dataset identity, and exits nonzero on any failure.
- The script's port-forwards bind the exact `publicOrigin` port and refuse a busy local port rather than talk
  through another process's listener.

## Upgrade, rollback, and the two locks

`deploy.sh upgrade` is a **maintenance window** by default and always safe (NF-09, ADR 0049): it records the
previous revision/image/migrations/dataset to the `<release>-deploy-record` ConfigMap, pauses dispatch, drains
the API and the workers (the full 420s SIGTERM grace is honored), migrates via the candidate's pre-upgrade hook,
rolls out, verifies readiness and dataset identity, then resumes dispatch. **A failure after the pause leaves
dispatch paused on purpose** - diagnose, then roll forward or `rollback`; never resume blind.

- `upgrade --rolling` is refused without `--compatibility-evidence "<why old and new are compatible>"`.
- `rollback` is code-only and refused when any migration was applied since the recorded revision - the refusal
  names the moved migrations. There is no automatic rollback across schema changes, no schema restore, and no
  ERP reversal, ever: fix forward.
- A failed migration hook fails the upgrade **before** any Pod changes: the running release keeps serving, the
  failed Job is kept for diagnosis. Recovery is an ordinary roll-forward with a corrected candidate
  (`deploy.sh app`).

Two locks, deliberately distinct: the migrator's session advisory lock (RC1-816) serializes migrators inside
the database; the Kubernetes Lease `deploy-lock-<release>` serializes whole release operations, so two upgrades
never interleave. A crashed holder leaves the Lease behind; the refusal names the holder and the exact command
to clear it - never delete a Lease someone else holds.

## Persistence and cleanup

State lives in the dependencies release's PVCs and survives Pod restarts, upgrades, and uninstalls of the app
releases (`tests/kubernetes/test_persistence_outage.py` proves all three). `helm uninstall` keeps PVCs by
design. The seed hook never reseeds a current dataset (ADR 0031), and a redeploy of the ERP does not reset it.

- `diagnose.sh cleanup-app` / `cleanup-erp` remove the application releases only; dependencies, Secrets, PVCs
  and the dataset stay, and a later `deploy.sh install` picks the data back up.
- Destroying data is deliberately manual: delete the PVCs, the namespace, or the kind cluster yourself,
  knowingly (`charts/demo-dependencies/README.md` spells out the semantics of each).

## Troubleshooting

Start with one command - it prints a sanitized state report (Secret data never read; logs pass a redactor):

```sh
scripts/k8s/diagnose.sh report --context <ctx> --namespace <ns>
```

| Symptom | Meaning | Action |
|---|---|---|
| `ImagePullBackOff` / `ErrImageNeverPull` | the image is not in the cluster | on kind, `kind load docker-image`; elsewhere check the repository/digest and pull Secrets |
| PVC `Pending` | no storage class, or WaitForFirstConsumer with no scheduled Pod | `kubectl get sc`; preflight checks a default class exists |
| `CreateContainerConfigError` | a missing Secret or key - the event names it | create/fix the Secret; the chart never creates one |
| worker crash-looping | the worker exits on database or object-store errors by design | fix the dependency; `restartPolicy` brings it back, a reclaim is fenced. With a non-empty dummy model key it survives; an **empty** `ANTHROPIC_API_KEY` crashes it |
| Pods `Running` but not `Ready` | a dependency is down | `GET /readyz` answers which (`database`, `object_store`, `schema`) and never names hosts. Liveness is process-only (RC1-863): an outage fails readiness without a restart storm, and recovery needs no Pod action |
| Okta callback mismatch | sign-in redirects to an unregistered URI | `publicOrigin` must be the browser's exact origin and `<publicOrigin>/auth/callback` must be among the Okta app's redirect URIs |
| source documents don't load in the review screen | the presigned URL's host is not the one the browser can reach | set `config.s3.publicEndpointUrl` to the browser's exact store address; URLs are signed for it and never rewritten (a host mismatch is a 403 by design, RC1-865) |
| failed `*-migrate` / `*-seed` hook Job | the migration/seed failed; the Job is kept | `diagnose.sh logs job/<name>`; the release did not move - roll forward. A migrator waiting forever is usually the advisory lock: it queues behind another migrator by design |
| an upgrade failed and intake looks stopped | dispatch stays paused after a failed window, on purpose | diagnose, roll forward or `rollback`, then resume happens on the next successful `upgrade`; see the runbook "Failed deployment" before touching anything |

**Queue and lease state is read-only.** Inspect `jobs` (`state`, `lease_until`, `hold_reason`, `attempts`) and
the case timeline through the API or SQL `SELECT`s; the runbook "Queue and lease problems" section lists what
each state means and what is safe. Never set `lease_until`, `fencing_token`, `state` or `attempts` by hand: a
lost worker's lease expires and a replacement reclaims with a higher fencing token on its own. An outage is not
a restore: recovery from a dependency outage needs no operator action beyond restoring the dependency, while
restoring a database from a backup is the runbook's own procedure with different rules.

Telemetry after a lost worker: a Pod killed between an outcome commit and its Datadog send loses nothing - the
emission is an outbox row. The runbook section "Worker lost with unsent cost telemetry" has the in-Pod flush.

## Acceptance and limits

Automated acceptance is `tests/kubernetes` (18 scenarios against real Pods; `HARBOR_KUBERNETES=1`, see
`tests/kubernetes/conftest.py` for the environment contract) plus the manual okta sign-in check (README
"Kubernetes interactive access"). CI runs the whole suite on a throwaway kind cluster per push with no paid or
Datadog credentials. The recorded outcomes, measured times and known failures are in
[phase1-acceptance.md](phase1-acceptance.md).

Claims are deliberately narrow (RC1-854): in the recorded scenarios, one destination order per approved intent,
under worker loss, duplicate delivery and upgrade windows. **Not claimed:** exactly-once processing (the
guarantee is fenced at-least-once work with verified-once submission evidence), production high availability
(single replicas of stateful dependencies), or any security boundary from namespaces alone - two installations
are proven independent in naming and data, which is not hostile-tenant isolation (Phase 2, vCluster, RC1-881).
