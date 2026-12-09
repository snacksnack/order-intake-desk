"""Evaluation spend ledger (config/model_budget.yaml evaluation_spend, PRD 17.2).

Append-only JSONL. A paid call is authorized only if its worst case keeps both the total and this invocation
under their caps; actual cost is recorded after the call. Refusals are recorded too.
"""

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path


class SpendLedger:
    def __init__(self, path: Path, total_cap: Decimal, invocation_cap: Decimal, label: str = ""):
        self.path = path
        self.total_cap = total_cap
        self.invocation_cap = invocation_cap
        self.invocation = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
        self.label = label
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.prior_total = sum((Decimal(e["cost_usd"]) for e in self._entries() if e["kind"] == "call"), Decimal(0))
        self.spent = Decimal(0)
        self.reserved = Decimal(0)

    def _entries(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]

    @property
    def total(self) -> Decimal:
        return self.prior_total + self.spent

    def authorize(self, worst_case: Decimal) -> bool:
        ok = (self.total + worst_case <= self.total_cap) and (self.spent + worst_case <= self.invocation_cap)
        if not ok:
            self._write({"kind": "refused", "worst_case_usd": str(worst_case), "total_usd": str(self.total),
                         "invocation_usd": str(self.spent)})
        return ok

    def record(self, cost: Decimal, **detail) -> None:
        self.spent += cost
        self._write({"kind": "call", "cost_usd": str(cost), **detail})

    def _write(self, entry: dict) -> None:
        entry = {"at": datetime.now(UTC).isoformat(timespec="seconds"), "invocation": self.invocation,
                 "label": self.label, **entry}
        with self.path.open("a") as f:
            f.write(json.dumps(entry, sort_keys=True, default=str) + "\n")
