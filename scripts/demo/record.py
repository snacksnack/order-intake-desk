"""Record the four demo videos against the deployed desk (RC1-757, ADR 0046).

    uv run python scripts/demo/record.py [--scene clean|exception|lost|declining|all] [--origin ...] [--sandbox ...]

Each scene drives the real screen with the session saved by scripts/demo/login.py, on the cases seeded by
scripts/demo/seed_cases.py (.demo/cases.json; seed with --reset before re-recording, because the scenes approve
cases). It writes docs/demo/NN-scene.mp4, docs/demo/NN-scene.vtt (the captions as WebVTT subtitles, also muxed into
the mp4 as a subtitle track) and docs/demo/NN-scene.md, the transcript: every caption with its time and the facts read
from the API at that moment (revisions, statuses, hashes, counts). The on-screen caption is drawn into the page in the
desk's style (ADR 0048), so it shows wherever the subtitle track is off.

Scenes, in order (exception, lost and the stale approval share DG-02, so record them in that order):

1. clean (LF-01): a PDF order, its evidence, revalidate, approve, and the one order in the sandbox ERP.
2. exception (DG-02): a pasted email with four blockers, two evidenced corrections, and an approval refused as stale
   because a colleague saved a revision while the confirm dialog was open.
3. lost (DG-02): the sandbox commits the order and drops its reply; Harbor reports the outcome as unknown, confirms
   it by lookup, and the sandbox shows one order and one create request.
4. declining (LF-04): unsupported freight terms block approval, and a scanned copy is refused at upload.

The sandbox admin token (.demo/sandbox-admin-token) is attached only to requests for the sandbox host, by a route
on that host; it is never sent to Harbor. Synthetic data only: Harbor Office Supply and its customers are fictional.
"""

import argparse
import io
import json
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import pypdfium2 as pdfium
from playwright.sync_api import Page, sync_playwright
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / ".demo"
OUT = ROOT / "docs" / "demo"
SIZE = {"width": 1920, "height": 1080}
SCENES = ["clean", "exception", "lost", "declining"]
NUMBER = {name: i + 1 for i, name in enumerate(SCENES)}
TITLES = {"clean": "A clean PDF order, approved and created once",
          "exception": "An emailed order with four blockers, corrected with evidence, and a stale approval refused",
          "lost": "The ERP commits the order and loses the reply: confirmed by lookup, created once",
          "declining": "What the desk declines: unsupported terms and a scanned PDF"}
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


@dataclass
class Scene:
    page: Page
    origin: str
    started: float = field(default_factory=time.monotonic)
    caption_text: str = ""
    sandbox_token: str = ""
    lines: list[str] = field(default_factory=list)
    cues: list[tuple[float, str]] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)

    def say(self, text: str, hold: float = 3.5) -> None:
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

    def goto(self, url: str) -> None:
        self.page.goto(url)
        self.page.wait_for_load_state("networkidle")
        self.page.evaluate(CAPTION_JS, self.caption_text)

    def reload(self) -> None:
        self.page.reload()
        self.page.wait_for_load_state("networkidle")
        self.page.evaluate(CAPTION_JS, self.caption_text)

    def click(self, locator, pause: float = 0.9) -> None:
        locator.wait_for(state="visible")
        locator.evaluate(RING_JS)
        self.page.wait_for_timeout(int(pause * 1000))
        locator.click()

    def type(self, locator, text: str) -> None:
        locator.evaluate(RING_JS)
        locator.press_sequentially(text, delay=25)

    def settled(self, revision: int | None = None, timeout: float = 120) -> None:
        sel = "main.case-screen[data-refreshing='false']"
        if revision is not None:
            sel = f"main.case-screen[data-revision='{revision}'][data-refreshing='false']"
        self.page.locator(sel).wait_for(timeout=timeout * 1000)
        self.page.get_by_text("Checks complete").wait_for(timeout=timeout * 1000)
        self.page.wait_for_timeout(600)

    # --- API reads, through the same signed-in context ---------------------------------------------------------
    def api(self, path: str) -> dict:
        r = self.page.request.get(self.origin + path)
        if not r.ok:
            raise SystemExit(f"GET {path}: {r.status} {r.text()[:300]}")
        return r.json()

    def write(self, path: str, body: dict) -> tuple[int, dict]:
        r = self.page.request.post(self.origin + path, data=body, headers={"Origin": self.origin})
        return r.status, r.json()


def _cases() -> dict[str, dict]:
    data = json.loads((DEMO / "cases.json").read_text())
    return {c["fixture"] + ("-2" if c["file"] == "message-2.eml" else ""): c for c in data["cases"]}


def _ensure_fresh(s: Scene) -> None:
    """Facts older than 300 s cannot be approved: revalidate on screen, as a reviewer would."""
    if s.page.get_by_text("too old to approve").count() == 0:
        return
    s.say("The ERP facts behind this report are more than five minutes old, so approval asks for a fresh "
          "validation first.")
    revision = int(s.page.locator("main.case-screen").get_attribute("data-revision"))
    s.click(s.page.locator(".status-bar").get_by_role("button", name="Revalidate"))
    s.page.wait_for_timeout(1500)
    s.settled(revision)
    s.page.locator("button.primary:text-is('Approve'):enabled").wait_for(timeout=60000)


def _approve(s: Scene) -> None:
    s.click(s.page.get_by_role("button", name="Approve", exact=True))
    s.page.get_by_test_id("confirm-hash").wait_for()
    s.page.get_by_test_id("confirm-hash").evaluate(RING_JS)


def _sandbox_view(s: Scene, sandbox: str, external_ref: str, dataset: str) -> str:
    s.goto(f"{sandbox}/admin/orders/view?external_ref={external_ref}&dataset={dataset}")
    return s.page.locator("body").inner_text()


def _poll_submission(s: Scene, case_id: str, captions: dict[str, str] | None = None,
                     timeout: float = 120) -> list[tuple[str, str]]:
    """Reload the screen at each status change until the submission settles (the screen does not follow a
    submission live), captioning the statuses named in `captions` as they appear."""
    seen: list[tuple[str, str]] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = s.api(f"/api/cases/{case_id}")["case"]["status"]
        if not seen or seen[-1][1] != status:
            seen.append((s.clock(), status))
            s.reload()
            s.page.locator(".status-bar .badge.info").evaluate(RING_JS)
            if captions and status in captions:
                s.say(captions[status], 5)
        if status in ("submitted", "submission_held", "needs_manual", "erp_rejected"):
            break
        s.page.wait_for_timeout(700)
    s.note("Case status as the screen was reloaded: " + ", ".join(f"{st} at {t}" for t, st in seen))
    return seen


def _submission_events(s: Scene, case_id: str) -> list[dict]:
    """The case timeline's submission and reconciliation entries, noted in the transcript."""
    entries = s.api(f"/api/cases/{case_id}/timeline?limit=500")["entries"]
    keep = [e for e in entries if e["kind"].startswith(("submission.", "reconcile."))
            or (e["kind"] == "case.status_changed" and e["actor"] and e["actor"].startswith("service:"))]
    for e in keep:
        detail = {k: e["detail"].get(k) for k in ("to", "from", "applied", "verified", "replayed", "outcome")
                  if k in (e.get("detail") or {})}
        refs = {k: e["refs"][k] for k in ("order_id", "confirmed_by", "attempt_id", "lookup_id") if k in e["refs"]}
        s.note(f"Timeline {e['at'][11:23]} {e['kind']} {json.dumps(detail)} {json.dumps(refs)}")
    return keep


def clean(s: Scene, cases: dict, sandbox: str) -> None:
    c = cases["LF-01"]
    s.goto(c["url"])
    s.settled()
    s.say("Harbor review desk. A purchase order PDF from Whitlock & Marsh LLP (synthetic) arrived through the "
          "intake API; the worker extracted it and validated it against the sandbox ERP.", 5)
    s.say("Three panes: the source, the order as written and as interpreted, and the blockers. This one has none.", 4)
    s.click(s.page.get_by_role("button", name="Open original"))
    s.page.wait_for_timeout(2500)
    s.say("The original opens from private storage through a link that expires in two minutes.", 3.5)
    s.click(s.page.locator(".lines-table button.cell-button", has_text="carton").first)
    s.page.wait_for_timeout(1500)
    s.say("Every value cites where it came from. Line 1 says 2 cartons; the catalog's packaging turns that into "
          "20 reams.", 4.5)
    _ensure_fresh(s)
    s.say("Approval shows the exact order Harbor will send: customer, PO, ship-to, lines and subtotal.", 4)
    _approve(s)
    preview = s.api(f"/api/cases/{c['case_id']}/approval")
    s.note(f"LF-01 case {c['case_id']}, revision {preview['revision']['number']}, report {preview['report']['id']}")
    s.note(f"Payload SHA-256 in the confirm dialog: {preview['payload_sha256']}")
    s.say("The confirm step names the revision, the validation report, and the SHA-256 of the payload.", 4)
    s.click(s.page.get_by_role("button", name="Confirm approval"))
    s.page.locator(".approved").wait_for(timeout=30000)
    s.say("Approved. The approval, the submission intent and its idempotency key commit in one transaction.", 4)
    _poll_submission(s, c["case_id"], {"submitted": "The worker sent it. Status: Submitted, and the intent is "
                                                    "confirmed."})
    _submission_events(s, c["case_id"])
    _destination(s, sandbox, c["case_id"])


def _destination(s: Scene, sandbox: str, case_id: str) -> None:
    """Harbor's command hash, then the sandbox's own record of the order, compared, never assumed."""
    existing = s.api(f"/api/cases/{case_id}/approval")["approval"]
    command, intent = existing["approval"]["command_sha256"], existing["intent"]
    s.note(f"Harbor approval: revision {existing['approval']['revision']}, payload SHA-256 "
           f"{existing['approval']['payload_sha256']}, command SHA-256 {command}, "
           f"idempotency key {intent['idempotency_key']}")
    s.page.get_by_test_id("command-hash").evaluate(RING_JS)
    s.say("Harbor keeps the hash of the exact command it sends: the approved payload plus traceability (case, "
          "revision, approval).", 5)
    text = _sandbox_view(s, sandbox, intent["external_ref"], intent["dataset"])
    found = {}
    for line in text.splitlines():
        for marker in ("Orders with this external reference:", "Create requests received:",
                       "Accepted payload SHA-256"):
            if line.strip().startswith(marker):
                found[marker] = line.strip().removeprefix(marker).strip()
                s.note(f"Sandbox page: {line.strip()}")
    orders = found.get("Orders with this external reference:")
    creates = found.get("Create requests received:")
    same = found.get("Accepted payload SHA-256") == command
    s.note(f"Command SHA-256 equals the sandbox's accepted payload SHA-256: {same}")
    s.say(f"The sandbox ERP's own record (an admin view of the destination): {orders} order(s) for this external "
          f"reference and {creates} create request(s). The accepted hash "
          f"{'matches Harbor' + chr(39) + 's command hash' if same else 'does NOT match Harbor' + chr(39) + 's'}.", 7)


def _choose_segment(s: Scene, contains: str) -> None:
    s.click(s.page.get_by_role("button", name="Choose a source segment").last)
    s.page.wait_for_timeout(800)
    s.click(s.page.locator(".pick-list button", has_text=contains).first)


def exception(s: Scene, cases: dict, sandbox: str) -> None:
    c = cases["DG-02"]
    s.goto(c["url"])
    s.settled(1)
    s.say("An order pasted from email (synthetic): no account number, \"the usual blue pens\", \"two cases\", "
          "\"the Westside office\".", 5)
    s.page.locator(".blockers-pane").evaluate(RING_JS)
    s.say("Four blockers. The desk does not guess: no customer, five pens that could match, a unit that most of "
          "them are not sold in, and no PO identity until the customer is known.", 6)
    s.click(s.page.get_by_role("button", name="Choose the customer"))
    s.page.locator("select[id$='-customer']").wait_for()
    s.page.locator("select[id$='-customer']").evaluate(RING_JS)
    s.page.locator("select[id$='-customer']").select_option("CUS-1003")
    s.page.wait_for_timeout(800)
    s.type(s.page.locator("input[id$='-reason']").last, "Sent from a Bright Harbor Dental address")
    _choose_segment(s, "From: Dana Whitfield")
    s.say("The reviewer picks the customer and cites the sender line as evidence. Pasted text carries no trusted "
          "sender, so a person makes this call.", 5)
    s.click(s.page.get_by_role("button", name="Save as a new revision"))
    s.settled(2)
    s.page.locator(".blockers-pane").evaluate(RING_JS)
    s.say("Revision 2, revalidated. One choice cleared three blockers: the customer, the Westside ship-to, and "
          "the PO identity.", 5)
    s.click(s.page.get_by_role("button", name="Choose the product").first)
    s.page.locator(".candidates").wait_for()
    s.page.locator(".candidates").evaluate(RING_JS)
    s.say("Five candidate pens, each with the reason it is listed. Only PEN-2001 is sold by the case.", 5)
    s.click(s.page.get_by_role("button", name="Use PEN-2001"))
    s.type(s.page.locator("input[id$='-reason']").last,
           "This customer's usual blue stick pen, and the only candidate sold by the case")
    _choose_segment(s, "usual blue pens")
    s.click(s.page.get_by_role("button", name="Save as a new revision"))
    s.settled(3)
    s.say("Revision 3: no blockers. Prices are derived from the customer's price list, and flagged as such.", 4.5)
    _ensure_fresh(s)
    _approve(s)
    s.say("The approver opens the confirm step for revision 3 ...", 3)
    doc = s.api(f"/api/cases/{c['case_id']}/sources")["sources"][0]
    status, out = s.write(f"/api/cases/{c['case_id']}/revisions", {"revision": 3, "corrections": [{
        "kind": "set_field", "line": 2, "field": "quantity", "value": "4", "basis": "instruction",
        "reason": "Customer called: make the gloves 4 boxes",
        "evidence": [{"note": "Phone call from Dana Whitfield, 12/14, asked for 4 boxes of large gloves"}]}]})
    s.note(f"Colleague's correction (API, same deployment): {status}, revision {out.get('revision', {}).get('number')}")
    s.note(f"Source artifact cited by the corrections: {doc['sha256']}")
    s.say("... while a colleague, in another session, saves revision 4: the customer phoned to make the gloves "
          "4 boxes.", 5)
    s.click(s.page.get_by_role("button", name="Confirm approval"))
    s.page.get_by_text("Not approved (STALE_REVISION)").wait_for(timeout=30000)
    s.page.get_by_text("Not approved (STALE_REVISION)").evaluate(RING_JS)
    s.say("Refused: STALE_REVISION. Nothing was written. The approver confirmed revision 3, and revision 3 is not "
          "what would be sent.", 6)
    s.settled(4)
    s.say("The screen reloads revision 4 with the new quantity, revalidated, for a fresh review.", 5)
    s.note("Approval refused with STALE_REVISION; the screen then showed revision 4")


def lost(s: Scene, cases: dict, sandbox: str) -> None:
    c = cases["DG-02"]
    s.goto(c["url"])
    s.settled(4)
    preview = s.api(f"/api/cases/{c['case_id']}/approval")
    external_ref = preview["payload"]["external_ref"]
    r = s.page.request.post(f"{sandbox}/admin/faults", data={
        "kind": "drop_response_after_commit", "external_ref": external_ref, "params": {"hold_seconds": 5}},
        headers={"Authorization": f"Bearer {s.sandbox_token}"})   # API requests bypass the page route
    if not r.ok:
        raise SystemExit(f"arming the fault: {r.status} {r.text()[:300]}")
    s.note(f"Fault armed on the sandbox for {external_ref}: drop_response_after_commit, hold 5 s")
    s.say("Revision 4 of the emailed order, ready to approve. For this run the sandbox ERP is armed with a fault: "
          "it will create the order, then drop its reply.", 6)
    _ensure_fresh(s)
    _approve(s)
    s.click(s.page.get_by_role("button", name="Confirm approval"))
    s.page.locator(".approved").wait_for(timeout=30000)
    s.say("Approved. The worker sends the order with its idempotency key. (The screen does not follow a "
          "submission live, so it is reloaded at each change.)", 5)
    _poll_submission(s, c["case_id"], {
        "outcome_unknown": "Status: Outcome unknown. The ERP's reply was lost, so Harbor does not know whether the "
                           "order exists, and it does not show the order as done."})
    events = _submission_events(s, c["case_id"])
    by_lookup = [e for e in events if e["kind"] == "case.status_changed"
                 and str(e["refs"].get("confirmed_by", "")).startswith("lookup")]
    if by_lookup:
        s.say(f"Before sending anything again, Harbor looked the order up by its external reference, found "
              f"{by_lookup[-1]['refs'].get('order_id')}, and confirmed it: submitted.", 6)
    else:
        s.say("Submitted. (The timeline shows no lookup confirmation for this run; see the transcript.)", 6)
    _destination(s, sandbox, c["case_id"])


def _scan(path: Path) -> bytes:
    """An image-only copy of a fixture PDF: what a scanner produces. No text layer."""
    page = pdfium.PdfDocument(str(path))[0]
    w, h = page.get_size()
    img = page.render(scale=2).to_pil().convert("L").rotate(0.6, fillcolor=255)
    buf = io.BytesIO()
    canvas = Canvas(buf, pagesize=(w, h))
    canvas.drawImage(ImageReader(img), 0, 0, w, h)
    canvas.save()
    return buf.getvalue()


def declining(s: Scene, cases: dict, sandbox: str) -> None:
    c = cases["LF-04"]
    s.goto(c["url"])
    s.settled()
    s.say("Another Whitlock & Marsh PO (synthetic). It reads cleanly, but it adds $12.50 freight and asks for a "
          "date that has passed.", 5)
    s.click(s.page.locator(".blocker-head", has_text="UNSUPPORTED_TERMS"))
    s.page.wait_for_timeout(2500)
    s.say("Only the merchandise subtotal can be sent. Freight is a term the ERP contract cannot carry, so the desk "
          "blocks it instead of dropping it silently.", 6)
    s.page.locator(".approval-pane").evaluate(RING_JS)
    s.say("Approve stays disabled, and the panel says why. A reviewer can reject the case or get a revised PO.", 5)
    scan = _scan(ROOT / "fixtures" / "LF-04" / "WM-PO-24-0198.pdf")
    r = s.page.request.post(s.origin + "/api/intakes", headers={
        "Origin": s.origin, "Idempotency-Key": f"demo-scan-{uuid.uuid4()}"},
        multipart={"file": {"name": "WM-PO-24-0198-scan.pdf", "mimeType": "application/pdf", "buffer": scan}})
    body = r.json()
    s.note(f"Scanned upload: HTTP {r.status} {json.dumps(body)}")
    code = body.get("error", {}).get("code")
    message = body.get("error", {}).get("message", "")
    s.say(f"A scanned copy of the same PO, uploaded just now: HTTP {r.status} {code}. \"{message}\"", 7)
    s.say("Refused before storage: no case, no model call, no spend. Scans need OCR, which this desk does not do.", 6)


RUN = {"clean": clean, "exception": exception, "lost": lost, "declining": declining}


def _stamp(t: float) -> str:
    ms = int(round(t * 1000))
    return f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def _vtt(s: Scene, end: float) -> str:
    """WebVTT from the captions: each runs until the next one starts (an empty caption clears the screen)."""
    out = ["WEBVTT", ""]
    cues = s.cues + [(end, "")]
    for n, ((start, text), (nxt, _)) in enumerate(zip(cues, cues[1:], strict=False), 1):
        if text and nxt > start:
            cue = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            out += [str(n), f"{_stamp(start)} --> {_stamp(nxt)}", cue, ""]
    return "\n".join(out)


def _transcript(name: str, s: Scene, mp4: Path) -> str:
    return "\n".join([
        f"# Demo {NUMBER[name]}: {TITLES[name]}", "",
        f"Video: [{mp4.name}]({mp4.name}). Recorded {time.strftime('%Y-%m-%d')} against the deployed desk "
        f"({s.origin}) and sandbox ERP. Synthetic data: Harbor Office Supply and its customers are fictional.", "",
        "## Captions", "", *s.lines, "",
        "## Facts read during the recording", "", *s.facts, ""])


def record(name: str, args, cases: dict, token: str) -> None:
    tmp = DEMO / "video-tmp" / name
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(storage_state=str(DEMO / "state.json"), viewport=SIZE,
                                  record_video_dir=str(tmp), record_video_size=SIZE)
        sandbox_host = args.sandbox.split("://", 1)[1]

        def with_token(route):
            route.continue_(headers={**route.request.headers, "authorization": f"Bearer {token}"})

        ctx.route(lambda url: url.split("://", 1)[-1].split("/", 1)[0] == sandbox_host, with_token)
        page = ctx.new_page()
        scene = Scene(page, args.origin, sandbox_token=token)   # the video starts with the page: so does the clock
        page.request.get(args.origin + "/healthz")   # wake the machine before the first frame
        try:
            RUN[name](scene, cases, args.sandbox)
            scene.say("", 1.5)
            ended = time.monotonic() - scene.started
        finally:
            video = page.video
            ctx.close()
            browser.close()
        webm = Path(video.path())
    OUT.mkdir(parents=True, exist_ok=True)
    mp4 = OUT / f"{NUMBER[name]:02d}-{name}.mp4"
    vtt = mp4.with_suffix(".vtt")
    vtt.write_text(_vtt(scene, ended))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(webm), "-i", str(vtt), "-map", "0:v", "-map", "1:s",
                    "-c:v", "libx264", "-preset", "slow", "-crf", "26", "-pix_fmt", "yuv420p",
                    "-c:s", "mov_text", "-metadata:s:s:0", "language=eng", "-metadata:s:s:0", "title=English",
                    "-movflags", "+faststart", str(mp4)], check=True)
    (OUT / f"{NUMBER[name]:02d}-{name}.md").write_text(_transcript(name, scene, mp4))
    print(f"{name}: {mp4.relative_to(ROOT)} ({mp4.stat().st_size // 1024} KiB), {scene.clock()}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scene", choices=SCENES + ["all"], default="all")
    ap.add_argument("--origin", default="https://order-intake-desk.fly.dev")
    ap.add_argument("--sandbox", default="https://order-intake-sandbox-erp.fly.dev")
    args = ap.parse_args()
    if not (DEMO / "state.json").exists():
        sys.exit("no saved session: run scripts/demo/login.py first")
    token = (DEMO / "sandbox-admin-token").read_text().strip()
    cases = _cases()
    for name in SCENES if args.scene == "all" else [args.scene]:
        record(name, args, cases, token)


if __name__ == "__main__":
    main()
