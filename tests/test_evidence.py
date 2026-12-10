"""Evidence locators (RC1-762, ADR 0025) without services: the measurement over the frozen dev runs, and the pure parts
of the CORS script and the download name."""

import copy
from collections import Counter
from pathlib import Path

import pytest

from harbor.evidence import check, implicit_position, summarize, walk
from harbor.parsing import parse_artifact
from harbor.revisions import build
from harbor.storage import download_name
from harbor.validation import SnapshotFacts, validate
from scripts import bucket_cors
from scripts.measure_resolution import senders
from tests.test_submission import REF, TOTAL_RUNS, _canonical, _runs

ROOT = Path(__file__).resolve().parent.parent

# Measured 2026-12-10 (ADR 0025): every reference in revision 1's payload and its report, for the 36 frozen Haiku 5.5
# medium dev extractions, against each fixture's own parse.
PAYLOAD_REFERENCES = 1030
REPORT_REFERENCES = 441


def test_measured_every_frozen_reference_resolves_to_a_locator():
    runs = _runs()
    assert len(runs) == TOTAL_RUNS
    counts, unresolved = Counter(), []
    for run in runs:
        path = ROOT / "fixtures" / run["case"] / run["artifact"]
        doc = parse_artifact(path.read_bytes(), path.name)
        assert doc.input_hash == run["input_hash"]          # the very parse the frozen extraction read
        built = build(REF, copy.deepcopy(run["extraction"]), senders(_canonical(run["case"])), [])
        skus = [ln.sku for ln in built.resolution.lines if ln.sku]
        facts = SnapshotFacts(REF).fetch(built.resolution.customer.customer_id, skus)
        report = validate(REF, built.payload, facts, facts.observed_at).to_json()
        for section, node in (("payload", built.payload), ("report", report)):
            for p, ev in walk(node):
                assert "artifact" not in ev and implicit_position(ev["segment"]) == 1
                counts[section] += 1
                reason = check(doc, doc.sha256, ev["segment"], ev["quote"])
                if reason:
                    unresolved.append((run["case"], p, reason))
    assert (counts["payload"], counts["report"]) == (PAYLOAD_REFERENCES, REPORT_REFERENCES)
    assert unresolved == []


def test_check_names_why_a_reference_does_not_resolve():
    doc = parse_artifact(b"PO Number: 42\nShip to: Dock 3\n", "po.txt")
    seg = doc.segments[0].id
    assert check(doc, doc.sha256, seg, "PO Number:  42") is None          # whitespace-insensitive, as at write time
    assert check(doc, doc.sha256, seg, None) is None                       # a segment alone (an inherited grant)
    assert check(doc, doc.sha256, seg, "PO Number: 43") == "QUOTE_NOT_IN_SEGMENT"
    assert check(doc, doc.sha256, "a1.l99", "x") == "UNKNOWN_SEGMENT"
    assert check(doc, "0" * 64, seg, "PO") == "ARTIFACT_MISMATCH"
    assert check(None, doc.sha256, seg, "PO") == "PARSE_MISSING"
    assert implicit_position("a2.p1.l3.c1") == 2 and implicit_position("x.l1") is None
    refs = [{"status": "resolved"}, {"status": "unresolved", "reason": "UNKNOWN_SEGMENT"}]
    assert summarize(refs) == {"references": 2, "resolved": 1, "unresolved": 1,
                               "unresolved_by_reason": {"UNKNOWN_SEGMENT": 1}}


def test_walk_finds_evidence_anywhere_and_nothing_else():
    tree = {"a": {"evidence": [{"segment": "a1.l1", "quote": "x"}]}, "b": [{"segment": "a1.l2"}],
            "c": [{"reasons": [{"evidence": [{"artifact": "f" * 64, "segment": "a1.l3", "quote": "y"}]}]}]}
    assert [p for p, _ in walk(tree)] == ["a.evidence[0]", "c[0].reasons[0].evidence[0]"]


def test_download_names_are_server_made():
    assert download_name("8c1da01c-dee9-48c0", 2, "application/pdf") == "case-8c1da01c-2.pdf"
    assert download_name("8c1da01c", 1, "text/plain; charset=utf-8") == "case-8c1da01c-1.txt"
    assert download_name("8c1da01c", 1, "application/x-unknown") == "case-8c1da01c-1.bin"


def test_the_cors_rules_allow_get_from_one_origin_only():
    [rule] = bucket_cors.render("https://orders.example")
    assert rule["AllowedOrigins"] == ["https://orders.example"] and rule["AllowedMethods"] == ["GET"]
    assert rule["AllowedHeaders"] == ["Range"]
    assert bucket_cors.render("http://localhost:8001")[0]["AllowedOrigins"] == ["http://localhost:8001"]
    for bad in (None, "", "*", "https://*.example", "https://orders.example/", "https://orders.example/app",
                "http://orders.example", "ftp://orders.example", "https://user@orders.example"):
        with pytest.raises(bucket_cors.UsageError):
            bucket_cors.render(bad)


def test_drift_ignores_order_and_case_but_not_content():
    want = bucket_cors.render("http://localhost:8001")
    same = [{**want[0], "AllowedHeaders": ["range"], "ExposeHeaders": list(reversed(want[0]["ExposeHeaders"]))}]
    assert bucket_cors.drift(want, same) is None
    assert bucket_cors.drift(want, None) is not None
    assert bucket_cors.drift(want, [{**want[0], "AllowedMethods": ["GET", "HEAD"]}]) is not None
    assert bucket_cors.drift(want, [*want, {"AllowedOrigins": ["*"], "AllowedMethods": ["GET"]}]) is not None
