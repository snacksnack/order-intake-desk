#!/usr/bin/env bash
# Deployment diagnostics and non-destructive cleanup (RC1-872). Everything printed is sanitized: Secret data is
# never read, logs pass through a redactor (connection strings, presigned-URL signatures, cookies, tokens), and
# no command here touches source documents. Cleanup removes application releases only; the dependencies release,
# its PVCs, and every Secret are separately owned and stay. Destroying data is deliberately not offered: delete
# PVCs, the namespace, or the kind cluster yourself, knowingly (see charts/demo-dependencies/README.md).
#
#   scripts/k8s/diagnose.sh <command> --context CTX --namespace NS [options]
#
# Commands:
#   report           one sanitized state report: releases, pods, warnings, failed jobs with logs, PVCs
#   logs NAME        sanitized logs of one pod or job (e.g. logs job/orders-order-intake-desk-migrate)
#   cleanup-app      helm uninstall the app release        (keeps dependencies, Secrets, PVCs, dataset)
#   cleanup-erp      helm uninstall the sandbox-erp release (same guarantees; the dataset lives in its DB, kept)
#
# Options: --context CTX (required) --namespace NS (required)
#          --deps-release NAME (default demo) --erp-release NAME (default erp) --app-release NAME (default orders)
#
# What the report identifies (the common failures):
#   image     ImagePullBackOff / ErrImageNeverPull (a kind cluster without `kind load docker-image`)
#   secrets   CreateContainerConfigError naming the missing Secret or key
#   PVC       Pending claims (no storage class, or a WaitForFirstConsumer claim with no scheduled pod)
#   migration a Failed *-migrate / *-seed hook Job, kept for diagnosis, with its sanitized logs
#   readiness pods Running but not Ready (readiness answers which dependency is false; it never names hosts)
#   worker    worker restarts (the worker exits on database/object-store errors; restartPolicy brings it back)
#
# Secret rotation: Pods read Secrets as env at start, so a rotated value is picked up only on restart:
#   kubectl rollout restart deployment/<release>-order-intake-desk-api   (likewise -worker, sandbox-erp)
# Hook Jobs (migrate, seed) read at run time and need nothing.
set -euo pipefail

CONTEXT="" NAMESPACE=""
DEPS_RELEASE=demo ERP_RELEASE=erp APP_RELEASE=orders
ARG=""

usage() { sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
say()   { printf '\n=== %s\n' "$*"; }
die()   { printf 'diagnose.sh: %s\n' "$*" >&2; exit 1; }

[ $# -ge 1 ] || usage
COMMAND=$1; shift
while [ $# -gt 0 ]; do
  case $1 in
    --context) CONTEXT=$2; shift 2;;
    --namespace) NAMESPACE=$2; shift 2;;
    --deps-release) DEPS_RELEASE=$2; shift 2;;
    --erp-release) ERP_RELEASE=$2; shift 2;;
    --app-release) APP_RELEASE=$2; shift 2;;
    -h|--help) usage;;
    -*) die "unknown option $1";;
    *) ARG=$1; shift;;
  esac
done
[ -n "$CONTEXT" ] || die "--context is required"
[ -n "$NAMESPACE" ] || die "--namespace is required"
KUBECTL=(kubectl --context "$CONTEXT" --namespace "$NAMESPACE")
HELM=(helm --kube-context "$CONTEXT" --namespace "$NAMESPACE")

redact() {
  # Sanitize collected text (RC1-872): connection strings, AWS-style signatures and presigned-URL query
  # credentials, session cookies, bearer/API tokens. Applied to every log this script prints.
  python3 -c '
import re, sys
rules = [
    (r"postgresql://\S+", "postgresql://<redacted>"),
    (r"(X-Amz-(?:Signature|Credential|Security-Token))=[^&\s]+", r"\1=<redacted>"),
    (r"(harbor_session=)\S+", r"\1<redacted>"),
    (r"(Authorization: *)(Bearer|Basic) +\S+", r"\1\2 <redacted>"),
    (r"(api[-_]?key[\"\x27]? *[:=] *[\"\x27]?)[A-Za-z0-9_\-]{8,}", r"\1<redacted>"),
    (r"\bsk-(ant-)?[A-Za-z0-9_\-]{20,}", "<redacted>"),   # \b: never the middle of order-intake-desk-migrate
]
for line in sys.stdin:
    for pat, rep in rules:
        line = re.sub(pat, rep, line, flags=re.IGNORECASE)
    sys.stdout.write(line)
'
}

cmd_report() {
  say "target: context=$CONTEXT namespace=$NAMESPACE"
  say "helm releases"
  "${HELM[@]}" list || true
  say "pods (image, readiness and worker-restart failures show here)"
  "${KUBECTL[@]}" get pods -o wide || true
  say "pods not ready, with their waiting reason (image pulls, missing Secret keys)"
  "${KUBECTL[@]}" get pods -o go-template='{{range .items}}{{$p := .}}{{range .status.containerStatuses}}{{if not .ready}}{{$p.metadata.name}}: restarts={{.restartCount}}{{with .state.waiting}} waiting={{.reason}}: {{.message}}{{end}}{{"\n"}}{{end}}{{end}}{{end}}' | redact || true
  say "persistent volume claims (Pending = no storage class, or nothing scheduled yet)"
  "${KUBECTL[@]}" get pvc || true
  say "warning events, newest last"
  "${KUBECTL[@]}" get events --field-selector type=Warning --sort-by=.lastTimestamp 2>/dev/null | tail -20 | redact || true
  say "failed jobs (failed migrate/seed hooks are kept for exactly this)"
  local jobs j
  jobs=$("${KUBECTL[@]}" get jobs -o go-template='{{range .items}}{{if .status.failed}}{{.metadata.name}}{{"\n"}}{{end}}{{end}}' || true)
  if [ -z "$jobs" ]; then echo "none"; else
    for j in $jobs; do
      echo "--- job/$j (sanitized logs)"
      "${KUBECTL[@]}" logs "job/$j" --tail=40 2>&1 | redact || true
    done
  fi
  say "report complete (logs above are sanitized; Secret values were never read)"
}

cmd_logs() {
  [ -n "$ARG" ] || die "logs needs a pod or job name (e.g. logs job/orders-order-intake-desk-migrate)"
  "${KUBECTL[@]}" logs "$ARG" --tail=200 2>&1 | redact
}

uninstall_release() {  # uninstall_release RELEASE LABEL
  local release=$1 label=$2
  "${HELM[@]}" status "$release" >/dev/null 2>&1 || { echo "$label release $release is not installed"; return 0; }
  say "removing $label release $release (context=$CONTEXT namespace=$NAMESPACE)"
  echo "kept, untouched: the $DEPS_RELEASE dependencies release, every PVC and its data, every Secret."
  "${HELM[@]}" uninstall "$release" --wait --timeout 300s
  say "$label release removed; dependencies, credentials and data are intact"
}

case $COMMAND in
  report) cmd_report;;
  logs) cmd_logs;;
  cleanup-app) uninstall_release "$APP_RELEASE" "application";;
  cleanup-erp) uninstall_release "$ERP_RELEASE" "sandbox ERP";;
  *) die "unknown command $COMMAND (see --help)";;
esac
