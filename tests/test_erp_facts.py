"""Live ERP facts (RC1-759) against a mock ERP: retries, failures that stay unknown, versions, one dataset, the
clock. No services needed; tests/integration/test_erp_facts.py runs the same source against the sandbox ERP."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from harbor.erp import ErpAdapter
from harbor.erp_facts import ATTEMPTS, MAX_RETRY_AFTER_SECONDS, ErpFacts
from harbor.reference import load_reference
from harbor.resolution import resolve
from harbor.validation import validate
from harbor.worker import main as worker_main
from tests.test_validation import blockers, check, draft, line, run

REF = load_reference("v1")
T0 = datetime(2026, 12, 9, 15, 0, 0, tzinfo=UTC)
PAPER = draft(line("PAP-1001", "2", "carton", "$54.00", "$108.00"), subtotal="$108.00")


class FakeErp:
    """Answers the two reads from the reference data, unless a test scripts something else."""

    def __init__(self):
        self.dataset = "harbor-v1-test"
        self.as_of = "2026-12-09T15:00:00Z"
        self.price_version, self.catalog_version = "v1.1", "v1.1"
        self.script: dict[str, list] = {"prices": [], "inventory": []}   # per read: responses/exceptions to give first
        self.calls: list[str] = []
        self.prices = {p.sku: str(p.unit_price) for p in REF.prices if p.customer_id == "CUS-1001"}
        self.stock = {s.sku: s.on_hand for s in REF.inventory.levels}

    def meta(self) -> dict:
        return {"dataset": self.dataset, "reference_version": "v1", "catalog_version": self.catalog_version,
                "price_version": self.price_version, "as_of": self.as_of}

    def handler(self, request: httpx.Request) -> httpx.Response:
        name = "prices" if request.url.path.startswith("/v1/prices/") else "inventory"
        self.calls.append(name)
        if self.script[name]:
            step = self.script[name].pop(0)
            if isinstance(step, Exception):
                raise step
            return step
        if name == "prices":
            unit = {p.sku: p.price_unit for p in REF.prices if p.customer_id == "CUS-1001"}
            return httpx.Response(200, json={**self.meta(), "prices": [
                {"sku": s, "price_unit": unit[s], "unit_price": v, "updated_at": self.as_of}
                for s, v in self.prices.items()]})
        return httpx.Response(200, json={**self.meta(), "levels": [
            {"sku": s, "on_hand": n, "reserved": 0, "available": n} for s, n in self.stock.items()]})


@pytest.fixture
def erp():
    return FakeErp()


def source(erp: FakeErp, clock=None, sleeps=None) -> ErpFacts:
    client = httpx.Client(base_url="http://erp", transport=httpx.MockTransport(erp.handler))
    ticks = iter([T0, T0 + timedelta(milliseconds=40)] * 10)
    return ErpFacts(ErpAdapter("http://erp", "t", client=client), clock=clock or (lambda: next(ticks)),
                    sleep=(sleeps.append if sleeps is not None else lambda s: None))


def fetch(erp, **kw):
    return source(erp, **kw).fetch("CUS-1001", ["PAP-1001"])


def test_fresh_erp_facts_make_a_clean_order_approvable(erp):
    facts = fetch(erp)
    assert facts.source == "erp" and facts.errors == ()
    assert facts.observed_at == T0   # Harbor's clock when the first read was sent
    assert facts.versions == {"price_list": "v1.1", "catalog": "v1.1"}
    assert set(facts.prices) == {"PAP-1001"} and facts.available == {"PAP-1001": 970}
    assert facts.detail["dataset"] == "harbor-v1-test" and facts.detail["clock_skew_seconds"] == {
        "prices": 0, "inventory": 0}
    r = run(REF, PAPER, facts=facts)
    assert r.approvable and r.complete and r.facts["source"] == "erp"
    assert erp.calls == ["prices", "inventory"]   # two reads per validation


def test_a_changed_price_and_lower_stock_are_picked_up_and_block(erp):
    erp.prices["PAP-1001"], erp.stock["PAP-1001"] = "56.00", 15
    r = run(REF, PAPER, facts=fetch(erp))
    assert blockers(r) == [("INSUFFICIENT_STOCK", None), ("PRICE_MISMATCH", 1)]
    assert check(r, "facts.versions").outcome == "pass"   # a changed price is a fact, not another price list


def test_transient_failures_are_retried_with_bounded_backoff(erp):
    erp.script["prices"] = [httpx.Response(503), httpx.ConnectError("refused")]
    erp.script["inventory"] = [httpx.Response(429, headers={"Retry-After": "30"})]
    sleeps = []
    facts = fetch(erp, sleeps=sleeps)
    assert facts.errors == () and run(REF, PAPER, facts=facts).approvable
    assert sleeps == [0.5, 1.0, MAX_RETRY_AFTER_SECONDS]   # Retry-After honored, but capped


@pytest.mark.parametrize("failure", [httpx.Response(503), httpx.ConnectTimeout("slow")])
def test_an_erp_that_stays_down_gives_unknown_never_pass(erp, failure):
    erp.script["prices"] = [failure] * ATTEMPTS
    erp.script["inventory"] = [failure] * ATTEMPTS
    facts = fetch(erp)
    assert erp.calls.count("prices") == ATTEMPTS and facts.prices is None and facts.available is None
    assert facts.observed_at is None and len(facts.errors) == 2
    r = validate(REF, {"draft": PAPER, "resolution": resolve(REF, PAPER).to_json()}, facts, T0)
    assert not r.approvable and not r.complete
    for rule, line_no in (("line.price", 1), ("stock.available", None), ("facts.freshness", None),
                          ("facts.versions", None)):
        assert check(r, rule, line_no).outcome == "unknown", rule
    assert r.facts["observed_at"] is None and "ERP" in " ".join(r.facts["errors"])
    assert {e["code"] for e in r.exceptions} == {"VALIDATION_STALE"}


def test_one_read_failing_leaves_the_other_facts_but_the_report_incomplete(erp):
    erp.script["inventory"] = [httpx.Response(502)] * ATTEMPTS
    facts = fetch(erp)
    assert facts.prices and facts.available is None and facts.observed_at == T0
    r = run(REF, PAPER, facts=facts)
    assert check(r, "line.price", 1).outcome == "pass" and check(r, "stock.available").outcome == "unknown"
    assert check(r, "facts.versions").outcome == "unknown" and not r.complete and not r.approvable


def test_refused_credentials_are_not_retried(erp):
    erp.script["prices"] = [httpx.Response(401, json={"error": {"code": "UNAUTHENTICATED"}})]
    facts = fetch(erp)
    assert erp.calls.count("prices") == 1 and facts.errors == ("prices: ERP returned HTTP 401",)


def test_a_reset_between_the_reads_leaves_no_facts(erp):
    answer = erp.handler

    def reset_after_prices(request):
        response = answer(request)
        erp.dataset = "harbor-v1-other"   # the inventory read lands on the new dataset
        return response
    erp.handler = reset_after_prices
    facts = fetch(erp)
    assert facts.prices is None and facts.available is None and facts.observed_at is None
    assert "dataset changed" in facts.errors[0]


def test_versions_the_erp_does_not_state_are_an_error(erp):
    erp.price_version = None
    facts = fetch(erp)
    assert facts.errors == ("the ERP did not state its price_list version",)
    assert not run(REF, PAPER, facts=facts).approvable


def test_a_different_price_list_is_stale(erp):
    erp.price_version = "v1.2"
    r = run(REF, PAPER, facts=fetch(erp))
    assert check(r, "facts.versions").outcome == "fail" and blockers(r) == [("VALIDATION_STALE", None)]


def test_erp_clock_skew_is_recorded_not_used(erp):
    erp.as_of = "2026-12-09T14:50:00Z"   # the ERP's clock is ten minutes behind Harbor's
    facts = fetch(erp)
    assert facts.observed_at == T0 and facts.detail["clock_skew_seconds"]["prices"] == 599
    assert run(REF, PAPER, facts=facts).approvable


def test_a_report_on_erp_facts_older_than_the_limit_is_stale(erp):
    """The approval window (RC1-747) reads facts_observed_at; with a fake clock, 300 s passes and 301 s does not."""
    facts = fetch(erp)
    assert run(REF, PAPER, facts=facts, age=300).approvable
    stale = run(REF, PAPER, facts=facts, age=301)
    assert check(stale, "facts.freshness").outcome == "fail" and blockers(stale) == [("VALIDATION_STALE", None)]


@pytest.mark.parametrize("missing", ["HARBOR_ERP_URL", "HARBOR_ERP_TOKEN"])
def test_the_worker_refuses_to_start_without_the_erp(monkeypatch, missing):
    """Fail closed: no silent fallback to snapshot facts, which would make every report stale."""
    env = {"HARBOR_DATABASE_URL": "postgresql://unused", "HARBOR_S3_BUCKET": "unused",
           "HARBOR_ERP_URL": "http://erp", "HARBOR_ERP_TOKEN": "t"}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(missing)
    monkeypatch.setattr("sys.argv", ["harbor.worker", "--once"])
    with pytest.raises(SystemExit, match=missing):
        worker_main()
