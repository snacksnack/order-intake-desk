#!/usr/bin/env bash
# vCluster Platform packaging of the evaluation environments (RC1-882, ADR 0050). Publishes the
# unchanged Phase 1 charts to an in-cluster chart repository, registers them as Platform Apps and a
# VirtualClusterTemplate (config/vcluster/platform/), and instantiates/bootstraps template-created
# environments. The CLI/Helm provisioning path (scripts/k8s/vcluster.sh) is unchanged and remains
# the base path; this script adds the self-service Platform path on top of it.
#
#   scripts/k8s/platform.sh <command> --context CTX [--env NAME] [options]
#
# The platform itself is installed once by the operator (docs/deployment/vcluster-platform.md):
#   vcluster platform start --context kind-oid --namespace vcluster-platform --version 5.0.1 \
#     --no-tunnel --local-port 59000 --values config/vcluster/platform-values.yaml
# That command also holds the localhost port-forward this script reaches the platform through.
#
# Commands, in provisioning order (`provision` runs create + bootstrap and prints the measured time;
# charts + apply are one-time setup, rerun only when charts or platform objects change):
#   preflight   tools, host context, platform reachable and logged in, app images on the kind node
#   charts      helm-package charts/* into the oid-charts ConfigMap and (re)deploy the nginx that
#               serves them to the platform (chart-repo.yaml); nothing is published outside the cluster
#   apply       apply apps.yaml + template.yaml against the platform's management API
#   create      instantiate the oid-eval-env template as environment NAME (vcluster platform create)
#   bootstrap   day-1 operations against environment NAME: write its kubeconfig and app overlay,
#               then deploy.sh bucket (CORS) + bind (dataset epoch 1) + smoke. Idempotent.
#   provision   create + bootstrap
#   status      platform, chart repo, instances; with --env also the releases inside NAME
#   cleanup     delete environment NAME from the platform: its virtual cluster, control plane state
#               and every synced PVC (both databases and the object store bucket of NAME). It never
#               touches another environment, the platform, or the CLI-provisioned environments.
#
# Ports: each environment needs a unique --public-port/--s3-port pair (defaults suit the first
# platform environment; CLI environments use 8090/58443 and 8091/58543). No secret value is printed.
set -euo pipefail

APP_NS=orders
CONTEXT="" ENV_NAME="" PROJECT=default TIMEOUT=600
PUBLIC_PORT=8092 S3_PORT=58643 WORKERS=1
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PLATFORM_NS=vcluster-platform
CHART_REPO_URL="http://oid-charts.$PLATFORM_NS.svc:8080"

die() { printf 'platform.sh: %s\n' "$*" >&2; exit 1; }
say() { printf '==> %s\n' "$*"; }

COMMAND=${1:-}; [ -n "$COMMAND" ] && shift
while [ $# -gt 0 ]; do
  case $1 in
    --context) CONTEXT=$2; shift 2 ;;
    --env) ENV_NAME=$2; shift 2 ;;
    --project) PROJECT=$2; shift 2 ;;
    --public-port) PUBLIC_PORT=$2; shift 2 ;;
    --s3-port) S3_PORT=$2; shift 2 ;;
    --workers) WORKERS=$2; shift 2 ;;
    --timeout) TIMEOUT=$2; shift 2 ;;
    *) die "unknown option $1" ;;
  esac
done
[ -n "$COMMAND" ] || die "usage: platform.sh <preflight|charts|apply|create|bootstrap|provision|status|cleanup> --context CTX [--env NAME]"
[ -n "$CONTEXT" ] || die "--context is required (no default)"

HK=(kubectl --context "$CONTEXT" -n "$PLATFORM_NS")
PLATFORM_PORT=$(grep -Eo 'loftHost: localhost:[0-9]+' "$REPO/config/vcluster/platform-values.yaml" | grep -Eo '[0-9]+$' || true)
[ -n "$PLATFORM_PORT" ] || die "config/vcluster/platform-values.yaml must set config.loftHost to localhost:<port>"
KCFG_DIR="$REPO/.vcluster"

need_env() { [ -n "$ENV_NAME" ] || die "$COMMAND needs --env NAME"; }

platform_reachable() {
  python3 -c "import socket;s=socket.socket();s.settimeout(0.5);s.connect(('127.0.0.1',$PLATFORM_PORT));s.close()" 2>/dev/null
}

require_platform() {
  "${HK[@]}" get deploy loft >/dev/null 2>&1 || die "no platform Deployment in $PLATFORM_NS: install it first (see header)"
  platform_reachable || die "platform not reachable on localhost:$PLATFORM_PORT: run  vcluster platform start --context $CONTEXT --namespace $PLATFORM_NS --no-tunnel --local-port $PLATFORM_PORT --values config/vcluster/platform-values.yaml"
}

management_kubeconfig() {  # writes a management-API kubeconfig and echoes its path (0600, temporary)
  local f
  f=$(mktemp "${TMPDIR:-/tmp}/oid-platform-mgmt.XXXXXX")
  chmod 600 "$f"
  vcluster platform connect management --print > "$f" 2>/dev/null || { rm -f "$f"; die "cannot connect to the management API: is the CLI logged in? (vcluster platform start logs it in)"; }
  echo "$f"
}

preflight() {
  for tool in helm kubectl python3 vcluster; do command -v "$tool" >/dev/null || die "$tool not found"; done
  kubectl config get-contexts -o name | grep -qx "$CONTEXT" || die "host kube-context $CONTEXT not found"
  require_platform
  say "tools, host context, platform on localhost:$PLATFORM_PORT: ok"
  # Best effort: the app images must already be on the kind node (virtual Pods run on the host node).
  local node
  node=$(kubectl --context "$CONTEXT" --request-timeout=5s get nodes -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
  if [ -n "$node" ] && command -v docker >/dev/null && docker inspect "$node" >/dev/null 2>&1; then
    for img in order-intake-desk:ci sandbox-erp:ci; do
      docker exec "$node" crictl images -q "docker.io/library/$img" 2>/dev/null | grep -q . \
        || die "image $img is not on node $node: run  kind load docker-image $img --name ${node%-control-plane}"
    done
    say "application images present on node $node"
  else
    say "image check skipped (no docker access to the node)"
  fi
}

seed_nginx_image() {  # best effort, same reasoning as vcluster.sh images: the node's own pulls are flaky
  command -v docker >/dev/null && command -v kind >/dev/null || return 0
  local img=nginxinc/nginx-unprivileged:1.29-alpine kind_name node arch tmp
  kind_name=${CONTEXT#kind-}
  node=$(kubectl --context "$CONTEXT" get nodes -o jsonpath='{.items[0].metadata.name}')
  arch=$(kubectl --context "$CONTEXT" get nodes -o jsonpath='{.items[0].status.nodeInfo.architecture}')
  docker exec "$node" crictl images -q "docker.io/$img" 2>/dev/null | grep -q . && { say "$img: already on node"; return 0; }
  docker image inspect "$img" >/dev/null 2>&1 || docker pull "$img"
  tmp=$(mktemp -d)
  docker save --platform "linux/$arch" "$img" -o "$tmp/image.tar" 2>/dev/null || docker save "$img" -o "$tmp/image.tar"
  kind load image-archive "$tmp/image.tar" --name "$kind_name"
  rm -rf "$tmp"
}

charts() {
  require_platform
  local dist
  dist=$(mktemp -d)
  say "packaging charts into the oid-charts ConfigMap (served only inside the cluster)"
  for c in demo-dependencies sandbox-erp order-intake-desk; do
    helm package "$REPO/charts/$c" --destination "$dist" >/dev/null
  done
  helm repo index "$dist" --url "$CHART_REPO_URL"
  kubectl --context "$CONTEXT" create configmap oid-charts -n "$PLATFORM_NS" \
    --from-file="$dist" --dry-run=client -o yaml | kubectl --context "$CONTEXT" apply -f -
  rm -rf "$dist"
  seed_nginx_image
  kubectl --context "$CONTEXT" apply -f "$REPO/config/vcluster/platform/chart-repo.yaml"
  "${HK[@]}" rollout restart deploy/oid-charts >/dev/null 2>&1 || true  # pick up the new ConfigMap
  "${HK[@]}" rollout status deploy/oid-charts --timeout="${TIMEOUT}s"
  "${HK[@]}" exec deploy/oid-charts -- wget -qO- "http://127.0.0.1:8080/index.yaml" | grep -q order-intake-desk \
    || die "chart repo is serving but its index has no order-intake-desk entry"
  say "chart repo ready at $CHART_REPO_URL"
}

apply() {
  require_platform
  local mk
  mk=$(management_kubeconfig)
  kubectl --kubeconfig "$mk" apply -f "$REPO/config/vcluster/platform/apps.yaml"
  kubectl --kubeconfig "$mk" apply -f "$REPO/config/vcluster/platform/template.yaml"
  rm -f "$mk"
  say "apps and template applied to the platform"
}

write_overlay() {  # the per-environment app overlay deploy.sh and the test harness read
  mkdir -p "$KCFG_DIR"
  cat > "$KCFG_DIR/$ENV_NAME-app.yaml" <<EOF
# Generated by scripts/k8s/platform.sh for platform environment $ENV_NAME (do not edit; regenerate
# with: platform.sh bootstrap --env $ENV_NAME --public-port $PUBLIC_PORT --s3-port $S3_PORT).
config:
  publicOrigin: http://localhost:$PUBLIC_PORT
  devRoles: reviewer,approver,administrator
  s3:
    publicEndpointUrl: http://localhost:$S3_PORT
EOF
}

create() {
  need_env; require_platform
  say "creating environment $ENV_NAME from template oid-eval-env (project $PROJECT)"
  vcluster platform create vcluster "$ENV_NAME" --project "$PROJECT" \
    --template oid-eval-env --connect=false \
    --set-parameters "envName=$ENV_NAME" \
    --set-parameters "publicPort=$PUBLIC_PORT" \
    --set-parameters "s3PublicPort=$S3_PORT" \
    --set-parameters "workerReplicas=$WORKERS"
  say "environment $ENV_NAME created; the platform is deploying its apps"
}

env_kubeconfig() {  # writes .vcluster/NAME.kubeconfig for the platform environment and echoes the context
  mkdir -p "$KCFG_DIR"
  local f="$KCFG_DIR/$ENV_NAME.kubeconfig"
  touch "$f"; chmod 600 "$f"
  vcluster platform connect vcluster "$ENV_NAME" --project "$PROJECT" --print > "$f" \
    || die "cannot connect to environment $ENV_NAME (is it created and running?)"
  kubectl --kubeconfig "$f" config current-context
}

wait_apps() {  # the template's apps install after the control plane; wait for the application rollout
  local f="$KCFG_DIR/$ENV_NAME.kubeconfig" end=$((SECONDS + TIMEOUT))
  say "waiting for the environment's releases (timeout ${TIMEOUT}s)"
  while :; do
    if kubectl --kubeconfig "$f" -n "$APP_NS" get deploy orders-order-intake-desk-api >/dev/null 2>&1; then
      kubectl --kubeconfig "$f" -n "$APP_NS" rollout status deploy/orders-order-intake-desk-api --timeout="$((end - SECONDS))s"
      return 0
    fi
    [ $SECONDS -lt $end ] || die "application never appeared in $ENV_NAME: check  platform.sh status --env $ENV_NAME  and the platform UI for the failing app"
    sleep 5
  done
}

bootstrap() {
  need_env; require_platform
  local ctx
  ctx=$(env_kubeconfig)
  write_overlay
  wait_apps
  say "running day-1 operations against $ENV_NAME (context $ctx)"
  local common=(--context "$ctx" --namespace "$APP_NS" --timeout "$TIMEOUT"
    --deps-values "$REPO/charts/demo-dependencies/examples/local-kind.yaml"
    --app-values "$REPO/charts/order-intake-desk/examples/local-kind.yaml"
    --app-values "$KCFG_DIR/$ENV_NAME-app.yaml")
  KUBECONFIG="$KCFG_DIR/$ENV_NAME.kubeconfig" "$REPO/scripts/k8s/deploy.sh" bucket "${common[@]}"
  KUBECONFIG="$KCFG_DIR/$ENV_NAME.kubeconfig" "$REPO/scripts/k8s/deploy.sh" bind "${common[@]}"
  KUBECONFIG="$KCFG_DIR/$ENV_NAME.kubeconfig" "$REPO/scripts/k8s/deploy.sh" smoke "${common[@]}"
  say "environment $ENV_NAME is bound and smoke-tested"
}

status() {
  require_platform
  "${HK[@]}" get deploy loft oid-charts 2>/dev/null || true
  vcluster platform list vclusters --project "$PROJECT" 2>/dev/null || true
  if [ -n "$ENV_NAME" ] && [ -f "$KCFG_DIR/$ENV_NAME.kubeconfig" ]; then
    say "releases inside $ENV_NAME:"
    helm --kubeconfig "$KCFG_DIR/$ENV_NAME.kubeconfig" -n "$APP_NS" list 2>/dev/null || true
    kubectl --kubeconfig "$KCFG_DIR/$ENV_NAME.kubeconfig" -n "$APP_NS" get pods 2>/dev/null || true
  fi
}

cleanup() {
  need_env; require_platform
  say "removing environment $ENV_NAME from the platform: this deletes its control plane state and"
  say "every synced PVC (both Postgres databases and the object store bucket of $ENV_NAME)"
  vcluster platform delete vcluster "$ENV_NAME" --project "$PROJECT"
  rm -f "$KCFG_DIR/$ENV_NAME.kubeconfig" "$KCFG_DIR/$ENV_NAME-app.yaml"
  say "environment $ENV_NAME removed (platform, apps, template and other environments untouched)"
}

provision() {
  local t0=$SECONDS
  create
  bootstrap
  say "provision complete in $((SECONDS - t0))s"
}

case $COMMAND in
  preflight) preflight;;
  charts) charts;;
  apply) apply;;
  create) create;;
  bootstrap) bootstrap;;
  provision) provision;;
  status) status;;
  cleanup) cleanup;;
  *) die "unknown command $COMMAND";;
esac
