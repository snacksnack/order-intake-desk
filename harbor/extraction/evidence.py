"""Check every claimed value against the original segments. Code decides what is verified, not the model."""

from dataclasses import dataclass

from harbor.extraction.schema import DRAFT_ONLY_STATUS, Evidence, Extraction, iter_fields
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


def withhold(ex: Extraction, failures: dict[str, list[EvidenceFailure]]) -> Extraction:
    """The usable draft: every value whose evidence failed is removed, and its field marked unverified.

    A failed present value is cleared. A failed candidate is dropped; the field becomes unverified because its
    remaining candidates no longer show the whole ambiguity or conflict. The raw model output is kept separately.
    """
    if not failures:
        return ex
    data = ex.model_dump()
    failed_fields: dict[str, set[int]] = {}
    for key in failures:
        path, _, cand = key.partition("#")
        failed_fields.setdefault(path, set())
        if cand:
            failed_fields[path].add(int(cand))
    for path, failed_candidates in failed_fields.items():
        node = _node(data, path)
        node["candidates"] = [c for i, c in enumerate(node["candidates"], start=1) if i not in failed_candidates]
        node.update(status=DRAFT_ONLY_STATUS, value=None,
                    evidence=[] if not failed_candidates else node["evidence"])
    return Extraction.model_validate(data)


def _node(data: dict, path: str) -> dict:
    section, _, name = path.partition(".")
    if "[" in section:
        key, idx = section[:-1].split("[")
        return data[key][int(idx) - 1][name]
    return data[section][name]
