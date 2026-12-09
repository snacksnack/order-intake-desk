"""Turn an original artifact into locatable text segments (RC1-742).

Every segment has a stable id and a locator (PDF page/line/box, spreadsheet cell, or character offsets), so a
quoted evidence span can be checked against the original by code, not by the model.
"""

from harbor.parsing.document import PARSER_VERSION, ParsedDocument, RejectedInput, Segment
from harbor.parsing.eml import parse_eml
from harbor.parsing.pdf import parse_pdf
from harbor.parsing.text import parse_text
from harbor.parsing.xlsx import parse_xlsx

__all__ = [
    "PARSER_VERSION", "ParsedDocument", "RejectedInput", "Segment",
    "parse_eml", "parse_pdf", "parse_text", "parse_xlsx", "parse_artifact",
]

_BY_SUFFIX = {".pdf": parse_pdf, ".xlsx": parse_xlsx, ".eml": parse_eml, ".txt": parse_text}


def parse_artifact(data: bytes, filename: str, artifact_id: str = "a1") -> ParsedDocument:
    suffix = filename[filename.rfind("."):].lower() if "." in filename else ""
    parser = _BY_SUFFIX.get(suffix)
    if parser is None:
        raise RejectedInput("UNSUPPORTED_FORMAT", f"no parser for {filename!r}")
    return parser(data, artifact_id)
