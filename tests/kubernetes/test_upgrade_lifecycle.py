"""RC1-875: the release lifecycle on the real deployment, through the operator's own tooling (deploy.sh,
RC1-871): a compatible maintenance upgrade passes, a compatible rollback passes, an incompatible rollback is
refused, and a failing migration blocks the candidate rollout while the running release keeps serving.

The four tests are one sequence: the upgrade writes the deploy record the rollbacks decide against."""

import subprocess
import time

from tests.kubernetes import harness

APP_VALUES = ("--app-values", "charts/order-intake-desk/examples/local-kind.yaml",
              "--app-values", "tests/kubernetes/values/app-ci.yaml")


def dataset_identity(api) -> str:
    r = api.get("/api/admin/dataset")
    assert r.status_code == 200, r.text
    return (r.json().get("open") or {}).get("dataset")


def test_maintenance_upgrade_passes(cluster, api, runner_settings, harbor_dsn, sandbox_dsn):
    # A submitted case first: the upgrade must carry it, and the dataset, across unchanged.
    (case,) = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 1)
    cluster.scale_workers(1)
    harness.make_approvable(api, case)
    harness.approve(api, case["case_id"], case["preview"])
    harness.wait_case(api, case["case_id"], {"submitted"})
    before = dataset_identity(api)

    out = harness.run_deploy(cluster, "upgrade", *APP_VALUES, needs_api_port=True)
    cluster.ensure_api_forward()
    assert out.returncode == 0, out.stdout + out.stderr
    assert "dispatch resume: ok" in out.stdout, out.stdout     # the window closed properly
    assert dataset_identity(api) == before
    harness.wait_case(api, case["case_id"], {"submitted"}, timeout=30)
    assert len(harness.destination(sandbox_dsn, case["external_ref"])["orders"]) == 1


def test_compatible_rollback_passes(cluster, api):
    before = dataset_identity(api)
    out = harness.run_deploy(cluster, "rollback", *APP_VALUES, needs_api_port=True)
    cluster.ensure_api_forward()
    assert out.returncode == 0, out.stdout + out.stderr
    assert "code-only rollback" in out.stdout, out.stdout      # the compatibility gate said yes
    assert dataset_identity(api) == before


def test_incompatible_rollback_is_refused(cluster, api):
    # Make the record claim fewer applied migrations than the database has: exactly what a rollback across a
    # schema change looks like. The refusal must name the moved schema; nothing may change.
    record = f"{cluster.app_release}-deploy-record"
    migrations = cluster.kubectl("get", "configmap", record, "-o",
                                 "go-template={{index .data \"migrations\"}}").stdout.strip().splitlines()
    cluster.kubectl("patch", "configmap", record, "--type", "merge", "-p",
                    '{"data": {"migrations": "' + "\\n".join(migrations[:-1]) + '"}}')
    out = harness.run_deploy(cluster, "rollback", *APP_VALUES, needs_api_port=True)
    cluster.ensure_api_forward()
    assert out.returncode != 0
    assert "rollback refused" in out.stderr, out.stderr
    assert migrations[-1] in out.stdout, out.stdout            # the refusal names the moved migration


def test_failed_migration_blocks_candidate_rollout(cluster, api):
    (pod,) = [p for p in cluster.kubectl(
        "get", "pods", "-l", f"app.kubernetes.io/instance={cluster.app_release},app.kubernetes.io/component=api",
        "-o", "go-template={{range .items}}{{.metadata.name}} {{end}}").stdout.split()]
    # Not deploy.sh's fault path: break the migrator's Secret reference directly, as a bad candidate would.
    bad = subprocess.run(["helm", "--kube-context", cluster.context, "-n", cluster.namespace,
                          "upgrade", cluster.app_release, str(harness.REPO / "charts" / "order-intake-desk"),
                          "-f", str(harness.REPO / "charts/order-intake-desk/examples/local-kind.yaml"),
                          "-f", str(harness.REPO / "tests/kubernetes/values/app-ci.yaml"),
                          "--set", "migrator.secretKeys.databaseUrl=no-such-key",
                          "--set", "migrator.activeDeadlineSeconds=30",
                          "--wait", "--timeout", "90s"], capture_output=True, text=True)
    assert bad.returncode != 0, bad.stdout                     # the candidate was refused
    assert "pre-upgrade hooks failed" in bad.stderr + bad.stdout

    # The running release never moved: same API Pod, still ready, still serving.
    cluster.ensure_api_forward()
    pods_now = cluster.kubectl("get", "pods", "-l",
                               f"app.kubernetes.io/instance={cluster.app_release},"
                               "app.kubernetes.io/component=api", "-o",
                               "go-template={{range .items}}{{.metadata.name}} {{end}}").stdout.split()
    assert pods_now == [pod], (pod, pods_now)
    deadline = time.monotonic() + 30
    while api.get("/readyz").status_code != 200:
        assert time.monotonic() < deadline, "the surviving release lost readiness"
        time.sleep(2)

    # Recovery is an ordinary roll-forward with a good candidate.
    out = harness.run_deploy(cluster, "app", *APP_VALUES, needs_api_port=True)
    cluster.ensure_api_forward()
    assert out.returncode == 0, out.stdout + out.stderr
    assert api.get("/readyz").status_code == 200
