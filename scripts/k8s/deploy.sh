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
# Release procedure (RC1-871):
#   upgrade          maintenance-window upgrade, the default and always-safe path: record the previous
#                    chart/image/migration/dataset state, pause dispatch, stop API writes and drain the workers
#                    (the 420s grace is honored), migrate via the candidate image's hook, roll out, verify
#                    readiness and dataset identity, then resume dispatch. The sandbox ERP is never touched and
#                    its availability is checked during the window. If verification fails, dispatch STAYS paused.
#     --rolling      app-only rolling update instead; refused without --compatibility-evidence TEXT, the
#                    operator's explicit old/new schema and queued-work compatibility statement (recorded).
#   rollback         code-only rollback to the recorded previous revision. Refused when any migration was
#                    applied since that revision: there is no automatic rollback across schema changes, no
#                    schema restore, and no ERP reversal, ever - roll forward instead (ADR 0049).
#
# Two different locks, deliberately: the migrator's session advisory lock (RC1-816) serializes migrators for
# correctness inside the database; a Kubernetes Lease (deploy-lock-<release>) serializes whole release
# operations per environment, so two upgrades never interleave their pause/drain/verify steps. upgrade and
# rollback take the Lease; a holder crash leaves it behind - the error names the holder and how to clear it.
#
# Options (the target is always explicit; there are no defaults for context or namespace):
#   --context CTX           kube-context, required
#   --namespace NS          namespace, required
#   --deps-release NAME     demo-dependencies release        (default demo;   "" skips deps+bucket in `install`)
#   --erp-release NAME      sandbox-erp release              (default erp)
#   --app-release NAME      order-intake-desk release        (default orders)
#   --deps-values FILE      values for demo-dependencies     (required by deps and bucket; repeatable, later wins)
#   --erp-values FILE       values for sandbox-erp           (required by erp; repeatable, later wins)
#   --app-values FILE       values for order-intake-desk     (required by app/bucket; repeatable, later wins)
#   --workers N             `app` only: override worker replicas (fresh installs use 0 until bind)
#   --timeout SECONDS       bound for every wait             (default 300)
#   --rolling               `upgrade` only: rolling app-only update (needs --compatibility-evidence)
#   --compatibility-evidence TEXT   the recorded compatibility statement a rolling upgrade requires
#
# Authentication for bind/smoke: the API is reached through a port-forward on the exact host:port of the
# release's config.publicOrigin (the Origin check and cookies depend on it). In dev-local the forwarded
# requests arrive as loopback and act as HARBOR_DEV_ROLES; bind needs the administrator role among them.
# In okta mode export HARBOR_DEPLOY_COOKIE with your harbor_session cookie value; it is sent, never printed.
set -euo pipefail

CONTEXT="" NAMESPACE="" TIMEOUT=300
DEPS_RELEASE=demo ERP_RELEASE=erp APP_RELEASE=orders
DEPS_VALUES=() ERP_VALUES=() APP_VALUES=() WORKERS=""
ROLLING=0 EVIDENCE=""
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PF_PID="" PUBLIC_ORIGIN="" API_OUT="" LEASE="" LEASE_HOLDER=""
# boto3 lives in the repository's environment, not the system python.
PY_BOTO="$REPO/.venv/bin/python"; [ -x "$PY_BOTO" ] || PY_BOTO="uv run --project $REPO python"

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 2; }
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
    --deps-values) DEPS_VALUES+=("$2"); shift 2;;
    --erp-values) ERP_VALUES+=("$2"); shift 2;;
    --app-values) APP_VALUES+=("$2"); shift 2;;
    --workers) WORKERS=$2; shift 2;;
    --timeout) TIMEOUT=$2; shift 2;;
    --rolling) ROLLING=1; shift;;
    --compatibility-evidence) EVIDENCE=$2; shift 2;;
    -h|--help) usage;;
    *) die "unknown option $1";;
  esac
done
[ -n "$CONTEXT" ] || die "--context is required (the target is always explicit)"
[ -n "$NAMESPACE" ] || die "--namespace is required"

KUBECTL=(kubectl --context "$CONTEXT" --namespace "$NAMESPACE")
HELM=(helm --kube-context "$CONTEXT" --namespace "$NAMESPACE")

target() { say "target: context=$CONTEXT namespace=$NAMESPACE $*"; }
cleanup() {
  { [ -n "$PF_PID" ] && kill "$PF_PID" 2>/dev/null; } || true   # an already-dead forward must not trip set -e
  if [ -n "$LEASE" ]; then  # release only a lease we hold
    local holder
    holder=$("${KUBECTL[@]}" get lease "$LEASE" -o go-template='{{.spec.holderIdentity}}' 2>/dev/null) || holder=""
    [ "$holder" = "$LEASE_HOLDER" ] && "${KUBECTL[@]}" delete lease "$LEASE" >/dev/null 2>&1
  fi
  true
}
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
  # A busy local port means some other process answers there: our forward would die and every request would
  # silently go through that stranger's tunnel - possibly to another namespace. Refuse instead.
  if python3 -c "import socket;s=socket.socket();s.settimeout(0.2);s.connect(('127.0.0.1',$local_port));s.close()" 2>/dev/null; then
    die "local port $local_port is already in use: refusing to reach $svc through another process's listener"
  fi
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

# --- release-procedure helpers (RC1-871) --------------------------------------------------------------------
lease_acquire() {
  LEASE="deploy-lock-$APP_RELEASE"
  LEASE_HOLDER="$(whoami)@$(hostname)-$$"
  if ! "${KUBECTL[@]}" create -f - >/dev/null 2>&1 <<EOF
apiVersion: coordination.k8s.io/v1
kind: Lease
metadata:
  name: $LEASE
spec:
  holderIdentity: "$LEASE_HOLDER"
  acquireTime: "$(date -u +%Y-%m-%dT%H:%M:%S.000000Z)"
EOF
  then
    local holder
    holder=$("${KUBECTL[@]}" get lease "$LEASE" -o go-template='{{.spec.holderIdentity}} since {{.spec.acquireTime}}' 2>/dev/null || echo "unknown")
    LEASE=""  # not ours: never delete it on exit
    die "another release operation holds this environment ($holder). If that run crashed, clear it knowingly: kubectl --context $CONTEXT -n $NAMESPACE delete lease deploy-lock-$APP_RELEASE"
  fi
  say "environment lock acquired (lease deploy-lock-$APP_RELEASE, holder $LEASE_HOLDER)"
}

api_deploy() { printf '%s-api' "$(fullname "$APP_RELEASE" order-intake-desk)"; }

applied_migrations() {
  # The applied set, read through the running API pod's own connection: this script never reads Secret values.
  "${KUBECTL[@]}" exec "deploy/$(api_deploy)" -c api -- /app/.venv/bin/python -c '
import os, psycopg
with psycopg.connect(os.environ["HARBOR_DATABASE_URL"], connect_timeout=5) as c:
    for (n,) in c.execute("SELECT name FROM schema_migrations ORDER BY name"):
        print(n)
'
}

release_revision() {
  "${HELM[@]}" status "$APP_RELEASE" -o json | python3 -c 'import json,sys;print(json.load(sys.stdin)["version"])'
}

release_image() {
  "${HELM[@]}" get values "$APP_RELEASE" --all -o json | python3 -c 'import json, sys
i = json.load(sys.stdin).get("image") or {}
print(i.get("digest") or str(i.get("repository", "?")) + ":" + str(i.get("tag", "?")))'
}

dataset_identity() {  # needs forward_app active; prints the open epoch's dataset, or dies if none is bound
  local code
  code=$(api_curl GET /api/admin/dataset)
  [ "$code" = 200 ] || { cat "$API_OUT" >&2; die "GET /api/admin/dataset answered $code"; }
  python3 -c "import json;d=json.load(open('$API_OUT'));o=d.get('open') or {};print(o.get('dataset') or '')"
}

record_write() {  # record_write key=value...  -> the release's deploy record, one ConfigMap, apply-overwritten
  local args=() kv
  for kv in "$@"; do args+=(--from-literal "$kv"); done
  "${KUBECTL[@]}" create configmap "$APP_RELEASE-deploy-record" "${args[@]}" \
    --dry-run=client -o yaml | "${KUBECTL[@]}" apply -f - >/dev/null
  say "deploy record written (configmap $APP_RELEASE-deploy-record)"
}

record_read() {  # record_read KEY
  "${KUBECTL[@]}" get configmap "$APP_RELEASE-deploy-record" -o go-template="{{index .data \"$1\"}}" 2>/dev/null
}

dispatch_control() {  # dispatch_control pause|resume REQUEST-ID TOLERATED-409-CODE
  local action=$1 req_id=$2 tolerated=$3 code body_code
  code=$(api_curl POST "/api/admin/dispatch/$action" \
    "{\"reason\": \"maintenance upgrade ($NAMESPACE/$APP_RELEASE)\", \"client_request_id\": \"$req_id\"}")
  case $code in
    201|200) say "dispatch $action: ok ($code)";;
    409) body_code=$(python3 -c "import json;print((json.load(open('$API_OUT')).get('error') or {}).get('code',''))" 2>/dev/null || true)
         if [ "$body_code" = "$tolerated" ]; then say "dispatch $action: $tolerated already - continuing"; else
           cat "$API_OUT" >&2; die "dispatch $action refused (409 $body_code)"; fi;;
    *) cat "$API_OUT" >&2; die "dispatch $action answered $code (the caller needs admin.operate; see the script header)";;
  esac
}

scale_and_drain() {  # scale_and_drain COMPONENT REPLICAS WAIT-SECONDS
  local component=$1 replicas=$2 wait_s=$3 deadline left
  "${KUBECTL[@]}" scale "deployment/$(fullname "$APP_RELEASE" order-intake-desk)-$component" --replicas="$replicas" >/dev/null
  [ "$replicas" = 0 ] || return 0
  deadline=$(( $(date +%s) + wait_s ))
  while :; do
    left=$("${KUBECTL[@]}" get pods -l "app.kubernetes.io/instance=$APP_RELEASE,app.kubernetes.io/component=$component" -o name | grep -c . || true)
    [ "$left" = 0 ] && { say "$component: drained"; return 0; }
    [ "$(date +%s)" -lt "$deadline" ] || die "$component pods still terminating after ${wait_s}s"
    sleep 3
  done
}

verify_release() {  # readiness + dataset identity against EXPECTED-DATASET ($1)
  local expected=$1 code now
  forward_app
  code=$(api_curl GET /readyz)
  [ "$code" = 200 ] || { cat "$API_OUT" >&2; die "readiness is $code after the rollout"; }
  now=$(dataset_identity)
  [ "$now" = "$expected" ] || die "dataset identity changed: expected $expected, found $now - investigate before resuming"
  stop_forward
  say "verified: ready, dataset $expected unchanged"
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
  if [ ${#DEPS_VALUES[@]} -gt 0 ]; then
    secret=$(values_get postgres.instances.harbor.existingSecret "${DEPS_VALUES[@]}")
    [ -n "$secret" ] && require_secret_keys "$secret" password
    secret=$(values_get postgres.instances.sandbox.existingSecret "${DEPS_VALUES[@]}")
    [ -n "$secret" ] && require_secret_keys "$secret" password
    secret=$(values_get versitygw.existingSecret "${DEPS_VALUES[@]}")
    [ -n "$secret" ] && require_secret_keys "$secret" root-access-key root-secret-key
  fi
  if [ ${#ERP_VALUES[@]} -gt 0 ]; then
    secret=$(values_get existingSecret "${ERP_VALUES[@]}")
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
  [ ${#DEPS_VALUES[@]} -gt 0 ] || die "deps needs --deps-values"
  local fargs=() v
  for v in "${DEPS_VALUES[@]}"; do fargs+=(-f "$v"); done
  target "release=$DEPS_RELEASE chart=charts/demo-dependencies values=${DEPS_VALUES[*]}"
  "${HELM[@]}" upgrade --install "$DEPS_RELEASE" "$REPO/charts/demo-dependencies" "${fargs[@]}" \
    --wait --timeout "${TIMEOUT}s"
  "${KUBECTL[@]}" rollout status "statefulset/$DEPS_RELEASE-harbor-db" "statefulset/$DEPS_RELEASE-sandbox-db" \
    "statefulset/$DEPS_RELEASE-versitygw" --timeout="${TIMEOUT}s"
  say "deps: both databases and the object store are ready"
}

cmd_bucket() {
  # Idempotent setup, separate from installs (RC1-859): create the private bucket if missing, apply its CORS
  # rules (RC1-762). Runs before `app`: the API's readiness heads this bucket. Credentials go from the
  # operator's Secret straight into the two python calls' environment; they are never echoed.
  [ ${#DEPS_VALUES[@]} -gt 0 ] || die "bucket needs --deps-values (to name the credentials Secret)"
  [ ${#APP_VALUES[@]} -gt 0 ] || die "bucket needs --app-values (for the bucket name and public origin)"
  local secret bucket origin
  secret=$(values_get versitygw.existingSecret "${DEPS_VALUES[@]}")
  [ -n "$secret" ] || die "versitygw.existingSecret not found in ${DEPS_VALUES[*]}"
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
  [ ${#ERP_VALUES[@]} -gt 0 ] || die "erp needs --erp-values"
  local fargs=() v
  for v in "${ERP_VALUES[@]}"; do fargs+=(-f "$v"); done
  target "release=$ERP_RELEASE chart=charts/sandbox-erp values=${ERP_VALUES[*]}"
  # The pre-install/pre-upgrade hook migrates and seeds only when nothing is current (ADR 0031): this command
  # never resets a dataset, and there is no flag here that could.
  "${HELM[@]}" upgrade --install "$ERP_RELEASE" "$REPO/charts/sandbox-erp" "${fargs[@]}" \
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

cmd_upgrade() {
  [ ${#APP_VALUES[@]} -gt 0 ] || die "upgrade needs --app-values (the candidate's values)"
  local fargs=() v rev image migs dataset mode
  for v in "${APP_VALUES[@]}"; do fargs+=(-f "$v"); done
  mode=maintenance; [ "$ROLLING" = 1 ] && mode=rolling
  if [ "$ROLLING" = 1 ] && [ -z "$EVIDENCE" ]; then
    die "a rolling upgrade is refused without --compatibility-evidence: state why the old and new schema, and the work already queued, are compatible (NF-09, ADR 0049); or run the default maintenance upgrade"
  fi
  target "upgrade ($mode) release=$APP_RELEASE values=${APP_VALUES[*]}"
  lease_acquire

  # Previous state, recorded before anything moves: this is what rollback decides against.
  rev=$(release_revision) || die "release $APP_RELEASE is not installed; use the install path"
  image=$(release_image)
  migs=$(applied_migrations) || die "cannot read the applied migrations through the API pod (is it running?)"
  forward_app; dataset=$(dataset_identity); stop_forward
  record_write "revision=$rev" "image=$image" "dataset=$dataset" \
    "recorded_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" "mode=$mode" "evidence=${EVIDENCE:-maintenance window}" \
    "migrations=$migs"
  say "previous state: revision $rev, image $image, $(printf '%s\n' "$migs" | grep -c .) migrations, dataset $dataset"

  if [ "$ROLLING" = 1 ]; then
    # App-only rolling update on the operator's recorded compatibility evidence; dispatch keeps running.
    "${HELM[@]}" upgrade "$APP_RELEASE" "$REPO/charts/order-intake-desk" "${fargs[@]}" --wait --timeout "${TIMEOUT}s"
    verify_release "$dataset"
    say "upgrade (rolling): complete"
    return 0
  fi

  # Maintenance window (the default; required for schema/queue/submission changes, NF-09):
  # pause dispatch -> stop API writes -> drain workers (420s grace honored) -> migrate+roll out -> verify -> resume.
  forward_app
  dispatch_control pause "deploy-pause-$NAMESPACE-$APP_RELEASE-rev$rev" ALREADY_PAUSED
  stop_forward
  scale_and_drain api 0 "$TIMEOUT"
  scale_and_drain worker 0 $(( TIMEOUT + 480 ))
  local erp_ready
  erp_ready=$("${KUBECTL[@]}" get "deployment/$(fullname "$ERP_RELEASE" sandbox-erp)" -o go-template='{{.status.readyReplicas}}' 2>/dev/null || echo 0)
  [ "${erp_ready:-0}" -ge 1 ] && say "destination: sandbox ERP stays available ($erp_ready ready)" \
    || say "WARNING: sandbox ERP reports no ready replicas during the window"
  # The candidate's pre-upgrade hook migrates first (advisory lock, RC1-816); then the new Pods roll out
  # with the values file's replica counts, which also undoes the scale-to-zero above.
  say "note: dispatch stays paused until the rollout verifies; on any failure below, diagnose (scripts/k8s/diagnose.sh report), then roll forward or run rollback - do not resume blind"
  "${HELM[@]}" upgrade "$APP_RELEASE" "$REPO/charts/order-intake-desk" "${fargs[@]}" --wait --timeout "${TIMEOUT}s" \
    || die "upgrade failed; dispatch STAYS paused and the previous revision $rev is recorded"
  verify_release "$dataset"
  forward_app
  dispatch_control resume "deploy-resume-$NAMESPACE-$APP_RELEASE-rev$rev" NOT_PAUSED
  stop_forward
  say "upgrade (maintenance): complete - revision $(release_revision), dispatch resumed"
}

cmd_rollback() {
  target "rollback release=$APP_RELEASE"
  lease_acquire
  local prev_rev prev_image prev_migs prev_dataset now_migs
  prev_rev=$(record_read revision); prev_image=$(record_read image)
  prev_migs=$(record_read migrations); prev_dataset=$(record_read dataset)
  [ -n "$prev_rev" ] || die "no deploy record (configmap $APP_RELEASE-deploy-record): nothing recorded to roll back to"
  now_migs=$(applied_migrations) || die "cannot read the applied migrations through the API pod (is it running?)"
  if [ "$now_migs" != "$prev_migs" ]; then
    say "migrations applied since revision $prev_rev:"
    comm -13 <(printf '%s\n' "$prev_migs") <(printf '%s\n' "$now_migs") | sed 's/^/>>>   /'
    die "rollback refused: the schema moved since revision $prev_rev. There is no automatic rollback across schema changes, no schema restore, and no ERP reversal - fix forward and run upgrade with a corrected candidate (ADR 0049)"
  fi
  say "compatible: the applied migrations are exactly revision $prev_rev's - code-only rollback to image $prev_image"
  # helm rollback reruns no migrate hook (it is pre-install/pre-upgrade only): the database is not touched.
  "${HELM[@]}" rollback "$APP_RELEASE" "$prev_rev" --wait --timeout "${TIMEOUT}s"
  verify_release "$prev_dataset"
  say "rollback: complete - revision $(release_revision) (chart state of revision $prev_rev)"
}

cmd_install() {
  cmd_preflight
  if [ -n "$DEPS_RELEASE" ] && [ ${#DEPS_VALUES[@]} -gt 0 ]; then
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
  upgrade) cmd_upgrade;;
  rollback) cmd_rollback;;
  *) die "unknown command $COMMAND (see --help)";;
esac
