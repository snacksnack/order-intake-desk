"""Pasted text: one segment per non-blank line, located by character offsets into the original string."""

from harbor.parsing.document import ParsedDocument, RejectedInput, Segment, new_document


def line_segments(text: str, prefix: str, part: str) -> list[Segment]:
    segments, offset = [], 0
    for line_no, line in enumerate(text.splitlines(keepends=True), start=1):
        body = line.rstrip("\r\n")
        if body.strip():
            segments.append(Segment(f"{prefix}.l{line_no}", body,
                                    {"part": part, "line": line_no, "start": offset, "end": offset + len(body)}))
        offset += len(line)
    return segments


def parse_text(data: bytes, artifact_id: str = "a1") -> ParsedDocument:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RejectedInput("UNREADABLE_FILE", "pasted text is not valid UTF-8") from exc
    segments = line_segments(text, artifact_id, "text")
    if not segments:
        raise RejectedInput("EMPTY_INPUT", "no text")
    return new_document(artifact_id, "text", data, segments)
