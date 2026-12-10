"""The submission payload (RC1-747, ADR 0019; PRD SU-02). Pure, no database, no model.

The measurement replays the 36 frozen Haiku 5.5 (effort medium) dev extractions through the production path: revision
build, validate-* against the pinned snapshot, then `harbor.submission.build_business` and `command`, and validates
every completed command, traceability included, against the sandbox's own `OrderPayload` model.
"""

import copy
import json
from collections import Counter
from pathlib import Path

import pytest

from harbor.erp import payload_sha256 as adapter_sha256
from harbor.hashing import sha256_json
from harbor.identity import identity_of
from harbor.reference import load_reference
from harbor.revisions import build
from harbor.submission import (
    Inputs,
    NotBuildable,
    build_business,
    business_of,
    canonical_quantity,
    command,
    external_ref,
)
from harbor.validation import RULESET_VERSION, SnapshotFacts, validate
from sandbox_erp.contract import OrderPayload
from sandbox_erp.contract import payload_sha256 as sandbox_sha256
from scripts.measure_resolution import EFFORT, MODEL, RUNS, senders

ROOT = Path(__file__).resolve().parent.parent
REF = load_reference("v1")
SCOPE = "harbor"
DATASET = "measure-ds"

# Measured 2026-12-09: these runs validate approvable, and they are exactly the dev cases whose canonical outcome is
# "ready". Pinned so the test cannot pass with zero approvable reports, or with a silently different set.
APPROVABLE = {"DG-03": 3, "DG-04": 6, "LF-01": 3, "LF-02": 3, "SD-01": 3}
TOTAL_RUNS = 36


def _runs() -> list[dict]:
    rows = [json.loads(x) for x in RUNS.read_text().splitlines() if x.strip()]
    return [r for r in rows if r["model"] == MODEL and r["effort"] == EFFORT and r.get("extraction")]


def _canonical(case: str) -> dict:
    return json.loads((ROOT / "eval" / "canonical" / f"{case}.json").read_text())


def inputs_for(run: dict) -> tuple[Inputs, object]:
    """Pinned inputs as approval reads them: revision 1, its report and its identity row. Snapshot facts carry no ERP
    provenance, so the measurement stamps the report's facts as ERP facts of DATASET; approval checks that provenance
    separately (tests/integration/test_approval.py)."""
    canon = _canonical(run["case"])
    built = build(REF, copy.deepcopy(run["extraction"]), senders(canon), [])
    skus = [ln.sku for ln in built.resolution.lines if ln.sku]
    facts = SnapshotFacts(REF).fetch(built.resolution.customer.customer_id, skus)
    report = validate(REF, built.payload, facts, facts.observed_at)
    meta = {**facts.meta(), "source": "erp", "detail": {"dataset": DATASET}}
    key, parts = identity_of(SCOPE, built.payload)
    ident = None if key is None else {"scope": SCOPE, "revision_id": 1, "role": "logical", **parts}
    revision = {"id": 1, "number": 1, "payload": built.payload, "payload_sha256": built.sha256,
                "rule_versions": {"reference": REF.version}}
    rep = {"id": 7, "revision_id": 1, "ruleset_version": report.ruleset_version,
           "reference_version": report.reference_version, "facts": meta, "report": report.to_json()}
    return Inputs("00000000-0000-0000-0000-000000000001", SCOPE, revision, rep, ident), report


def test_measured_every_approvable_dev_report_makes_a_contract_valid_command():
    runs = _runs()
    assert len(runs) == TOTAL_RUNS
    approvable, built = Counter(), Counter()
    for run in runs:
        inputs, report = inputs_for(run)
        if not report.approvable:
            continue
        approvable[run["case"]] += 1
        business = build_business(inputs)
        cmd = command(business.payload, case_id=inputs.case_id, revision=1, approval_id="APR-test")
        model = OrderPayload.model_validate(cmd)                   # the sandbox's own contract, traceability included
        assert business_of(cmd) == business.payload
        assert sha256_json(business_of(cmd)) == business.sha256
        # One canonical encoding everywhere: Harbor's hash, the adapter's and the sandbox's agree byte for byte.
        assert sha256_json(cmd) == adapter_sha256(cmd) == sandbox_sha256(model)
        assert business.payload["subtotal"] == report.order["subtotal"]
        refs = [f"L{ol['line']}" for ol in report.order["lines"]]
        assert [ln["line_ref"] for ln in business.payload["lines"]] == refs
        built[run["case"]] += 1
    assert dict(approvable) == APPROVABLE
    assert built == approvable and sum(built.values()) == 18
    ready = {c for c in APPROVABLE if _canonical(c)["expected"]["outcome"] == "ready"}
    assert ready == set(APPROVABLE)


@pytest.fixture(scope="module")
def lf01():
    run = next(r for r in _runs() if r["case"] == "LF-01")
    inputs, report = inputs_for(run)
    assert report.approvable and report.ruleset_version == RULESET_VERSION
    return inputs


def _with(inputs: Inputs, **parts) -> Inputs:
    fields = {"revision": inputs.revision, "report": inputs.report, "identity": inputs.identity}
    for name, change in parts.items():
        fields[name] = {**fields[name], **change}
    return Inputs(inputs.case_id, inputs.scope, **fields)


def test_the_business_payload_is_deterministic_and_has_no_traceability(lf01):
    a, b = build_business(lf01), build_business(copy.deepcopy(lf01))
    assert a.payload == b.payload and a.sha256 == b.sha256
    assert "traceability" not in a.payload
    with pytest.raises(ValueError):
        command({**a.payload, "traceability": {}}, case_id="c", revision=1, approval_id="a")


@pytest.mark.parametrize(("part", "change", "needle"), [
    ("report", {"revision_id": 2}, "checked revision id"),
    ("report", {"reference_version": "v2"}, "uses reference v2"),
    ("report", {"ruleset_version": "validate-1.0"}, "ruleset validate-1.0"),
    ("report", {"facts": {"source": "snapshot", "detail": {"dataset": DATASET}}}, "not the ERP"),
    ("report", {"facts": {"source": "erp", "detail": {}}}, "no ERP dataset"),
    ("identity", {"revision_id": 9}, "identity was computed on revision"),
    ("identity", {"role": "linked"}, "not the logical case"),
    ("identity", {"customer_id": "CUS-9999"}, "differs from identity"),
    ("identity", {"po_normalized": "another po"}, "does not normalize"),
    ("identity", {"scope": "elsewhere"}, "scope differs"),
])
def test_inputs_that_do_not_belong_together_refuse_the_build(lf01, part, change, needle):
    with pytest.raises(NotBuildable) as err:
        build_business(_with(lf01, **{part: change}))
    assert err.value.code == "INPUTS_INCONSISTENT" and any(needle in p for p in err.value.problems)


def test_no_identity_refuses_the_build(lf01):
    with pytest.raises(NotBuildable) as err:
        build_business(Inputs(lf01.case_id, lf01.scope, lf01.revision, lf01.report, None))
    assert "no business identity" in err.value.problems[0]


def test_an_incomplete_order_refuses_the_build(lf01):
    report = copy.deepcopy(lf01.report["report"])
    report["order"]["lines"][0]["unit_price"] = None
    with pytest.raises(NotBuildable) as err:
        build_business(_with(lf01, report={"report": report}))
    assert err.value.code == "ORDER_INCOMPLETE"
    report = copy.deepcopy(lf01.report["report"])
    report["order"]["subtotal"] = "0.01"
    with pytest.raises(NotBuildable) as err:
        build_business(_with(lf01, report={"report": report}))
    assert "not the sum of the line amounts" in err.value.problems[0]


def test_the_reference_version_comes_from_the_revision_not_a_literal(lf01):
    with pytest.raises(FileNotFoundError):
        build_business(_with(lf01, revision={"rule_versions": {"reference": "v-missing"}},
                             report={"reference_version": "v-missing"}))


def test_the_external_reference_is_a_versioned_hash_of_the_identity(lf01):
    ident = lf01.identity
    ref = external_ref(SCOPE, ident["customer_id"], ident["po_normalized"], ident["po_norm_version"])
    assert build_business(lf01).payload["external_ref"] == ref
    assert ref.startswith("HOS-") and len(ref) == 36
    assert ref != external_ref("other", ident["customer_id"], ident["po_normalized"], ident["po_norm_version"])
    assert build_business(lf01, reuse_external_ref="HOS-EARLIER").payload["external_ref"] == "HOS-EARLIER"


@pytest.mark.parametrize(("text", "out"), [("2", "2"), ("2.50", "2.5"), ("10", "10"), ("1E+1", "10"), ("0.5", "0.5")])
def test_quantities_are_canonical(text, out):
    assert canonical_quantity(text) == out
