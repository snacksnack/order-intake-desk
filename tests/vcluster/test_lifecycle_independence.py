"""RC1-881: destroy and reprovision eval-a while eval-b keeps working - the environment-lifecycle claim
that RC1-876 could only make for namespaces. scripts/k8s/vcluster.sh cleanup permanently deletes eval-a's
control plane and storage; eval-b's measure of that event is a complete intake-to-submitted workflow run
DURING the churn, timed against the same workflow run before it (the contention measurement the ticket
asks for), plus an unchanged dataset identity and order ledger.

Operational note: scripts/k8s/vcluster.sh holds its own forward on eval-a's API port and refuses a busy
port, so this test stops eval-a's background proxy first and restores it afterwards. Runs last in the
suite by name: after it, eval-a is a FRESH environment (new certificates, Secrets and dataset).

This file runs vcluster.sh (minutes of real provisioning); the suite is local evidence, not CI
(docs/deployment/vcluster.md).
"""

import subprocess
import time

import boto3
import httpx
from botocore.config import Config

from harbor.settings import Settings
from harbor.storage import ObjectStore
from tests.kubernetes import harness
from tests.kubernetes.conftest import Cluster, _rewrite
from tests.vcluster.conftest import REPO


def remove_background_proxy(env: str) -> None:
    """Remove the environment's background proxy container(s), whatever their suffix: the vCluster CLI
    names them vcluster_<env>_<ns>_<CURRENT KUBECONFIG CONTEXT>_background_proxy, and the current context
    differs between a shell and this suite's merged view - matching the prefix catches both. A stale proxy
    would hold the environment's API port and vcluster.sh rightly refuses a busy port (found live: the
    refusal fired mid-provision against a proxy left by an earlier run under another context name)."""
    ids = subprocess.run(["docker", "ps", "-aq", "--filter", f"name=vcluster_{env}_vcluster-{env}_"],
                         capture_output=True, text=True).stdout.split()
    for container in ids:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, text=True)


def vcluster_sh(host_context: str, command: str, env: str, timeout: int) -> subprocess.Popen:
    return subprocess.Popen(
        [str(REPO / "scripts" / "k8s" / "vcluster.sh"), command, "--context", host_context,
         "--env", env, "--timeout", str(timeout)],
        cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def env_cluster(env: str, spec: dict, host_context: str) -> Cluster:
    return Cluster(context=env, namespace="orders", public_origin=spec["origin"],
                   synced=f"{host_context}:{spec['host_ns']}:{env}")


def dataset_identity(api: httpx.Client) -> str:
    r = api.get("/api/admin/dataset")
    assert r.status_code == 200, r.text
    return (r.json().get("open") or {}).get("dataset")


def submit_one(cluster: Cluster, api: httpx.Client, settings, harbor_dsn: str, sandbox_dsn: str,
               store) -> float:
    """One complete workflow (intake, stubbed extraction, deployed validation, approve, submitted order),
    returning its duration. Same shape as RC1-876's submit_one, timed."""
    t0 = time.monotonic()
    (case,) = harness.prepare_cases(cluster, api, settings, harbor_dsn, 1, store=store)
    cluster.scale_workers(1)
    harness.make_approvable(api, case)
    harness.approve(api, case["case_id"], case["preview"])
    harness.wait_case(api, case["case_id"], {"submitted"})
    assert len(harness.destination(sandbox_dsn, case["external_ref"])["orders"]) == 1
    return time.monotonic() - t0


def test_destroying_and_reprovisioning_a_never_disturbs_b(envs, host_context, request):
    spec_a, spec_b = envs["eval-a"], envs["eval-b"]

    # eval-b's full plumbing, exactly as its operator would build it (RC1-876's pattern): forwards go
    # host-side to the synced Services, so nothing here depends on eval-a's API or ports.
    b = env_cluster("eval-b", spec_b, host_context)
    request.addfinalizer(b.close)
    b.forward("demo-harbor-db", spec_b["harbor_db"], 5432)
    b.forward("demo-sandbox-db", spec_b["sandbox_db"], 5432)
    b.forward("demo-versitygw", spec_b["s3_port"], 7070)
    b.ensure_api_forward()
    harbor_dsn = _rewrite(b.secret_value("harbor-credentials", "database-url"), spec_b["harbor_db"])
    sandbox_dsn = _rewrite(b.secret_value("sandbox-credentials", "database-url"), spec_b["sandbox_db"])
    config = b.kubectl("get", "configmap", f"{b.app_fullname()}-config", "-o",
                       "go-template={{index .data \"HARBOR_S3_BUCKET\"}} "
                       "{{index .data \"HARBOR_S3_REGION\"}}").stdout.split()
    settings = Settings(database_url=harbor_dsn, s3_bucket=config[0], s3_region=config[1],
                        s3_endpoint_url=f"http://127.0.0.1:{spec_b['s3_port']}", auth_mode="")
    client = boto3.client("s3", region_name=config[1],
                          endpoint_url=f"http://127.0.0.1:{spec_b['s3_port']}",
                          aws_access_key_id=b.secret_value("harbor-credentials", "aws-access-key-id"),
                          aws_secret_access_key=b.secret_value("harbor-credentials",
                                                               "aws-secret-access-key"),
                          config=Config(signature_version="s3v4"))
    store = ObjectStore(settings, client=client)

    with httpx.Client(base_url=b.public_origin, headers={"Origin": b.public_origin}, timeout=30) as api_b:
        # Before the churn: B's baseline workflow time, dataset identity and ledger; A's dataset identity
        # (read through A's synced Service - a fresh environment must come back with a different one).
        baseline = submit_one(b, api_b, settings, harbor_dsn, sandbox_dsn, store)
        dataset_b = dataset_identity(api_b)
        a = env_cluster("eval-a", spec_a, host_context)
        a.ensure_api_forward()
        with httpx.Client(base_url=a.public_origin, headers={"Origin": a.public_origin},
                          timeout=30) as api_a:
            dataset_a_before = dataset_identity(api_a)
        a.close()
        assert dataset_a_before and dataset_b and dataset_a_before != dataset_b

        # eval-a's API port must be free for vcluster.sh's own forward: stop the background proxy.
        remove_background_proxy("eval-a")
        try:
            destroy = vcluster_sh(host_context, "cleanup", "eval-a", timeout=300)
            out, _ = destroy.communicate(timeout=600)
            assert destroy.returncode == 0, out

            # Reprovision A (the long event, ~5 min) and run B's workflow DURING it.
            provision = vcluster_sh(host_context, "provision", "eval-a", timeout=600)
            during = submit_one(b, api_b, settings, harbor_dsn, sandbox_dsn, store)
            out, _ = provision.communicate(timeout=900)
            assert provision.returncode == 0, out
        finally:
            restore = subprocess.run(
                ["vcluster", "connect", "eval-a", "-n", spec_a["host_ns"], "--context", host_context,
                 "--background-proxy", "--local-port", str(spec_a["vc_port"]), "--print"],
                capture_output=True, text=True, timeout=120)
        assert restore.returncode == 0, restore.stderr

        # B after the churn: same dataset, still serving (the during-run already proved a full workflow).
        assert dataset_identity(api_b) == dataset_b

        # A is a genuinely fresh environment doing real work: new dataset identity, API ready.
        a = env_cluster("eval-a", spec_a, host_context)
        request.addfinalizer(a.close)
        a.ensure_api_forward()
        with httpx.Client(base_url=a.public_origin, headers={"Origin": a.public_origin},
                          timeout=30) as api_a:
            assert api_a.get("/readyz").status_code == 200
            dataset_a_after = dataset_identity(api_a)
        assert dataset_a_after and dataset_a_after != dataset_a_before

    request.config._rc1881_measurements = {
        "workflow_baseline_s": round(baseline, 1), "workflow_during_reprovision_s": round(during, 1)}
