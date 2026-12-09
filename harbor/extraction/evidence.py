"""Check every claimed value against the original segments. Code decides what is verified, not the model."""

from dataclasses import dataclass

from harbor.extraction.schema import Evidence, Extraction, iter_fields
from harbor.parsing import ParsedDocument


@dataclass(frozen=True)
class EvidenceFailure:
    path: str
    value: str
    reason: str             # UNKNOWN_SEGMENT | QUOTE_NOT_IN_SEGMENT | VALUE_NOT_IN_QUOTES | NO_EVIDENCE
    segment: str | None = None
    quote: str | None = None


def _norm(text: str) -> str:
    return " ".join(text.split())


def _fold(text: str) -> str:
    return _norm(text).casefold()


def check_value(doc: ParsedDocument, path: str, value: str, evidence: list[Evidence]) -> list[EvidenceFailure]:
    if not evidence:
        return [EvidenceFailure(path, value, "NO_EVIDENCE")]
    failures = []
    for ev in evidence:
        seg = doc.segment(ev.segment)
        if seg is None:
            failures.append(EvidenceFailure(path, value, "UNKNOWN_SEGMENT", ev.segment, ev.quote))
        elif not ev.quote.strip() or _norm(ev.quote) not in _norm(seg.text):
            failures.append(EvidenceFailure(path, value, "QUOTE_NOT_IN_SEGMENT", ev.segment, ev.quote))
    if failures:
        return failures
    joined = _fold(" ".join(ev.quote for ev in evidence))
    parts = [p for p in (_fold(x) for x in value.split(",")) if p] if len(evidence) > 1 else [_fold(value)]
    if not all(p in joined for p in parts):
        return [EvidenceFailure(path, value, "VALUE_NOT_IN_QUOTES")]
    return []


def verify(doc: ParsedDocument, ex: Extraction) -> tuple[dict[str, list[EvidenceFailure]], int]:
    """Returns failures keyed by field path (a candidate failure is keyed path#i) and the number of values checked."""
    failures: dict[str, list[EvidenceFailure]] = {}
    checked = 0
    for path, f in iter_fields(ex):
        if f.status == "present" and f.value is not None:
            checked += 1
            if bad := check_value(doc, path, f.value, f.evidence):
                failures[path] = bad
        for i, cand in enumerate(f.candidates, start=1):
            checked += 1
            if bad := check_value(doc, f"{path}#{i}", cand.value, cand.evidence):
                failures[f"{path}#{i}"] = bad
    return failures, checked
