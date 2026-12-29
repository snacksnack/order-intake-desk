"""RC1-881 harness: boundary and lifecycle verification across the two vCluster evaluation environments.

Unlike tests/kubernetes (which drives ONE installation from inside its own cluster view), this suite stands
on the HOST and looks at both environments at once: eval-a and eval-b, each a vCluster (ADR 0050) whose
application namespace is `orders`. It verifies what Phase 1 could only name as remaining work
(tests/kubernetes/test_independent_installations.py): separate control planes, API server isolation, and
the honest limits of resource/network containment on this host (kindnet enforces no NetworkPolicy).

Environment contract (the suite FAILS - never skips - without it):
  HARBOR_VCLUSTER=1     the collection gate (tests/conftest.py)
  K8S_HOST_CONTEXT      the host cluster's kube-context (e.g. kind-oid)
Both environments must be provisioned (scripts/k8s/vcluster.sh provision) with kubeconfigs in .vcluster/,
and each virtual API server reachable at its exportKubeConfig port (58440 / 58540) - the stable way is the
vCluster CLI's background proxy (docs/deployment/vcluster.md), because a kubectl port-forward tunnel dies
on its first broken stream. The lifecycle test stops and restores eval-a's background proxy itself while it
runs scripts/k8s/vcluster.sh (whose own forward refuses a busy port).

KUBECONFIG handling: the suite needs the host context and both virtual contexts in one view, so it extends
KUBECONFIG with both .vcluster files. Data-plane forwards (databases, object store, app) go host-side to
the synced Services, exactly as tests/kubernetes does with K8S_SYNCED_FORWARDS (same reason: one broken
stream must not take every forward down).
"""

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
GATED = os.environ.get("HARBOR_VCLUSTER") == "1"

# The two environments, as provisioned by scripts/k8s/vcluster.sh with config/vcluster/*.yaml. Local data
# ports (db/erp) are this suite's own; vc (the virtual API), origin and s3 are the environments' contracts.
ENVS = {
    "eval-a": {"host_ns": "vcluster-eval-a", "vc_port": 58440, "origin": "http://localhost:8090",
               "s3_port": 58443, "harbor_db": 58441, "sandbox_db": 58442, "erp": 58444},
    "eval-b": {"host_ns": "vcluster-eval-b", "vc_port": 58540, "origin": "http://localhost:8091",
               "s3_port": 58543, "harbor_db": 58541, "sandbox_db": 58542, "erp": 58544},
}

if GATED:  # the merged view must exist before any fixture (or imported module) shells out to kubectl
    _parts = [str(REPO / ".vcluster" / f"{env}.kubeconfig") for env in ENVS]
    _parts.append(os.environ.get("KUBECONFIG", str(Path.home() / ".kube" / "config")))
    os.environ["KUBECONFIG"] = ":".join(_parts)


def pytest_sessionfinish(session, exitstatus):
    """Required tests cannot pass by skipping or by collecting nothing (same stance as tests/kubernetes)."""
    if not GATED:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    stats = reporter.stats if reporter else {}
    if not stats.get("passed") or stats.get("skipped"):
        session.exitstatus = 1
        if reporter:
            reporter.write_line("vcluster tests: none passed or some were skipped; this job requires them all")


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """The lifecycle test's contention measurement, kept in the run record (RC1-881)."""
    measurements = getattr(config, "_rc1881_measurements", None)
    if GATED and measurements:
        terminalreporter.write_line(f"vcluster suite record: {measurements}")


@pytest.fixture(scope="session")
def host_context() -> str:
    context = os.environ.get("K8S_HOST_CONTEXT")
    if not context:
        pytest.fail("K8S_HOST_CONTEXT is not set; the vcluster suite fails rather than skips (RC1-881)")
    return context


def kubectl(context: str, *args: str, check: bool = True,
            stdin: str | None = None) -> subprocess.CompletedProcess:
    """kubectl against any context in the merged view: an environment's name, or the host context.
    stdin is for secret material (with exec -i): argv is visible, standard input is not."""
    return subprocess.run(["kubectl", "--context", context, *args],
                          check=check, capture_output=True, text=True, input=stdin)


def api_server(context: str) -> str:
    """The context's API server URL, from the merged kubeconfig."""
    out = kubectl(context, "config", "view", "-o",
                  f"jsonpath={{.clusters[?(@.name==\"{cluster_name(context)}\")].cluster.server}}")
    return out.stdout.strip()


def cluster_name(context: str) -> str:
    out = kubectl(context, "config", "view", "-o",
                  f"jsonpath={{.contexts[?(@.name==\"{context}\")].context.cluster}}")
    return out.stdout.strip()


@pytest.fixture(scope="session")
def envs(host_context):
    """Both environments verified reachable: the host sees each control plane, and each virtual API answers
    as a different cluster (its own node view). Fails with the provisioning command when one is missing."""
    for env, spec in ENVS.items():
        if kubectl(host_context, "-n", spec["host_ns"], "get", f"svc/{env}", check=False).returncode != 0:
            pytest.fail(f"environment {env} is not provisioned on {host_context}: "
                        f"run scripts/k8s/vcluster.sh provision --context {host_context} --env {env}")
        if kubectl(env, "get", "--raw", "/readyz", check=False).returncode != 0:
            pytest.fail(f"virtual API of {env} is not reachable at localhost:{spec['vc_port']}: "
                        f"start its background proxy (docs/deployment/vcluster.md)")
    return ENVS
