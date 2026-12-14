"""Preload the deployed demo with the eight dev fixtures, through the real API (RC1-757).

    uv run python scripts/demo/seed_cases.py [--origin https://order-intake-desk.fly.dev] [--reset]

Uses the session saved by scripts/demo/login.py (.demo/state.json): every case is submitted by that signed-in person,
exactly as a client would, and extracted by the deployed worker with the real model (about $0.002 a case). PDFs go
through POST /api/intakes; emails are pasted whole (headers and body) through POST /api/intakes/paste, since uploaded
.eml is not supported yet (RC1-755). Nothing is approved.

Each intake's Idempotency-Key names the fixture and the dataset epoch, so running it again in the same epoch replays
(no new cases, no spend). --reset first resets the demo dataset (an audited administrator action, ADR 0031): the old
cases stay as they were, retired from approval, and the same files start new cases in the new epoch.

Writes .demo/cases.json (for the recorder) and .demo/cases.md (a link per case) and prints the links. Synthetic data
only: Harbor Office Supply and its customers are fictional.
"""

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

from playwright.sync_api import APIRequestContext, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / ".demo"
STATE = DEMO / "state.json"
FIXTURES = ["LF-01", "LF-02", "LF-03", "LF-04", "DG-01", "DG-02", "DG-03", "DG-04"]
PENDING = {"received", "extracting"}


def _intakes(fixture: str) -> list[tuple[str, Path]]:
    folder = ROOT / "fixtures" / fixture
    return ([("pdf", p) for p in sorted(folder.glob("*.pdf"))] + [("eml", p) for p in sorted(folder.glob("*.eml"))])


def _check(r, what: str) -> dict:
    if not r.ok:
        raise SystemExit(f"{what}: {r.status} {r.text()[:400]}")
    return r.json()


def _reset(api: APIRequestContext) -> None:
    body = {"reason": "Reset before seeding the demo cases", "client_request_id": f"seed-reset-{uuid.uuid4()}"}
    out = _check(api.post("/api/admin/dataset-reset", data=body), "dataset reset")
    print(f"dataset reset: {json.dumps(out)[:300]}")


def _epoch(api: APIRequestContext) -> str:
    state = _check(api.get("/api/admin/dataset"), "dataset state")
    if not state.get("open"):
        raise SystemExit(f"the demo dataset has no open epoch: {json.dumps(state)[:300]}")
    return str(state["current_epoch"])


def _submit(api: APIRequestContext, fixture: str, kind: str, path: Path, epoch: str) -> dict:
    key = f"seed-{fixture}-{path.stem}-epoch-{epoch}"
    if kind == "pdf":
        r = api.post("/api/intakes", headers={"Idempotency-Key": key},
                     multipart={"file": {"name": path.name, "mimeType": "application/pdf",
                                         "buffer": path.read_bytes()}})
    else:
        r = api.post("/api/intakes/paste", headers={"Idempotency-Key": key},
                     data={"text": path.read_text(encoding="utf-8")})
    return _check(r, f"{fixture} {path.name}")


def _wait(api: APIRequestContext, case_id: str, timeout: float = 240) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        case = _check(api.get(f"/api/cases/{case_id}"), f"case {case_id}")["case"]
        if case["status"] not in PENDING and (case["status"] != "draft_ready" or case.get("validation")):
            return case
        if time.monotonic() > deadline:
            return case
        time.sleep(3)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--origin", default="https://order-intake-desk.fly.dev")
    parser.add_argument("--reset", action="store_true", help="reset the demo dataset first (new epoch)")
    args = parser.parse_args()
    if not STATE.exists():
        print("no saved session: run scripts/demo/login.py first", file=sys.stderr)
        return 2
    with sync_playwright() as p:
        api = p.request.new_context(base_url=args.origin, storage_state=str(STATE),
                                    extra_http_headers={"Origin": args.origin}, timeout=60_000)
        for _ in range(5):                                   # an idle machine takes ~10 s to start
            if api.get("/healthz").ok:
                break
            time.sleep(3)
        me = _check(api.get("/api/me"), "session (run scripts/demo/login.py again if it expired)")
        print(f"signed in as {me['actor']} with roles {me['roles']}")
        if args.reset:
            _reset(api)
        epoch = _epoch(api)
        canon = {f: json.loads((ROOT / "eval" / "canonical" / f"{f}.json").read_text()) for f in FIXTURES}
        submitted = []
        for fixture in FIXTURES:
            for kind, path in _intakes(fixture):
                out = _submit(api, fixture, kind, path, epoch)
                case = out["case"]
                note = "replayed" if out["replayed"] else f"repeat of {out['repeat_of']}" if out["repeat_of"] else "new"
                print(f"{fixture} {path.name}: case {case['case_id']} ({note})")
                submitted.append({"fixture": fixture, "file": path.name, "case_id": case["case_id"],
                                  "repeat_of": out["repeat_of"], "categories": canon[fixture]["categories"],
                                  "expected": canon[fixture]["expected"]["outcome"]})
        rows = []
        for item in submitted:
            if item["repeat_of"]:
                item["status"] = "repeat delivery"
            else:
                item["status"] = _wait(api, item["case_id"])["status"]
            item["url"] = f"{args.origin}/cases/{item['case_id']}"
            rows.append(f"| {item['fixture']} | {item['file']} | {', '.join(item['categories'])} | "
                        f"{item['status']} | {item['url']} |")
        DEMO.mkdir(mode=0o700, exist_ok=True)
        (DEMO / "cases.json").write_text(json.dumps({"origin": args.origin, "epoch": epoch, "cases": submitted},
                                                    indent=2))
        table = ["| Fixture | File | Shows | Status | Link |", "|---|---|---|---|---|", *rows]
        (DEMO / "cases.md").write_text("Demo cases (synthetic)\n\n" + "\n".join(table) + "\n")
        print("\n".join(table))
    return 0


if __name__ == "__main__":
    sys.exit(main())
