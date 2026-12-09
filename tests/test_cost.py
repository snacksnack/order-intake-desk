import json
from decimal import Decimal
from pathlib import Path

import pytest

from harbor.cost import CallCaps, Usage, load_budget

# Guard mechanics are tested on the original Sonnet caps, where the margins are tight enough to exercise them.
SONNET = CallCaps("claude-sonnet-5-5", 4000, 20000, 10000)


@pytest.fixture(scope="module")
def budget():
    return load_budget()


def test_price_table_is_complete(budget):
    for model in ("claude-sonnet-5-5", "claude-haiku-5-5"):
        for tier in budget.prices.models[model]["tiers"]:
            assert {"input", "cache_write_5m", "cache_write_1h", "cache_read", "output"} <= set(tier)


def test_call_cost_and_haiku_long_context_tier(budget):
    p = budget.prices
    usage = Usage(input_tokens=10_000, cache_read_tokens=4_000, output_tokens=3_000)
    assert p.call_cost("claude-sonnet-5-5", usage) == Decimal("0.0504")  # 0.02 + 0.0004 + 0.03
    small = Usage(input_tokens=96_000, cache_read_tokens=4_000)
    big = Usage(input_tokens=96_001, cache_read_tokens=4_000)  # over 100K: the whole request pays the higher tier
    assert p.call_cost("claude-haiku-5-5", small) == Decimal("0.00964")
    assert p.call_cost("claude-haiku-5-5", big) == Decimal("0.0482005")


def test_allocation_invariant_holds_for_the_reference_intake(budget):
    """A worst-case first extraction still leaves room for the ranking reserve and a minimum useful retry."""
    ext = budget.caps("extraction")
    first = budget.prices.worst_case(ext)
    retry = budget.prices.worst_case(ext, output_tokens=budget.min_retry_output)
    assert first == Decimal("0.006275")  # Haiku 5.5 at the calibrated caps
    assert first + budget.ranking_reserve() + retry <= budget.ceiling
    sonnet_first = budget.prices.worst_case(SONNET)  # the invariant also holds if extraction reverts to Sonnet
    assert sonnet_first == Decimal("0.15")
    assert sonnet_first + budget.ranking_reserve() + budget.prices.worst_case(SONNET, 3000) <= budget.ceiling


@pytest.mark.parametrize("pages, lines", [(5, 10), (25, 100), (12, 30)])
def test_allocation_invariant_holds_when_scaled(budget, pages, lines):
    ext = budget.caps("extraction", pages, lines)
    total = (budget.prices.worst_case(ext) + budget.ranking_reserve(pages, lines)
             + budget.prices.worst_case(ext, output_tokens=budget.min_retry_output))
    assert total <= budget.case_cap(pages, lines)


def test_scaling_tops_out_at_the_envelope(budget):
    assert budget.case_cap(5, 10) == Decimal("0.25")
    assert budget.case_cap(25, 100) == Decimal("2.50")
    assert budget.case_cap(1, 3) == Decimal("0.25")


def test_guard_shrinks_or_refuses_a_retry(budget):
    ext = SONNET
    remaining_after_worst = budget.ceiling - budget.prices.worst_case(ext) - budget.ranking_reserve()
    allowance = budget.retry_output_allowance(ext, remaining_after_worst)
    assert budget.min_retry_output <= allowance < ext.max_output_tokens
    assert budget.prices.worst_case(ext, output_tokens=allowance) <= remaining_after_worst
    assert budget.retry_output_allowance(ext, Decimal("0.05")) == 0  # not enough left: technical hold
    assert not budget.may_send(ext, Decimal("0.10"))


def test_ranking_reserve_follows_the_haiku_price_tier(budget):
    assert budget.ranking_reserve() == Decimal("0.00225")
    assert budget.ranking_reserve(25, 100) == Decimal("0.10125")  # scaled prompt crosses 100K tokens


def test_later_runs_share_the_case_budget(budget):
    """A second run gets what the first left, never a fresh $0.25: total case spend stays under the ceiling."""
    ext = SONNET
    typical_first_run = Decimal("0.12")
    remaining = budget.case_cap(5, 10) - typical_first_run - budget.ranking_reserve()
    allowance = budget.retry_output_allowance(ext, remaining)
    assert 0 < allowance < ext.max_output_tokens
    assert typical_first_run + budget.prices.worst_case(ext, output_tokens=allowance) <= budget.ceiling
    heavy_first_run = Decimal("0.23")  # first attempt plus a retry, both near their caps
    assert budget.retry_output_allowance(ext, budget.case_cap(5, 10) - heavy_first_run) == 0  # manual review


def test_configured_caps_are_the_spike_calibration(budget):
    """The extraction caps in config are exactly what scripts/spike.py report computed from the run records."""
    summary = Path(__file__).resolve().parent.parent / "eval" / "results" / "spike" / "summary.json"
    cal = json.loads(summary.read_text())["calibrated_caps"]
    conf = budget.doc["calls"]["extraction"]
    for cap in ("max_prefix_tokens", "max_input_tokens", "max_output_tokens"):
        assert conf[cap] == cal[cap], cap
