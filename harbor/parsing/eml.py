"""Minimal .eml reader for the Gate 0 spike: sender headers plus the plain-text body, located by offsets.

RC1-755 owns the production .eml parser (multipart, attachments, limits and the rejection matrix).
"""

from email import policy
from email.parser import BytesParser

from harbor.parsing.document import ParsedDocument, RejectedInput, Segment, new_document
from harbor.parsing.text import line_segments

HEADERS = ("From", "To", "Date", "Subject")


def parse_eml(data: bytes, artifact_id: str = "a1") -> ParsedDocument:
    msg = BytesParser(policy=policy.default).parsebytes(data)
    body_part = msg.get_body(preferencelist=("plain",))
    if body_part is None:
        raise RejectedInput("NO_TEXT_BODY", "no text/plain body")
    segments = [Segment(f"{artifact_id}.h.{name.lower()}", f"{name}: {msg[name]}", {"part": "header", "header": name})
                for name in HEADERS if msg[name]]
    segments += line_segments(body_part.get_content(), f"{artifact_id}.b", "body")
    return new_document(artifact_id, "eml", data, segments, message_id=str(msg["Message-ID"] or ""))
