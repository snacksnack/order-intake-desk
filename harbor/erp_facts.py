"""Live facts from the ERP (RC1-759): the customer's current prices and available stock, read through the adapter.

Two reads per validation: the customer's price list and the inventory levels (filtered to the order's SKUs).

- **observed_at** is Harbor's clock when the first read was sent. The facts reflect the ERP somewhere between that
  moment and the last response, so this overstates their age slightly, which is the safe direction. Harbor's clock
  is also the one `validated_at` and the approval window (RC1-747) use. The ERP's own `as_of` is kept in the
  metadata with its skew from Harbor's send/receive window; skew is logged, never used for a decision.
- **Versions**: `price_list` and `catalog` are compared with the revision's reference by the validator. A live
  price or stock change does not bump them: a changed price is a fact, so it shows as PRICE_MISMATCH, not stale.
- **One dataset**: both reads must name the same dataset. A reset between them leaves neither trustworthy.
- **Failures**: timeouts, connection loss, 5xx and 429 are retried (bounded); 4xx and malformed bodies are not.
  A read that still fails supplies no facts and an error, so its checks are unknown and the report incomplete.
  A failed read never becomes a pass.
"""

import logging
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import httpx

from harbor.erp import ErpAdapter
from harbor.validation import Facts, PriceFact

log = logging.getLogger("harbor.erp_facts")

ATTEMPTS = 3
BACKOFF_SECONDS = (0.5, 1.0, 2.0)
MAX_RETRY_AFTER_SECONDS = 5.0
SKEW_WARN_SECONDS = 60
READ_TIMEOUT_SECONDS = 5.0   # 2 reads x 3 attempts x 5 s + backoff stays inside the 60 s validate lease


class ReadFailed(Exception):
    pass


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_time(text: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


class ErpFacts:
    def __init__(self, adapter: ErpAdapter, *, clock: Callable[[], datetime] = _utc_now,
                 sleep: Callable[[float], None] = time.sleep):
        self.erp, self.clock, self.sleep = adapter, clock, sleep

    def _read(self, what: str, call: Callable[[], dict | None]) -> dict:
        """One read with bounded retries. Raises ReadFailed with a reviewer-readable reason."""
        for attempt in range(ATTEMPTS):
            wait = BACKOFF_SECONDS[attempt]
            try:
                body = call()
            except httpx.TransportError as exc:   # timeouts included
                reason = f"{what}: ERP unreachable ({type(exc).__name__})"
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                reason = f"{what}: ERP returned HTTP {status}"
                if status == 429:
                    try:
                        wait = min(float(exc.response.headers.get("Retry-After", wait)), MAX_RETRY_AFTER_SECONDS)
                    except ValueError:
                        pass
                elif status < 500:
                    raise ReadFailed(reason) from exc   # credentials or contract: retrying cannot help
            except ValueError as exc:
                raise ReadFailed(f"{what}: ERP response is not JSON") from exc
            else:
                if not isinstance(body, dict):
                    raise ReadFailed(f"{what}: ERP returned no body")
                return body
            log.warning("%s (attempt %d of %d)", reason, attempt + 1, ATTEMPTS)
            if attempt + 1 < ATTEMPTS:
                self.sleep(wait)
        raise ReadFailed(reason)

    def fetch(self, customer_id: str | None, skus: Iterable[str]) -> Facts:
        wanted = set(skus)
        errors: list[str] = []
        sent = self.clock()
        reads: dict[str, dict] = {}
        if customer_id is not None:   # without a customer the price checks are blocked anyway
            try:
                reads["prices"] = self._read("prices", lambda: self.erp.prices(customer_id))
            except ReadFailed as exc:
                errors.append(str(exc))
        try:
            reads["inventory"] = self._read("inventory", lambda: self.erp.inventory())
        except ReadFailed as exc:
            errors.append(str(exc))
        received = self.clock()

        datasets = {name: body.get("dataset") for name, body in reads.items()}
        if len(set(datasets.values())) > 1:
            errors.append("the ERP dataset changed between reads (" + ", ".join(
                f"{n} {d}" for n, d in datasets.items()) + ")")
            reads = {}

        prices = available = None
        if "prices" in reads:
            try:
                prices = {r["sku"]: PriceFact(r["price_unit"], Decimal(r["unit_price"]))
                          for r in reads["prices"]["prices"] if r["sku"] in wanted}
            except (KeyError, TypeError, InvalidOperation):
                errors.append("prices: ERP response does not match the contract")
                del reads["prices"]
        if "inventory" in reads:
            try:
                available = {r["sku"]: int(r["available"]) for r in reads["inventory"]["levels"] if r["sku"] in wanted}
            except (KeyError, TypeError, ValueError):
                errors.append("inventory: ERP response does not match the contract")
                del reads["inventory"]

        versions: dict[str, str] = {}
        detail: dict = {}
        for name, body in reads.items():
            for key, field in (("price_list", "price_version"), ("catalog", "catalog_version")):
                if body.get(field) is not None:
                    versions.setdefault(key, str(body[field]))
            detail.setdefault("dataset", body.get("dataset"))
            detail.setdefault("reference_version", body.get("reference_version"))
            as_of = _parse_time(body.get("as_of"))
            if as_of is not None:
                # The ERP's clock has whole seconds: allow one second either side of Harbor's window.
                skew = max((sent - as_of).total_seconds() - 1, (as_of - received).total_seconds() - 1, 0)
                detail.setdefault("erp_as_of", {})[name] = body["as_of"]
                detail.setdefault("clock_skew_seconds", {})[name] = round(skew, 3)
                if skew > SKEW_WARN_SECONDS:
                    log.warning("ERP clock is %.0f s outside Harbor's read window (%s)", skew, name)
        missing = [k for k in ("price_list", "catalog") if reads and k not in versions]
        if missing:
            errors.append("the ERP did not state its " + " and ".join(missing) + " version")
        detail["read_seconds"] = round((received - sent).total_seconds(), 3)

        return Facts("erp", sent if reads else None, versions, prices, available, tuple(errors), detail)
