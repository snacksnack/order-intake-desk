"""The submission retry policy and the lookup classifier (RC1-749, ADR 0021): pure functions, no services."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from harbor import retry_policy as p
from harbor.erp import _retry_after, classify, classify_lookup

T0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def plan(now=T0, start=T0, dispatches=1, lookups=0, uncertain=True, retry_after=None, problem=None, draw=0.0,
         until=None):
    return p.next_claim(now=now, window_started_at=start, dispatches=dispatches, lookups=lookups, uncertain=uncertain,
                        retry_after=retry_after, retry_problem=problem, draw=draw, retry_until=until)


def test_backoff_starts_at_five_seconds_doubles_and_caps_at_five_minutes():
    assert [p.backoff(n, 0.0) for n in range(1, 9)] == [5, 10, 20, 40, 80, 160, 300, 300]
    assert p.backoff(1, 0.999) == pytest.approx(6.25, abs=0.01)         # jitter adds at most 25 %
    assert p.backoff(7, 0.999) == 300 and p.backoff(10_000, 0.5) == 300   # never above the cap, never overflows
    assert all(5 <= p.backoff(n, d) <= 300 for n in range(1, 40) for d in (0.0, 0.3, 0.999))
    with pytest.raises(ValueError):
        p.backoff(0, 0.0)


def test_retry_after_is_honored_when_longer_than_the_backoff():
    assert plan(retry_after=7).at == T0 + timedelta(seconds=7)
    assert plan(retry_after=1).at == T0 + timedelta(seconds=5)           # the backoff is longer
    assert plan(retry_after=7).remote_not_before == T0 + timedelta(seconds=7)


def test_a_wait_that_does_not_fit_the_window_exhausts_now_and_keeps_the_wait():
    late = plan(retry_after=1_799)
    assert late.exhaust == p.THROTTLE_EXCEEDS_WINDOW and late.remote_not_before == T0 + timedelta(seconds=1_799)
    two_days = plan(problem="TOO_LONG", until=T0 + timedelta(seconds=172_800))
    assert two_days.exhaust == p.THROTTLE_EXCEEDS_WINDOW and not two_days.remote_wait_unresolved
    assert two_days.remote_not_before == T0 + timedelta(seconds=172_800)   # the deadline asked for, not a day
    endless = plan(problem="TOO_LONG")                                       # no timestamp can hold it
    assert endless.exhaust == p.THROTTLE_EXCEEDS_WINDOW
    assert endless.remote_not_before is None and endless.remote_wait_unresolved


def test_unusable_or_absent_retry_after_falls_back_to_backoff():
    for problem in ("ABSENT", "UNUSABLE"):
        assert plan(problem=problem).at == T0 + timedelta(seconds=5)


def test_the_dispatch_budget_stops_posts_but_allows_a_final_lookup_when_uncertain():
    final = plan(dispatches=p.MAX_DISPATCHES, lookups=7, uncertain=True)
    assert final.at is not None and final.exhaust is None              # one more claim, which may only look up
    assert plan(dispatches=p.MAX_DISPATCHES, uncertain=False).exhaust == p.EXHAUSTED   # nothing left to find
    assert plan(dispatches=3, lookups=p.MAX_LOOKUPS).exhaust == p.EXHAUSTED


def test_nothing_is_scheduled_after_the_window_and_the_last_claim_still_fits():
    start = T0 - timedelta(seconds=p.WINDOW_SECONDS - 60)               # one minute left
    last = plan(start=start, dispatches=7)                              # backoff would be 5 minutes
    assert last.at == p.deadline(start) - timedelta(seconds=p.FINAL_MARGIN_SECONDS)
    gone = plan(start=T0 - timedelta(seconds=p.WINDOW_SECONDS), dispatches=2)
    assert gone.exhaust == p.EXHAUSTED
    assert p.window_over(T0 + timedelta(seconds=p.WINDOW_SECONDS + 1), T0)
    assert not p.window_over(T0 + timedelta(seconds=p.WINDOW_SECONDS), T0)


def test_retry_after_problems_are_typed():
    assert _retry_after(None) == (None, "ABSENT", None)
    assert _retry_after("soon") == (None, "UNUSABLE", None)
    assert _retry_after("nan") == (None, "UNUSABLE", None)
    assert _retry_after("-3") == (None, "UNUSABLE", None)
    assert _retry_after("inf") == (None, "TOO_LONG", None)      # unresolved: real, but no datetime holds it
    assert _retry_after("1e300") == (None, "TOO_LONG", None)
    assert _retry_after("7") == (7.0, None, None)
    before = datetime.now(UTC)
    _, problem, until = _retry_after("172800")
    assert problem == "TOO_LONG" and timedelta(seconds=172_799) < until - before < timedelta(seconds=172_801)
    _, problem, until = _retry_after("Fri, 31 Dec 9999 23:59:59 GMT")
    assert problem == "TOO_LONG" and until == datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
    throttle = json.dumps({"error": {"code": "THROTTLED", "no_order_created": True}}).encode()
    out = classify(429, throttle, "86401")
    assert (out.kind, out.retry_after, out.retry_problem, out.detail) == ("THROTTLED", None, "TOO_LONG",
                                                                          "Retry-After above 86400 s")


@pytest.mark.parametrize(("status", "content", "kind"), [
    (200, b'{"order_id": "SO-12", "dataset": "d"}', "FOUND"),
    (404, b'{"error": {"code": "NOT_FOUND", "message": "not visible"}}', "NOT_VISIBLE"),
    (404, b'{"error": {"code": "SOMETHING_ELSE"}}', "UNKNOWN"),     # only the contract's 404 means "not visible"
    (404, b"<html>gateway</html>", "UNKNOWN"),
    (200, b'["SO-12"]', "UNKNOWN"),
    (200, b'{"order_id": "SO 12; DROP"}', "UNKNOWN"),
    (200, b'{"order_id": 12}', "UNKNOWN"),
    (503, b'{"error": {"code": "UNAVAILABLE"}}', "UNKNOWN"),
    (200, b"[" * 100_000 + b"]" * 100_000, "UNKNOWN"),
    (200, b"\xff\xfe", "UNKNOWN"),
])
def test_a_lookup_is_classified_by_what_it_proves_and_never_raises(status, content, kind):
    out = classify_lookup(status, content)
    assert out.kind == kind
    assert out.found == (kind == "FOUND")


def test_a_lookup_with_unstorable_values_keeps_its_raw_text():
    out = classify_lookup(200, b'{"order_id": "SO-1", "subtotal": 1e400, "note": "\\ud800\\u0000"}')
    assert out.kind == "FOUND" and out.body["subtotal"] == "<non-finite number>" and out.body["note"] == "��"
    assert out.raw is not None and "1e400" in out.raw


# --- lookup-only claims while dispatch is paused (RC1-772, ADR 0030) --------------------------------------------------

def lookup_only(now=T0, start=T0, lookups=1, draw=0.0, remote=None):
    return p.next_lookup_only(now=now, window_started_at=start, lookups=lookups, draw=draw, remote_not_before=remote)


def test_paused_lookups_back_off_like_any_retry_and_never_busy_poll():
    waits = [(lookup_only(lookups=n).at - T0).total_seconds() for n in range(1, 9)]
    assert waits == [5, 10, 20, 40, 80, 160, 300, 300]
    assert min(waits) >= p.BASE_SECONDS


def test_paused_lookups_stop_at_the_lookup_budget_and_the_window():
    assert lookup_only(lookups=p.MAX_LOOKUPS).exhaust == p.EXHAUSTED
    assert lookup_only(lookups=p.MAX_LOOKUPS - 1).at is not None
    near_end = T0 + timedelta(seconds=p.WINDOW_SECONDS - 7)
    assert lookup_only(now=near_end, lookups=3).at == p.deadline(T0) - timedelta(seconds=p.FINAL_MARGIN_SECONDS)
    assert lookup_only(now=p.deadline(T0), lookups=3).exhaust == p.EXHAUSTED


def test_paused_lookups_honor_a_destination_wait_still_on_the_job():
    remote = T0 + timedelta(seconds=90)
    assert lookup_only(lookups=1, remote=remote).at == remote
    assert lookup_only(lookups=1, remote=T0 - timedelta(seconds=1)).at == T0 + timedelta(seconds=5)
