# Demo recordings

Three sets: the product demos (1-4, RC1-757) on the deployed desk, the Kubernetes operator demos (5-8,
RC1-878) on a real local cluster, and the vCluster evaluation-environment demos (9-12, RC1-883) on the
live Phase 2 environments.

## Product demos (RC1-757)

Four screen recordings of the deployed desk and its sandbox ERP, made by `scripts/demo/record.py` on cases seeded
by `scripts/demo/seed_cases.py`. Each has a transcript with its captions and the facts read from the API during the
recording (revisions, statuses, timeline entries, hashes, counts). Synthetic data only: Harbor Office Supply and its
customers are fictional.

Captions appear three ways: drawn on screen in the desk's style (so they show with subtitles off), as a WebVTT file
next to each video (`NN-scene.vtt`, for a web player's captions track), and as an English subtitle track inside each
mp4. All three come from the same timed captions as the transcript.

| # | Video | Transcript | Shows |
|---|---|---|---|
| 1 | [01-clean.mp4](01-clean.mp4) | [01-clean.md](01-clean.md) | A PDF order with evidence, approved, created once; Harbor's command hash matches the ERP's record |
| 2 | [02-exception.mp4](02-exception.mp4) | [02-exception.md](02-exception.md) | A pasted email with four blockers, two evidenced corrections, and an approval refused as stale |
| 3 | [03-lost.mp4](03-lost.mp4) | [03-lost.md](03-lost.md) | The ERP commits and drops its reply: `outcome_unknown`, confirmed by lookup, one order and one create request |
| 4 | [04-declining.mp4](04-declining.mp4) | [04-declining.md](04-declining.md) | Unsupported freight terms block approval; a scanned PDF is refused at upload |

To re-record: `uv run python scripts/demo/login.py` (or `--from-cookie`), then
`uv run python scripts/demo/seed_cases.py --reset` and `uv run python scripts/demo/record.py`. The scenes approve
cases, so seed again before each full run. Scenes 2 and 3 share one case and run in that order.

What the recordings do not show: the screen has no upload form (intake goes through the API), it does not follow a
submission live (the recorder reloads it), and pasted email carries no trusted sender, so the customer is chosen by
a reviewer. Uploaded `.eml` (RC1-755) and the review inbox (RC1-756) are not built.

## Kubernetes operator demos (RC1-878)

Four recordings of the Phase 1 Kubernetes deployment (docs/deployment/kubernetes.md), made by
`scripts/demo/record_k8s.py` against a kind cluster: it creates two fresh namespaces, runs every command shown in a
terminal pane rendered into the recorded page (output streamed as it arrives, so the timings are real), and drives
the one browser scene through a kubectl port-forward on the exact configured origin. Database evidence is read on
camera with `kubectl exec ... psql`. Same caption treatment as the product demos; each transcript records every
command's exit and the facts read. No paid model or Datadog credential exists in the demo namespaces; extraction is
the test runner's stub (ADR 0008 keeps stubs out of the images, so the runner claims extract jobs directly).

| # | Video | Transcript | Shows |
|---|---|---|---|
| 5 | [05-k8s-install.mp4](05-k8s-install.mp4) | [05-k8s-install.md](05-k8s-install.md) | An empty namespace, operator Secrets (names only), and `deploy.sh install` to ready and smoke-checked |
| 6 | [06-k8s-review.mp4](06-k8s-review.mp4) | [06-k8s-review.md](06-k8s-review.md) | Review and approval through the forwarded origin; the one order shown at the sandbox ERP |
| 7 | [07-k8s-recovery.mp4](07-k8s-recovery.mp4) | [07-k8s-recovery.md](07-k8s-recovery.md) | The ERP commits, the worker is force-killed holding the reply; the 120 s lease is waited out for real, a fenced lookup confirms: one order |
| 8 | [08-k8s-upgrade.mp4](08-k8s-upgrade.mp4) | [08-k8s-upgrade.md](08-k8s-upgrade.md) | A maintenance-window `deploy.sh upgrade` of installation A; installation B's dataset identity and counts unmoved throughout |

To re-record: `uv run python scripts/demo/record_k8s.py` (images loaded in the cluster as `:ci`; scenes share one
installation and run in order; the script recreates the `demo-k8s` namespaces each full run). The claims are the
narrow ones from docs/deployment/phase1-acceptance.md: one order per approved intent in the recorded scenarios,
not "exactly-once", and namespace independence is not a hostile-tenant isolation claim.

## vCluster evaluation-environment demos (RC1-883)

Four recordings of the Phase 2 virtual-cluster environments (docs/deployment/phase2-acceptance.md), made by
`scripts/demo/record_vcluster.py` against the LIVE environments - eval-a/eval-b (provisioned by
`scripts/k8s/vcluster.sh`) and eval-c (provisioned from the vCluster Platform template, free tier). Same
terminal-pane and caption treatment as the Phase 1 set; every command shown runs during the recording, database
evidence is read on camera with `kubectl exec ... psql` against each environment's own database, and the last
scene ends in the platform UI. Takes that fail their own claim (a moved environment, a restarted API Pod, an
unrecovered readiness check) refuse to publish.

| # | Video | Transcript | Shows |
|---|---|---|---|
| 9 | [09-vcluster-environments.mp4](09-vcluster-environments.mp4) | [09-vcluster-environments.md](09-vcluster-environments.md) | Three complete installations on one host: same release and Secret names everywhere, each behind its own API server (virtual v1.36.8 on a v1.37.0 host), three distinct dataset identities |
| 10 | [10-vcluster-outage.mp4](10-vcluster-outage.mp4) | [10-vcluster-outage.md](10-vcluster-outage.md) | eval-a's database scaled to zero through its own API server: `/readyz` names the dependency, the API Pod never restarts, recovery is the scale back |
| 11 | [11-vcluster-independence.mp4](11-vcluster-independence.mp4) | [11-vcluster-independence.md](11-vcluster-independence.md) | A full maintenance-window `deploy.sh upgrade` of eval-a (76 s) while eval-b's dataset identity and counts stay byte-identical |
| 12 | [12-vcluster-platform.mp4](12-vcluster-platform.mp4) | [12-vcluster-platform.md](12-vcluster-platform.md) | The platform environment deleted whole and reprovisioned from the `oid-eval-env` template in 77 s - create, four Apps, bind, smoke - then shown running in the platform UI |

To re-record: `uv run python scripts/demo/record_vcluster.py` (all three environments provisioned and healthy,
the platform port-forward up on localhost:59000; scenes are independent takes). The claims are
docs/deployment/phase2-acceptance.md's: independent control planes and disjoint data, not hostile-tenant
isolation.
