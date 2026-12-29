"""RC1-881: each environment's control plane is its own - its view, its identities and its cluster-scoped
objects stop at the virtual API server. These are the checks Phase 1 deferred: two namespaces on one API
server could never make them, two vClusters must.

What these tests do NOT claim: workload isolation. Both environments' Pods still run on the shared host
node under one kubelet (the OSS shared-nodes model); the data-plane limits are in
test_data_plane_boundaries.py, and the distinction is spelled out in the published evidence.
"""

import httpx

from tests.vcluster.conftest import api_server, kubectl

VIRTUAL_NAMESPACES = {"default", "kube-node-lease", "kube-public", "kube-system", "orders"}


def names(context: str, *args: str) -> set[str]:
    out = kubectl(context, *args, "-o", "go-template={{range .items}}{{.metadata.name}} {{end}}")
    return set(out.stdout.split())


def test_virtual_view_contains_no_host_state(envs, host_context):
    """An environment's API serves its own world: the application namespaces and Kubernetes' own, never a
    namespace that exists only on the host (the vcluster-* namespaces above all) and never the sibling
    environment's existence. Suites may have created extra application namespaces inside an environment
    (RC1-876's orders-b), so the check is a boundary, not an exact inventory."""
    host_namespaces = names(host_context, "get", "namespaces")
    kubernetes_own = {"default", "kube-node-lease", "kube-public", "kube-system"}
    for env, spec in envs.items():
        assert spec["host_ns"] in host_namespaces  # the host hosts it...
        virtual = names(env, "get", "namespaces")
        assert VIRTUAL_NAMESPACES <= virtual, f"{env} sees {virtual}"
        host_only = host_namespaces - kubernetes_own
        assert not virtual & host_only, f"{env} sees host state: {virtual & host_only}"
        for other, other_spec in envs.items():
            if other == env:
                continue
            # The sibling's control-plane Secret (its kubeconfig) is beyond this API's horizon: the
            # namespace holding it does not resolve here at all.
            r = kubectl(env, "-n", other_spec["host_ns"], "get", f"secret/vc-{other}", check=False)
            assert r.returncode != 0 and "NotFound" in r.stderr, r.stderr


def test_identity_minted_in_one_environment_is_anonymous_everywhere_else(envs, host_context):
    """A ServiceAccount token from eval-a is a KNOWN identity to eval-a's API (authenticated, then subject
    to RBAC) and an UNKNOWN credential to eval-b's and the host's (401 before any authorization). This is
    API-server isolation, not namespace RBAC: three authenticators, three trust domains."""
    token = kubectl("eval-a", "-n", "orders", "create", "token", "default").stdout.strip()
    assert token
    path = "/api/v1/namespaces/orders/pods"
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}, verify=False, timeout=15) as client:
        home = client.get(f"https://127.0.0.1:{envs['eval-a']['vc_port']}{path}")
        assert home.status_code != 401, home.text  # authenticated at home (200 or an RBAC 403)...
        if home.status_code == 403:
            assert "system:serviceaccount:orders:default" in home.text  # ...and known by name
        for stranger in (f"https://127.0.0.1:{envs['eval-b']['vc_port']}{path}",
                         f"{api_server(host_context)}{path}"):
            r = client.get(stranger)
            assert r.status_code == 401, f"{stranger}: {r.status_code} {r.text[:200]}"


def test_cluster_scoped_writes_stay_virtual(envs, host_context):
    """cluster-admin inside an environment is real (it can create cluster-scoped objects) and bounded (the
    object exists only in that environment). Phase 1's charts never needed cluster scope; the point here is
    that even deliberate cluster-scoped writes cannot escape."""
    name = "rc1-881-boundary-probe"
    kubectl("eval-a", "create", "clusterrole", name, "--verb=get", "--resource=pods")
    try:
        assert name in names("eval-a", "get", "clusterroles")
        assert name not in names(host_context, "get", "clusterroles")
        assert name not in names("eval-b", "get", "clusterroles")
    finally:
        kubectl("eval-a", "delete", "clusterrole", name, check=False)
    assert name not in names("eval-a", "get", "clusterroles")


def test_application_pods_hold_no_credential_for_any_control_plane(envs):
    """The Phase 1 charts set automountServiceAccountToken: false; inside a vCluster that means an
    application Pod holds no token for the virtual API - and it never had one for the host's. A compromised
    Pod starts with no Kubernetes credential at all."""
    for env in envs:
        pods = names(env, "-n", "orders", "get", "pods",
                     "-l", "app.kubernetes.io/instance=orders,app.kubernetes.io/component=api")
        assert pods, f"no API pod in {env}"
        r = kubectl(env, "-n", "orders", "exec", pods.pop(), "--", "sh", "-c",
                    "test -e /var/run/secrets/kubernetes.io/serviceaccount && echo mounted || echo absent")
        assert r.stdout.strip() == "absent", r.stdout
