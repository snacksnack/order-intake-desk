"""Text-based PDF parsing with pdfplumber. Locators are page, line, column chunk and bounding box.

Words on one visual line are split into column chunks wherever the horizontal gap is wider than a word space,
so side-by-side blocks (Ship To | Bill To) and table cells stay separate and carry their x position.
"""

import io

import pdfplumber

from harbor.parsing.document import ParsedDocument, RejectedInput, Segment, new_document

LINE_TOLERANCE = 3.0   # points: words whose tops differ by less than this share a line
COLUMN_GAP = 8.0       # points: a wider gap starts a new chunk (word spaces measure about 2-3.5 pt)


def parse_pdf(data: bytes, artifact_id: str = "a1") -> ParsedDocument:
    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as exc:  # pdfminer raises several unrelated types for damaged files
        raise RejectedInput("UNREADABLE_FILE", f"not a readable PDF: {type(exc).__name__}") from exc
    segments: list[Segment] = []
    with pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            words = sorted(page.extract_words(), key=lambda w: (w["top"], w["x0"]))
            for line_no, line in enumerate(_lines(words), start=1):
                for col_no, chunk in enumerate(_chunks(line), start=1):
                    bbox = [round(min(w["x0"] for w in chunk), 1), round(min(w["top"] for w in chunk), 1),
                            round(max(w["x1"] for w in chunk), 1), round(max(w["bottom"] for w in chunk), 1)]
                    segments.append(Segment(
                        id=f"{artifact_id}.p{page_no}.l{line_no}.c{col_no}",
                        text=" ".join(w["text"] for w in chunk),
                        locator={"page": page_no, "line": line_no, "chunk": col_no, "x0": round(bbox[0]),
                                 "bbox": bbox},
                    ))
        pages = len(pdf.pages)
    if not segments:
        raise RejectedInput("NO_TEXT_LAYER", "the PDF has no extractable text; scanned PDFs are out of scope")
    return new_document(artifact_id, "pdf", data, segments, pages=pages)


def _lines(words: list[dict]) -> list[list[dict]]:
    lines: list[list[dict]] = []
    for w in words:
        if lines and abs(w["top"] - lines[-1][0]["top"]) <= LINE_TOLERANCE:
            lines[-1].append(w)
        else:
            lines.append([w])
    return [sorted(line, key=lambda w: w["x0"]) for line in lines]


def _chunks(line: list[dict]) -> list[list[dict]]:
    chunks = [[line[0]]]
    for w in line[1:]:
        if w["x0"] - chunks[-1][-1]["x1"] > COLUMN_GAP:
            chunks.append([w])
        else:
            chunks[-1].append(w)
    return chunks
