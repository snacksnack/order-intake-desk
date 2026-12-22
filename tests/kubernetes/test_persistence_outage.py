"""RC1-875: persistence across Pod restarts and dependency outages, on the real deployment.

Restarting every stateful Pod must lose nothing (the PVCs are the state, RC1-868); a redeploy must not reseed
(ADR 0031). A dependency outage must fail readiness - and only readiness: the API's liveness probe never touches
a dependency (RC1-863), so there is no restart storm to ride out, and recovery is observed, not manufactured."""

import hashlib
import time

import httpx

from tests.kubernetes import harness
from tests.kubernetes.conftest import HARBOR_DB_PORT, S3_PORT, SANDBOX_DB_PORT


def dataset_identity(api) -> str:
    r = api.get("/api/admin/dataset")
    assert r.status_code == 200, r.text
    return (r.json().get("open") or {}).get("dataset")


def restore_forwards(cluster) -> None:
    """After Pod restarts every forward is suspect (a broken tunnel can look alive): re-take them all."""
    cluster.refresh_forward(f"{cluster.deps_release}-harbor-db", HARBOR_DB_PORT, 5432)
    cluster.refresh_forward(f"{cluster.deps_release}-sandbox-db", SANDBOX_DB_PORT, 5432)
    cluster.refresh_forward(f"{cluster.deps_release}-versitygw", S3_PORT, 7070)
    cluster.stop_forward(cluster.app_fullname(), cluster.app_port())
    cluster.ensure_api_forward()


def wait_readyz(api, cluster, ok: bool, timeout: int = 90) -> dict:
    deadline = time.monotonic() + timeout
    body = None
    while time.monotonic() < deadline:
        cluster.ensure_api_forward()
        try:
            r = api.get("/readyz")
        except httpx.HTTPError:
            time.sleep(2)
            continue
        body = r.json()
        if (r.status_code == 200) == ok:
            return body
        time.sleep(2)
    raise AssertionError(f"readyz never became {'ready' if ok else 'unready'} in {timeout}s: {body}")


def test_restarting_every_stateful_pod_loses_nothing(cluster, api, runner_settings, harbor_dsn, sandbox_dsn):
    # One case all the way through, plus the evidence we expect to survive.
    (case,) = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 1)
    cluster.scale_workers(1)
    harness.make_approvable(api, case)
    harness.approve(api, case["case_id"], case["preview"])
    harness.wait_case(api, case["case_id"], {"submitted"})
    ref = case["external_ref"]
    before = {"dataset": dataset_identity(api), "truth": harness.destination(sandbox_dsn, ref),
              "evidence": harness.submission_evidence(harbor_dsn, case["case_id"])}
    assert len(before["truth"]["orders"]) == 1

    # Restart the API and every stateful dependency: both databases and the object store.
    for sts in ("harbor-db", "sandbox-db", "versitygw"):
        cluster.kubectl("delete", "pod", f"{cluster.deps_release}-{sts}-0", "--wait=false")
    cluster.kubectl("rollout", "restart", f"deployment/{cluster.app_fullname()}-api")
    for sts in ("harbor-db", "sandbox-db", "versitygw"):
        cluster.kubectl("rollout", "status", f"statefulset/{cluster.deps_release}-{sts}", "--timeout=180s")
    cluster.kubectl("rollout", "status", f"deployment/{cluster.app_fullname()}-api", "--timeout=180s")
    restore_forwards(cluster)
    wait_readyz(api, cluster, ok=True)

    # Nothing moved: approved intent, destination order, original bytes and dataset identity all survive.
    assert dataset_identity(api) == before["dataset"]
    harness.wait_case(api, case["case_id"], {"submitted"}, timeout=30)
    after = harness.destination(sandbox_dsn, ref)
    assert after["orders"] == before["truth"]["orders"]
    assert after["received"] == before["truth"]["received"]
    ev = harness.submission_evidence(harbor_dsn, case["case_id"])
    assert ev["intent"]["status"] == before["evidence"]["intent"]["status"]
    sha = hashlib.sha256(case["pdf"]).hexdigest()
    link = api.post(f"/api/cases/{case['case_id']}/originals/{sha}/link")
    assert link.status_code == 200, link.text
    assert httpx.get(link.json()["url"]).content == case["pdf"]   # the original's bytes, from the restarted store

    # Redeploy does not reseed: the erp release's seed hook reruns and leaves the dataset alone (ADR 0031).
    out = harness.run_deploy(cluster, "erp",
                             "--erp-values", "charts/sandbox-erp/examples/local-kind.yaml",
                             "--erp-values", "tests/kubernetes/values/erp-ci.yaml")
    assert out.returncode == 0, out.stderr
    assert dataset_identity(api) == before["dataset"]
    assert harness.destination(sandbox_dsn, ref)["orders"] == before["truth"]["orders"]


def test_dependency_outage_fails_readiness_without_restart_storm(cluster, api, runner_settings, harbor_dsn,
                                                                 sandbox_dsn):
    outages = (("harbor-db", "database"), ("versitygw", "object_store"))
    for sts, key in outages:
        restarts = cluster.api_restart_count()
        cluster.scale_statefulset(f"{cluster.deps_release}-{sts}", 0)
        body = wait_readyz(api, cluster, ok=False)
        assert body[key] is False, body

        # Hold the outage: readiness stays false, the API Pod is NOT restarted (liveness never touches
        # a dependency, RC1-863), so there is no dependency-driven restart storm.
        hold_until = time.monotonic() + 30
        while time.monotonic() < hold_until:
            assert cluster.api_restart_count() == restarts
            r = api.get("/readyz")
            assert r.status_code == 503 and r.json()[key] is False
            time.sleep(5)

        cluster.scale_statefulset(f"{cluster.deps_release}-{sts}", 1)
        restore_forwards(cluster)
        wait_readyz(api, cluster, ok=True)
        assert cluster.api_restart_count() == restarts, f"the API was restarted during the {sts} outage"

    # Documented recovery, observed: after both outages the whole pipeline still works end to end.
    (case,) = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 1)
    cluster.scale_workers(1)
    harness.make_approvable(api, case)
    harness.approve(api, case["case_id"], case["preview"])
    harness.wait_case(api, case["case_id"], {"submitted"})
    assert len(harness.destination(sandbox_dsn, case["external_ref"])["orders"]) == 1
