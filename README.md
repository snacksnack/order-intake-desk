# Order Intake & Exception Desk

Turns a messy customer purchase order into a confirmed order in a sandbox ERP: every extracted field is traceable
to the source, ambiguity becomes a reviewable exception, a human approves the exact payload, and submission
survives lost responses without duplicate orders. Epic RC1-738.

Case study: [docs/case-study.md](docs/case-study.md). Demo recordings: [docs/demo/](docs/demo/).

**Everything here is synthetic.** Harbor Office Supply, its customers, people, addresses, catalog, prices and
stock are fictional, and no real orders are accepted.

## The demo business

Harbor Office Supply is a fictional B2B office-supplies distributor with one warehouse, USD pricing and three
customers, each with its own input format and typical failure:

| Customer | Format | Typical failure |
|---|---|---|
| Whitlock & Marsh LLP (law firm) | text PDF purchase orders on Harbor SKUs | stale quoted prices, unsupported charges |
| Calder Valley Unified School District | `.xlsx` order template, its own item codes | leading-zero POs, one ship-to per school, discontinued codes |
| Bright Harbor Dental Group | informal email | ambiguous products and pack sizes, missing PO, forwards and resends |

## Layout

```
harbor/              domain core: reference loader, money and document arithmetic, units, cost guard
harbor/parsing/      PDF, pasted text, .eml and .xlsx into locatable segments
harbor/extraction/   extraction contract, prompt, evidence verifier, guarded model call
harbor/intake/       intake service: validate, store the original, create case and job (ADR 0010)
harbor/api/          HTTP API (FastAPI): upload, paste, read a case, correct, resume a hold, revalidate, approval
                     preview and approve, carry forward after a rejection, reject an unsubmitted case,
                     decide an amendment or PO collision (reviewer), resume a held submission (administrator),
                     evidence locators and presigned links to originals (ADR 0025), the case audit timeline
                     (ADR 0029), submission conflicts: view, verify, resolve from evidence (ADR 0028), health
harbor/restore.py    records a restore of Harbor's database: suspects, counter gap, ended sessions (ADR 0035)
harbor/worker.py     worker loop: submit jobs first, then conflict verification lookups, then extraction (claim, parse once, reserve spend, extract,
                     persist; ADR 0011), then validation
harbor/resolution.py customer and product resolution, units, selection checks (ADR 0014)
harbor/dates.py      requested dates: reading written-out dates, finding stated delivery timing (ADR 0036)
harbor/revisions.py  immutable draft revisions: revision 1 from the worker, corrections as revisions, carry-forward
                     after a verified no-create rejection (ADR 0014, 0018, 0022)
harbor/corrections.py   typed, evidenced correction batches; review view and 409 diff (ADR 0018)
harbor/draft_views.py   extracted draft, source view (transcriptions) and effective view (instructions) (ADR 0018)
harbor/exception_history.py  append-only history of each blocker across revisions and revalidations (ADR 0018)
harbor/readiness.py  approval readiness: pending validation, report, freshness, identity, carry-forward, submission
                     conflicts, under the locks (ADR 0018, 0022)
harbor/rejection.py  reject an unsubmitted case: cancel its queued and held jobs, release its PO, one transaction
                     (ADR 0023)
harbor/link_decisions.py  decide a link: apply or dismiss an amendment, refer it, confirm or reject a PO collision,
                     close a now-equal repeat; both case rows by id, then the identity key (ADR 0024)
harbor/approval.py   approve the exact revision: approval, immutable intent and submit job in one transaction (ADR 0019)
harbor/submission.py order-1.0 business payload and command from pinned inputs; external reference (ADR 0019)
harbor/submission_jobs.py  claim and fence submit jobs; queued, lease-expired or due retries (ADR 0019, 0021)
harbor/submit_worker.py    per claim: decide from evidence, else look up, else the same key and bytes; a verified
                           rejection invalidates the approval and reopens review (ADR 0020, 0021, 0022)
harbor/retry_policy.py     backoff, Retry-After, dispatch and lookup budgets, the 30-minute window (ADR 0021)
harbor/submission_resume.py  an administrator's resume of a held submission: once per hold, same intent (ADR 0021)
harbor/conflict_resolution.py  resolve a submission conflict only to "created", from a fresh verified lookup;
                             never "not created"; verification budget per episode (ADR 0028)
harbor/conflict_verify.py    the lookup-only verification job: one lookup per claim, never a POST (ADR 0028)
harbor/dispatch_control.py   pause and resume dispatch per scope: no new POST authorized once a pause commits;
                             lookups continue (ADR 0030)
harbor/evidence.py   resolve every evidence reference of a revision to its page/line/box, cell or offsets, against
                     the parse it was verified against; drift reported per reference (ADR 0025)
harbor/originals.py  presigned GET links to an original the case holds or was granted: rate limit and audit row in
                     one transaction, committed before the URL leaves (ADR 0025)
harbor/logging_policy.py  botocore's signer never logs a presigned URL's signature or session token (ADR 0025)
harbor/timeline.py   one case's audit timeline from the append-only tables: whitelisted entries in event timestamp
                     order (not causal or commit order), paged through an expiring snapshot (ADR 0029)
harbor/states.py     the one path that changes a case's state; the database writes its audit event (ADR 0019)
harbor/validation.py commercial and stock validation of one revision; facts behind FactsSource (ADR 0015)
harbor/validation_jobs.py  validate jobs, immutable reports and exceptions (ADR 0015)
harbor/erp_facts.py  live ERP prices and stock for validation, bounded retries, unknown on failure (ADR 0016)
harbor/erp.py        destination adapter: canonical bytes, classify results and lookups by proof, verify receipts
                     (ADR 0012, 0020, 0021)
sandbox_erp/         sandbox ERP service with its own database (docs/sandbox-erp-contract.md)
migrations/          SQL migrations (python -m harbor.db)
reference/v1/        versioned reference data and MANIFEST.json (catalog, customers, prices, packaging, stock)
fixtures/            customer-facing documents rendered from the canonical cases, plus the order template
eval/canonical/      hand-written expected orders and exceptions (application code cannot read eval/)
eval/manifests/      frozen dev and held-out manifests, SHA-256 for every case and artifact
eval/extraction/     extraction gold for the dev cases (what each document says)
eval/results/spike/  Gate 0 spike records, scores and the spend ledger
config/              model price tables, model budget and caps (proposed), release targets (proposed), bucket CORS
                     rules (bucket-cors.json, changed only through scripts/bucket_cors.py apply)
docs/gate-0.md       Gate 0 contract freeze: profile, rules, targets, model and cost budget, split
docs/adr/            architecture decisions
docs/spike/          Gate 0 extraction spike report
docs/schemas/        extraction contract schema and real example outputs
scripts/             reference generator, fixture renderer, extraction gold, spike runner, measurements
```

## Sign-in

Two modes (ADR 0013). `dev-local` lets loopback requests act as one local user holding `HARBOR_DEV_ROLES`
(default `reviewer`). `okta` uses Okta OIDC: open `/auth/login`, sign in, and `/api/me` shows your roles and
capabilities; sign-in returns to `/` (or to a case named by a validated `next`, e.g.
`/auth/login?next=/cases/<id>`). `POST /auth/logout` ends the session on the server. Writes need an `Origin` header that matches the
site (browsers send it).

Okta app (created by the tenant owner in the Okta admin console):
- Applications > Create App Integration > OIDC > **Web Application**. Grant type: Authorization Code. Under client
  authentication, also tick **Require PKCE as additional verification**.
- Sign-in redirect URI `<HARBOR_PUBLIC_ORIGIN>/auth/callback`, e.g. `http://localhost:8000/auth/callback`; it must
  match the public origin exactly (add the deployed origin's later).
- Sign On tab > OpenID Connect ID Token: set **Issuer** to **Okta URL**, not Dynamic. Then **Show legacy
  configuration** > Group Claims: type **Filter**, name `groups`, **Starts with** `harbor-`. Leave *Token claims*
  empty: that dialog reserves the name `groups`. Okta leaves the claim out entirely when no group matches, so a typo
  here shows up as "groups claim absent" in the server log.
- Groups `harbor-viewer`, `harbor-reviewer`, `harbor-approver`, `harbor-administrator`, each assigned to the
  app, with users added to them. A user in none of them is refused at sign-in.
- Put the issuer (`https://<tenant>.okta.com`: the org URL, not the `-admin` console URL, which fails the issuer
  check), client ID and client secret in `.env`, set `HARBOR_AUTH_MODE=okta`,
  `HARBOR_PUBLIC_ORIGIN=http://localhost:8000` and `HARBOR_SESSION_SECRET`, then start the API on port 8000.

Kubernetes interactive access (RC1-866) is the same `okta` profile reached through a port-forward (or an HTTPS
ingress): set `HARBOR_PUBLIC_ORIGIN` to the exact origin the browser uses — `http://localhost:<forwarded port>`,
or the ingress origin — and list `<that origin>/auth/callback` among the Okta app's sign-in redirect URIs. Missing
or unsafe configuration refuses to start (`check_config`); an unreachable issuer fails sign-in closed. `dev-local`
stays what it is — true loopback only; Pod and node IPs are never added to it. The manual acceptance check is
sign-in, `/api/me` showing the mapped roles, a write, and `POST /auth/logout`, all through the forwarded origin.
CI never signs in interactively: it seeds short-lived synthetic sessions straight into its **disposable** database
with `tests/session_fixtures.py` and exercises normal cookie and `Origin` authorization — the app ships no seeding
endpoint or bypass flag.

## Review screen

The reviewer's desk (RC1-760, ADR 0026): source, normalized order and blockers side by side, the correction tray and
the approval panel. Its source is in `web/` (Vite, React, TypeScript, pdf.js). The API serves the build from its own
origin under a strict CSP whenever `web/dist/index.html` exists (or `HARBOR_WEB_DIR` points at a build); open
`http://localhost:8000/cases/<case id>`. The bucket needs CORS for the screen's origin (`scripts/bucket_cors.py`).

```sh
cd web && npm ci                             # Node 24 (.nvmrc)
npm run build                                # typecheck and build to web/dist; the API then serves it
npm test                                     # Vitest component tests against web/test-fixtures
uv run python scripts/gen_web_fixtures.py    # regenerate the contract fixtures from the real API (--check in CI)
HARBOR_BROWSER=1 uv run pytest tests/browser # Playwright end to end on the built screen (needs compose and a build;
                                             # once: uv run playwright install chromium)
```

`npm run dev` proxies `/api` and `/auth` to port 8001 for quick UI work, but it has no CSP and no pdf.js standard
fonts: the production build is the one tested.

## Commands

```sh
uv sync --all-groups
docker compose up -d --wait                  # Postgres and an S3-compatible store for local work and tests
cp .env.example .env && set -a && . ./.env && set +a
uv run python -m harbor.db                   # apply migrations
uv run python -c "import boto3,os; boto3.client('s3', endpoint_url=os.environ['HARBOR_S3_ENDPOINT_URL']).create_bucket(Bucket=os.environ['HARBOR_S3_BUCKET'])"
uv run uvicorn --factory harbor.api.app:create_app --port 8000
uv run python -m sandbox_erp.seed           # sandbox ERP: migrate its own database, seed a dataset
uv run uvicorn --factory sandbox_erp.app:create_app --port 8100   # sandbox ERP
# Once per database: bind the demo dataset (ADR 0031), as an administrator (HARBOR_DEV_ROLES=administrator locally).
curl -X POST localhost:8000/api/admin/dataset-bind -H 'Content-Type: application/json' -H 'Origin: http://localhost:8000' \
  -d '{"reason": "Bind the local demo dataset", "client_request_id": "bind-local-0001"}'
# Reset the demo dataset: POST /api/admin/dataset-reset; finish a pending one: POST .../dataset-reset/{id}/complete.
# Restoring Harbor's database from a backup (ADR 0035): follow docs/runbook.md. After pg_restore and migrate, with
# every Harbor process stopped: python -m harbor.restore record ...; then python -m harbor.restore status <id>.
uv run python -m harbor.worker               # needs ANTHROPIC_API_KEY, HARBOR_ERP_URL, HARBOR_ERP_TOKEN (and a destination
                                             # declaring the 4 capabilities); --once
uv run pytest                                # unit and integration tests (integration needs compose)
uv run pytest -n 4 -m "not serial" && uv run pytest -m serial   # the same, in parallel, as CI runs it
uv run pytest -n 4 -m "not serial" --store-durations --durations-path .test_durations   # refresh CI shard balance
docker build -t order-intake-desk . && uv run python scripts/check_image.py order-intake-desk
uv run python scripts/gen_reference.py       # regenerate catalog, prices, inventory and MANIFEST.json
uv run python scripts/render_fixtures.py     # re-render fixtures and freeze manifests (--check in CI)
uv run python scripts/gen_extraction_gold.py # regenerate PDF and .xlsx extraction gold (--check in CI)
uv run python scripts/spike.py run --model claude-haiku-5-5 --effort medium --repeat 1   # paid calls, ledger-capped
uv run python scripts/spike.py report        # score runs, apply ADR 0009's rule, write docs/spike results
uv run python scripts/measure_resolution.py  # replay frozen extractions through resolution, no model calls
uv run python scripts/measure_validation.py  # ... through resolution and validation, scored against eval/canonical
uv run python scripts/bucket_cors.py check   # bucket CORS vs config/bucket-cors.json: exit 1 on drift, never writes
uv run python scripts/bucket_cors.py apply   # operator only, by hand: write the rules, then check (ADR 0025)
```

## Configuration names

Names only: values live in `.env` locally (`.env.example` holds the local throwaway values) and as Fly secrets when
deployed. "Secret" means it is never committed, logged or pasted anywhere but the secret store.

| Name | Read by | Secret | What it is |
|---|---|---|---|
| `HARBOR_DATABASE_URL` | API, worker, migrations, restore, cost flush | yes | Harbor's Postgres |
| `HARBOR_S3_ENDPOINT_URL` | API, worker | no | S3 endpoint; unset for AWS S3, the VersityGW URL locally |
| `HARBOR_S3_PUBLIC_ENDPOINT_URL` | API | no | the exact host presigned GETs are signed for, when the browser reaches the store at a different address than the app (RC1-865); unset = the endpoint above |
| `HARBOR_S3_REGION` | API, worker | no | bucket region |
| `HARBOR_S3_BUCKET` | API, worker | no | originals bucket (private; ADR 0003, 0025) |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | API, worker (boto3) | yes | credentials scoped to that one bucket |
| `HARBOR_AUTH_MODE` | API | no | `okta` deployed; `dev-local` only on loopback, refused on Fly (ADR 0013) |
| `HARBOR_DEV_ROLES` | API | no | roles of the local user in `dev-local` |
| `HARBOR_PUBLIC_ORIGIN` | API | no | the site's origin; Okta redirect and write `Origin` check |
| `HARBOR_REDIRECT_HOSTS` | API | no | comma-separated old hostnames answered with a 308 to `HARBOR_PUBLIC_ORIGIN` |
| `HARBOR_OIDC_ISSUER`, `HARBOR_OIDC_CLIENT_ID` | API | no | Okta org URL and app client ID |
| `HARBOR_OIDC_CLIENT_SECRET` | API | yes | Okta app client secret |
| `HARBOR_SESSION_SECRET` | API | yes | session signing key, 32+ characters |
| `HARBOR_SESSION_HOURS` | API | no | session length (default 8) |
| `HARBOR_OKTA_GROUP_*` | API | no | optional group-name overrides |
| `HARBOR_SCOPE` | API, worker | no | scope name (default `harbor`) |
| `HARBOR_WEB_DIR` | API | no | built screen directory (default `web/dist`) |
| `HARBOR_LINE_EDITS` | API | no | adding and removing lines; unset (off) in every deployment |
| `HARBOR_WORKER_WAKE_URL` | API | no | the worker's wake address, called after a write (ADR 0052); set with the port or not at all |
| `HARBOR_WORKER_WAKE_PORT` | worker | no | private port for that signal; unset, the worker polls every 2 s and never goes idle |
| `HARBOR_ERP_URL` | worker, API (dataset admin), restore | no | sandbox ERP base URL |
| `HARBOR_ERP_TOKEN` | worker, API, restore | yes | Harbor's ERP service token |
| `HARBOR_ERP_RESET_TOKEN` | API, restore | yes | the reset-only credential (ADR 0031) |
| `ANTHROPIC_API_KEY` | worker | yes | model calls for extraction (about $0.002 per order, `docs/cost-report.md`) |
| `DD_API_KEY` | worker, cost flush | yes | Datadog; unset means no cost telemetry is sent |
| `DD_SITE`, `DD_ENV`, `DD_SERVICE`, `DD_VERSION` | worker, cost flush | no | Datadog site and tags |
| `SANDBOX_DATABASE_URL` | sandbox ERP, its seed | yes | the sandbox's own Postgres (ADR 0005) |
| `SANDBOX_API_TOKEN` | sandbox ERP | yes | accepts Harbor's service calls; same value as `HARBOR_ERP_TOKEN` |
| `SANDBOX_ADMIN_TOKEN` | sandbox ERP | yes | admin routes: faults, facts, fault events |
| `SANDBOX_FAULTS_ENABLED` | sandbox ERP | no | `1` turns fault injection on; absent means the routes do not exist |
| `SANDBOX_RESET_OWNER` | sandbox ERP, its seed | no | the one Harbor scope allowed to reset the dataset |
| `SANDBOX_RESET_TOKEN` | sandbox ERP | yes | reset-only credential; same value as `HARBOR_ERP_RESET_TOKEN` |

## Fault-injection record

The case study's headline quotes a recorded run, never a number typed into a doc (ADR 0046 Q5):

```sh
docker compose up -d --wait
uv run python scripts/record_fault_run.py --repeats 10    # on main, clean tree; writes eval/results/faults/run-<id>.json
```

It runs `tests/integration/test_recovery_measurement.py` with more repeats (CI runs 3) and records each case's
scenario and counts, read from the sandbox's tables and Harbor's evidence rows. No model spend. A lost response
counts only when the evidence confirms it: the destination holds the order and Harbor never recorded a first-hand
answer for it.

## Deployment

The demo runs on Fly with Neon Postgres, AWS S3 and Okta (ADR 0046 Q1). Everything in it is synthetic. Two Fly apps,
each with its own Neon database (ADR 0005):

| App | Config | Image | Processes |
|---|---|---|---|
| `order-intake-desk` | `fly.toml` | `Dockerfile` | `app` (API and screen, port 8080), `worker` |
| `order-intake-sandbox-erp` | `sandbox.fly.toml` | `sandbox.Dockerfile` (allow-list in `sandbox.Dockerfile.dockerignore`) | `app` |

Non-secret settings are in each `fly.toml` `[env]`; secrets are set once with `fly secrets set` (names in the table
above). Harbor's `HARBOR_DATABASE_URL` uses Neon's direct endpoint, not the `-pooler` one: advisory locks and the
restore drill need a session. The app's AWS key can put and get objects and list the one bucket, nothing else.

```sh
fly deploy -c sandbox.fly.toml --local-only --ha=false   # release step: migrate the sandbox, seed if none current
fly deploy --local-only --ha=false                       # release step: python -m harbor.db (migrators serialize)
uv run python scripts/bucket_cors.py apply --origin https://orders.hihelloreid.com   # operator, once
uv run python scripts/check_s3_links.py                  # operator: ADR 0025 checks against the real bucket
```

`--local-only` builds with the local Docker, which honors the per-Dockerfile ignore file. Migrations run in Fly's
release step, on one machine, before any new process starts: never run a second migrator by hand while it runs.
Then, signed in as a `harbor-administrator`, bind the dataset once (`POST /api/admin/dataset-bind`, as in Commands).

The `app` machines stop when idle and start on the next request. The worker has no HTTP service and runs until
scaled down. To stop spending: `fly scale count 0 -a order-intake-desk --process-group worker -y` and
`fly scale count 0 -a order-intake-sandbox-erp -y`; scale back to 1 to resume.

### Kubernetes

The same services deploy to Kubernetes from `charts/` (RC1-858, ADR 0049; each chart's README has its contract).
`scripts/k8s/deploy.sh` runs the ordered fresh install — prerequisites, dependencies, bucket + CORS, sandbox seed,
migrations, the one-time dataset bind, workers, smoke checks — against an explicit `--context` and `--namespace`,
idempotently: rerunning preserves the dataset and every order, and nothing in it can reset or delete anything
(RC1-870). `deploy.sh upgrade` and `rollback` enforce the release policy (RC1-871, NF-09): maintenance windows by
default, rolling only with recorded compatibility evidence, code-only rollback refused across schema changes.
Cluster tests (`tests/kubernetes`, RC1-860) run in their own workflow against a kind deployment of the images
built from the tested commit; extraction is stubbed by the external runner, never inside a Pod, and CI carries
no paid model credentials. The suite also provisions a second installation in a sibling namespace and proves
naming and data independence between the two — which is not a hostile-tenant isolation claim; that distinction
and the remaining checks are Phase 2 (vCluster) material. The operator handbook —
prerequisites, Secrets, profiles, install, upgrade and rollback policy, persistence, cleanup and
troubleshooting — is [docs/deployment/kubernetes.md](docs/deployment/kubernetes.md), and the Phase 1
acceptance evidence (scenario denominators, measured times, the bounded live-model check, failures found)
is [docs/deployment/phase1-acceptance.md](docs/deployment/phase1-acceptance.md) (RC1-861). Phase 2 runs
complete, disposable copies of the installation as vCluster evaluation environments - CLI-provisioned
([docs/deployment/vcluster.md](docs/deployment/vcluster.md)) or self-service from a vCluster Platform
template ([docs/deployment/vcluster-platform.md](docs/deployment/vcluster-platform.md)) - with its own
evidence in [docs/deployment/phase2-acceptance.md](docs/deployment/phase2-acceptance.md) (RC1-883).
