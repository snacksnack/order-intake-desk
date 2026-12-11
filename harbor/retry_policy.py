"""Submission retry policy (PRD SU-08; RC1-749, ADR 0021). Pure: every decision is a function of counts, times and a
random draw passed in, so the arithmetic is unit-tested without a clock or a destination.

Two budgets, both per window. A window opens at the job's first claim (approval's job) and again at the first claim
after a manual resume; crashes before any attempt still run its clock.

- **Dispatch budget:** at most MAX_DISPATCHES POSTs (attempt rows). The ninth POST is never sent.
- **Reconciliation budget:** at most MAX_LOOKUPS lookups by external reference. When the eighth POST's outcome is
  uncertain, one more claim may still look the order up and confirm it; it may not POST.
- **Time:** nothing is scheduled after the window's deadline (WINDOW_SECONDS after it opened), and a claim that
  starts after the deadline exhausts without calling the destination.

Backoff before retry n (n >= 1, the number of POSTs already sent in the window): 5 s x 2^(n-1), capped at 300 s,
plus 0-25 % jitter, capped again at 300 s. So a wait is never under 5 s and never over 5 min. A destination's
Retry-After is honored: the wait is the longer of the two. A Retry-After that does not fit in the window (or is above
the adapter's bound) exhausts the budget now; its actual deadline is kept on the job, never shortened, so a manual
resume cannot schedule earlier. A wait too long for any datetime is kept as an unresolved wait, which an ordinary
resume refuses.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

BASE_SECONDS = 5.0
CAP_SECONDS = 300.0
JITTER = 0.25
MAX_DISPATCHES = 8
MAX_LOOKUPS = MAX_DISPATCHES + 1
WINDOW_SECONDS = 1800.0
FINAL_MARGIN_SECONDS = 5.0     # the last claim is scheduled this long before the deadline, so it still runs
MAX_CLAIMS_BEFORE_DISPATCH = 3   # claims of a pending intent that never reached an attempt (crash handling only)

EXHAUSTED = "SUBMISSION_BUDGET_EXHAUSTED"
THROTTLE_EXCEEDS_WINDOW = "THROTTLE_EXCEEDS_WINDOW"


def backoff(n: int, draw: float) -> float:
    """Seconds to wait before retry n (n >= 1), given a uniform draw in [0, 1)."""
    if n < 1:
        raise ValueError("retry numbers start at 1")
    base = min(CAP_SECONDS, BASE_SECONDS * 2 ** min(n - 1, 16))
    return min(CAP_SECONDS, base * (1 + JITTER * min(max(draw, 0.0), 1.0)))


def deadline(window_started_at: datetime) -> datetime:
    return window_started_at + timedelta(seconds=WINDOW_SECONDS)


@dataclass(frozen=True)
class Plan:
    """Either `at` (schedule the next claim then) or `exhaust` (a hold reason)."""
    at: datetime | None = None
    exhaust: str | None = None
    remote_not_before: datetime | None = None   # the destination's own wait, kept on the job either way
    remote_wait_unresolved: bool = False        # the destination asked for a wait no datetime can hold


def next_claim(*, now: datetime, window_started_at: datetime, dispatches: int, lookups: int, uncertain: bool,
               retry_after: float | None, retry_problem: str | None, draw: float,
               retry_until: datetime | None = None) -> Plan:
    """When to claim again after an attempt that decided nothing (UNKNOWN or THROTTLED).

    `uncertain` is whether any attempt in the intent's history might have created an order (an UNKNOWN outcome or
    none recorded): only then is a lookup-only claim worth making once the dispatch budget is spent."""
    end = deadline(window_started_at)
    remote = None
    if retry_problem == "TOO_LONG":
        # The destination asked for more than a day: keep its actual deadline, or an unresolved wait.
        return Plan(exhaust=THROTTLE_EXCEEDS_WINDOW, remote_not_before=retry_until,
                    remote_wait_unresolved=retry_until is None)
    if retry_after is not None:
        remote = now + timedelta(seconds=retry_after)
        if remote > end - timedelta(seconds=FINAL_MARGIN_SECONDS):
            return Plan(exhaust=THROTTLE_EXCEEDS_WINDOW, remote_not_before=remote)
    if dispatches >= MAX_DISPATCHES and not uncertain:
        return Plan(exhaust=EXHAUSTED, remote_not_before=remote)
    if lookups >= MAX_LOOKUPS:
        return Plan(exhaust=EXHAUSTED, remote_not_before=remote)
    wait = max(backoff(max(dispatches, 1), draw), retry_after or 0.0)
    at = now + timedelta(seconds=wait)
    last = end - timedelta(seconds=FINAL_MARGIN_SECONDS)
    if at > last:
        if last <= now:
            return Plan(exhaust=EXHAUSTED, remote_not_before=remote)
        at = last     # one last claim inside the window rather than none
    return Plan(at=at, remote_not_before=remote)


def next_lookup_only(*, now: datetime, window_started_at: datetime, lookups: int, draw: float,
                     remote_not_before: datetime | None = None) -> Plan:
    """While dispatch is paused (RC1-772, ADR 0030), when to claim again to look an uncertain order up, never to POST.

    Same budgets as any other claim: at most MAX_LOOKUPS lookups in the window, nothing after its deadline. The wait
    is the backoff for the number of lookups already made, so repeated misses slow down (5 s, 10 s, ... 300 s) and
    never poll faster than the policy allows; a destination wait still on the job is honored too."""
    if lookups >= MAX_LOOKUPS:
        return Plan(exhaust=EXHAUSTED)
    at = now + timedelta(seconds=backoff(max(lookups, 1), draw))
    if remote_not_before is not None and remote_not_before > at:
        at = remote_not_before
    last = deadline(window_started_at) - timedelta(seconds=FINAL_MARGIN_SECONDS)
    if at > last:
        if last <= now:
            return Plan(exhaust=EXHAUSTED)
        at = last
    return Plan(at=at)


def window_over(now: datetime, window_started_at: datetime) -> bool:
    return now > deadline(window_started_at)
