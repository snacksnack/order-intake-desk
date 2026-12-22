"""RC1-876: two independent installations of the SAME charts in one cluster, and the portability the charts
must have for that to be honest - no cluster-scoped resources, no host-cluster API access, nothing hardcoded
to a namespace or storage class.

Environment B is provisioned here, exactly as an operator would: its own namespace, its own generated
credentials (different by generation, not configuration), its own databases, bucket, dataset, session secret
and origin, installed with scripts/k8s/deploy.sh and the same chart versions as A.

What this proves is NAMING AND DATA INDEPENDENCE: two installations do not share or collide. It is NOT
hostile-tenant isolation - both share one cluster, one node pool and one kubelet, and a namespace is not a
security boundary. The checks that remain for real tenancy claims are Phase 2 (vCluster, RC1-881) material:
separate control planes, API server isolation, and resource/network containment under an adversarial tenant.
"""

import secrets
import subprocess
import time

import boto3
import httpx
import pytest
import yaml
from botocore.config import Config

from harbor.settings import Settings
from harbor.storage import ObjectStore
from tests.kubernetes import harness
from tests.kubernetes.conftest import Cluster, _rewrite

# Environment B's local ports and origin: disjoint from A's (56441-56444 and 8080) so both run side by side.
B_HARBOR_DB_PORT = 56541
B_SANDBOX_DB_PORT = 56542
B_S3_PORT = 56543
B_PUBLIC_ORIGIN = "http://localhost:8081"

CHARTS = ("demo-dependencies", "sandbox-erp", "order-intake-desk")
CLUSTER_SCOPED = {"ClusterRole", "ClusterRoleBinding", "CustomResourceDefinition", "Namespace",
                  "PersistentVolume", "StorageClass", "PriorityClass", "MutatingWebhookConfiguration",
                  "ValidatingWebhookConfiguration", "APIService"}


class EnvironmentB:
    """Environment B's plumbing, mirroring the session fixtures A gets from conftest."""

    def __init__(self, cluster: Cluster, api: httpx.Client, settings: Settings, store: ObjectStore,
                 harbor_dsn: str, sandbox_dsn: str):
        self.cluster, self.api, self.settings, self.store = cluster, api, settings, store
        self.harbor_dsn, self.sandbox_dsn = harbor_dsn, sandbox_dsn


def _ensure_secret(c: Cluster, name: str, literals: dict[str, str]) -> None:
    """Create an operator Secret with generated values, or keep the existing one (local reruns reuse the
    running installation). Values go to kubectl exactly as the operator's own commands would; never printed."""
    if c.kubectl("get", "secret", name, check=False).returncode == 0:
        return
    c.kubectl("create", "secret", "generic", name,
              *[f"--from-literal={k}={v}" for k, v in literals.items()])


def _provision_b(cluster_a: Cluster) -> Cluster:
    b = Cluster(namespace=f"{cluster_a.namespace}-b", public_origin=B_PUBLIC_ORIGIN)
    create = subprocess.run(["kubectl", "--context", b.context, "create", "namespace", b.namespace],
                            capture_output=True, text=True)
    assert create.returncode == 0 or "AlreadyExists" in create.stderr, create.stderr

    # B's credentials: same Secret names (names are namespaced), freshly generated values.
    pw_h, pw_s, sk = secrets.token_hex(16), secrets.token_hex(16), secrets.token_hex(16)
    t_api, t_adm, t_rst = secrets.token_hex(16), secrets.token_hex(16), secrets.token_hex(16)
    _ensure_secret(b, "demo-harbor-db", {"password": pw_h})
    _ensure_secret(b, "demo-sandbox-db", {"password": pw_s})
    _ensure_secret(b, "demo-versitygw", {"root-access-key": "harbor-ci-b", "root-secret-key": sk})
    _ensure_secret(b, "sandbox-credentials", {
        "database-url": f"postgresql://sandbox:{pw_s}@demo-sandbox-db:5432/sandbox",
        "api-token": t_api, "admin-token": t_adm, "reset-token": t_rst})
    _ensure_secret(b, "harbor-credentials", {
        "database-url": f"postgresql://harbor:{pw_h}@demo-harbor-db:5432/harbor",
        "aws-access-key-id": "harbor-ci-b", "aws-secret-access-key": sk,
        "oidc-client-secret": "unused", "session-secret": secrets.token_hex(32),
        "erp-token": t_api, "erp-reset-token": t_rst,
        "anthropic-api-key": "ci-dummy-model-key-never-used"})

    out = harness.run_deploy(
        b, "install",
        "--deps-values", "charts/demo-dependencies/examples/local-kind.yaml",
        "--erp-values", "charts/sandbox-erp/examples/local-kind.yaml",
        "--erp-values", "tests/kubernetes/values/erp-ci.yaml",
        "--app-values", "charts/order-intake-desk/examples/local-kind.yaml",
        "--app-values", "tests/kubernetes/values/app-ci-b.yaml")
    assert out.returncode == 0, f"environment B install failed:\n{out.stdout}\n{out.stderr}"
    return b


@pytest.fixture(scope="module")
def env_b(cluster, request):
    """A second complete installation, provisioned by this suite acting as B's operator."""
    b = _provision_b(cluster)
    request.addfinalizer(b.close)   # a later setup failure must not leak forwards onto B's ports
    b.forward(f"{b.deps_release}-harbor-db", B_HARBOR_DB_PORT, 5432)
    b.forward(f"{b.deps_release}-sandbox-db", B_SANDBOX_DB_PORT, 5432)
    b.forward(f"{b.deps_release}-versitygw", B_S3_PORT, 7070)
    b.ensure_api_forward()

    harbor_dsn = _rewrite(b.secret_value("harbor-credentials", "database-url"), B_HARBOR_DB_PORT)
    sandbox_dsn = _rewrite(b.secret_value("sandbox-credentials", "database-url"), B_SANDBOX_DB_PORT)
    config = b.kubectl("get", "configmap", f"{b.app_fullname()}-config", "-o",
                       "go-template={{index .data \"HARBOR_S3_BUCKET\"}} "
                       "{{index .data \"HARBOR_S3_REGION\"}}").stdout.split()
    settings = Settings(database_url=harbor_dsn, s3_bucket=config[0], s3_region=config[1],
                        s3_endpoint_url=f"http://127.0.0.1:{B_S3_PORT}", auth_mode="")
    # B's store client carries B's credentials explicitly, so A's env-level AWS credentials never bleed in.
    client = boto3.client("s3", region_name=config[1], endpoint_url=f"http://127.0.0.1:{B_S3_PORT}",
                          aws_access_key_id=b.secret_value("harbor-credentials", "aws-access-key-id"),
                          aws_secret_access_key=b.secret_value("harbor-credentials", "aws-secret-access-key"),
                          config=Config(signature_version="s3v4"))
    with httpx.Client(base_url=b.public_origin, headers={"Origin": b.public_origin}, timeout=30) as api:
        yield EnvironmentB(b, api, settings, ObjectStore(settings, client=client), harbor_dsn, sandbox_dsn)


def dataset_identity(api) -> str:
    r = api.get("/api/admin/dataset")
    assert r.status_code == 200, r.text
    return (r.json().get("open") or {}).get("dataset")


def submit_one(cluster, api, settings, harbor_dsn, sandbox_dsn, store=None) -> dict:
    (case,) = harness.prepare_cases(cluster, api, settings, harbor_dsn, 1, store=store)
    cluster.scale_workers(1)
    harness.make_approvable(api, case)
    harness.approve(api, case["case_id"], case["preview"])
    harness.wait_case(api, case["case_id"], {"submitted"})
    assert len(harness.destination(sandbox_dsn, case["external_ref"])["orders"]) == 1
    return case


def order_count(sandbox_dsn: str) -> int:
    with harness.connect(sandbox_dsn) as conn:
        return conn.execute("SELECT count(*) AS n FROM orders").fetchone()["n"]


def test_rendered_charts_are_namespace_portable():
    """Every chart renders with its example profile into resources a plain namespace admin can apply: nothing
    cluster-scoped, no namespace or storage class baked in, and no Pod ever mounts a cluster API token."""
    for chart in CHARTS:
        rendered = subprocess.run(
            ["helm", "template", "probe", str(harness.REPO / "charts" / chart),
             "-f", str(harness.REPO / "charts" / chart / "examples" / "local-kind.yaml")],
            capture_output=True, text=True, check=True).stdout
        docs = [d for d in yaml.safe_load_all(rendered) if d]
        assert docs, chart
        pod_specs = 0
        for doc in docs:
            kind = doc["kind"]
            assert kind not in CLUSTER_SCOPED, f"{chart} renders cluster-scoped {kind}"
            assert "namespace" not in doc["metadata"], f"{chart} hardcodes a namespace on {kind}"
            assert kind not in ("Role", "RoleBinding"), f"{chart} grants cluster API access via {kind}"
            spec = doc.get("spec", {})
            for claim in spec.get("volumeClaimTemplates", []):
                assert "storageClassName" not in claim["spec"], f"{chart} pins a storage class"
            pod = doc if kind == "Pod" else (
                spec.get("template") or spec.get("jobTemplate", {}).get("spec", {}).get("template"))
            if pod:
                pod_specs += 1
                assert pod["spec"]["automountServiceAccountToken"] is False, \
                    f"{chart} {kind} would mount a cluster API token"
        assert pod_specs, f"{chart} rendered no workloads"


def test_both_environments_complete_the_workflow(cluster, api, runner_settings, harbor_dsn, sandbox_dsn, env_b):
    """The same charts, twice: each installation runs the whole synthetic workflow against its own data."""
    case_a = submit_one(cluster, api, runner_settings, harbor_dsn, sandbox_dsn)
    case_b = submit_one(env_b.cluster, env_b.api, env_b.settings, env_b.harbor_dsn, env_b.sandbox_dsn,
                        store=env_b.store)

    # Separate datasets and separate data: neither installation ever sees the other's order.
    assert dataset_identity(api) != dataset_identity(env_b.api)
    assert harness.destination(sandbox_dsn, case_b["external_ref"])["orders"] == []
    assert harness.destination(env_b.sandbox_dsn, case_a["external_ref"])["orders"] == []


def test_operating_on_a_never_touches_b(cluster, api, runner_settings, harbor_dsn, sandbox_dsn, env_b):
    """A maintenance upgrade and a full uninstall/reinstall of A, through the supported tooling, while B's
    dataset identity, order count and workflow availability never move."""
    app_values = ("--app-values", "charts/order-intake-desk/examples/local-kind.yaml",
                  "--app-values", "tests/kubernetes/values/app-ci.yaml")
    before = {"dataset": dataset_identity(env_b.api), "orders": order_count(env_b.sandbox_dsn)}

    def b_unmoved():
        assert dataset_identity(env_b.api) == before["dataset"]
        assert order_count(env_b.sandbox_dsn) == before["orders"]
        assert env_b.api.get("/readyz").status_code == 200

    out = harness.run_deploy(cluster, "upgrade", *app_values, needs_api_port=True)
    cluster.ensure_api_forward()
    assert out.returncode == 0, out.stdout + out.stderr
    b_unmoved()

    # The sharpest supported operation: A's app releases removed entirely, then reinstalled.
    gone = subprocess.run([str(harness.REPO / "scripts" / "k8s" / "diagnose.sh"), "cleanup-app",
                           "--context", cluster.context, "--namespace", cluster.namespace],
                          capture_output=True, text=True, cwd=harness.REPO)
    assert gone.returncode == 0, gone.stdout + gone.stderr
    deadline = time.monotonic() + 120
    while cluster.kubectl("get", f"deployment/{cluster.app_fullname()}-api", check=False).returncode == 0:
        assert time.monotonic() < deadline, "A's API deployment survived cleanup-app"
        time.sleep(2)
    b_unmoved()

    out = harness.run_deploy(cluster, "install",
                             "--deps-values", "charts/demo-dependencies/examples/local-kind.yaml",
                             "--erp-values", "charts/sandbox-erp/examples/local-kind.yaml",
                             "--erp-values", "tests/kubernetes/values/erp-ci.yaml",
                             *app_values, needs_api_port=True)
    cluster.ensure_api_forward()
    assert out.returncode == 0, out.stdout + out.stderr
    b_unmoved()

    # Both still work end to end afterward: availability, not just untouched rows.
    submit_one(env_b.cluster, env_b.api, env_b.settings, env_b.harbor_dsn, env_b.sandbox_dsn,
               store=env_b.store)
    submit_one(cluster, api, runner_settings, harbor_dsn, sandbox_dsn)
