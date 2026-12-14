import email
import json
import subprocess
import sys
from email import policy
from pathlib import Path

import pdfplumber
from openpyxl import load_workbook

from harbor.hashing import sha256_file, sha256_json
from tests.conftest import ROOT, canonical_cases

MANIFESTS = {s: json.loads((ROOT / "eval" / "manifests" / f"{s}.json").read_text())
             for s in ("dev", "heldout", "heldout-2", "heldout-3", "heldout-4")}
CASES = {c["case_id"]: c for c in canonical_cases()}


def test_rendered_fixtures_and_manifests_are_current():
    result = subprocess.run([sys.executable, "scripts/render_fixtures.py", "--check"], cwd=ROOT,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_manifests_pin_every_case_and_artifact():
    seen = set()
    for split, manifest in MANIFESTS.items():
        assert manifest["reference_manifest_sha256"] == sha256_file(ROOT / "reference" / "v1" / "MANIFEST.json")
        for entry in manifest["cases"]:
            case = CASES[entry["case_id"]]
            assert case["split"] == split
            assert entry["canonical_sha256"] == sha256_json(case)
            for art in entry["artifacts"]:
                assert sha256_file(ROOT / art["path"]) == art["sha256"]
            seen.add(entry["case_id"])
    assert seen == set(CASES)


def test_held_out_layouts_and_aliases_never_appear_in_development():
    dev, held = MANIFESTS["dev"], MANIFESTS["heldout"]
    assert len(held["held_out_layouts"]) >= 2
    assert held["held_out_alias_families"]
    assert not set(held["held_out_layouts"]) & set(dev["layouts"])
    assert not set(held["held_out_alias_families"]) & set(dev["alias_families"])
    assert {c["case_id"] for c in dev["cases"]}.isdisjoint(c["case_id"] for c in held["cases"])


def test_pdfs_are_text_based():
    for case in (c for c in CASES.values() if c["format"] == "pdf"):
        path = ROOT / "fixtures" / case["case_id"] / f"{case['source']['po_number']}.pdf"
        with pdfplumber.open(path) as pdf:
            text = "\n".join(page.extract_text() for page in pdf.pages)
        assert case["source"]["po_number"] in text
        for line in case["source"]["lines"]:
            assert line["item"] in text and line["description"] in text


def test_spreadsheets_follow_the_template_contract():
    template = load_workbook(ROOT / "fixtures" / "templates" / "harbor-order-template.xlsx")
    headers = [c.value for c in template["Order"][1]]
    assert template.sheetnames == ["Order"] and headers[1] == "PO Number" and len(headers) == 10
    for case in (c for c in CASES.values() if c["format"] == "xlsx"):
        po = case["source"]["rows"][0]["po_number"]
        ws = load_workbook(ROOT / "fixtures" / case["case_id"] / f"CVUSD-PO-{po}.xlsx")["Order"]
        assert [c.value for c in ws[1]] == headers
        assert ws["B2"].value == po and ws["B2"].data_type == "s"  # leading zeros survive as text
    formula = load_workbook(ROOT / "fixtures" / "SD-03" / "CVUSD-PO-000453.xlsx")["Order"]
    assert formula["G2"].data_type == "f"


def test_emails_parse_and_keep_their_identity():
    for case in (c for c in CASES.values() if c["format"] == "eml"):
        for i, src in enumerate(case["source"]["messages"], start=1):
            path: Path = ROOT / "fixtures" / case["case_id"] / f"message-{i}.eml"
            msg = email.message_from_bytes(path.read_bytes(), policy=policy.default)
            assert msg["Message-ID"] == src["message_id"]
            assert msg.get_content().replace("\r\n", "\n") == src["body"]
