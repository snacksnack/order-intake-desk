"""The three layers of a revision payload (RC1-746, ADR 0018).

- `payload["draft"]` is the extracted draft. It is never changed.
- `payload["corrections"]` are the reviewer's field corrections, each a transcription (the document says otherwise) or
  an instruction (the customer asked for otherwise). A requested-date correction with a null value records that no
  delivery date was requested (ADR 0036): the field is missing, with the reviewer as its source.
- Two views are derived from them. The *source view* applies transcriptions only: it is what the document says, and
  document arithmetic is checked on it. The *effective view* applies instructions on top: it is the order, and
  resolution, identity and every other check read it.

Lines carry stable IDs: the number a line had in extraction order. Nothing renumbers them.

`payload["line_edits"]` (RC1-763, ADR 0027) adds and removes whole lines, each with a basis like a field correction:
- a *transcription* add is a line the document contains that extraction dropped; a transcription removal is a line
  the document does not contain. Both change the source view, so document arithmetic sees them;
- an *instruction* add or removal changes only the order (the effective view). A line the customer cancelled stays
  in the source view, because the document still states it.

An added line takes the next ID after every ID the case has used; a removed line's ID is never used again, and its
removal record stays in the payload. Line edits apply before field corrections of the same basis.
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


def known_ids(payload: dict) -> set[int]:
    """Every line ID the case has used: the extracted lines and every line edit, removed lines included."""
    return {lid for lid, _ in lines(payload["draft"])} | {e["line"] for e in payload.get("line_edits", [])}


def next_id(payload: dict) -> int:
    return max(known_ids(payload), default=0) + 1


def removal(payload: dict, line: int) -> dict | None:
    """The latest removal of a line, or None."""
    return next((e for e in reversed(payload.get("line_edits", [])) if e["op"] == "remove" and e["line"] == line),
                None)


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
        # A null value is a reviewer's "not requested" (ADR 0036): missing, but decided, so it names its source.
        node[name] = {"status": "present" if c["value"] is not None else "missing", "value": c["value"],
                      "evidence": list(c["evidence"]), "candidates": [],
                      "note": None, "source": c["basis"], "revision": c["revision"], "actor": c["actor"],
                      "reason": c["reason"], "prior": c["prior"]}
    return draft


def _edit_lines(draft: dict, edits: list[dict]) -> dict:
    for e in edits:
        if e["op"] == "add":
            line = copy.deepcopy(e["fields"])
            line["line_id"] = e["line"]
            line["edit"] = {"op": "add", "basis": e["basis"], "revision": e["revision"], "actor": e["actor"]}
            draft.setdefault("lines", []).append(line)
        else:
            draft["lines"] = [ln for ln in draft.get("lines", []) if ln.get("line_id") != e["line"]]
    return draft


def _of(payload: dict, key: str, basis: str) -> list[dict]:
    return [c for c in payload.get(key, []) if c["basis"] == basis]


def source_view(payload: dict) -> dict:
    """What the document says: the extracted draft with transcription line edits and corrections."""
    draft = _edit_lines(_with_ids(payload["draft"]), _of(payload, "line_edits", TRANSCRIPTION))
    return _apply(draft, _of(payload, "corrections", TRANSCRIPTION))


def effective_view(payload: dict) -> dict:
    """The order: the source view with instruction line edits and corrections."""
    draft = _edit_lines(source_view(payload), _of(payload, "line_edits", INSTRUCTION))
    return _apply(draft, _of(payload, "corrections", INSTRUCTION))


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
