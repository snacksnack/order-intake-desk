"""The three layers of a revision payload (RC1-746, ADR 0018).

- `payload["draft"]` is the extracted draft. It is never changed.
- `payload["corrections"]` are the reviewer's field corrections, each a transcription (the document says otherwise) or
  an instruction (the customer asked for otherwise).
- Two views are derived from them. The *source view* applies transcriptions only: it is what the document says, and
  document arithmetic is checked on it. The *effective view* applies instructions on top: it is the order, and
  resolution, identity and every other check read it.

Lines carry stable IDs: the number a line had in extraction order. Nothing renumbers them; RC1-763 adds new IDs and
retires removed ones without reuse.
"""

import copy
from collections.abc import Iterator

TRANSCRIPTION = "transcription"
INSTRUCTION = "instruction"
BASES = (TRANSCRIPTION, INSTRUCTION)

HEADER_FIELDS = frozenset({"po_number", "requested_date", "stated_subtotal"})
LINE_FIELDS = frozenset({"quantity", "unit", "amount"})


def lines(draft: dict) -> Iterator[tuple[int, dict]]:
    """(stable line ID, line) for every line of a draft or view."""
    for pos, line in enumerate(draft.get("lines", []), start=1):
        yield line.get("line_id", pos), line


def _with_ids(draft: dict) -> dict:
    out = copy.deepcopy(draft)
    for pos, line in enumerate(out.get("lines", []), start=1):
        line.setdefault("line_id", pos)
    return out


def _target(draft: dict, c: dict) -> tuple[dict, str] | None:
    if c.get("line") is None:
        return draft.setdefault("header", {}), c["field"]
    line = next((ln for lid, ln in lines(draft) if lid == c["line"]), None)
    return None if line is None else (line, c["field"])


def _apply(draft: dict, corrections: list[dict]) -> dict:
    for c in corrections:
        hit = _target(draft, c)
        if hit is None:
            continue
        node, name = hit
        node[name] = {"status": "present", "value": c["value"], "evidence": list(c["evidence"]), "candidates": [],
                      "note": None, "source": c["basis"], "revision": c["revision"], "actor": c["actor"],
                      "reason": c["reason"], "prior": c["prior"]}
    return draft


def source_view(payload: dict) -> dict:
    """What the document says: the extracted draft with transcription corrections."""
    draft = _with_ids(payload["draft"])
    return _apply(draft, [c for c in payload.get("corrections", []) if c["basis"] == TRANSCRIPTION])


def effective_view(payload: dict) -> dict:
    """The order: the source view with instruction corrections."""
    draft = source_view(payload)
    return _apply(draft, [c for c in payload.get("corrections", []) if c["basis"] == INSTRUCTION])


def field_source(f: dict | None) -> str:
    """Where a view's field value came from: extraction, transcription@rN or instruction@rN."""
    if f and f.get("source") in BASES:
        return f"{f['source']}@r{f['revision']}"
    return "extraction"


def instructions_on(payload: dict, line: int | None, fields: frozenset[str] | set[str]) -> list[dict]:
    return [c for c in payload.get("corrections", [])
            if c["basis"] == INSTRUCTION and c.get("line") == line and c["field"] in fields]


def acceptance(payload: dict, line: int) -> dict | None:
    return next((a for a in payload.get("acceptances", []) if a["line"] == line), None)
