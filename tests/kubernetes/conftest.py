"""Cluster test harness (RC1-873, RC1-860): drives a DEPLOYED installation from outside the cluster.

These tests never import an application server: the API, workers and sandbox under test are real Pods, deployed
with the charts and scripts/k8s/deploy.sh, and the suite talks to them through port-forwards. The runner holds
the only extraction stub (ADR 0008 keeps stubs out of the runtime images): it claims extract jobs directly
against the Harbor database with a canned model client, so the deployed workers - which carry a dummy
ANTHROPIC_API_KEY and no paid credentials - are never asked to extract. Any extraction work reaching a Pod is a
suite failure (tests assert it), visible as a technical_hold case.

Environment contract (the workflow or a local operator sets these; the suite FAILS - never skips - without them):
  HARBOR_KUBERNETES=1   the collection gate (tests/conftest.py)
  K8S_CONTEXT           kube-context of the target cluster (e.g. kind-oid-ci)
  K8S_NAMESPACE         namespace holding the three releases
  K8S_APP_RELEASE / K8S_ERP_RELEASE / K8S_DEPS_RELEASE   release names (default orders / erp / demo)
  K8S_PUBLIC_ORIGIN     the app's config.publicOrigin (default http://localhost:8080); the app port-forward
                        binds this exact host:port, because the Origin check and cookies depend on it

The installation must already be deployed and bound (deploy.sh install). Database DSNs and S3 credentials are
read from the operator Secrets in the namespace - this runner IS the operator - and hosts are rewritten to the
port-forwards. Secret values never appear in test output or diagnostics.

A REUSED namespace eventually runs the dataset out of stock: every case reserves 20 base units of PAP-1001 and
36 of PEN-2001, reservations are never released, and the dataset never resets (ADR 0031). Exhaustion looks like
`wait_approvable` timing out on a complete-but-unapprovable report. CI never sees this (fresh cluster per run);
locally, replenish through the sandbox's admin facts API: POST /admin/faults-gated /admin/facts with
{"sku": ..., "on_hand": ...} and the sandbox admin token.
"""

import json
import os
import socket
import subprocess
import time
import urllib.parse
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
GATED = os.environ.get("HARBOR_KUBERNETES") == "1"

# Fixed local ports for the forwards this suite owns (the app forward uses K8S_PUBLIC_ORIGIN's port).
# S3_PORT is browser-facing (presigned URLs, CORS, CSP), so it must equal the port in the target's
# s3.publicEndpointUrl; K8S_S3_PORT overrides it for environments with their own port (RC1-880).
HARBOR_DB_PORT = 56441
SANDBOX_DB_PORT = 56442
S3_PORT = int(os.environ.get("K8S_S3_PORT", "56443"))
ERP_ADMIN_PORT = 56444

# K8S_SYNCED_FORWARDS (RC1-881): "host-context:host-namespace:env-name", set only when the target is a
# virtual cluster (vCluster). Every data-plane port-forward (databases, object store, app, ERP admin) then
# goes from the HOST to the synced Service (<name>-x-<namespace>-x-<env>) instead of through the virtual
# API server's own port-forward tunnel. Without it, all of the suite's data traffic multiplexes through
# that one kubectl tunnel, and one broken stream tears the tunnel - and every forward - down (kubectl
# port-forward exits on the first error). Control-plane kubectl calls still go to the virtual API.
SYNCED = os.environ.get("K8S_SYNCED_FORWARDS", "")


def pytest_sessionfinish(session, exitstatus):
    """Required tests cannot pass by skipping or by collecting nothing (RC1-873)."""
    if not GATED:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    stats = reporter.stats if reporter else {}
    if not stats.get("passed") or stats.get("skipped"):
        session.exitstatus = 1
        if reporter:
            reporter.write_line("kubernetes tests: none passed or some were skipped; this job requires them all")


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """Record what ran and against which versions (RC1-874): scenario count, images, chart, Kubernetes."""
    if not GATED:
        return
    try:
        c = Cluster()
        image = c.kubectl("get", f"deployment/{c.app_fullname()}-api", "-o",
                          "go-template={{(index .spec.template.spec.containers 0).image}}").stdout
        chart = c.kubectl("get", f"deployment/{c.app_fullname()}-api", "-o",
                          "go-template={{index .metadata.labels \"helm.sh/chart\"}}").stdout
        server = subprocess.run(["kubectl", "--context", c.context, "version", "-o", "json"],
                                capture_output=True, text=True, check=True).stdout
        version = json.loads(server)["serverVersion"]["gitVersion"]
    except Exception as exc:  # versions are a record, not a gate; the guard above decides pass or fail
        terminalreporter.write_line(f"kubernetes suite record: versions unavailable ({exc})")
        return
    passed = len(terminalreporter.stats.get("passed", []))
    terminalreporter.write_line(
        f"kubernetes suite record: {passed} scenario(s) passed; image {image}; chart {chart}; kubernetes {version}")


class Cluster:
    """Names and plumbing for one deployed installation. The defaults describe the suite's primary target;
    pass namespace/public_origin for a second installation in the same cluster (RC1-876), and context plus
    synced for an installation inside a virtual cluster (RC1-881; synced is K8S_SYNCED_FORWARDS's shape)."""

    def __init__(self, namespace: str | None = None, public_origin: str | None = None,
                 context: str | None = None, synced: str | None = None):
        if context is None:
            for var in ("K8S_CONTEXT", "K8S_NAMESPACE"):
                if not os.environ.get(var):
                    pytest.fail(f"{var} is not set; the kubernetes suite fails rather than skips (RC1-873)")
        self.context = context or os.environ["K8S_CONTEXT"]
        self.synced = SYNCED if synced is None else synced
        self.namespace = namespace or os.environ["K8S_NAMESPACE"]
        self.app_release = os.environ.get("K8S_APP_RELEASE", "orders")
        self.erp_release = os.environ.get("K8S_ERP_RELEASE", "erp")
        self.deps_release = os.environ.get("K8S_DEPS_RELEASE", "demo")
        self.public_origin = public_origin or os.environ.get("K8S_PUBLIC_ORIGIN", "http://localhost:8080")
        self._forwards: dict[str, subprocess.Popen] = {}

    def kubectl(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["kubectl", "--context", self.context, "--namespace", self.namespace, *args],
                              check=check, capture_output=True, text=True)

    def secret_value(self, secret: str, key: str) -> str:
        out = self.kubectl("get", "secret", secret, "-o",
                           f"go-template={{{{index .data \"{key}\" | base64decode}}}}")
        return out.stdout

    def forward(self, service: str, local_port: int, remote_port: int) -> None:
        """Start (once) a port-forward and wait until it answers. With K8S_SYNCED_FORWARDS, the forward
        targets the synced Service on the host cluster (same endpoints, no virtual-API tunnel)."""
        key = f"{service}:{local_port}"
        proc = self._forwards.get(key)
        if proc is not None and proc.poll() is None:
            return
        context, namespace = self.context, self.namespace
        if SYNCED:
            host_context, host_namespace, env = SYNCED.split(":")
            context, namespace = host_context, host_namespace
            service = f"{service}-x-{self.namespace}-x-{env}"
        self._forwards[key] = subprocess.Popen(
            ["kubectl", "--context", context, "--namespace", namespace,
             "port-forward", f"svc/{service}", f"{local_port}:{remote_port}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", local_port), timeout=0.2).close()
                return
            except OSError:
                if self._forwards[key].poll() is not None:
                    pytest.fail(f"port-forward to svc/{service} exited")
                time.sleep(0.2)
        pytest.fail(f"port-forward to svc/{service} never answered on 127.0.0.1:{local_port}")

    def close(self) -> None:
        for proc in self._forwards.values():
            proc.terminate()

    # --- workload control -------------------------------------------------------------------------------
    def app_fullname(self) -> str:
        chart = "order-intake-desk"
        return self.app_release if chart in self.app_release else f"{self.app_release}-{chart}"

    def erp_fullname(self) -> str:
        chart = "sandbox-erp"
        return self.erp_release if chart in self.erp_release else f"{self.erp_release}-{chart}"

    def worker_pods(self) -> list[str]:
        selector = f"app.kubernetes.io/instance={self.app_release},app.kubernetes.io/component=worker"
        return self.kubectl("get", "pods", "-l", selector, "-o",
                            "go-template={{range .items}}{{.metadata.name}} {{end}}").stdout.split()

    def force_kill_pod(self, name: str) -> None:
        """An abrupt loss: no SIGTERM grace, the Pod is gone now (a normal delete is a graceful drain)."""
        self.kubectl("delete", "pod", name, "--grace-period=0", "--force", "--wait=false")

    def stop_forward(self, service: str, local_port: int) -> None:
        proc = self._forwards.pop(f"{service}:{local_port}", None)
        if proc is not None:
            proc.terminate()
            proc.wait()

    def refresh_forward(self, service: str, local_port: int, remote_port: int) -> None:
        """A kubectl port-forward follows ONE Pod and can outlive it as a broken tunnel: after restarting a
        Pod, always stop and re-take the forward instead of trusting a live-looking process."""
        self.stop_forward(service, local_port)
        self.forward(service, local_port, remote_port)

    def app_port(self) -> int:
        parts = urllib.parse.urlsplit(self.public_origin)
        return parts.port or (443 if parts.scheme == "https" else 80)

    def ensure_api_forward(self) -> None:
        """(Re)start the app forward; call after anything that replaced the API Pod (a forward follows one Pod)."""
        self.forward(self.app_fullname(), self.app_port(), 8080)

    def release_api_forward(self) -> None:
        """Free the publicOrigin port, e.g. before scripts/k8s/deploy.sh takes its own forward on it."""
        self.stop_forward(self.app_fullname(), self.app_port())

    def api_restart_count(self) -> int:
        selector = f"app.kubernetes.io/instance={self.app_release},app.kubernetes.io/component=api"
        out = self.kubectl("get", "pods", "-l", selector, "-o",
                           "go-template={{range .items}}{{range .status.containerStatuses}}{{.restartCount}} "
                           "{{end}}{{end}}").stdout.split()
        return sum(int(n) for n in out)

    def scale_statefulset(self, name: str, replicas: int, timeout: int = 180) -> None:
        """A StatefulSet's one Pod is NAME-0: down waits for it to vanish, up waits for the rollout."""
        self.kubectl("scale", f"statefulset/{name}", f"--replicas={replicas}")
        if replicas > 0:
            self.kubectl("rollout", "status", f"statefulset/{name}", f"--timeout={timeout}s")
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.kubectl("get", "pod", f"{name}-0", check=False).returncode != 0:
                return
            time.sleep(2)
        pytest.fail(f"statefulset {name} still has a Pod after {timeout}s")

    def scale_workers(self, replicas: int, timeout: int = 540) -> None:
        """Scale the worker deployment; scaling to zero waits for the Pods to finish terminating (420s grace)."""
        name = f"deployment/{self.app_fullname()}-worker"
        self.kubectl("scale", name, f"--replicas={replicas}")
        deadline = time.monotonic() + timeout
        selector = (f"app.kubernetes.io/instance={self.app_release},app.kubernetes.io/component=worker")
        while time.monotonic() < deadline:
            out = self.kubectl("get", "pods", "-l", selector, "-o",
                               "go-template={{range .items}}{{.metadata.name}} {{end}}").stdout.split()
            ready = self.kubectl("get", name, "-o", "go-template={{.status.readyReplicas}}",
                                 check=False).stdout.strip()
            if replicas == 0 and not out:
                return
            if replicas > 0 and ready == str(replicas):
                return
            time.sleep(2)
        pytest.fail(f"worker did not reach {replicas} replicas within {timeout}s")


@pytest.fixture(scope="session")
def cluster():
    c = Cluster()
    yield c
    c.close()


def _rewrite(dsn: str, local_port: int) -> str:
    """The in-cluster DSN, pointed at a port-forward. Never printed: it embeds a password."""
    parts = urllib.parse.urlsplit(dsn)
    auth = parts.netloc.rsplit("@", 1)[0]
    return urllib.parse.urlunsplit(parts._replace(netloc=f"{auth}@127.0.0.1:{local_port}"))


@pytest.fixture(scope="session")
def harbor_dsn(cluster) -> str:
    cluster.forward(f"{cluster.deps_release}-harbor-db", HARBOR_DB_PORT, 5432)
    return _rewrite(cluster.secret_value("harbor-credentials", "database-url"), HARBOR_DB_PORT)


@pytest.fixture(scope="session")
def sandbox_dsn(cluster) -> str:
    cluster.forward(f"{cluster.deps_release}-sandbox-db", SANDBOX_DB_PORT, 5432)
    return _rewrite(cluster.secret_value("sandbox-credentials", "database-url"), SANDBOX_DB_PORT)


@pytest.fixture(scope="session")
def runner_settings(cluster, harbor_dsn):
    """Settings for the external stub-extraction runner: the deployed database and object store, through
    forwards, with the same bucket the Pods use. The runner never needs ERP or model credentials."""
    from harbor.settings import Settings
    cluster.forward(f"{cluster.deps_release}-versitygw", S3_PORT, 7070)
    config = cluster.kubectl("get", "configmap", f"{cluster.app_fullname()}-config", "-o",
                             "go-template={{index .data \"HARBOR_S3_BUCKET\"}} "
                             "{{index .data \"HARBOR_S3_REGION\"}}").stdout.split()
    os.environ["AWS_ACCESS_KEY_ID"] = cluster.secret_value("harbor-credentials", "aws-access-key-id")
    os.environ["AWS_SECRET_ACCESS_KEY"] = cluster.secret_value("harbor-credentials", "aws-secret-access-key")
    env = {"HARBOR_DATABASE_URL": harbor_dsn, "HARBOR_S3_BUCKET": config[0], "HARBOR_S3_REGION": config[1],
           "HARBOR_S3_ENDPOINT_URL": f"http://127.0.0.1:{S3_PORT}"}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        yield Settings.from_env()
    finally:
        for k, v in saved.items():
            os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)


@pytest.fixture(scope="session")
def erp_admin(cluster):
    """The sandbox ERP's fault-injection admin API (RC1-874): deterministic faults and their ground-truth
    events. Admin bearer token from the operator Secret; never printed."""
    cluster.forward(cluster.erp_fullname(), ERP_ADMIN_PORT, 8100)
    token = cluster.secret_value("sandbox-credentials", "admin-token")
    with httpx.Client(base_url=f"http://127.0.0.1:{ERP_ADMIN_PORT}",
                      headers={"Authorization": f"Bearer {token}"}, timeout=30) as client:
        yield client


@pytest.fixture(scope="session")
def api(cluster):
    """An authenticated client against the deployed API, on the exact public origin (Origin check, cookies).
    dev-local: the forwarded requests arrive as loopback and act as the chart's HARBOR_DEV_ROLES."""
    cluster.ensure_api_forward()
    with httpx.Client(base_url=cluster.public_origin, headers={"Origin": cluster.public_origin},
                      timeout=30) as client:
        yield client
