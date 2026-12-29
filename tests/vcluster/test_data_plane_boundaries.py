"""RC1-881: what the data plane does and does not separate, measured rather than assumed.

Separated per environment: service discovery (each vCluster runs its own CoreDNS, so the same service name
answers differently in each), storage claims (each environment's PVCs sync to its own host namespace), and
admission (quota written in one environment binds there and nowhere else).

NOT separated on this host, and recorded as a limit instead of patched over: raw L3 reachability. Both
environments' Pods share the host node's flat pod network, and kindnet enforces no NetworkPolicy (ADR 0050
records the gap), so a Pod in eval-a CAN open a TCP connection to eval-b's database. The test asserts that
reachability - so the evidence names it - and then shows the boundary that actually holds there:
independently generated credentials, under which the foreign database refuses authentication.

The credential check runs from INSIDE eval-a's Pod, deliberately: a port-forwarded connection arrives as
loopback inside the Postgres Pod, where the stock image's pg_hba trusts local connections, so a forward can
never exercise password authentication (the dev-local twin of deploy.sh's documented loopback-identity
note). Pod-to-Pod traffic is not loopback, so there the password is actually checked.
"""

from tests.vcluster.conftest import kubectl
from tests.vcluster.test_control_plane_boundaries import names

PROBE_NS = "rc1-881-quota-probe"


def exec_python(env: str, code: str, stdin: str | None = None) -> str:
    """Run a line of Python inside the environment's API Pod (the app image's venv python). Anything secret
    goes through stdin, never through argv (visible) or the output (asserted by shape, printed by code)."""
    pods = names(env, "-n", "orders", "get", "pods",
                 "-l", "app.kubernetes.io/instance=orders,app.kubernetes.io/component=api")
    return kubectl(env, "-n", "orders", "exec", "-i", pods.pop(), "--",
                   "/app/.venv/bin/python", "-c", code, stdin=stdin).stdout.strip()


def test_same_service_name_answers_per_environment(envs):
    """Both environments run a service literally named erp-sandbox-erp.orders - the Phase 1 charts
    unchanged. Each environment's DNS answers with its OWN service, so a cross-environment request cannot
    even be addressed by name: there is no name that reaches the sibling."""
    resolved, declared = {}, {}
    for env in envs:
        resolved[env] = exec_python(
            env, "import socket; print(socket.gethostbyname('erp-sandbox-erp.orders.svc.cluster.local'))")
        declared[env] = kubectl(env, "-n", "orders", "get", "svc", "erp-sandbox-erp",
                                "-o", "jsonpath={.spec.clusterIP}").stdout.strip()
    for env in envs:
        assert resolved[env] == declared[env], (env, resolved[env], declared[env])
    assert resolved["eval-a"] != resolved["eval-b"]


def test_cross_environment_reachability_is_open_but_credentials_refuse(envs, host_context):
    """The honest limit: eval-a's Pod CAN reach eval-b's database socket (shared node, no NetworkPolicy
    enforcement on kind). What holds is the credential boundary: each environment's Secrets are generated
    at provision time, and eval-b's Postgres refuses eval-a's credentials. If this test ever finds the
    connection refused instead, the limit has closed and the evidence should say so."""
    b_db_ip = kubectl(host_context, "-n", envs["eval-b"]["host_ns"], "get", "svc",
                      "demo-harbor-db-x-orders-x-eval-b", "-o", "jsonpath={.spec.clusterIP}").stdout.strip()
    reached = exec_python("eval-a", (
        "import socket\n"
        f"socket.create_connection(('{b_db_ip}', 5432), timeout=5).close()\n"
        "print('reached')"))
    assert reached == "reached", "L3 now blocked: update the published limits before changing this test"

    # The credential boundary, exercised Pod-to-Pod (see the module docstring for why never through a
    # forward): eval-a's own database credentials, pointed at eval-b's database. The DSN goes to the Pod
    # through stdin and the Pod prints only the failure's shape, so no secret is ever printed or in argv.
    a_dsn = kubectl("eval-a", "-n", "orders", "get", "secret", "harbor-credentials", "-o",
                    "go-template={{index .data \"database-url\" | base64decode}}").stdout
    probe = (
        "import sys, psycopg\n"
        "dsn = sys.stdin.read().strip().replace('demo-harbor-db', sys.argv[1])\n"
        "try:\n"
        "    psycopg.connect(dsn, connect_timeout=10).close(); print('accepted')\n"
        "except psycopg.OperationalError as exc:\n"
        "    print('password authentication failed' if 'password authentication failed' in str(exc)\n"
        "          else f'other: {type(exc).__name__}')\n")
    pods = names("eval-a", "-n", "orders", "get", "pods",
                 "-l", "app.kubernetes.io/instance=orders,app.kubernetes.io/component=api")
    out = kubectl("eval-a", "-n", "orders", "exec", "-i", pods.pop(), "--",
                  "/app/.venv/bin/python", "-c", probe, b_db_ip, stdin=a_dsn)
    assert out.stdout.strip() == "password authentication failed", out.stdout

    # Positive control for the probe itself: the same path with the RIGHT identity is accepted.
    b_dsn = kubectl("eval-b", "-n", "orders", "get", "secret", "harbor-credentials", "-o",
                    "go-template={{index .data \"database-url\" | base64decode}}").stdout
    b_pods = names("eval-b", "-n", "orders", "get", "pods",
                   "-l", "app.kubernetes.io/instance=orders,app.kubernetes.io/component=api")
    out = kubectl("eval-b", "-n", "orders", "exec", "-i", b_pods.pop(), "--",
                  "/app/.venv/bin/python", "-c", probe, b_db_ip, stdin=b_dsn)
    assert out.stdout.strip() == "accepted", out.stdout


def test_storage_claims_sync_to_their_own_host_namespace(envs, host_context):
    """Each environment's PersistentVolumeClaims land in that environment's host namespace - the `orders`
    installation's three, Bound, plus whatever other virtual namespaces the suites created there (RC1-876
    provisions orders-b, and uninstall keeps PVCs by design) - and the two environments' sets never meet.
    Inside an environment, the orders namespace sees exactly its own three claims."""
    host_sets = {}
    for env, spec in envs.items():
        claims = kubectl(host_context, "-n", spec["host_ns"], "get", "pvc", "-o",
                         "go-template={{range .items}}{{.metadata.name}}={{.status.phase}} {{end}}").stdout.split()
        host_sets[env] = {c.split("=")[0] for c in claims}
        orders_claims = [c for c in claims if f"-x-orders-x-{env}=" in c]
        assert len(orders_claims) == 3 and all(c.endswith("=Bound") for c in orders_claims), claims
        # Every claim is either synced from this environment (the -x-<env> suffix) or the environment's
        # own control-plane state (data-<env>-N): nothing foreign.
        assert all(f"-x-{env}=" in c or c.startswith(f"data-{env}-") for c in claims), \
            f"a foreign claim in {spec['host_ns']}: {claims}"
        assert len(names(env, "-n", "orders", "get", "pvc")) == 3
    assert not host_sets["eval-a"] & host_sets["eval-b"]


def test_quota_written_in_one_environment_binds_only_there(envs, host_context):
    """A ResourceQuota created in eval-a is enforced by eval-a's own admission (a Pod create is refused by
    quota, before any scheduling) - and neither the probe namespace nor the quota ever exists on the host
    or in eval-b. Virtual namespaces are control-plane state, not host namespaces."""
    kubectl("eval-a", "create", "namespace", PROBE_NS)
    try:
        kubectl("eval-a", "-n", PROBE_NS, "create", "quota", "no-pods", "--hard=pods=0")
        r = kubectl("eval-a", "-n", PROBE_NS, "run", "probe", "--image=order-intake-desk:ci", check=False)
        assert r.returncode != 0 and "exceeded quota" in r.stderr, r.stderr
        assert PROBE_NS not in names(host_context, "get", "namespaces")
        assert PROBE_NS not in names("eval-b", "get", "namespaces")
    finally:
        kubectl("eval-a", "delete", "namespace", PROBE_NS, "--wait=false", check=False)
