"""Cost per call and the pre-call budget guard (ADR 0009, config/model_budget.yaml).

Costs are exact decimals from token counts and a versioned price table. The guard sends a call only when its
worst case fits in what remains of the case cap, and lowers a retry's output cap to fit.
"""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
BUDGET_PATH = ROOT / "config" / "model_budget.yaml"
_MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0  # thinking included

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_write_5m_tokens + self.cache_write_1h_tokens + self.cache_read_tokens


@dataclass(frozen=True)
class CallCaps:
    model: str
    max_prefix_tokens: int
    max_input_tokens: int
    max_output_tokens: int


class PriceTable:
    def __init__(self, doc: dict):
        self.version = doc["price_table_version"]
        self.models = doc["models"]

    def rates(self, model: str, prompt_tokens: int) -> dict[str, Decimal]:
        for tier in self.models[model]["tiers"]:
            limit = tier["max_prompt_tokens"]
            if limit is None or prompt_tokens <= limit:
                return {k: Decimal(v) for k, v in tier.items() if k != "max_prompt_tokens"}
        raise ValueError(f"no price tier for {model} at {prompt_tokens} prompt tokens")

    def call_cost(self, model: str, usage: Usage) -> Decimal:
        r = self.rates(model, usage.prompt_tokens)
        return (usage.input_tokens * r["input"] + usage.cache_write_5m_tokens * r["cache_write_5m"]
                + usage.cache_write_1h_tokens * r["cache_write_1h"] + usage.cache_read_tokens * r["cache_read"]
                + usage.output_tokens * r["output"]) / _MILLION

    def request_worst_case(self, model: str, prompt_tokens: int, output_tokens: int) -> Decimal:
        """Worst case for a counted request: every prompt token at the higher of the input and cache-write rates."""
        r = self.rates(model, prompt_tokens)
        return (prompt_tokens * max(r["input"], r["cache_write_5m"]) + output_tokens * r["output"]) / _MILLION

    def output_allowance(self, model: str, prompt_tokens: int, remaining: Decimal, cap: int) -> int:
        """Largest output cap (up to `cap`) whose request worst case fits in `remaining`."""
        fixed = self.request_worst_case(model, prompt_tokens, 0)
        if remaining <= fixed:
            return 0
        rate = self.rates(model, prompt_tokens)["output"] / _MILLION
        return min(int((remaining - fixed) / rate), cap)

    def worst_case(self, caps: CallCaps, output_tokens: int | None = None) -> Decimal:
        """Prefix billed as a 5-minute cache write, every input and output token at its cap."""
        out = caps.max_output_tokens if output_tokens is None else output_tokens
        return self.call_cost(caps.model, Usage(input_tokens=caps.max_input_tokens,
                                                cache_write_5m_tokens=caps.max_prefix_tokens, output_tokens=out))


class Budget:
    def __init__(self, doc: dict, prices: PriceTable):
        self.doc = doc
        self.prices = prices
        self.ceiling = Decimal(doc["ceiling_usd"])
        self.ref_lines = doc["reference_intake"]["lines"]
        self.ref_pages = doc["reference_intake"]["pages"]
        self.max_factor = doc["scaling"]["max_factor"]
        self.min_retry_output = doc["allocation"]["min_retry_output_tokens"]

    def factor(self, pages: int, lines: int) -> Decimal:
        f = max(Decimal(1), Decimal(pages) / self.ref_pages, Decimal(lines) / self.ref_lines)
        return min(f, Decimal(self.max_factor))

    def case_cap(self, pages: int, lines: int) -> Decimal:
        """One budget for the whole case: every run, attempt and retry draws on it."""
        return self.ceiling * self.factor(pages, lines)

    def caps(self, call: str, pages: int = 5, lines: int = 10) -> CallCaps:
        c = self.doc["calls"][call]
        f = self.factor(pages, lines)
        return CallCaps(c["model"], c["max_prefix_tokens"], int(c["max_input_tokens"] * f),
                        int(c["max_output_tokens"] * f))

    def ranking_reserve(self, pages: int = 5, lines: int = 10) -> Decimal:
        return self.prices.worst_case(self.caps("ranking", pages, lines))

    def may_send(self, caps: CallCaps, remaining: Decimal) -> bool:
        return self.prices.worst_case(caps) <= remaining

    def retry_output_allowance(self, caps: CallCaps, remaining: Decimal) -> int:
        """Largest output cap that keeps a retry's worst case within `remaining`; 0 means do not send."""
        fixed = self.prices.worst_case(caps, output_tokens=0)
        rate = self.prices.rates(caps.model, caps.max_prefix_tokens + caps.max_input_tokens)["output"] / _MILLION
        allowance = int((remaining - fixed) / rate) if remaining > fixed else 0
        allowance = min(allowance, caps.max_output_tokens)
        return allowance if allowance >= self.min_retry_output else 0


def load_budget(path: Path = BUDGET_PATH) -> Budget:
    doc = yaml.safe_load(path.read_text())
    prices = PriceTable(yaml.safe_load((ROOT / doc["price_table"]).read_text()))
    return Budget(doc, prices)
