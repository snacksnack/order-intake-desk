#!/usr/bin/env bash
# Ordered Kubernetes deployment (RC1-870, ADR 0049). Explicit target, bounded waits, nothing destructive:
# this script never resets datasets, never deletes storage, never prints a secret value, and never passes
# --reset to anything. Cleanup and diagnostics are separate operator actions (RC1-872).
#
#   scripts/k8s/deploy.sh <command> --context CTX --namespace NS [options]
#
# Commands, in fresh-install order (`install` runs them all):
#   preflight        tools, context, namespace, storage class, required Secrets and their keys (names only)
#   deps             install/upgrade demo-dependencies and wait for both databases and the object store
#   bucket           idempotent: create the private originals bucket if missing, apply its CORS rules
#                    (RC1-762; the API is not ready before the bucket exists, so this precedes `app`)
#   erp              install/upgrade sandbox-erp (its hook migrates and seeds only if nothing is current)
#   app              install/upgrade order-intake-desk; --workers 0 keeps the worker down until binding
#   bind             bind the demo dataset once, idempotently (stable client_request_id; 200 replay on rerun)
#   enable-workers   upgrade the app release back to the values file's worker replica count
#   smoke            helm test + dataset identity + readiness; exits nonzero on any failure
#
# Options (the target is always explicit; there are no defaults for context or namespace):
#   --context CTX           kube-context, required
#   --namespace NS          namespace, required
#   --deps-release NAME     demo-dependencies release        (default demo;   "" skips deps+bucket in `install`)
#   --erp-release NAME      sandbox-erp release              (default erp)
#   --app-release NAME      order-intake-desk release        (default orders)
#   --deps-values FILE      values for demo-dependencies     (required by deps and bucket)
#   --erp-values FILE       values for sandbox-erp           (required by erp)
#   --app-values FILE       values for order-intake-desk     (required by app/bucket; repeatable, later wins)
#   --workers N             `app` only: override worker replicas (fresh installs use 0 until bind)
#   --timeout SECONDS       bound for every wait             (default 300)
#
# Authentication for bind/smoke: the API is reached through a port-forward on the exact host:port of the
# release's config.publicOrigin (the Origin check and cookies depend on it). In dev-local the forwarded
# requests arrive as loopback and act as HARBOR_DEV_ROLES; bind needs the administrator role among them.
# In okta mode export HARBOR_DEPLOY_COOKIE with your harbor_session cookie value; it is sent, never printed.
set -euo pipefail

CONTEXT="" NAMESPACE="" TIMEOUT=300
DEPS_RELEASE=demo ERP_RELEASE=erp APP_RELEASE=orders
DEPS_VALUES="" ERP_VALUES="" APP_VALUES=() WORKERS=""
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PF_PID="" PUBLIC_ORIGIN="" API_OUT=""
# boto3 lives in the repository's environment, not the system python.
PY_BOTO="$REPO/.venv/bin/python"; [ -x "$PY_BOTO" ] || PY_BOTO="uv run --project $REPO python"

usage() { sed -n '2,35p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
say()   { printf '>>> %s\n' "$*"; }
die()   { printf 'deploy.sh: %s\n' "$*" >&2; exit 1; }

[ $# -ge 1 ] || usage
COMMAND=$1; shift
while [ $# -gt 0 ]; do
  case $1 in
    --context) CONTEXT=$2; shift 2;;
    --namespace) NAMESPACE=$2; shift 2;;
    --deps-release) DEPS_RELEASE=$2; shift 2;;
    --erp-release) ERP_RELEASE=$2; shift 2;;
    --app-release) APP_RELEASE=$2; shift 2;;
    --deps-values) DEPS_VALUES=$2; shift 2;;
    --erp-values) ERP_VALUES=$2; shift 2;;
    --app-values) APP_VALUES+=("$2"); shift 2;;
    --workers) WORKERS=$2; shift 2;;
    --timeout) TIMEOUT=$2; shift 2;;
    -h|--help) usage;;
    *) die "unknown option $1";;
  esac
done
[ -n "$CONTEXT" ] || die "--context is required (the target is always explicit)"
[ -n "$NAMESPACE" ] || die "--namespace is required"

KUBECTL=(kubectl --context "$CONTEXT" --namespace "$NAMESPACE")
HELM=(helm --kube-context "$CONTEXT" --namespace "$NAMESPACE")

target() { say "target: context=$CONTEXT namespace=$NAMESPACE $*"; }
cleanup() { [ -n "$PF_PID" ] && kill "$PF_PID" 2>/dev/null || true; }
trap cleanup EXIT

# --- helpers ----------------------------------------------------------------------------------------------
fullname() {  # fullname RELEASE CHART -> the charts' fullname rule (release, or release-chart)
  case $1 in *"$2"*) printf '%s' "$1";; *) printf '%s-%s' "$1" "$2";; esac
}

values_get() {  # values_get DOTTED.PATH FILE...  -> the value from the LAST file that sets it (later wins)
  python3 - "$@" <<'PY'
import sys
path, files = sys.argv[1].split("."), sys.argv[2:]
def walk(lines):  # the simple mapping/scalar subset our values files use
    found = None
    stack = []  # (indent, key)
    for raw in lines:
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip() or ":" not in line:
            continue
        indent = len(line) - len(line.lstrip())
        key, _, value = line.strip().partition(":")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key.strip()))
        if [k for _, k in stack] == path and value.strip():
            found = value.strip().strip("'\"")
    return found
out = None
for f in files:
    got = walk(open(f))
    if got is not None:
        out = got
print(out or "")
PY
}

require_secret_keys() {  # require_secret_keys SECRET key...
  local secret=$1; shift
  local keys k
  keys=$("${KUBECTL[@]}" get secret "$secret" -o go-template='{{range $k, $_ := .data}}{{$k}} {{end}}' 2>/dev/null) \
    || die "Secret $secret not found in $NAMESPACE (the operator creates it; this script never writes secrets)"
  for k in "$@"; do
    case " $keys " in *" $k "*) ;; *) die "Secret $secret is missing key '$k' (keys present: $keys)";; esac
  done
  say "secret $secret: all required keys present (values not read)"
}

port_forward() {  # port_forward SERVICE LOCAL:REMOTE -> waits until the local port answers
  local svc=$1 ports=$2 local_port=${2%%:*}
  "${KUBECTL[@]}" port-forward "svc/$svc" "$ports" >/dev/null 2>&1 &
  PF_PID=$!
  disown "$PF_PID"   # quiet job control when the forward is killed on cleanup
  for _ in $(seq 1 50); do
    if python3 -c "import socket;s=socket.socket();s.settimeout(0.2);s.connect(('127.0.0.1',$local_port));s.close()" 2>/dev/null; then
      return 0
    fi
    kill -0 "$PF_PID" 2>/dev/null || die "port-forward to svc/$svc exited (is the Service there?)"
    sleep 0.2
  done
  die "port-forward to svc/$svc never answered on 127.0.0.1:$local_port"
}
stop_forward() { cleanup; PF_PID=""; }

api_curl() {  # api_curl METHOD PATH [JSON-BODY] -> status code; body lands in $API_OUT. Cookie never printed.
  local method=$1 path=$2 body=${3:-}
  local args=(-sS -X "$method" -H "Origin: $PUBLIC_ORIGIN" -o "$API_OUT" -w '%{http_code}' "$PUBLIC_ORIGIN$path")
  [ -n "${HARBOR_DEPLOY_COOKIE:-}" ] && args+=(-H "Cookie: harbor_session=$HARBOR_DEPLOY_COOKIE")
  [ -n "$body" ] && args+=(-H 'Content-Type: application/json' -d "$body")
  curl "${args[@]}"
}

forward_app() {
  PUBLIC_ORIGIN=$(values_get config.publicOrigin "${APP_VALUES[@]}")
  [ -n "$PUBLIC_ORIGIN" ] || die "config.publicOrigin not found in ${APP_VALUES[*]}"
  local port svc_port
  port=$(python3 -c "from urllib.parse import urlsplit;p=urlsplit('$PUBLIC_ORIGIN');print(p.port or (443 if p.scheme=='https' else 80))")
  svc_port=$(values_get service.port "${APP_VALUES[@]}"); svc_port=${svc_port:-8080}
  API_OUT=$(mktemp)
  port_forward "$(fullname "$APP_RELEASE" order-intake-desk)" "$port:$svc_port"
}

# --- commands ---------------------------------------------------------------------------------------------
cmd_preflight() {
  target "preflight"
  local tool secret v
  for tool in kubectl helm curl python3; do command -v "$tool" >/dev/null || die "$tool is not installed"; done
  kubectl config get-contexts -o name | grep -qx "$CONTEXT" || die "kube-context $CONTEXT not found"
  "${KUBECTL[@]}" get namespace "$NAMESPACE" >/dev/null || die "namespace $NAMESPACE not found (create it first)"
  kubectl --context "$CONTEXT" get storageclass >/dev/null || die "cannot list storage classes"
  say "tools, context, namespace, storage classes: ok"
  if [ -n "$DEPS_VALUES" ]; then
    secret=$(values_get postgres.instances.harbor.existingSecret "$DEPS_VALUES")
    [ -n "$secret" ] && require_secret_keys "$secret" password
    secret=$(values_get postgres.instances.sandbox.existingSecret "$DEPS_VALUES")
    [ -n "$secret" ] && require_secret_keys "$secret" password
    secret=$(values_get versitygw.existingSecret "$DEPS_VALUES")
    [ -n "$secret" ] && require_secret_keys "$secret" root-access-key root-secret-key
  fi
  if [ -n "$ERP_VALUES" ]; then
    secret=$(values_get existingSecret "$ERP_VALUES")
    [ -n "$secret" ] && require_secret_keys "$secret" database-url api-token admin-token reset-token
  fi
  if [ ${#APP_VALUES[@]} -gt 0 ]; then
    for v in api worker migrator; do
      secret=$(values_get "$v.existingSecret" "${APP_VALUES[@]}")
      [ -n "$secret" ] || continue
      case $v in
        api) require_secret_keys "$secret" database-url aws-access-key-id aws-secret-access-key \
               oidc-client-secret session-secret erp-token erp-reset-token;;
        worker) require_secret_keys "$secret" database-url aws-access-key-id aws-secret-access-key \
               erp-token anthropic-api-key;;
        migrator) require_secret_keys "$secret" database-url;;
      esac
    done
  fi
  say "preflight: ok"
}

cmd_deps() {
  [ -n "$DEPS_VALUES" ] || die "deps needs --deps-values"
  target "release=$DEPS_RELEASE chart=charts/demo-dependencies values=$DEPS_VALUES"
  "${HELM[@]}" upgrade --install "$DEPS_RELEASE" "$REPO/charts/demo-dependencies" -f "$DEPS_VALUES" \
    --wait --timeout "${TIMEOUT}s"
  "${KUBECTL[@]}" rollout status "statefulset/$DEPS_RELEASE-harbor-db" "statefulset/$DEPS_RELEASE-sandbox-db" \
    "statefulset/$DEPS_RELEASE-versitygw" --timeout="${TIMEOUT}s"
  say "deps: both databases and the object store are ready"
}

cmd_bucket() {
  # Idempotent setup, separate from installs (RC1-859): create the private bucket if missing, apply its CORS
  # rules (RC1-762). Runs before `app`: the API's readiness heads this bucket. Credentials go from the
  # operator's Secret straight into the two python calls' environment; they are never echoed.
  [ -n "$DEPS_VALUES" ] || die "bucket needs --deps-values (to name the credentials Secret)"
  [ ${#APP_VALUES[@]} -gt 0 ] || die "bucket needs --app-values (for the bucket name and public origin)"
  local secret bucket origin
  secret=$(values_get versitygw.existingSecret "$DEPS_VALUES")
  [ -n "$secret" ] || die "versitygw.existingSecret not found in $DEPS_VALUES"
  bucket=$(values_get config.s3.bucket "${APP_VALUES[@]}")
  origin=$(values_get config.publicOrigin "${APP_VALUES[@]}")
  [ -n "$bucket" ] && [ -n "$origin" ] || die "config.s3.bucket / config.publicOrigin not found in ${APP_VALUES[*]}"
  target "bucket=$bucket origin=$origin store=svc/$DEPS_RELEASE-versitygw"
  port_forward "$DEPS_RELEASE-versitygw" "57071:7070"
  local ak sk
  ak=$("${KUBECTL[@]}" get secret "$secret" -o go-template='{{index .data "root-access-key" | base64decode}}')
  sk=$("${KUBECTL[@]}" get secret "$secret" -o go-template='{{index .data "root-secret-key" | base64decode}}')
  AWS_ACCESS_KEY_ID=$ak AWS_SECRET_ACCESS_KEY=$sk HARBOR_S3_BUCKET="$bucket" $PY_BOTO - <<'PY'
import os
import boto3
from botocore.exceptions import ClientError
c = boto3.client("s3", endpoint_url="http://127.0.0.1:57071", region_name="us-east-1")
bucket = os.environ["HARBOR_S3_BUCKET"]
try:
    c.create_bucket(Bucket=bucket)
    print(f"bucket {bucket}: created")
except ClientError as exc:
    if exc.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
        raise
    print(f"bucket {bucket}: already there (kept as is)")
PY
  AWS_ACCESS_KEY_ID=$ak AWS_SECRET_ACCESS_KEY=$sk $PY_BOTO "$REPO/scripts/bucket_cors.py" apply \
    --bucket "$bucket" --origin "$origin" --endpoint-url http://127.0.0.1:57071
  stop_forward
  say "bucket: ok (idempotent; rerunning changes nothing)"
}

cmd_erp() {
  [ -n "$ERP_VALUES" ] || die "erp needs --erp-values"
  target "release=$ERP_RELEASE chart=charts/sandbox-erp values=$ERP_VALUES"
  # The pre-install/pre-upgrade hook migrates and seeds only when nothing is current (ADR 0031): this command
  # never resets a dataset, and there is no flag here that could.
  "${HELM[@]}" upgrade --install "$ERP_RELEASE" "$REPO/charts/sandbox-erp" -f "$ERP_VALUES" \
    --wait --timeout "${TIMEOUT}s"
  say "erp: ready (seed hook ran in seed-only-if-absent mode)"
}

cmd_app() {
  [ ${#APP_VALUES[@]} -gt 0 ] || die "app needs --app-values"
  local fargs=() setargs=() v
  for v in "${APP_VALUES[@]}"; do fargs+=(-f "$v"); done
  [ -n "$WORKERS" ] && setargs=(--set "worker.replicas=$WORKERS")
  target "release=$APP_RELEASE chart=charts/order-intake-desk values=${APP_VALUES[*]} workers=${WORKERS:-from-values}"
  # The migration hook (python -m harbor.db, the candidate image) runs before any new Pod starts; a failed
  # migration fails this command and the previous Pods keep running untouched.
  "${HELM[@]}" upgrade --install "$APP_RELEASE" "$REPO/charts/order-intake-desk" "${fargs[@]}" ${setargs[@]+"${setargs[@]}"} \
    --wait --timeout "${TIMEOUT}s"
  say "app: ready"
}

cmd_bind() {
  # Bind the demo dataset to epoch 1, once (RC1-774, ADR 0031). The client_request_id is stable per target,
  # so a rerun is an exact replay (200) and never a second bind. Nothing here can reset anything.
  target "bind release=$APP_RELEASE"
  forward_app
  local code
  code=$(api_curl GET /api/admin/dataset)
  if [ "$code" = 200 ] && python3 -c "import json;d=json.load(open('$API_OUT'));exit(0 if d.get('bound') else 1)" 2>/dev/null; then
    say "bind: already bound to $(python3 -c "import json;print((json.load(open('$API_OUT')).get('open') or {}).get('dataset','<no open epoch>'))" 2>/dev/null || echo '<unparsed>') (kept)"
    stop_forward; return 0
  fi
  [ "$code" = 200 ] || { cat "$API_OUT" >&2; die "GET /api/admin/dataset answered $code (does the caller hold admin.operate? see the script header)"; }
  code=$(api_curl POST /api/admin/dataset-bind \
    "{\"reason\": \"initial deployment bind ($NAMESPACE/$APP_RELEASE)\", \"client_request_id\": \"deploy-initial-bind-$NAMESPACE-$APP_RELEASE\"}")
  case $code in
    201) say "bind: bound $(python3 -c "import json;print(((json.load(open('$API_OUT')).get('state') or {}).get('open') or {}).get('dataset',''))" 2>/dev/null)";;
    200) say "bind: exact replay of the earlier bind (nothing written)";;
    *) cat "$API_OUT" >&2; die "dataset-bind answered $code";;
  esac
  stop_forward
}

cmd_enable_workers() {
  [ ${#APP_VALUES[@]} -gt 0 ] || die "enable-workers needs --app-values"
  local fargs=() v
  for v in "${APP_VALUES[@]}"; do fargs+=(-f "$v"); done
  target "enable-workers release=$APP_RELEASE (replicas back to the values file)"
  "${HELM[@]}" upgrade "$APP_RELEASE" "$REPO/charts/order-intake-desk" "${fargs[@]}" --wait --timeout "${TIMEOUT}s"
  "${KUBECTL[@]}" rollout status "deployment/$(fullname "$APP_RELEASE" order-intake-desk)-worker" --timeout="${TIMEOUT}s"
  say "workers: running"
}

cmd_smoke() {
  target "smoke release=$APP_RELEASE"
  local failed=0 code
  "${HELM[@]}" test "$APP_RELEASE" --timeout "${TIMEOUT}s" || failed=1
  forward_app
  code=$(api_curl GET /readyz)
  [ "$code" = 200 ] || { echo "readyz: $code $(cat "$API_OUT")" >&2; failed=1; }
  code=$(api_curl GET /api/admin/dataset)
  if [ "$code" = 200 ] && python3 -c "import json;d=json.load(open('$API_OUT'));exit(0 if d.get('bound') else 1)" 2>/dev/null; then
    say "smoke: dataset bound: $(python3 -c "import json;print((json.load(open('$API_OUT')).get('open') or {}).get('dataset','<no open epoch>'))")"
  else
    echo "smoke: no bound dataset (code $code)" >&2; failed=1
  fi
  stop_forward
  [ "$failed" = 0 ] || die "smoke checks failed"
  say "smoke: ok"
}

cmd_install() {
  cmd_preflight
  if [ -n "$DEPS_RELEASE" ] && [ -n "$DEPS_VALUES" ]; then
    cmd_deps
    cmd_bucket
  fi
  cmd_erp
  if "${HELM[@]}" status "$APP_RELEASE" >/dev/null 2>&1; then
    cmd_app            # rerun: the release exists and is bound; workers stay at the values file's count
  else
    WORKERS=0 cmd_app  # first install: no workers until the dataset is bound
  fi
  cmd_bind
  cmd_enable_workers
  cmd_smoke
  say "install: complete"
}

case $COMMAND in
  preflight) cmd_preflight;;
  deps) cmd_deps;;
  bucket) cmd_bucket;;
  erp) cmd_erp;;
  app) cmd_app;;
  bind) cmd_bind;;
  enable-workers) cmd_enable_workers;;
  smoke) cmd_smoke;;
  install) cmd_install;;
  *) die "unknown command $COMMAND (see --help)";;
esac
