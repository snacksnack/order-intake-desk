"""The held-out scorer and runner contract (RC1-751, ADR 0034 sections 4-5), on development cases only.

Synthetic run records built from development canonical answers check the counting: abstentions, failures,
unsupported formats, exposed cases kept apart, "k of n" below 30, and verdicts only when the exact bound settles them.
No held-out answer is opened here.
"""

import json

import pytest

from scripts.gen_extraction_gold import pdf_gold
from scripts.heldout_score import (
    bounds,
    figure,
    floor_n,
    key_mismatches,
    render,
    score_case,
    size_band_table,
    totals,
    verdict,
)
from tests.conftest import ROOT

CANON = ROOT / "eval" / "canonical"
RUNNER = ROOT / "tests" / "integration" / "paid" / "test_heldout_run.py"


def canon(name: str) -> dict:
    case = json.loads((CANON / f"{name}.json").read_text())
    assert case["split"] == "dev"
    return case


def present(value) -> dict:
    return {"status": "present", "value": value, "evidence": [], "candidates": [], "note": None}


def missing() -> dict:
    return {"status": "missing", "value": None, "evidence": [], "candidates": [], "note": None}


def draft_from_gold(gold: dict) -> dict:
    def field(g):
        if isinstance(g, dict) and "contains_all" in g:
            return present(", ".join(g["contains_all"]))
        if isinstance(g, dict):
            return missing()
        return present(g)
    return {"header": {k: field(v) for k, v in gold["header"].items()},
            "lines": [{k: field(v) for k, v in ln.items()} for ln in gold["lines"]],
            "charges": [{"label": present(c["label"]), "amount": present(c["amount"])} for c in gold["charges"]]}


def recorded(order: dict, exceptions: list[dict], approvable: bool, draft: dict | None = None,
             delivered: str = "upload") -> dict:
    return {"state": "recorded", "delivered_as": delivered, "case_id": "c", "record": {
        "case": {"received_at": "2026-12-12 10:00:00+00:00"},
        "extraction": {"status": "draft", "draft": draft, "exceptions": []},
        "report_1": {"created_at": "2026-12-12 10:00:14.5+00:00",
                     "report": {"order": order, "exceptions": exceptions, "approvable": approvable}},
        "model_calls": [{"result": "ok", "cost_usd": "0.0021", "latency_s": "12.1"}]}}


@pytest.fixture(scope="module")
def rows():
    lf02, dg02, sd01, lf03 = canon("LF-02"), canon("DG-02"), canon("SD-01"), canon("LF-03")
    clean = recorded({**lf02["expected"]["header"], "lines": lf02["expected"]["lines"],
                      "subtotal": lf02["expected"]["subtotal"]}, [], True, draft_from_gold(pdf_gold(lf02)))
    exp = dg02["expected"]
    ambiguous = recorded({**exp["header"], "subtotal": exp["subtotal"],
                          "lines": [{"line": ln["line"], "sku": None} for ln in exp["lines"]]},
                         [{"code": "AMBIGUOUS_PRODUCT", "line": 1, "field": "sku", "severity": "blocking"},
                          {"code": "UNKNOWN_UNIT", "line": 1, "field": "unit", "severity": "warning"}],
                         False, delivered="pasted text")
    return [score_case("LF-02", clean, lf02), score_case("DG-02", ambiguous, dg02),
            score_case("SD-01", {"state": "refused_at_intake", "error": {"code": "UNSUPPORTED_FORMAT"}}, sd01),
            score_case("LF-03", {"state": "harness_failure", "spent_usd": "0.0019", "note": "not rerun"}, lf03)]


def test_the_report_counts_abstentions_failures_and_unsupported_cases(rows):
    """AT-36's reporting half: abstentions, failures and unsupported formats are counted, never dropped."""
    t = totals(rows)["counts"]
    assert t["cases"] == 4 and t["recorded"] == 2
    assert t["failure:refused_at_intake"] == 1 and t["failure:harness_failure"] == 1
    assert (t["sku.unresolvable"], t["sku.abstained_ok"]) == (1, 1)        # DG-02 line 1 is ambiguous by design
    assert t["sku.abstained_resolvable"] == 1                                  # its line 2 was resolvable
    assert t["fields.unscorable_cases"] == 1                     # the pasted email has no held-out gold
    assert t["exc.expected"] == 2 and t["exc.found"] == 1        # UNKNOWN_UNIT came back as a warning only
    assert t["exc.severity_errors"] == 1
    assert t["expected_blockers_unscored"] == len(canon("LF-03")["expected"]["exceptions"])
    assert t["clean.cases"] == 1 and t["clean.false_blocks"] == 0


def test_a_clean_case_with_a_perfect_draft_scores_every_field(rows):
    clean = rows[0]
    assert clean["fields"]["correct"] == clean["fields"]["fields"] > 0
    assert clean["fields"]["false_fills"] == 0 and clean["outcome_correct"]
    assert clean["intake_to_review_s"] == 14.5 and clean["cost_usd"] == "0.0021"


def test_small_samples_are_counts_and_verdicts_need_the_bound():
    assert figure(3, 3) == "3 of 3"
    assert figure(29, 30) == "29 of 30 (96.7%)"
    assert verdict(3, 3, 0.95).startswith("not established (n = 3; needs >= 59")
    assert verdict(59, 59, 0.95) == "met"
    assert verdict(1, 3, 0.95) == "missed"
    assert (floor_n(0.95), floor_n(0.98), floor_n(0.99)) == (59, 149, 299)
    lower, upper = bounds(0, 10)
    assert lower == 0 and 0.25 < upper < 0.27


def test_the_report_keeps_exposed_cases_apart_and_states_the_config(rows):
    cfg = {"run": "t", "code_commit": "a" * 40, "manifest": {"path": "m", "sha256": "b" * 64, "frozen": "2026-12-08"},
           "versions": {"model": "claude-haiku-5-5"}, "facts": "sandbox", "delivery": "upload or paste",
           "spend_cap_usd": "0.05", "cap_approved": "by Reid", "set_title": "Seed set"}
    run = {"config": "c.json", "git_head": "a" * 40, "started_at": "s", "finished_at": "f", "spent_usd": "0.004"}
    text = render(run, cfg, {"Seed set (excluding exposed cases)": rows[:1] + rows[2:],
                             "Exposed cases (scored on their own, outside every total)": rows[1:2]}, None, "")
    assert "## Exposed cases" in text and "refused_at_intake" in text and "harness_failure" in text
    assert "$0.004 of a $0.05 cap" in text
    customer = next(ln for ln in text.splitlines() if ln.startswith("| Customer resolved correctly"))
    assert "of 1 |" in customer and "%" not in customer                       # n < 30: a count, not a rate


def test_key_mismatches_are_shown_apart_and_still_counted():
    """ADR 0041 pack Q-A: the same code on the same line under another field is listed, never rescored."""
    row = {"case": "X-1", "state": "recorded",
           "exceptions": {"missed": [["UNSUPPORTED_TERMS", None, "ship_to"], ["PRICE_MISMATCH", 2, "unit_price"]],
                          "extra": [["UNSUPPORTED_TERMS", None, "notes"], ["UNKNOWN_UNIT", 2, "unit"]]}}
    assert key_mismatches([row]) == ["- X-1: UNSUPPORTED_TERMS expected on `ship_to`, raised on `notes` (order)"]
    assert key_mismatches([{**row, "exceptions": {"missed": [], "extra": []}}]) == ["- none"]


def test_disclosures_and_cases_shown_apart_render_only_when_configured(rows):
    cfg = {"run": "t", "code_commit": "a" * 40, "manifest": {"path": "m", "sha256": "b" * 64, "frozen": "2026-12-08"},
           "versions": {"model": "claude-haiku-5-5"}, "facts": "sandbox", "delivery": "upload or paste",
           "spend_cap_usd": "0.05", "cap_approved": "by Reid", "set_title": "Seed set"}
    run = {"config": "c.json", "git_head": "a" * 40, "started_at": "s", "finished_at": "f", "spent_usd": "0.004"}
    plain = render(run, cfg, {"Seed set": rows}, None, "")
    assert "## Independence" not in plain and "Missed only by key" not in plain and "Shown apart" not in plain
    text = render(run, {**cfg, "disclosures": ["Not independent."], "show_key_mismatches": True},
                  {"Seed set": rows}, None, "", {"Near misses": rows[:1]})
    assert "## Independence\n\n- Not independent." in text and "Missed only by key" in text
    assert "## Near misses" in text and "also counted in the totals above" in text


def test_bounds_hold_at_held_out_2_scale():
    """R2 has well over a thousand field observations; the bound must not overflow there (RC1-800)."""
    lower, upper = bounds(1500, 1500)
    assert upper == 1.0 and abs(lower - 0.05 ** (1 / 1500)) < 1e-9          # closed form with none missed
    assert verdict(1500, 1500, 0.98) == "met" and verdict(1450, 1500, 0.98) == "missed"


def test_size_bands_judge_only_reference_size_against_the_operational_targets():
    def row(band, seconds, cost, state="recorded"):
        return {"state": state, "size_band": band, "intake_to_review_s": seconds, "cost_usd": cost}
    rows = [row("reference", 20.0, "0.010"), row("reference", 61.5, "0.30"), row("reference", None, "0", "refused"),
            row("small", 9.0, "0.002"), row("small", 11.0, "0.003")]
    table = size_band_table(rows)
    reference = next(ln for ln in table if ln.startswith("| reference"))
    assert "| 3 / 2 |" in reference and "1 of 2 |" in reference and "$0.30 |" in reference
    assert "20.0 / 61.5 / 61.5 s" in reference
    small = next(ln for ln in table if ln.startswith("| small"))
    assert "n/a (targets are for reference size)" in small and "9.0 / 11.0 / 11.0 s" in small


def test_a_report_without_size_bands_has_no_band_table(rows):
    cfg = {"run": "t", "code_commit": "a" * 40, "manifest": {"path": "m", "sha256": "b" * 64, "frozen": "f"},
           "versions": {}, "facts": "f", "delivery": "d", "spend_cap_usd": "1", "cap_approved": "r", "set_title": "S"}
    run = {"config": "c.json", "git_head": "a" * 40, "started_at": "s"}
    assert "By size band" not in render(run, cfg, {"S": rows}, None, "")


def test_the_runner_never_reads_expected_answers():
    source = RUNNER.read_text()
    assert "eval/canonical" not in source and "[\"expected\"]" not in source and "canonical_path\"]" not in source
