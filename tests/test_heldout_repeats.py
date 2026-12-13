"""No case orders one product twice or beside a line that could mean it (RC1-813).

heldout-3 is frozen with 7 such cases; the check must find exactly those, so it is known to work. Dev and every
held-out set after heldout-3 must have none. Read-only and model-free; it never opens heldout or heldout-2 cases.
"""

import json
import re

import pytest

from scripts.heldout_checks import assert_distinct_products, repeated_products
from tests.conftest import ROOT

MANIFESTS = ROOT / "eval" / "manifests"
# Disclosed in eval/heldout/notes-rc1-809-r3-heldout-3.md. Only DG-251 changed an R3 result.
HELDOUT_3_KNOWN = {
    "DG-204": ["BRK-7001 on lines 1 and 2"],
    "DG-215": ["BRK-7001 on line 2 is a candidate of line 1"],
    "DG-218": ["BRK-7003 on lines 1 and 2"],
    "DG-240": ["BRK-7006 on lines 3 and 5"],
    "DG-251": ["GLV-7103 on lines 3 and 4"],
    "DG-268": ["GLV-7101 on line 1 is a candidate of line 3"],
    "LF-285": ["PAP-1001 on line 3 is a candidate of line 1"],
}


def _cases(manifest: str) -> list[dict]:
    m = json.loads((MANIFESTS / manifest).read_text())
    return [json.loads((ROOT / c["canonical_path"]).read_text()) for c in m["cases"]]


def _later_heldout_manifests() -> list[str]:
    return sorted(p.name for p in MANIFESTS.glob("heldout-*.json")
                  if (n := re.fullmatch(r"heldout-(\d+)\.json", p.name)) and int(n.group(1)) >= 4)


def _line(n: int, sku: str | None, candidates: list[str] | None = None) -> dict:
    return {"line": n, "sku": sku, **({"candidates": candidates} if candidates else {})}


def test_one_product_on_two_lines_is_a_repeat():
    assert repeated_products([_line(1, "GLV-7103"), _line(2, "GLV-7103")]) == ["GLV-7103 on lines 1 and 2"]


def test_a_product_beside_a_line_that_could_mean_it_is_a_repeat():
    lines = [_line(1, None, ["PAP-1090", "PAP-1001"]), _line(2, "PAP-1001")]
    assert repeated_products(lines) == ["PAP-1001 on line 2 is a candidate of line 1"]


def test_distinct_products_and_unresolved_lines_are_not_repeats():
    lines = [_line(1, None, ["GLV-7101", "GLV-7103"]), _line(2, None), _line(3, None), _line(4, "BRK-7001")]
    assert repeated_products(lines) == []


def test_the_guard_stops_a_generator_on_a_repeat():
    case = {"case_id": "DG-401", "expected": {"lines": [_line(1, "BRK-7006"), _line(2, "BRK-7006")]}}
    with pytest.raises(AssertionError, match="DG-401 repeats a product: BRK-7006 on lines 1 and 2"):
        assert_distinct_products(case)


def test_heldout_3_has_exactly_the_disclosed_repeats():
    found = {c["case_id"]: r for c in _cases("heldout-3.json") if (r := repeated_products(c["expected"]["lines"]))}
    assert found == HELDOUT_3_KNOWN


@pytest.mark.parametrize("manifest", ["dev.json", *_later_heldout_manifests()])
def test_no_case_repeats_a_product(manifest):
    for case in _cases(manifest):
        assert_distinct_products(case)
