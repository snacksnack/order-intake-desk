"""Parsed document model shared by every parser."""

from dataclasses import dataclass, field

from harbor.hashing import sha256_bytes, sha256_json

PARSER_VERSION = "0.1.0"


class RejectedInput(Exception):
    """The artifact cannot be processed as an order; no model call is made."""

    def __init__(self, code: str, detail: str, locator: dict | None = None):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.locator = locator or {}


@dataclass(frozen=True)
class Segment:
    id: str                 # stable within the document, e.g. a1.p1.l6.c2, a1.Order!F2, a1.b.l12
    text: str
    locator: dict           # page/line/bbox, sheet/cell, or part/start/end character offsets

    def render(self) -> str:
        hint = f"x={self.locator['x0']} " if "x0" in self.locator else ""
        return f"{hint}[{self.id}] {self.text}"


@dataclass
class ParsedDocument:
    artifact_id: str
    kind: str               # pdf | xlsx | eml | text
    sha256: str
    segments: list[Segment]
    metadata: dict = field(default_factory=dict)

    def __post_init__(self):
        self._by_id = {s.id: s for s in self.segments}
        if len(self._by_id) != len(self.segments):
            raise ValueError("duplicate segment ids")

    def segment(self, segment_id: str) -> Segment | None:
        return self._by_id.get(segment_id)

    def render(self) -> str:
        return "\n".join(s.render() for s in self.segments)

    @property
    def input_hash(self) -> str:
        """Hash of exactly what the model sees, plus the parser version and the original's hash."""
        return sha256_json({"parser": PARSER_VERSION, "artifact": self.sha256, "rendered": self.render()})


def new_document(artifact_id: str, kind: str, data: bytes, segments: list[Segment], **metadata) -> ParsedDocument:
    return ParsedDocument(artifact_id, kind, sha256_bytes(data), segments, metadata)
