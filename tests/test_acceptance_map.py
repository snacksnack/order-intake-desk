"""The acceptance trace (tests/acceptance_map.yaml, ADR 0034 section 1) cannot drift from the suite unnoticed.

Owners are checked statically: the file exists and defines the test (a pytest function by name, a Vitest case by its
title). This needs no collection, no services and no network, so it is xdist-safe.
"""

import ast
from functools import cache

import yaml

from tests.conftest import ROOT

MAP = yaml.safe_load((ROOT / "tests" / "acceptance_map.yaml").read_text())
SCENARIOS = MAP["scenarios"]
ALL_IDS = [f"AT-{n:02d}" for n in range(1, 37)]
MUST_PASS = {"AT-16", "AT-19", "AT-20", "AT-21", "AT-22", "AT-23", "AT-24", "AT-25", "AT-26", "AT-27", "AT-31",
             "AT-32", "AT-34"}


@cache
def _python_tests(path: str) -> frozenset[str]:
    tree = ast.parse((ROOT / path).read_text())
    return frozenset(n.name for n in ast.walk(tree)
                     if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name.startswith("test_"))


def _exists(owner: str) -> bool:
    path, _, name = owner.partition("::")
    if not (ROOT / path).is_file():
        return False
    if path.endswith(".py"):
        return name in _python_tests(path)
    text = (ROOT / path).read_text()
    return f'it("{name}"' in text or f"it('{name}'" in text or f'test("{name}"' in text


def test_every_prd_scenario_is_mapped_once_and_nothing_else():
    assert list(SCENARIOS) == ALL_IDS


def test_every_owner_exists():
    missing = [(at, o) for at, s in SCENARIOS.items() for o in s["owners"] if not _exists(o)]
    assert missing == []


def test_coverage_values_and_gaps_are_consistent():
    for at, s in SCENARIOS.items():
        assert s["coverage"] in {"covered", "partial", "none"}, at
        assert bool(s["owners"]) == (s["coverage"] != "none"), at
        assert ("gap" in s and "gap_owner" in s) == (s["coverage"] != "covered"), at


def test_must_pass_scenarios_are_exactly_the_release_blockers():
    assert {at for at, s in SCENARIOS.items() if s.get("must_pass")} == MUST_PASS
