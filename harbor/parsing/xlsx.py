"""Minimal .xlsx reader for the Gate 0 spike: one segment per non-empty cell, located by sheet and cell.

A formula anywhere in the order sheet is rejected before any model call (the template contract forbids them).
RC1-755 owns the production parser (template version checks, limits and the rejection matrix).
"""

import datetime as dt
import io
import zipfile

import openpyxl

from harbor.parsing.document import ParsedDocument, RejectedInput, Segment, new_document


def parse_xlsx(data: bytes, artifact_id: str = "a1") -> ParsedDocument:
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=False, read_only=False)
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise RejectedInput("UNREADABLE_FILE", "not a readable .xlsx workbook") from exc
    segments: list[Segment] = []
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.value is None or (isinstance(cell.value, str) and not cell.value.strip()):
                    continue
                if cell.data_type == "f":
                    raise RejectedInput("FORMULA_IN_REQUIRED_COLUMN", f"formula in {ws.title}!{cell.coordinate}",
                                        {"sheet": ws.title, "cell": cell.coordinate})
                segments.append(Segment(f"{artifact_id}.{ws.title}!{cell.coordinate}", _text(cell.value),
                                        {"sheet": ws.title, "cell": cell.coordinate}))
    if not segments:
        raise RejectedInput("EMPTY_INPUT", "workbook has no values")
    return new_document(artifact_id, "xlsx", data, segments, sheets=[ws.title for ws in wb.worksheets])


def _text(value) -> str:
    if isinstance(value, dt.datetime):
        return value.date().isoformat() if value.time() == dt.time() else value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)
