"""One extraction: parsed document in, verified draft or a typed non-result out.

- The call has no tools and returns only the schema'd JSON, so document text cannot trigger actions, reach other
  cases or submit anything; instruction-like text is reported in instructions_in_document.
- Before every attempt the complete request (system prompt, schema, document and any retry history) is counted
  with the token-counting endpoint. Its worst case at that count plus the output cap must fit the remaining
  budget and pass the optional spend authorizer, which receives the attempt record (worst case, max_tokens,
  versions) so it can reserve the spend durably before the call is sent. A first attempt over the prefix + input
  caps is not sent.
- Malformed output (schema or contract violations, truncation) is retried within max_attempts; provider and
  transport failures end in a resumable technical hold that keeps the parsed document.
- Evidence is verified in code. A value whose evidence fails is withheld from the usable draft (status
  unverified) and raised as an EVIDENCE_UNVERIFIED exception; the raw model output is kept separately.
"""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

import anthropic
from pydantic import ValidationError

from harbor.cost import Budget, CallCaps, Usage
from harbor.diagnostics import field_path
from harbor.extraction.evidence import EvidenceFailure, verify, withhold
from harbor.extraction.prompt import PROMPT_VERSION, SYSTEM_PROMPT, user_message
from harbor.extraction.schema import SCHEMA_VERSION, Extraction, contract_problems, json_schema
from harbor.parsing import PARSER_VERSION, ParsedDocument


@dataclass
class AttemptRecord:
    attempt: int
    model: str
    effort: str
    max_tokens: int
    prompt_version: str
    schema_version: str
    parser_version: str
    input_hash: str
    price_table_version: str
    usage: Usage | None = None
    cost_usd: Decimal = Decimal(0)
    worst_case_usd: Decimal = Decimal(0)
    counted_prompt_tokens: int | None = None   # from count_tokens before sending; billed prompt must not exceed it
    latency_s: float | None = None
    thinking_tokens: int | None = None   # reported inside output_tokens; recorded to confirm thinking bills as output
    stop_reason: str | None = None
    result: str = "pending"       # ok | malformed | refused | provider_error | not_sent
    detail: str | None = None
    # A timeout or dropped connection after sending may still have been processed and billed: callers that track
    # spend charge such a call at its worst case rather than assume it was free.
    billing_unknown: bool = False


@dataclass
class ExtractionOutcome:
    status: str                    # draft | technical_hold | refused | over_budget
    document: ParsedDocument
    extraction: Extraction | None = None        # usable draft: values with failed evidence withheld
    raw_extraction: Extraction | None = None    # the model's output as received, for audit
    evidence_failures: dict[str, list[EvidenceFailure]] = field(default_factory=dict)
    values_checked: int = 0
    attempts: list[AttemptRecord] = field(default_factory=list)
    hold_reason: str | None = None

    @property
    def cost_usd(self) -> Decimal:
        return sum((a.cost_usd for a in self.attempts), Decimal(0))

    def exceptions(self) -> list[dict]:
        return [{"code": "EVIDENCE_UNVERIFIED", "field": path, "reason": fs[0].reason, "claimed": fs[0].value}
                for path, fs in self.evidence_failures.items()]


def _usage(u) -> Usage:
    cc = getattr(u, "cache_creation", None)
    w5 = getattr(cc, "ephemeral_5m_input_tokens", None) if cc else None
    w1 = getattr(cc, "ephemeral_1h_input_tokens", None) if cc else None
    total_write = u.cache_creation_input_tokens or 0
    if w5 is None and w1 is None:
        w5, w1 = total_write, 0   # TTL split not reported: bill all writes at the 5-minute rate
    return Usage(input_tokens=u.input_tokens or 0, cache_write_5m_tokens=w5 or 0, cache_write_1h_tokens=w1 or 0,
                 cache_read_tokens=u.cache_read_input_tokens or 0, output_tokens=u.output_tokens or 0)


def extract(doc: ParsedDocument, client: anthropic.Anthropic, budget: Budget, *, remaining_usd: Decimal,
            model: str | None = None, effort: str | None = None,
            authorize: Callable[[AttemptRecord], bool] | None = None,
            on_attempt: Callable[[AttemptRecord], None] | None = None) -> ExtractionOutcome:
    conf = budget.doc["calls"]["extraction"]
    caps = budget.caps("extraction", pages=doc.metadata.get("pages", 1), lines=1)
    model = model or conf["model"]
    caps = CallCaps(model, caps.max_prefix_tokens, caps.max_input_tokens, caps.max_output_tokens)
    effort = effort or conf["effort"]
    outcome = ExtractionOutcome("technical_hold", doc)
    rendered = user_message(doc.render())
    messages: list[dict] = [{"role": "user", "content": rendered}]
    # The ranking pass is reserved at its worst case before extraction may spend (ADR 0009).
    remaining_usd -= budget.ranking_reserve(pages=doc.metadata.get("pages", 1), lines=1)

    for n in range(1, conf["max_attempts"] + 1):
        request = {"model": model, "messages": messages, "thinking": {"type": "adaptive"},
                   "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                   "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": json_schema()}}}
        rec = AttemptRecord(n, model, effort, 0, PROMPT_VERSION, SCHEMA_VERSION, PARSER_VERSION,
                            doc.input_hash, budget.prices.version)
        outcome.attempts.append(rec)
        try:
            rec.counted_prompt_tokens = client.messages.count_tokens(**request).input_tokens
        except (anthropic.APIConnectionError, anthropic.APIStatusError) as exc:
            rec.result, rec.detail = "provider_error", f"count_tokens {provider_error(exc)}"
            outcome.status, outcome.hold_reason = "technical_hold", "PROVIDER_ERROR"
            _emit(on_attempt, rec)
            return outcome
        prompt = rec.counted_prompt_tokens
        if n == 1 and prompt > caps.max_prefix_tokens + caps.max_input_tokens:
            rec.result, rec.detail = "not_sent", f"{prompt} prompt tokens over the prefix + input caps"
            outcome.status, outcome.hold_reason = "over_budget", "INPUT_OVER_TOKEN_CAP"
            _emit(on_attempt, rec)
            return outcome
        allowance = budget.prices.output_allowance(model, prompt, remaining_usd, caps.max_output_tokens)
        # The first attempt needs its full output cap; a retry may shrink to the configured minimum.
        floor = caps.max_output_tokens if n == 1 else budget.min_retry_output
        rec.max_tokens = allowance if allowance >= floor else 0
        rec.worst_case_usd = budget.prices.request_worst_case(model, prompt, rec.max_tokens)
        if rec.max_tokens == 0 or (authorize and not authorize(rec)):
            rec.result, rec.detail = "not_sent", "worst case does not fit the remaining budget"
            outcome.status = "over_budget"
            outcome.hold_reason = outcome.hold_reason or "BUDGET_EXHAUSTED"
            _emit(on_attempt, rec)
            return outcome

        started = time.monotonic()
        try:
            resp = client.messages.create(max_tokens=rec.max_tokens, **request)
        except (anthropic.APIConnectionError, anthropic.APIStatusError) as exc:
            rec.latency_s = round(time.monotonic() - started, 3)
            rec.result, rec.detail = "provider_error", provider_error(exc)
            rec.billing_unknown = isinstance(exc, anthropic.APIConnectionError)
            outcome.status, outcome.hold_reason = "technical_hold", "PROVIDER_ERROR"
            _emit(on_attempt, rec)
            return outcome

        rec.latency_s = round(time.monotonic() - started, 3)
        rec.stop_reason = resp.stop_reason
        rec.usage = _usage(resp.usage)
        details = getattr(resp.usage, "output_tokens_details", None)
        rec.thinking_tokens = getattr(details, "thinking_tokens", None)
        rec.cost_usd = budget.prices.call_cost(model, rec.usage)
        remaining_usd -= rec.cost_usd

        if resp.stop_reason == "refusal":
            rec.result = "refused"
            outcome.status, outcome.hold_reason = "refused", "MODEL_REFUSAL"
            _emit(on_attempt, rec)
            return outcome

        parsed, problem = _parse(resp)
        if parsed is None:
            rec.result, rec.detail = "malformed", problem
            outcome.hold_reason = "MALFORMED_OUTPUT"
            _emit(on_attempt, rec)
            # The retry sees its own answer and what was wrong with it; a blind retry repeats the same mistake.
            messages = [messages[0], {"role": "assistant", "content": resp.content},
                        {"role": "user", "content": f"That response broke the output rules: {problem}. "
                                                    "Respond again with the corrected JSON object."}]
            continue

        rec.result = "ok"
        _emit(on_attempt, rec)
        outcome.status, outcome.hold_reason, outcome.raw_extraction = "draft", None, parsed
        outcome.evidence_failures, outcome.values_checked = verify(doc, parsed)
        outcome.extraction = withhold(parsed, outcome.evidence_failures)
        return outcome

    outcome.status = "technical_hold"
    return outcome


def _parse(resp) -> tuple[Extraction | None, str | None]:
    if resp.stop_reason == "max_tokens":
        return None, "truncated at max_tokens"
    text = next((b.text for b in resp.content if b.type == "text"), None)
    if text is None:
        return None, "no text block"
    try:
        ex = Extraction.model_validate(json.loads(text))
    except json.JSONDecodeError as exc:
        return None, f"json: {exc.msg} at character {exc.pos}"
    except ValidationError as exc:
        return None, schema_problem(exc)
    if problems := contract_problems(ex):
        return None, "contract: " + "; ".join(problems[:5])
    return ex, None


# Diagnostics name where and what kind, never the value (ADR 0032): this text is stored in model_calls.detail.
_MAX_ERRORS = 5


def provider_error(exc: Exception) -> str:
    """The provider's error class, HTTP status and request id. Its message is dropped: it can quote the request."""
    parts = [type(exc).__name__]
    status, request_id = getattr(exc, "status_code", None), getattr(exc, "request_id", None)
    if status is not None:
        parts.append(f"status={status}")
    if request_id:
        parts.append(f"request_id={request_id}")
    return " ".join(parts)


def _loc(loc: tuple, error_type: str) -> str:
    out = ""
    for part in field_path(loc, error_type):
        out += f"[{part}]" if isinstance(part, int) else ("." if out else "") + part
    return out or "<root>"


def schema_problem(exc: ValidationError) -> str:
    """Where the output broke the schema and how, from `loc` and `type` only: never the input value."""
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    shown = ", ".join(f"{_loc(e['loc'], e['type'])} ({e['type']})" for e in errors[:_MAX_ERRORS])
    more = f", and {len(errors) - _MAX_ERRORS} more" if len(errors) > _MAX_ERRORS else ""
    return f"schema: {len(errors)} errors at {shown}{more}"


def _emit(cb, rec):
    if cb:
        cb(rec)
