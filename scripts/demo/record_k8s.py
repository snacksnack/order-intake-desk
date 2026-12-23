"""Record the Phase 1 Kubernetes operator demos (RC1-878, docs/deployment/phase1-acceptance.md).

    uv run python scripts/demo/record_k8s.py [--scene install|review|recovery|upgrade|all] [--context kind-oid]

Four scenes against a REAL cluster, driven end to end by this recorder: terminal work renders in a styled
terminal pane inside the recorded page, and every command shown is actually run, its output streamed into the
pane as it arrives, so the timings are real. Captions follow the product demos' style (scripts/demo/record.py):
drawn on screen, written as WebVTT, muxed into the mp4, and collected into a transcript with the facts read
during the recording. Synthetic data only; no paid model key and no Datadog key exist in these namespaces.

Scenes, in order (they share one installation and must run in this order; `all` records them all):

5. install  - an empty namespace, the operator Secrets (values never shown), and deploy.sh install to ready.
6. review   - a case reviewed and approved in the browser through the forwarded origin; the order appears in
              the sandbox ERP. Extraction is the runner's stub: the cluster holds no model credential.
7. recovery - the ERP commits an order and the reply is lost with the worker killed outright; the lease is
              waited out for real (the runbook forbids shortening it) while the evidence rows are inspected;
              the replacement confirms by lookup. One order.
8. upgrade  - a second installation's identity is read, the first is upgraded through its maintenance window,
              and both are shown unmoved where it counts.

Namespaces demo-k8s and demo-k8s-b are recreated at the start of a full run (--keep reuses them). The images
must already be in the cluster as order-intake-desk:ci and sandbox-erp:ci (kind load docker-image).
"""

import argparse
import json
import os
import secrets as pysecrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))   # tests/ holds the cluster harness; neither ships in any image (ADR 0008)

from harbor.settings import Settings  # noqa: E402
from tests.kubernetes import harness  # noqa: E402
from tests.kubernetes.conftest import Cluster, _rewrite  # noqa: E402

DEMO = ROOT / ".demo"
OUT = ROOT / "docs" / "demo"
SIZE = {"width": 1920, "height": 1080}
SCENES = ["install", "review", "recovery", "upgrade"]
NUMBER = {name: i + 5 for i, name in enumerate(SCENES)}   # the product demos are 1-4
TITLES = {"install": "A fresh Kubernetes install, from an empty namespace to ready",
          "review": "Review and approval through the forwarded origin, order created once",
          "recovery": "A worker killed after the ERP commits: the lease expires, a lookup confirms, one order",
          "upgrade": "A maintenance-window upgrade; a second installation unmoved throughout"}

NS, NS_B = "demo-k8s", "demo-k8s-b"
APP = "orders-order-intake-desk"
HARBOR_DB_PORT, SANDBOX_DB_PORT, S3_PORT, ERP_PORT = 57441, 57442, 57443, 57444
ORIGIN = "http://localhost:8080"

CAPTION_JS = """text => {
  let el = document.getElementById('demo-caption');
  if (!el) {
    el = document.createElement('div');
    el.id = 'demo-caption';
    el.style.cssText = 'position:fixed;left:50%;bottom:32px;transform:translateX(-50%);max-width:1500px;z-index:99999;'
      + 'background:#ffffff;color:#16150f;border:1.5px solid #16150f;border-radius:2px;'
      + 'font:500 24px/1.45 "Space Grotesk",system-ui,-apple-system,"Segoe UI",sans-serif;padding:14px 24px;'
      + 'box-shadow:0 0 0 6px rgba(250,250,247,0.85);pointer-events:none;text-align:left';
    document.body.appendChild(el);
  }
  el.textContent = text;
  el.style.display = text ? 'block' : 'none';
}"""
RING_JS = """el => {
  el.scrollIntoView({block: 'center', inline: 'nearest'});
  el.style.outline = '3px solid #2f6bff';
  el.style.outlineOffset = '2px';
  setTimeout(() => { el.style.outline = ''; el.style.outlineOffset = ''; }, 1400);
}"""

TERMINAL_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>operator terminal</title><style>
  body { margin:0; background:#fafaf7; font-family:"Space Grotesk",system-ui,sans-serif; }
  #card { margin:48px auto 24px; max-width:1500px; background:#ffffff; border:1.5px solid #16150f;
          border-radius:2px; padding:28px 36px; color:#16150f; }
  #card h1 { font-size:34px; margin:0 0 10px; } #card p { font-size:21px; margin:4px 0; color:#3c3a33; }
  #card table { border-collapse:collapse; margin-top:12px; font-size:19px; }
  #card td { padding:3px 18px 3px 0; vertical-align:top; } #card td:first-child { color:#6b6959; }
  #wrap { margin:0 auto 140px; max-width:1760px; background:#131310; border:1.5px solid #16150f;
          border-radius:4px; padding:10px 0 14px; }
  #bar { padding:4px 18px 10px; color:#8a8778; font:500 17px "Space Grotesk",sans-serif;
         border-bottom:1px solid #2a2a24; }
  #term { margin:0; padding:14px 22px; color:#e8e6dc; font:17px/1.42 ui-monospace,SFMono-Regular,Menlo,monospace;
          white-space:pre-wrap; word-break:break-all; height:780px; overflow:hidden; }
  #term span.cmd { color:#9fd0ff; } #term span.say { color:#b9b5a4; } #term span.ok { color:#9fe0a8; }
</style></head><body>
  <div id="card" style="display:none"></div>
  <div id="wrap"><div id="bar">operator@local — kubectl context: <b id="ctx"></b></div>
  <pre id="term"></pre></div>
<script>
  const term = document.getElementById('term');
  window.append = (text, cls) => {
    const s = document.createElement('span');
    if (cls) s.className = cls;
    s.textContent = text + "\\n";
    term.appendChild(s);
    while (term.children.length > 220) term.removeChild(term.firstChild);
    term.scrollTop = term.scrollHeight;
  };
  window.card = html => { const c = document.getElementById('card');
    c.innerHTML = html; c.style.display = html ? 'block' : 'none'; };
  window.setctx = t => document.getElementById('ctx').textContent = t;
</script></body></html>"""


def sh(*cmd: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


@dataclass
class KScene:
    page: Page
    context: str
    started: float = field(default_factory=time.monotonic)
    caption_text: str = ""
    cues: list[tuple[float, str]] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)

    def say(self, text: str, hold: float = 4.0) -> None:
        self.caption_text = text
        self.page.evaluate(CAPTION_JS, text)
        self.cues.append((time.monotonic() - self.started, text))
        if text:
            self.lines.append(f"- **{self.clock()}** {text}")
        self.page.wait_for_timeout(int(hold * 1000))

    def note(self, fact: str) -> None:
        self.facts.append(f"- {fact}")

    def clock(self) -> str:
        s = int(time.monotonic() - self.started)
        return f"{s // 60}:{s % 60:02d}"

    # --- terminal ----------------------------------------------------------------------------------------------
    def echo(self, text: str, cls: str = "") -> None:
        self.page.evaluate("a => append(a[0], a[1])", [text, cls])

    def run(self, cmd: list[str], display: str | None = None, note: bool = True, tail: int | None = None,
            ok: bool = True) -> str:
        """Run a real command, streaming its output into the terminal pane as it arrives. `display` is what the
        screen shows (secrets never go on screen); the transcript records the display form and the exit code."""
        shown = display or " ".join(cmd)
        self.echo(f"$ {shown}", "cmd")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        out: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            out.append(line.rstrip("\n"))
            if tail is None or len(out) <= tail:
                self.echo(out[-1])
        proc.wait()
        if tail is not None and len(out) > tail:
            self.echo(f"... ({len(out) - tail} more lines)")
        self.page.wait_for_timeout(500)
        if note:
            self.note(f"`{shown}` exit {proc.returncode}" + (f": {out[-1]}" if out else ""))
        if ok and proc.returncode != 0:
            raise SystemExit(f"{shown}: exit {proc.returncode}\n" + "\n".join(out[-25:]))
        return "\n".join(out)

    def psql(self, namespace: str, pod: str, user: str, db: str, sql: str, what: str) -> str:
        """A real psql through kubectl exec: the description goes on screen as a comment, the SQL runs as
        shown, and the full result table goes into the transcript's facts."""
        self.echo(f"# {what}", "say")
        out = self.run(["kubectl", "--context", self.context, "-n", namespace, "exec", pod, "--",
                        "psql", "-U", user, "-d", db, "-P", "border=2", "-c", sql],
                       display=f"kubectl -n {namespace} exec {pod} -- psql -U {user} -d {db} -c \"{sql}\"",
                       note=False)
        self.facts += [f"- {what} (`psql` in {namespace}):", "", "```", out.rstrip(), "```", ""]
        return out

    def card(self, html: str) -> None:
        self.page.evaluate("h => card(h)", html)

    def click(self, locator, pause: float = 0.9) -> None:
        locator.wait_for(state="visible")
        locator.evaluate(RING_JS)
        self.page.wait_for_timeout(int(pause * 1000))
        locator.click()


def _vtt(s: KScene, end: float) -> str:
    def stamp(t: float) -> str:
        ms = int(round(t * 1000))
        return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"
    out = ["WEBVTT", ""]
    cues = s.cues + [(end, "")]
    for n, ((start, text), (nxt, _)) in enumerate(zip(cues, cues[1:], strict=False), 1):
        if text and nxt > start:
            cue = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            out += [str(n), f"{stamp(start)} --> {stamp(nxt)}", cue, ""]
    return "\n".join(out)


def _transcript(name: str, s: KScene, mp4: Path) -> str:
    return "\n".join([
        f"# Demo {NUMBER[name]}: {TITLES[name]}", "",
        f"Video: [{mp4.name}]({mp4.name}). Recorded {time.strftime('%Y-%m-%d')} by scripts/demo/record_k8s.py "
        f"against a kind cluster (context {s.context}, namespaces {NS} and {NS_B}); every command shown was run "
        "during the recording. Synthetic data only; no paid model or Datadog credential exists in these "
        "namespaces.", "",
        "## Captions", "", *s.lines, "",
        "## Facts read during the recording", "", *s.facts, ""])


# --- cluster plumbing (offscreen) --------------------------------------------------------------------------------

def set_cluster_env(context: str) -> None:
    os.environ["K8S_CONTEXT"] = context
    os.environ["K8S_NAMESPACE"] = NS
    os.environ["K8S_PUBLIC_ORIGIN"] = ORIGIN


def provision_namespaces(context: str, keep: bool) -> None:
    """Fresh namespaces and operator Secrets. Secret values are generated here and go only to kubectl."""
    for ns in (NS, NS_B):
        exists = sh("kubectl", "--context", context, "get", "namespace", ns, check=False).returncode == 0
        if exists and keep:
            continue
        if exists:
            print(f"deleting namespace {ns} ...")
            sh("kubectl", "--context", context, "delete", "namespace", ns, "--wait=true")
        sh("kubectl", "--context", context, "create", "namespace", ns)
        pw_h, pw_s, sk = pysecrets.token_hex(16), pysecrets.token_hex(16), pysecrets.token_hex(16)
        t_api, t_rst = pysecrets.token_hex(16), pysecrets.token_hex(16)
        ak = f"harbor-{ns}"
        k = ["kubectl", "--context", context, "-n", ns, "create", "secret", "generic"]
        sh(*k, "demo-harbor-db", f"--from-literal=password={pw_h}")
        sh(*k, "demo-sandbox-db", f"--from-literal=password={pw_s}")
        sh(*k, "demo-versitygw", f"--from-literal=root-access-key={ak}", f"--from-literal=root-secret-key={sk}")
        sh(*k, "sandbox-credentials",
           f"--from-literal=database-url=postgresql://sandbox:{pw_s}@demo-sandbox-db:5432/sandbox",
           f"--from-literal=api-token={t_api}", f"--from-literal=admin-token={pysecrets.token_hex(16)}",
           f"--from-literal=reset-token={t_rst}")
        sh(*k, "harbor-credentials",
           f"--from-literal=database-url=postgresql://harbor:{pw_h}@demo-harbor-db:5432/harbor",
           f"--from-literal=aws-access-key-id={ak}", f"--from-literal=aws-secret-access-key={sk}",
           "--from-literal=oidc-client-secret=unused",
           f"--from-literal=session-secret={pysecrets.token_hex(32)}",
           f"--from-literal=erp-token={t_api}", f"--from-literal=erp-reset-token={t_rst}",
           "--from-literal=anthropic-api-key=demo-dummy-model-key-never-used")


def overlay(path: Path, origin: str, public_s3: str | None) -> Path:
    lines = ["image:", "  tag: ci", "config:",
             f"  publicOrigin: {origin}", "  devRoles: reviewer,approver,administrator"]
    if public_s3:
        lines += ["  s3:", f"    publicEndpointUrl: {public_s3}"]
    path.write_text("\n".join(lines) + "\n")
    return path


def deploy_cmd(command: str, namespace: str, context: str, ov: Path) -> list[str]:
    return [str(ROOT / "scripts" / "k8s" / "deploy.sh"), command, "--context", context, "--namespace", namespace,
            "--deps-values", "charts/demo-dependencies/examples/local-kind.yaml",
            "--erp-values", "charts/sandbox-erp/examples/local-kind.yaml",
            "--erp-values", "tests/kubernetes/values/erp-ci.yaml",
            "--app-values", "charts/order-intake-desk/examples/local-kind.yaml",
            "--app-values", str(ov.relative_to(ROOT))]


class Env:
    """Forwards, API client and stub extraction for the A installation (offscreen preparation only)."""

    def __init__(self, context: str):
        set_cluster_env(context)
        self.cluster = Cluster()
        c = self.cluster
        c.forward("demo-harbor-db", HARBOR_DB_PORT, 5432)
        c.forward("demo-sandbox-db", SANDBOX_DB_PORT, 5432)
        c.forward("demo-versitygw", S3_PORT, 7070)
        c.forward(c.erp_fullname(), ERP_PORT, 8100)
        self.harbor_dsn = _rewrite(c.secret_value("harbor-credentials", "database-url"), HARBOR_DB_PORT)
        os.environ["AWS_ACCESS_KEY_ID"] = c.secret_value("harbor-credentials", "aws-access-key-id")
        os.environ["AWS_SECRET_ACCESS_KEY"] = c.secret_value("harbor-credentials", "aws-secret-access-key")
        config = c.kubectl("get", "configmap", f"{APP}-config", "-o",
                           "go-template={{index .data \"HARBOR_S3_BUCKET\"}} "
                           "{{index .data \"HARBOR_S3_REGION\"}}").stdout.split()
        os.environ.update({"HARBOR_DATABASE_URL": self.harbor_dsn, "HARBOR_S3_BUCKET": config[0],
                           "HARBOR_S3_REGION": config[1], "HARBOR_S3_ENDPOINT_URL": f"http://127.0.0.1:{S3_PORT}"})
        self.settings = Settings.from_env()
        self.api = httpx.Client(base_url=ORIGIN, headers={"Origin": ORIGIN}, timeout=30)
        self.erp_admin = httpx.Client(base_url=f"http://127.0.0.1:{ERP_PORT}", timeout=30, headers={
            "Authorization": f"Bearer {c.secret_value('sandbox-credentials', 'admin-token')}"})

    def draft_case(self) -> dict:
        """Intake + runner-stubbed extraction with the workers down; workers back up afterward."""
        self.cluster.ensure_api_forward()
        self.cluster.scale_workers(0)
        case = harness.intake_pdf(self.api)
        ran = dict(harness.stub_extract_all(self.settings, {case["case_id"]: case}))
        assert ran.get(case["case_id"]) == "draft", ran
        self.cluster.scale_workers(1)
        harness.wait_case(self.api, case["case_id"], {"draft_ready"})
        return case


# --- scenes -------------------------------------------------------------------------------------------------------

def identity_card(context: str) -> str:
    commit = sh("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD").stdout.strip()
    helm = sh("helm", "version", "--template", "{{.Version}}").stdout.strip()
    server = json.loads(sh("kubectl", "--context", context, "version", "-o", "json").stdout)
    kube = server["serverVersion"]["gitVersion"]
    chart = next(line.split()[1] for line in
                 (ROOT / "charts" / "order-intake-desk" / "Chart.yaml").read_text().splitlines()
                 if line.startswith("version:"))
    return ("<h1>Order Intake Desk on Kubernetes — Phase 1 operator demo</h1>"
            "<p>Everything on screen runs now, against a real cluster. Synthetic data; no paid credentials.</p>"
            f"<table><tr><td>commit</td><td>{commit}</td></tr>"
            "<tr><td>images</td><td>order-intake-desk:ci, sandbox-erp:ci (contents gated, ADR 0008)</td></tr>"
            f"<tr><td>chart</td><td>order-intake-desk-{chart}</td></tr>"
            f"<tr><td>kubernetes</td><td>{kube} on kind</td></tr>"
            f"<tr><td>helm</td><td>{helm}</td></tr>"
            "<tr><td>acceptance</td><td>18 scenarios in tests/kubernetes; evidence in "
            "docs/deployment/phase1-acceptance.md</td></tr></table>")


def install(s: KScene, args) -> None:
    s.card(identity_card(s.context))
    s.say("Order Intake Desk, deployed to Kubernetes. One commit, two images, three Helm releases - and an "
          "operator procedure that is scripted, bounded and never destructive.", 9)
    s.card("")
    s.say("The namespace is empty. The only thing that exists is the operator's Secrets - created outside the "
          "charts, referenced by name, never carried as Helm values.", 6)
    s.run(["kubectl", "--context", s.context, "-n", NS, "get", "pods"])
    s.run(["kubectl", "--context", s.context, "-n", NS, "get", "secrets"])
    s.say("One command installs everything in order: preflight, databases and object store, bucket and CORS, "
          "the sandbox ERP and its seed, migrations, the app, the one-time dataset bind, workers, smoke.", 7)
    t0 = time.monotonic()
    s.run(deploy_cmd("install", NS, s.context, args.overlay_a), tail=60)
    took = time.monotonic() - t0
    s.note(f"deploy.sh install wall time: {took:.1f}s")
    s.say(f"Installed and verified in {took:.0f} seconds: migrations applied under the advisory lock, dataset "
          "bound exactly once, smoke checks green.", 6)
    s.run(["kubectl", "--context", s.context, "-n", NS, "get", "pods"])
    s.say("Preflight checked the Secrets by key NAME only; nothing in this procedure can print a secret, reset "
          "a dataset, or delete storage.", 6)


def review(s: KScene, args, env: Env, case: dict) -> None:
    s.say("A purchase order arrived through the intake API and was extracted by the test runner's stub: the "
          "cluster carries no model credential, so extraction work reaching a Pod would fail visibly.", 7)
    s.page.goto(f"{ORIGIN}/cases/{case['case_id']}")
    s.page.wait_for_load_state("networkidle")
    s.page.locator("main.case-screen[data-refreshing='false']").wait_for(timeout=120000)
    s.page.evaluate(CAPTION_JS, s.caption_text)
    s.say("The review desk, through a kubectl port-forward on the exact configured origin - the Origin check, "
          "cookies and CSP all depend on it being exact.", 6)
    s.click(s.page.get_by_role("button", name="Open original"))
    s.page.wait_for_timeout(2500)
    s.say("The original renders from private object storage through a presigned link, signed for the one "
          "public store address the browser can reach. A different host - even the same listener - is a 403.", 7)
    preview = env.api.get(f"/api/cases/{case['case_id']}/approval").json()
    s.note(f"Approval preview: revision {preview['revision']['number']}, report {preview['report']['id']}, "
           f"facts_source {preview['report']['facts_source']}, payload sha256 {preview['payload_sha256']}")
    s.say("Validation ran in the cluster against the live sandbox ERP - facts_source says erp, and the facts "
          "expire after five minutes.", 5)
    if s.page.get_by_text("too old to approve").count():   # facts aged while earlier scenes recorded
        s.click(s.page.locator(".status-bar").get_by_role("button", name="Revalidate"))
        s.page.wait_for_timeout(1500)
    s.page.locator("button.primary:text-is('Approve'):enabled").wait_for(timeout=90000)
    s.click(s.page.get_by_role("button", name="Approve", exact=True))
    s.page.get_by_test_id("confirm-hash").wait_for()
    s.page.get_by_test_id("confirm-hash").evaluate(RING_JS)
    s.say("The confirm step names the revision, the report and the SHA-256 of the exact payload.", 5)
    s.click(s.page.get_by_role("button", name="Confirm approval"))
    s.page.locator(".approved").wait_for(timeout=30000)
    s.say("Approved: the approval, the submission intent and its idempotency key commit in one transaction. A "
          "worker Pod picks it up from here.", 5)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status = env.api.get(f"/api/cases/{case['case_id']}").json()["case"]["status"]
        if status == "submitted":
            break
        s.page.wait_for_timeout(700)
    s.page.reload()
    s.page.wait_for_load_state("networkidle")
    s.page.evaluate(CAPTION_JS, s.caption_text)
    s.say("Submitted. The sandbox ERP's own record, read from its admin view:", 4)
    intent = env.api.get(f"/api/cases/{case['case_id']}/approval").json()["approval"]["intent"]
    ref, dataset = intent["external_ref"], intent["dataset"]
    s.page.goto(f"http://localhost:{ERP_PORT}/admin/orders/view?external_ref={ref}&dataset={dataset}")
    s.page.wait_for_load_state("networkidle")
    s.page.evaluate(CAPTION_JS, s.caption_text)
    body = s.page.locator("body").inner_text()
    s.note(f"Sandbox order view for {ref}: " + " | ".join(line for line in body.splitlines()
                                                          if "SO-" in line or "order" in line.lower())[:400])
    s.say("One order, one create request, for this external reference. Created once - shown at the "
          "destination, never assumed from a reply.", 7)


def recovery(s: KScene, args, env: Env, case: dict) -> None:
    s.say("The hard case: the ERP commits the order and the reply never arrives, because the worker dies at "
          "that exact moment. The sandbox can arm that fault deterministically.", 7)
    # Fresh facts: approval refuses a validation report older than five minutes, and ours has been aging.
    # Wait for the NEW report (the old one stays approvable while revalidation is pending, and approve
    # refuses VALIDATION_PENDING until the queued job lands).
    old_report = case["preview"]["report"]["id"]
    env.api.post(f"/api/cases/{case['case_id']}/revalidate",
                 json={"revision": case["preview"]["revision"]["number"]})
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        p = env.api.get(f"/api/cases/{case['case_id']}/approval").json()
        if (p.get("report") or {}).get("id") != old_report and p["report"].get("approvable"):
            break
        time.sleep(2)
    harness.make_approvable(env.api, case)
    ref = case["external_ref"]
    fid = harness.arm_fault(env.erp_admin, "drop_response_after_commit", ref, {"hold_seconds": 30})
    s.note(f"Armed drop_response_after_commit fault {fid} for {ref}")
    s.echo(f"POST /admin/faults  drop_response_after_commit  external_ref={ref}  -> armed (fault {fid})", "say")
    harness.approve(env.api, case["case_id"], case["preview"])
    s.note("Approved via the forwarded API")
    s.say("Approved. The worker claims the submission, sends the create - and the sandbox holds the reply.", 3)
    harness.wait_attempt(env.harbor_dsn, case["case_id"], 1)
    event = harness.wait_fault_event(env.erp_admin, ref)
    s.note(f"Fault event ground truth: order_created={event['ground_truth']['order_created']} "
           f"order_id={event['ground_truth'].get('order_id')}")
    # The kill must land inside the client-timeout window: caption AFTER, not before.
    (pod,) = env.cluster.worker_pods()
    s.run(["kubectl", "--context", s.context, "-n", NS, "delete", "pod", pod,
           "--grace-period=0", "--force", "--wait=false"])
    s.killed_at = time.monotonic()
    s.say("The sandbox's ground truth says the order EXISTS - and the worker just died holding the reply. "
          "No grace period, no goodbye.", 6)
    s.psql(NS, "demo-harbor-db-0", "harbor", "harbor",
           f"SELECT state, attempts, (lease_until > now()) AS lease_live FROM jobs WHERE kind='submit' "
           f"AND case_id='{case['case_id']}'",
           "SELECT state, attempts, (lease_until > now()) AS lease_live FROM jobs WHERE kind='submit' AND case_id=...")
    s.say("The job is still leased to the dead worker. Nobody shortens a lease by hand - the runbook forbids "
          "it - so the replacement must wait the full two minutes out. Meanwhile, the evidence so far:", 8)
    s.psql(NS, "demo-harbor-db-0", "harbor", "harbor",
           f"SELECT a.attempt_no, a.fencing_token, o.classification FROM submission_attempts a LEFT JOIN "
           f"submission_attempt_outcomes o ON o.attempt_id = a.id JOIN submission_intents i ON a.intent_id = i.id "
           f"WHERE i.case_id='{case['case_id']}'",
           "attempt 1 and its (missing) outcome for this case")
    s.say("One attempt, no outcome: Harbor knows it sent something and never learned what happened. It will "
          "not guess, and it will not resend blindly.", 7)
    s.psql(NS, "demo-sandbox-db-0", "sandbox", "sandbox",
           f"SELECT external_ref, id FROM orders WHERE external_ref='{ref}'",
           "the destination's truth: the order this reply would have confirmed")
    s.say("The destination already has the order. Resending would duplicate it; doing nothing would lose the "
          "confirmation. The protocol does neither: it waits, then looks.", 8)
    last_tick = 0.0
    while True:   # the wait ticks on screen; measured from the kill, and the lease is never shortened
        since = time.monotonic() - s.killed_at
        if env.api.get(f"/api/cases/{case['case_id']}").json()["case"]["status"] == "submitted":
            break
        if since - last_tick >= 20:
            s.echo(f"... still leased to the dead worker: {since:.0f}s since the kill (lease 120s)", "say")
            last_tick = since
        if since > 300:
            raise SystemExit("case never confirmed after the lease")
        s.page.wait_for_timeout(3000)
    waited = time.monotonic() - s.killed_at
    s.note(f"Kill to confirmed: {waited:.1f}s (submission lease 120s, unshortened)")
    s.echo(f"... confirmed, {waited:.0f}s after the kill", "ok")
    s.say(f"{waited:.0f} seconds after the kill: the lease expired, a replacement worker reclaimed the SAME job "
          "with a higher fencing token, and confirmed by LOOKUP - it asked the ERP what happened instead of "
          "resending.", 8)
    s.psql(NS, "demo-harbor-db-0", "harbor", "harbor",
           f"SELECT l.fencing_token, lo.classification, lo.verified, lo.order_id FROM submission_lookups l "
           f"JOIN submission_lookup_outcomes lo ON lo.lookup_id = l.id JOIN submission_intents i "
           f"ON l.intent_id = i.id WHERE i.case_id='{case['case_id']}'",
           "the lookup that confirmed it: FOUND, verified, the order id")
    s.psql(NS, "demo-sandbox-db-0", "sandbox", "sandbox",
           f"SELECT (SELECT count(*) FROM orders WHERE external_ref='{ref}') AS orders, "
           f"(SELECT count(*) FROM received_requests WHERE external_ref='{ref}') AS create_requests",
           "orders and create requests at the destination for this reference")
    s.say("One order, one create request, one confirmed intent - in THIS recorded scenario. That is the claim: "
          "fenced at-least-once work with verified-once evidence, not \"exactly-once\".", 9)


def upgrade(s: KScene, args, env: Env, case: dict) -> None:
    s.say("Two installations of the same charts share this cluster: different namespaces, credentials, "
          "databases and datasets. First, B's identity - we will read it again after operating on A.", 7)
    b_forward = subprocess.Popen(["kubectl", "--context", s.context, "-n", NS_B, "port-forward",
                                  f"svc/{APP}", "8081:8080"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2)
    counts_sql = "SELECT (SELECT count(*) FROM orders) AS orders, (SELECT count(*) FROM received_requests) AS received"
    try:
        b_before = s.run(["curl", "-s", "http://localhost:8081/api/admin/dataset"],
                         display="curl -s http://localhost:8081/api/admin/dataset   # B, through its own forward")
        before = s.psql(NS_B, "demo-sandbox-db-0", "sandbox", "sandbox", counts_sql,
                        "B's order and request counts, before")
        s.say("Now A is upgraded through the default maintenance window: record the previous state, pause "
              "dispatch, drain the workers, migrate under the advisory lock, roll out, verify, resume.", 7)
        env.cluster.release_api_forward()
        s.run(deploy_cmd("upgrade", NS, s.context, args.overlay_a), tail=45)
        env.cluster.ensure_api_forward()
        status = env.api.get(f"/api/cases/{case['case_id']}").json()["case"]["status"]
        s.note(f"Case {case['case_id']} after the upgrade window: {status}")
        s.say(f"The window closed, dispatch resumed, and the data came across: the case approved on camera "
              f"earlier is still {status}. Same databases, same dataset, nothing reseeded.", 7)
        b_after = s.run(["curl", "-s", "http://localhost:8081/api/admin/dataset"],
                        display="curl -s http://localhost:8081/api/admin/dataset   # B, again")
        after = s.psql(NS_B, "demo-sandbox-db-0", "sandbox", "sandbox", counts_sql,
                       "B's order and request counts, after")
    finally:
        b_forward.terminate()
    unmoved = b_before.strip() == b_after.strip() and before.strip() == after.strip()
    s.note(f"B unmoved (dataset identity and counts byte-identical before/after): {unmoved}")
    if not unmoved:
        raise SystemExit("B moved during A's upgrade - not publishing this take")
    s.say("And B never moved: same dataset identity, same counts, reachable throughout. Independent in naming "
          "and data - which is NOT a hostile-tenant isolation claim. Separate control planes are Phase 2: "
          "vCluster.", 9)


# --- recording ------------------------------------------------------------------------------------------------------

def record(name: str, args, env: Env | None, cases: dict[str, dict]) -> None:
    tmp = DEMO / "video-tmp" / f"k8s-{name}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=SIZE, record_video_dir=str(tmp), record_video_size=SIZE)
        if env is not None:   # the sandbox admin view needs its bearer token, attached only for that host
            token = env.erp_admin.headers["Authorization"]

            def with_token(route):
                route.continue_(headers={**route.request.headers, "authorization": token})

            ctx.route(lambda url: url.split("://", 1)[-1].split("/", 1)[0] == f"localhost:{ERP_PORT}", with_token)
        page = ctx.new_page()
        page.set_content(TERMINAL_HTML, wait_until="load")
        page.evaluate("t => setctx(t)", args.context)
        scene = KScene(page, args.context)
        try:
            if name == "install":
                install(scene, args)
            elif name == "review":
                review(scene, args, env, cases["review"])
            elif name == "recovery":
                recovery(scene, args, env, cases["recovery"])
            else:
                upgrade(scene, args, env, cases["review"])
            scene.say("", 1.5)
            ended = time.monotonic() - scene.started
        finally:
            video = page.video
            ctx.close()
            browser.close()
        webm = Path(video.path())
    OUT.mkdir(parents=True, exist_ok=True)
    mp4 = OUT / f"{NUMBER[name]:02d}-k8s-{name}.mp4"
    vtt = mp4.with_suffix(".vtt")
    vtt.write_text(_vtt(scene, ended))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(webm), "-i", str(vtt), "-map", "0:v",
                    "-map", "1:s", "-c:v", "libx264", "-preset", "slow", "-crf", "26", "-pix_fmt", "yuv420p",
                    "-c:s", "mov_text", "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English",
                    "-movflags", "+faststart", str(mp4)], check=True)
    (OUT / f"{NUMBER[name]:02d}-k8s-{name}.md").write_text(_transcript(name, scene, mp4))
    print(f"{name}: {mp4.relative_to(ROOT)} ({mp4.stat().st_size // 1024} KiB), {scene.clock()}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scene", choices=[*SCENES, "all"], default="all")
    ap.add_argument("--context", default="kind-oid")
    ap.add_argument("--keep", action="store_true", help="reuse existing demo-k8s namespaces (skips reprovision)")
    args = ap.parse_args()
    names = SCENES if args.scene == "all" else [args.scene]
    os.chdir(ROOT)   # deploy.sh values paths are repo-relative

    args.overlay_a = overlay(DEMO / "k8s-overlay-a.yaml", ORIGIN, f"http://localhost:{S3_PORT}")
    overlay_b = overlay(DEMO / "k8s-overlay-b.yaml", "http://localhost:8081", None)
    DEMO.mkdir(exist_ok=True)
    provision_namespaces(args.context, args.keep)
    if "upgrade" in names:   # B is installed offscreen; the camera only reads it
        print("installing the B environment (offscreen) ...")
        subprocess.run(deploy_cmd("install", NS_B, args.context, overlay_b), check=True,
                       capture_output=True, text=True)

    if names == ["install"]:
        record("install", args, None, {})
        return
    if "install" in names:
        record("install", args, None, {})
    env = Env(args.context)
    cases: dict[str, dict] = {}
    if "review" in names or "upgrade" in names:
        print("preparing the review case (offscreen stub extraction) ...")
        cases["review"] = env.draft_case()
    if "recovery" in names:
        print("preparing the recovery case (offscreen stub extraction) ...")
        cases["recovery"] = env.draft_case()
        harness.make_approvable(env.api, cases["recovery"])
    for name in names:
        if name != "install":
            record(name, args, env, cases)
    env.cluster.close()


if __name__ == "__main__":
    main()
