#!/usr/bin/env bash
# vCluster evaluation environments (RC1-880, ADR 0050). Provisions an Order Intake Desk evaluation
# environment as a virtual cluster on an existing host cluster, then installs the application into it with
# the unchanged Phase 1 charts via scripts/k8s/deploy.sh. Explicit target, bounded waits, nothing
# destructive outside the selected environment; no secret value is ever printed.
#
#   scripts/k8s/vcluster.sh <command> --context CTX --env NAME [--timeout SECONDS]
#
# NAME must have config/vcluster/NAME.yaml (vCluster chart values) and config/vcluster/NAME-app.yaml
# (order-intake-desk overlay). The environment lives in host namespace vcluster-NAME; inside the virtual
# cluster the application uses namespace "orders" in every environment - same name, no collision, because
# each environment has its own API server (that is the point).
#
# Commands, in provisioning order (`provision` runs them all and prints the measured time):
#   preflight     tools, host context, values files, images on the kind node (best effort)
#   images        pull the two pinned vCluster control plane images with host Docker and kind-load them
#                 onto the node (best effort; skipped without docker/kind). The images are pinned,
#                 registry-accessible and immutable; this step only pre-seeds the node's cache, because a
#                 kind node's own registry access has proven flaky where the host's is fine
#   create        helm install/upgrade the pinned vCluster chart into vcluster-NAME and wait until Ready
#   kubeconfig    write the chart-generated kubeconfig to .vcluster/NAME.kubeconfig (0600, gitignored)
#   secrets       create the application Secrets inside the virtual cluster if missing (values generated
#                 here go only to kubectl; reruns keep existing Secrets)
#   app           run deploy.sh install against the virtual cluster (deps, bucket, erp, app, bind,
#                 enable-workers, smoke - the full Phase 1 fresh-install path)
#   status        host release + control plane Pod + app releases inside the virtual cluster
#   cleanup       remove THIS environment only: uninstall the vCluster release, delete host namespace
#                 vcluster-NAME, remove the kubeconfig file. This permanently deletes the environment's
#                 control plane state and every synced PVC - both databases and the object store bucket of
#                 this environment. It never touches another environment or any non-vcluster namespace.
#
# The virtual API server is reached through a port-forward on the exact port named by exportKubeConfig.server
# in config/vcluster/NAME.yaml (one port per environment); commands that need it hold the forward and clean
# it up on exit. The CLI equivalent (`vcluster connect NAME -n vcluster-NAME`) remains for interactive use;
# nothing in this script depends on the CLI (ADR 0050 §2).
set -euo pipefail

CHART_VERSION=0.38.1                     # ADR 0050 §2; bump deliberately, with the ADR
CHART_REPO=https://charts.loft.sh
APP_NS=orders
CONTEXT="" ENV_NAME="" TIMEOUT=600
REPO="$(cd "$(dirname "$0")/../.." && pwd)"

die() { printf 'vcluster.sh: %s\n' "$*" >&2; exit 1; }
say() { printf '==> %s\n' "$*"; }

COMMAND=${1:-}; [ -n "$COMMAND" ] && shift
while [ $# -gt 0 ]; do
  case $1 in
    --context) CONTEXT=$2; shift 2 ;;
    --env) ENV_NAME=$2; shift 2 ;;
    --timeout) TIMEOUT=$2; shift 2 ;;
    *) die "unknown option $1" ;;
  esac
done
[ -n "$COMMAND" ] || die "usage: vcluster.sh <preflight|create|kubeconfig|secrets|app|provision|status|cleanup> --context CTX --env NAME"
[ -n "$CONTEXT" ] || die "--context is required (no default)"
[ -n "$ENV_NAME" ] || die "--env is required (no default)"

HOST_NS="vcluster-$ENV_NAME"
VALUES="$REPO/config/vcluster/$ENV_NAME.yaml"
APP_VALUES="$REPO/config/vcluster/$ENV_NAME-app.yaml"
KCFG_DIR="$REPO/.vcluster"
KCFG="$KCFG_DIR/$ENV_NAME.kubeconfig"
HK=(kubectl --context "$CONTEXT" -n "$HOST_NS")          # host cluster, environment namespace
VK=(kubectl --kubeconfig "$KCFG" --context "$ENV_NAME")  # virtual cluster

[ -f "$VALUES" ] || die "no values file $VALUES for environment $ENV_NAME"
[ -f "$APP_VALUES" ] || die "no app overlay $APP_VALUES for environment $ENV_NAME"
VC_PORT=$(grep -Eo 'server: https://localhost:[0-9]+' "$VALUES" | grep -Eo '[0-9]+$' || true)
[ -n "$VC_PORT" ] || die "$VALUES must set exportKubeConfig.server to https://localhost:<port>"

say "target: host context $CONTEXT, namespace $HOST_NS, environment $ENV_NAME (virtual API on localhost:$VC_PORT)"

PF_PID=""
cleanup_forward() { [ -n "$PF_PID" ] && kill "$PF_PID" 2>/dev/null || true; }
trap cleanup_forward EXIT

port_free() { ! python3 -c "import socket;s=socket.socket();s.settimeout(0.2);s.connect(('127.0.0.1',$1));s.close()" 2>/dev/null; }

vc_forward() {  # hold a forward to the virtual API server on its per-environment port
  if [ -n "$PF_PID" ] && kill -0 "$PF_PID" 2>/dev/null && ! port_free "$VC_PORT"; then
    return 0  # this run's own forward from an earlier step (provision chains commands)
  fi
  port_free "$VC_PORT" || die "local port $VC_PORT is already in use: refusing to reach $ENV_NAME through another process's listener"
  "${HK[@]}" port-forward "svc/$ENV_NAME" "$VC_PORT:443" >/dev/null 2>&1 &
  PF_PID=$!
  disown "$PF_PID"
  for _ in $(seq 1 50); do
    port_free "$VC_PORT" || return 0
    kill -0 "$PF_PID" 2>/dev/null || die "port-forward to svc/$ENV_NAME exited (is the control plane there?)"
    sleep 0.2
  done
  die "port-forward to svc/$ENV_NAME never answered on 127.0.0.1:$VC_PORT"
}

preflight() {
  for tool in helm kubectl python3; do command -v "$tool" >/dev/null || die "$tool not found"; done
  kubectl config get-contexts -o name | grep -qx "$CONTEXT" || die "host kube-context $CONTEXT not found"
  say "tools, host context, values files: ok"
  # Best effort: the app images must already be on the kind node (synced Pods are host Pods).
  local node; node=$(kubectl --context "$CONTEXT" --request-timeout=5s get nodes -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
  if [ -n "$node" ] && command -v docker >/dev/null && docker inspect "$node" >/dev/null 2>&1; then
    for img in order-intake-desk:ci sandbox-erp:ci; do
      docker exec "$node" crictl images -q "docker.io/library/$img" 2>/dev/null | grep -q . \
        || die "image $img is not on node $node: run  kind load docker-image $img --name ${node%-control-plane}"
    done
    say "application images present on node $node"
  else
    say "image check skipped (no docker access to the node); synced Pods need order-intake-desk:ci and sandbox-erp:ci on the node"
  fi
}

images() {
  if ! command -v docker >/dev/null || ! command -v kind >/dev/null; then
    say "image pre-seed skipped (docker or kind not available); the node pulls from ghcr.io itself"
    return 0
  fi
  local distro_tag kind_name node arch tmp
  distro_tag=$(grep -Eo 'tag: v[0-9.]+' "$VALUES" | head -1 | cut -d' ' -f2)
  [ -n "$distro_tag" ] || die "$VALUES must pin distro.k8s.image.tag"
  kind_name=${CONTEXT#kind-}
  node=$(kubectl --context "$CONTEXT" get nodes -o jsonpath='{.items[0].metadata.name}')
  arch=$(kubectl --context "$CONTEXT" get nodes -o jsonpath='{.items[0].status.nodeInfo.architecture}')
  tmp=$(mktemp -d)
  for img in "ghcr.io/loft-sh/vcluster-oss:$CHART_VERSION" "ghcr.io/loft-sh/kubernetes:$distro_tag"; do
    if docker exec "$node" crictl images -q "$img" 2>/dev/null | grep -q .; then
      say "$img: already on node $node"
      continue
    fi
    docker image inspect "$img" >/dev/null 2>&1 || docker pull "$img"
    # Plain `kind load docker-image` fails under Docker's containerd image store (the saved multi-platform
    # index references blobs that are not local); a single-platform save avoids that.
    docker save --platform "linux/$arch" "$img" -o "$tmp/image.tar" 2>/dev/null || docker save "$img" -o "$tmp/image.tar"
    kind load image-archive "$tmp/image.tar" --name "$kind_name"
  done
  rm -rf "$tmp"
  say "control plane images pre-seeded onto the kind node"
}

create() {
  kubectl --context "$CONTEXT" get namespace "$HOST_NS" >/dev/null 2>&1 \
    || kubectl --context "$CONTEXT" create namespace "$HOST_NS"
  say "installing vCluster chart $CHART_VERSION as release $ENV_NAME in $HOST_NS"
  helm --kube-context "$CONTEXT" upgrade --install "$ENV_NAME" vcluster \
    --repo "$CHART_REPO" --version "$CHART_VERSION" --repository-config='' \
    --namespace "$HOST_NS" -f "$VALUES" --wait --timeout "${TIMEOUT}s"
  for _ in $(seq 1 "$TIMEOUT"); do
    "${HK[@]}" get secret "vc-$ENV_NAME" >/dev/null 2>&1 && { say "control plane ready; kubeconfig Secret vc-$ENV_NAME present"; return 0; }
    sleep 1
  done
  die "Secret vc-$ENV_NAME never appeared within ${TIMEOUT}s"
}

write_kubeconfig() {
  mkdir -p "$KCFG_DIR"
  "${HK[@]}" get secret "vc-$ENV_NAME" -o jsonpath='{.data.config}' | base64 -d > "$KCFG"
  chmod 600 "$KCFG"
  grep -q "localhost:$VC_PORT" "$KCFG" || die "generated kubeconfig does not point at localhost:$VC_PORT (check exportKubeConfig.server)"
  say "kubeconfig written to .vcluster/$ENV_NAME.kubeconfig (never printed; delete it with cleanup)"
}

gen() { python3 -c 'import secrets;print(secrets.token_hex('"$1"'))'; }

ensure_secret() {  # ensure_secret NAME --from-literal=... ; existing Secrets are kept (idempotent rerun)
  local name=$1; shift
  if "${VK[@]}" -n "$APP_NS" get secret "$name" >/dev/null 2>&1; then
    say "secret $name: exists, kept"
  else
    "${VK[@]}" -n "$APP_NS" create secret generic "$name" "$@" >/dev/null
    say "secret $name: created"
  fi
}

secrets() {
  vc_forward
  "${VK[@]}" get namespace "$APP_NS" >/dev/null 2>&1 || "${VK[@]}" create namespace "$APP_NS"
  # Same shapes and sharing as the CI/demo environments: the harbor ERP tokens are the sandbox tokens.
  local pw_h pw_s sk ak t_api t_rst
  pw_h=$(gen 16); pw_s=$(gen 16); sk=$(gen 16); t_api=$(gen 16); t_rst=$(gen 16)
  ak="harbor-$ENV_NAME"
  ensure_secret demo-harbor-db "--from-literal=password=$pw_h"
  ensure_secret demo-sandbox-db "--from-literal=password=$pw_s"
  ensure_secret demo-versitygw "--from-literal=root-access-key=$ak" "--from-literal=root-secret-key=$sk"
  ensure_secret sandbox-credentials \
    "--from-literal=database-url=postgresql://sandbox:$pw_s@demo-sandbox-db:5432/sandbox" \
    "--from-literal=api-token=$t_api" "--from-literal=admin-token=$(gen 16)" \
    "--from-literal=reset-token=$t_rst"
  ensure_secret harbor-credentials \
    "--from-literal=database-url=postgresql://harbor:$pw_h@demo-harbor-db:5432/harbor" \
    "--from-literal=aws-access-key-id=$ak" "--from-literal=aws-secret-access-key=$sk" \
    "--from-literal=oidc-client-secret=unused" \
    "--from-literal=session-secret=$(gen 32)" \
    "--from-literal=erp-token=$t_api" "--from-literal=erp-reset-token=$t_rst" \
    "--from-literal=anthropic-api-key=$ENV_NAME-dummy-model-key-never-used"
  # Reruns that kept an existing partial set would mix generations; check the pair that must agree.
  local a b
  a=$("${VK[@]}" -n "$APP_NS" get secret sandbox-credentials -o jsonpath='{.data.reset-token}')
  b=$("${VK[@]}" -n "$APP_NS" get secret harbor-credentials -o jsonpath='{.data.erp-reset-token}')
  [ "$a" = "$b" ] || die "sandbox reset-token and harbor erp-reset-token disagree (delete both Secrets and rerun secrets)"
}

app() {
  vc_forward
  say "running deploy.sh install against the virtual cluster (context $ENV_NAME, namespace $APP_NS)"
  KUBECONFIG="$KCFG" "$REPO/scripts/k8s/deploy.sh" install \
    --context "$ENV_NAME" --namespace "$APP_NS" --timeout "$TIMEOUT" \
    --deps-values charts/demo-dependencies/examples/local-kind.yaml \
    --erp-values charts/sandbox-erp/examples/local-kind.yaml \
    --erp-values tests/kubernetes/values/erp-ci.yaml \
    --app-values charts/order-intake-desk/examples/local-kind.yaml \
    --app-values "config/vcluster/$ENV_NAME-app.yaml"
}

status() {
  helm --kube-context "$CONTEXT" -n "$HOST_NS" list 2>/dev/null || true
  "${HK[@]}" get pods 2>/dev/null || say "host namespace $HOST_NS not found"
  if [ -f "$KCFG" ]; then
    vc_forward
    say "releases inside $ENV_NAME:"
    helm --kubeconfig "$KCFG" --kube-context "$ENV_NAME" -n "$APP_NS" list || true
    "${VK[@]}" -n "$APP_NS" get pods || true
  else
    say "no kubeconfig at .vcluster/$ENV_NAME.kubeconfig (run kubeconfig first)"
  fi
}

cleanup() {
  say "removing environment $ENV_NAME: this deletes its control plane state and every synced PVC"
  say "(both Postgres databases and the object store bucket of $ENV_NAME; no other environment is touched)"
  helm --kube-context "$CONTEXT" -n "$HOST_NS" uninstall "$ENV_NAME" 2>/dev/null || say "release $ENV_NAME not installed"
  kubectl --context "$CONTEXT" delete namespace "$HOST_NS" --wait=true --timeout="${TIMEOUT}s" 2>/dev/null \
    || say "namespace $HOST_NS not found"
  rm -f "$KCFG"
  say "environment $ENV_NAME removed"
}

provision() {
  local t0=$SECONDS
  preflight
  images
  create
  local t_create=$((SECONDS - t0))
  write_kubeconfig
  secrets
  app
  say "provisioned $ENV_NAME: virtual cluster in ${t_create}s, environment total $((SECONDS - t0))s (chart $CHART_VERSION)"
}

case $COMMAND in
  preflight) preflight ;;
  images) images ;;
  create) create ;;
  kubeconfig) write_kubeconfig ;;
  secrets) secrets ;;
  app) app ;;
  provision) provision ;;
  status) status ;;
  cleanup) cleanup ;;
  *) die "unknown command $COMMAND" ;;
esac
