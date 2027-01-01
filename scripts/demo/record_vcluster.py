"""Record the Phase 2 vCluster operator demos (RC1-883, docs/deployment/phase2-acceptance.md).

    uv run python scripts/demo/record_vcluster.py [--scene environments|outage|independence|platform|all]
                                                  [--context kind-oid]

Four scenes against the REAL evaluation environments (eval-a and eval-b from scripts/k8s/vcluster.sh,
eval-c from the vCluster Platform template), reusing the Phase 1 recorder's terminal pane and caption
stack (scripts/demo/record_k8s.py): every command shown is actually run, its output streamed as it
arrives, so the timings are real. Synthetic data only; no paid model credential exists anywhere here.

Scenes (independent takes; `all` records them in order):

 9. environments  - one host cluster, three complete installations of the same charts, each behind its
                    own API server: same release names, same Secret names, zero collisions.
10. outage        - a database StatefulSet scaled to zero inside one environment: readiness names the
                    dependency, the API Pod never restarts, recovery is the scale back.
11. independence  - eval-a is upgraded through its maintenance window while eval-b's identity is read
                    before and after: byte-identical, reachable throughout.
12. platform      - self-service: the platform environment is deleted and reprovisioned from the
                    template on camera, then shown in the platform UI. Free tier, activated instance.

Prerequisites: eval-a/eval-b provisioned (vcluster.sh) with kubeconfigs in .vcluster/, eval-c
provisioned (platform.sh), the platform port-forward up on localhost:59000, and enough free node
memory for one environment's delete/recreate (scene 12). The recorder kills no forwards it did not
start; stray kubectl port-forwards on 8090/59441/59442 make takes fail early and honestly.
"""

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.demo.record_k8s import (  # noqa: E402
    CAPTION_JS,
    SIZE,
    TERMINAL_HTML,
    KScene,
    _vtt,
    sh,
)

DEMO = ROOT / ".demo"
OUT = ROOT / "docs" / "demo"
SCENES = ["environments", "outage", "independence", "platform"]
NUMBER = {name: i + 9 for i, name in enumerate(SCENES)}   # Phase 1 k8s demos are 5-8
TITLES = {
    "environments": "Three complete installations on one host, each behind its own API server",
    "outage": "A database taken down inside one environment: readiness names it, nothing restarts",
    "independence": "eval-a upgraded through its maintenance window; eval-b byte-identical throughout",
    "platform": "Self-service: an environment deleted and reprovisioned from the platform template",
}

HOST_NS = {"eval-a": "vcluster-eval-a", "eval-b": "vcluster-eval-b", "eval-c": "loft-default-v-eval-c"}
APP = "orders-order-intake-desk"
PLATFORM_URL = "https://localhost:59000"
PLATFORM_PASSWORD_CMD = ["kubectl", "--context", "kind-oid", "get", "ns", "vcluster-platform",
                         "-o", "jsonpath={.metadata.uid}"]
READYZ_PORT_A = 59441
DATASET_SQL = "SELECT dataset, epoch, kind FROM dataset_events ORDER BY created_at DESC LIMIT 1"
COUNTS_SQL = ("SELECT (SELECT count(*) FROM orders) AS orders, "
              "(SELECT count(*) FROM received_requests) AS received")


def synced(service: str, env: str) -> str:
    return f"{service}-x-orders-x-{env}"


def synced_pod(statefulset: str, env: str) -> str:
    """The host-side name of a synced StatefulSet Pod: the ordinal stays with the Pod name."""
    return f"{statefulset}-0-x-orders-x-{env}"


def vkubectl(env: str, *args: str) -> list[str]:
    return ["kubectl", "--kubeconfig", f".vcluster/{env}.kubeconfig", "-n", "orders", *args]


def forward(context: str, env: str, service: str, local: int, remote: int) -> subprocess.Popen:
    """A host-side forward to a synced Service (the stable path: no virtual-API tunnel)."""
    proc = subprocess.Popen(["kubectl", "--context", context, "-n", HOST_NS[env], "port-forward",
                             f"svc/{synced(service, env)}", f"{local}:{remote}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2.5)
    if proc.poll() is not None:
        raise SystemExit(f"port-forward {local} -> {synced(service, env)} died at start (port busy?)")
    return proc


# --- scenes -------------------------------------------------------------------------------------------------------

def identity_card(context: str) -> str:
    commit = sh("git", "-C", str(ROOT), "rev-parse", "--short", "HEAD").stdout.strip()
    chart = next(line.split()[1] for line in
                 (ROOT / "charts" / "order-intake-desk" / "Chart.yaml").read_text().splitlines()
                 if line.startswith("version:"))
    return ("<h1>Order Intake Desk on vCluster — Phase 2 operator demo</h1>"
            "<p>Everything on screen runs now, against real virtual clusters on one kind host. "
            "Synthetic data; no paid credentials.</p>"
            f"<table><tr><td>commit</td><td>{commit}</td></tr>"
            f"<tr><td>charts</td><td>the unchanged Phase 1 charts (order-intake-desk-{chart})</td></tr>"
            "<tr><td>vCluster</td><td>chart 0.38.1, virtual Kubernetes v1.36.8; Platform 5.0.1, free tier</td></tr>"
            "<tr><td>environments</td><td>eval-a, eval-b (CLI-provisioned) and eval-c (platform template)</td></tr>"
            "<tr><td>evidence</td><td>docs/deployment/phase2-acceptance.md</td></tr></table>")


def environments(s: KScene, args) -> None:
    s.card(identity_card(s.context))
    s.say("Phase 1 put Order Intake Desk on Kubernetes. Phase 2 runs complete, disposable copies of it - "
          "each evaluation environment a virtual cluster with its own API server on one shared host.", 9)
    s.card("")
    s.say("The host sees three environments as namespaces. Two were provisioned by script, one by a "
          "platform template - same charts either way.", 6)
    s.run(["sh", "-c", f"kubectl --context {s.context} get ns | grep -E 'NAME|vcluster|loft'"],
          display="kubectl get ns | grep -E 'vcluster|loft'")
    s.say("Each environment answers on its own API server, running its own Kubernetes - one minor version "
          "behind the host, which no namespace could do.", 6)
    s.run(["sh", "-c", "kubectl --context kind-oid version 2>/dev/null | tail -1"],
          display="kubectl version | tail -1   # host: v1.37.x")
    s.run(["sh", "-c", "kubectl --kubeconfig .vcluster/eval-a.kubeconfig version 2>/dev/null | tail -1"],
          display="kubectl --kubeconfig .vcluster/eval-a.kubeconfig version | tail -1   # eval-a: virtual v1.36.8")
    s.say("Inside every environment: the same namespace, the same three releases, the same Service and "
          "Secret names. Nothing is renamed to avoid collisions, because there is nothing to collide with.", 7)
    for env in ("eval-a", "eval-b", "eval-c"):
        s.run(["sh", "-c", " ".join(vkubectl(env, "get", "pods")) + " | head -8"],
              display=f"kubectl --kubeconfig .vcluster/{env}.kubeconfig -n orders get pods | head -8")
    s.say("And each owns its data: a different dataset identity in every environment, read from each "
          "environment's own database.", 5)
    for env in ("eval-a", "eval-b", "eval-c"):
        s.psql(HOST_NS[env], synced_pod("demo-harbor-db", env), "harbor", "harbor", DATASET_SQL,
               f"{env}'s dataset identity")
    s.say("Three complete installations, one host, zero shared state. Disposable by design - an "
          "environment is deleted whole, and the others never notice. That is the Phase 2 boundary.", 8)


def outage(s: KScene, args) -> None:
    s.say("A dependency fails inside one environment: eval-a's Harbor database goes away. The claim to "
          "check is not that nothing breaks - it is that the breakage is named, contained and undone.", 8)
    fwd = forward(s.context, "eval-a", APP, READYZ_PORT_A, 8080)
    try:
        s.run(["curl", "-s", f"http://localhost:{READYZ_PORT_A}/readyz"],
              display=f"curl -s localhost:{READYZ_PORT_A}/readyz   # eval-a's API, before")
        restarts_before = s.run(vkubectl("eval-a", "get", "pods", "-l",
                                         "app.kubernetes.io/name=order-intake-desk,app.kubernetes.io/component=api",
                                         "-o",
                                         "custom-columns=NAME:.metadata.name,RESTARTS:.status.containerStatuses[0].restartCount"),
                                display="kubectl -n orders get pods -o custom-columns=NAME,RESTARTS  # eval-a")
        s.say("Scale the database StatefulSet to zero - through eval-a's own API server. The host cluster "
              "is not touched.", 5)
        s.run(vkubectl("eval-a", "scale", "sts/demo-harbor-db", "--replicas=0"),
              display="kubectl --kubeconfig .vcluster/eval-a.kubeconfig -n orders "
                      "scale sts/demo-harbor-db --replicas=0")
        time.sleep(12)
        s.say("Readiness fails and says why. The API Pod itself keeps running: liveness is process-only, "
              "so a dependency outage never becomes a restart storm.", 6)
        s.run(["sh", "-c", f"curl -s -o /dev/null -w '%{{http_code}}\\n' http://localhost:{READYZ_PORT_A}/readyz; "
                           f"curl -s http://localhost:{READYZ_PORT_A}/readyz"],
              display=f"curl -s localhost:{READYZ_PORT_A}/readyz   # during the outage")
        s.say("Recovery is the reverse, and nothing needed repair in between.", 4)
        s.run(vkubectl("eval-a", "scale", "sts/demo-harbor-db", "--replicas=1"),
              display="kubectl ... scale sts/demo-harbor-db --replicas=1")
        s.run(vkubectl("eval-a", "rollout", "status", "sts/demo-harbor-db", "--timeout=180s"),
              display="kubectl ... rollout status sts/demo-harbor-db")
        deadline = time.monotonic() + 120
        code = ""
        while time.monotonic() < deadline:
            code = sh("curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                      f"http://localhost:{READYZ_PORT_A}/readyz", check=False).stdout.strip()
            if code == "200":
                break
            time.sleep(3)
        s.run(["sh", "-c", f"curl -s -o /dev/null -w '%{{http_code}}\\n' http://localhost:{READYZ_PORT_A}/readyz"],
              display=f"curl -s localhost:{READYZ_PORT_A}/readyz   # after recovery")
        if code != "200":
            raise SystemExit("eval-a readiness did not recover - not publishing this take")
        restarts_after = s.run(vkubectl("eval-a", "get", "pods", "-l",
                                        "app.kubernetes.io/name=order-intake-desk,app.kubernetes.io/component=api",
                                        "-o",
                                        "custom-columns=NAME:.metadata.name,RESTARTS:.status.containerStatuses[0].restartCount"),
                               display="kubectl -n orders get pods -o custom-columns=NAME,RESTARTS  # unchanged")
        if restarts_before.strip() != restarts_after.strip():
            raise SystemExit("the API Pod restarted during the outage - not publishing this take")
        s.note("API restart counts identical before/after: True")
        s.say("Ready again, restart counts unchanged. The same behavior the Phase 1 acceptance suite pins "
              "down - here, inside a virtual cluster.", 7)
    finally:
        fwd.terminate()


def independence(s: KScene, args) -> None:
    s.say("The change-isolation claim: operate on one environment while another is measured. eval-a gets "
          "a full maintenance-window upgrade; eval-b is read before and after.", 8)
    before_ds = s.psql(HOST_NS["eval-b"], synced_pod("demo-harbor-db", "eval-b"), "harbor", "harbor",
                       DATASET_SQL, "eval-b's dataset identity, before")
    before_counts = s.psql(HOST_NS["eval-b"], synced_pod("demo-sandbox-db", "eval-b"), "sandbox",
                           "sandbox", COUNTS_SQL, "eval-b's order and request counts, before")
    s.say("Now the upgrade, through eval-a's own API server: record state, pause dispatch, drain the "
          "workers, migrate under the advisory lock, roll out, verify, resume.", 7)
    t0 = time.monotonic()
    s.run(["env", "KUBECONFIG=.vcluster/eval-a.kubeconfig", "scripts/k8s/deploy.sh", "upgrade",
           "--context", "eval-a", "--namespace", "orders",
           "--app-values", "charts/order-intake-desk/examples/local-kind.yaml",
           "--app-values", "config/vcluster/eval-a-app.yaml"],
          display="KUBECONFIG=.vcluster/eval-a.kubeconfig scripts/k8s/deploy.sh upgrade --context eval-a "
                  "--namespace orders --app-values ... eval-a-app.yaml", tail=40)
    s.note(f"deploy.sh upgrade wall time: {time.monotonic() - t0:.1f}s")
    s.say("The window closed and eval-a verified itself: same dataset, migrations recorded, dispatch "
          "resumed.", 5)
    s.psql(HOST_NS["eval-a"], synced_pod("demo-harbor-db", "eval-a"), "harbor", "harbor",
           DATASET_SQL, "eval-a's dataset identity, after its upgrade")
    after_ds = s.psql(HOST_NS["eval-b"], synced_pod("demo-harbor-db", "eval-b"), "harbor", "harbor",
                      DATASET_SQL, "eval-b's dataset identity, after")
    after_counts = s.psql(HOST_NS["eval-b"], synced_pod("demo-sandbox-db", "eval-b"), "sandbox",
                          "sandbox", COUNTS_SQL, "eval-b's order and request counts, after")
    unmoved = before_ds.strip() == after_ds.strip() and before_counts.strip() == after_counts.strip()
    s.note(f"eval-b unmoved (dataset identity and counts byte-identical): {unmoved}")
    if not unmoved:
        raise SystemExit("eval-b moved during eval-a's upgrade - not publishing this take")
    s.say("eval-b never moved: same dataset identity, same counts. An operator mistake in one "
          "environment has one environment's blast radius.", 8)


def platform(s: KScene, args) -> None:
    s.say("Provisioning an environment was a script. With vCluster Platform it is a template: the same "
          "charts wrapped as platform Apps, parameters for the rest - on the free tier.", 8)
    s.run(["vcluster", "platform", "list", "vclusters"],
          display="vcluster platform list vclusters")
    s.say("Environments are disposable, so prove it: delete the platform environment entirely - control "
          "plane, databases, object store, dataset - and reprovision it from the template.", 7)
    s.run(["scripts/k8s/platform.sh", "cleanup", "--context", s.context, "--env", "eval-c"],
          display="scripts/k8s/platform.sh cleanup --context kind-oid --env eval-c", tail=12)
    s.say("Gone. Now one command: create from the template, let the platform converge the four Apps, "
          "then bind the dataset and run the smoke checks.", 5)
    t0 = time.monotonic()
    s.run(["scripts/k8s/platform.sh", "provision", "--context", s.context, "--env", "eval-c"],
          display="scripts/k8s/platform.sh provision --context kind-oid --env eval-c", tail=40)
    took = time.monotonic() - t0
    s.note(f"platform.sh provision wall time: {took:.1f}s")
    s.say(f"A complete environment - virtual cluster, three application releases, generated credentials, "
          f"bound dataset, smoke-tested - in {took:.0f} seconds.", 7)
    s.run(["sh", "-c", "helm --kubeconfig .vcluster/eval-c.kubeconfig list -n orders"],
          display="helm --kubeconfig .vcluster/eval-c.kubeconfig list -n orders")
    s.say("The platform's view of the same thing - the template, its parameters, and the environment it "
          "produced.", 4)
    password = sh(*PLATFORM_PASSWORD_CMD).stdout.strip()
    s.page.goto(f"{PLATFORM_URL}/login", wait_until="networkidle")
    s.page.locator('input[placeholder="name@company.tld"]').fill("admin")
    s.page.locator('input[type="password"]').fill(password)
    s.page.locator('button[type="submit"]').click()
    s.page.wait_for_url("**/projects/**", timeout=30000)
    s.page.wait_for_timeout(2500)
    s.page.evaluate(CAPTION_JS, s.caption_text)
    s.say("eval-c, running, in project default - created from the oid-eval-env template. The form asks "
          "for an environment name and ports; the Apps do what the runbook used to.", 8)
    s.page.get_by_text("eval-c").first.wait_for(timeout=30000)
    s.say("Templates, Apps and reconciliation on the free tier; day-1 operations stay with the same "
          "deploy.sh as every other path. Phase 2 complete - evidence in phase2-acceptance.md.", 9)


# --- recording ------------------------------------------------------------------------------------------------------

def _transcript(name: str, s: KScene, mp4: Path) -> str:
    return "\n".join([
        f"# Demo {NUMBER[name]}: {TITLES[name]}", "",
        f"Video: [{mp4.name}]({mp4.name}). Recorded {time.strftime('%Y-%m-%d')} by "
        f"scripts/demo/record_vcluster.py against the kind host (context {s.context}) and the live "
        "evaluation environments; every command shown was run during the recording. Synthetic data only; "
        "no paid model credential exists in any environment.", "",
        "## Captions", "", *s.lines, "",
        "## Facts read during the recording", "", *s.facts, ""])


def record(name: str, args) -> None:
    tmp = DEMO / "video-tmp" / f"vcluster-{name}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=SIZE, record_video_dir=str(tmp), record_video_size=SIZE,
                                  ignore_https_errors=True)   # the platform UI is self-signed, localhost-only
        page = ctx.new_page()
        page.set_content(TERMINAL_HTML, wait_until="load")
        page.evaluate("t => setctx(t)", args.context)
        scene = KScene(page, args.context)
        try:
            {"environments": environments, "outage": outage,
             "independence": independence, "platform": platform}[name](scene, args)
            scene.say("", 1.5)
            ended = time.monotonic() - scene.started
        finally:
            video = page.video
            ctx.close()
            browser.close()
        webm = Path(video.path())
    OUT.mkdir(parents=True, exist_ok=True)
    mp4 = OUT / f"{NUMBER[name]:02d}-vcluster-{name}.mp4"
    vtt = mp4.with_suffix(".vtt")
    vtt.write_text(_vtt(scene, ended))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(webm), "-i", str(vtt), "-map", "0:v",
                    "-map", "1:s", "-c:v", "libx264", "-preset", "slow", "-crf", "26", "-pix_fmt", "yuv420p",
                    "-c:s", "mov_text", "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English",
                    "-movflags", "+faststart", str(mp4)], check=True)
    (OUT / f"{NUMBER[name]:02d}-vcluster-{name}.md").write_text(_transcript(name, scene, mp4))
    print(f"{name}: {mp4.relative_to(ROOT)} ({mp4.stat().st_size // 1024} KiB), {scene.clock()}")


def preflight(context: str, names: list[str]) -> None:
    """Fail before any camera rolls, naming what is missing."""
    for env in ("eval-a", "eval-b", "eval-c"):
        if not (ROOT / ".vcluster" / f"{env}.kubeconfig").exists():
            raise SystemExit(f"missing .vcluster/{env}.kubeconfig - provision {env} first")
        bad = sh("sh", "-c", " ".join(vkubectl(env, "get", "pods", "--no-headers")) +
                 " | awk '$3!=\"Running\"'", check=False).stdout.strip()
        if bad:
            raise SystemExit(f"{env} has non-Running pods:\n{bad}")
    if "platform" in names:
        code = sh("curl", "-ks", "-o", "/dev/null", "-w", "%{http_code}", PLATFORM_URL, check=False).stdout
        if code not in ("200", "302", "303"):
            raise SystemExit(f"platform UI not reachable at {PLATFORM_URL} (HTTP {code}) - "
                             "is `vcluster platform start` running?")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scene", choices=[*SCENES, "all"], default="all")
    ap.add_argument("--context", default="kind-oid")
    args = ap.parse_args()
    names = SCENES if args.scene == "all" else [args.scene]
    os.chdir(ROOT)   # deploy.sh / platform.sh values paths are repo-relative
    DEMO.mkdir(exist_ok=True)
    preflight(args.context, names)
    for name in names:
        record(name, args)


if __name__ == "__main__":
    main()
