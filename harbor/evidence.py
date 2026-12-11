"""Resolve a case's evidence references to locators (RC1-762, ADR 0025).

`GET /api/cases/{id}/evidence[?revision=N]` answers for one revision (default: the current one), in four sections:

- `revision`: every reference in that revision's payload: the extracted draft (implicit references: a segment and a
  quote, no artifact), and the selections, corrections, acceptances and line edits (RC1-763) it carries (explicit:
  artifact, segment, quote), including their copies inside the resolution's reasons.
- `validation`: the references in that revision's latest validation report.
- `decisions`: link decisions that compared this revision (as the secondary's or the logical case's revision). A
  decision on any other revision is not listed: it is not this revision's evidence.
- `inherited`: the segments the amendments applied up to this revision granted (case_inherited_sources).

Each reference is resolved against the parse it was verified against, never against a timestamp:
- implicit references: the parse of the extraction the revision was built from (revisions.extraction_result_id),
  at the position the segment id names (a1 -> position 1);
- explicit references with a recorded `source` (written since RC1-762): exactly that case, position and parser
  version. A copy of a choice in a later revision carries the record of the revision that made it;
- inherited segments: the parser version recorded on the grant;
- explicit references written before RC1-762 (no `source`): the legacy fallback. The candidates are every parse of
  every original the reference could have cited: the case's own originals with that SHA-256 (any parser version)
  and, for a choice, the grants applied up to the revision that made it; for a decision, both cases' own originals.
  One candidate resolves it (`provenance: legacy_inferred`); none or several leave it unresolved
  (`ARTIFACT_NOT_IN_CASE`, `PROVENANCE_AMBIGUOUS`). Nothing is rewritten.

The quote is checked again with the rule extraction and corrections use (harbor.extraction.evidence.check_value), so
parser drift or a damaged parse is reported per reference (`status: unresolved` with a reason), never refused as a
whole and never shown as resolved. Document text is returned only as JSON strings.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

import psycopg

from harbor.db import connect
from harbor.extraction.evidence import check_value
from harbor.extraction.schema import Evidence
from harbor.parsing import ParsedDocument, Segment

_POSITION = re.compile(r"^a(\d+)\.")
_CHOICES = ("selections", "corrections", "acceptances", "line_edits")


class EvidenceRefused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message


@dataclass(frozen=True)
class ParseKey:
    case_id: str
    position: int
    parser_version: str

    def location(self, segment: str) -> str:
        return f"{self.case_id}/{self.position}/{self.parser_version}/{segment}"


# --- pure: collect and check -----------------------------------------------------------------------------------------

def walk(node: object, path: str = "") -> Iterator[tuple[str, dict]]:
    """Every evidence reference in a JSON tree: a dict holding a string `segment` and a string `quote`."""
    if isinstance(node, dict):
        if isinstance(node.get("segment"), str) and isinstance(node.get("quote"), str):
            yield path, node
            return
        for key, value in node.items():
            yield from walk(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from walk(value, f"{path}[{i}]")


def check(doc: ParsedDocument | None, artifact: str | None, segment: str, quote: str | None) -> str | None:
    """None when the reference resolves in `doc`, else the reason it does not."""
    if doc is None:
        return "PARSE_MISSING"
    if artifact is not None and doc.sha256 != artifact:
        return "ARTIFACT_MISMATCH"
    if doc.segment(segment) is None:
        return "UNKNOWN_SEGMENT"
    if quote is None:
        return None
    failures = check_value(doc, "evidence", quote, [Evidence(segment=segment, quote=quote)])
    return failures[0].reason if failures else None


def implicit_position(segment: str) -> int | None:
    m = _POSITION.match(segment)
    return int(m.group(1)) if m else None


def summarize(references: list[dict]) -> dict:
    by_reason: dict[str, int] = {}
    for r in references:
        if r["status"] == "unresolved":
            by_reason[r["reason"]] = by_reason.get(r["reason"], 0) + 1
    resolved = sum(r["status"] == "resolved" for r in references)
    return {"references": len(references), "resolved": resolved, "unresolved": len(references) - resolved,
            "unresolved_by_reason": dict(sorted(by_reason.items()))}


# --- database --------------------------------------------------------------------------------------------------------

class _Resolver:
    def __init__(self, conn: psycopg.Connection, case_id: str, revision: dict):
        self.conn, self.case_id, self.revision = conn, case_id, revision
        self._parses: dict[ParseKey, ParsedDocument | None] = {}
        self._versions: dict[tuple[str, int], list[str]] = {}
        self._own: dict[str, dict[int, str]] = {}
        self.segments: dict[str, dict] = {}
        ext = conn.execute("SELECT case_id, parser_version FROM extraction_results WHERE id = %s",
                           (revision["extraction_result_id"],)).fetchone()
        self.extraction = (str(ext["case_id"]), ext["parser_version"]) if ext else None
        self.grants = conn.execute(
            "SELECT s.id, s.source_case_id, s.position, s.artifact_sha256, s.parser_version, s.segments, "
            "s.decision_id, r.number AS revision FROM case_inherited_sources s "
            "JOIN revisions r ON r.id = s.revision_id WHERE s.case_id = %s AND r.number <= %s ORDER BY s.id",
            (case_id, revision["number"])).fetchall()

    def own(self, case_id: str) -> dict[int, str]:
        """position -> SHA-256 of a case's originals."""
        if case_id not in self._own:
            self._own[case_id] = {r["position"]: r["artifact_sha256"].strip() for r in self.conn.execute(
                "SELECT position, artifact_sha256 FROM case_artifacts WHERE case_id = %s", (case_id,))}
        return self._own[case_id]

    def versions(self, case_id: str, position: int) -> list[str]:
        if (case_id, position) not in self._versions:
            self._versions[(case_id, position)] = [r["parser_version"] for r in self.conn.execute(
                "SELECT parser_version FROM parsed_documents WHERE case_id = %s AND position = %s "
                "ORDER BY parser_version", (case_id, position))]
        return self._versions[(case_id, position)]

    def parse(self, key: ParseKey) -> ParsedDocument | None:
        if key not in self._parses:
            row = self.conn.execute("SELECT document FROM parsed_documents WHERE case_id = %s AND position = %s "
                                    "AND parser_version = %s", (key.case_id, key.position, key.parser_version)
                                    ).fetchone()
            d = row["document"] if row else None
            self._parses[key] = None if d is None else ParsedDocument(
                d["artifact_id"], d["kind"], d["sha256"], [Segment(**s) for s in d["segments"]], d["metadata"])
        return self._parses[key]

    # Which parse a reference was verified against.

    def _legacy(self, artifact: str, cases: list[str], grants_up_to: int | None) -> tuple[ParseKey | None, str | None]:
        candidates = {ParseKey(c, pos, pv) for c in cases for pos, sha in self.own(c).items() if sha == artifact
                      for pv in self.versions(c, pos)}
        if grants_up_to is not None:
            candidates |= {ParseKey(str(g["source_case_id"]), g["position"], g["parser_version"]) for g in self.grants
                           if g["artifact_sha256"].strip() == artifact and g["revision"] <= grants_up_to}
        if len(candidates) == 1:
            return candidates.pop(), None
        return None, "ARTIFACT_NOT_IN_CASE" if not candidates else "PROVENANCE_AMBIGUOUS"

    def locate(self, ev: dict, *, cases: list[str],
               grants_up_to: int | None) -> tuple[ParseKey | None, str, str | None]:
        """(parse, provenance, reason-if-unlocatable) for one reference."""
        if "artifact" not in ev:
            pos = implicit_position(ev["segment"])
            if self.extraction is None:
                return None, "extraction", "PARSE_MISSING"
            if pos is None:
                return None, "extraction", "UNKNOWN_SEGMENT"
            return ParseKey(self.extraction[0], pos, self.extraction[1]), "extraction", None
        src = ev.get("source")
        if isinstance(src, dict) and {"case_id", "position", "parser_version"} <= set(src):
            return ParseKey(str(src["case_id"]), int(src["position"]), str(src["parser_version"])), "recorded", None
        key, reason = self._legacy(ev["artifact"], cases, grants_up_to)
        return key, "legacy_inferred", reason

    def reference(self, ev: dict, *, section: str, path: str, cases: list[str], grants_up_to: int | None,
                  **extra) -> dict:
        key, provenance, reason = self.locate(ev, cases=cases, grants_up_to=grants_up_to)
        artifact = ev.get("artifact")
        if artifact is None and key is not None:
            artifact = self.own(key.case_id).get(key.position)
        out = {"section": section, "path": path, **extra, "artifact": artifact, "segment": ev["segment"],
               "quote": ev.get("quote"), "provenance": provenance, "status": "unresolved", "reason": reason,
               "location": None}
        if key is None:
            return out
        if artifact is None:
            out["reason"] = "ARTIFACT_NOT_IN_CASE"
            return out
        doc = self.parse(key)
        out["reason"] = check(doc, artifact, ev["segment"], ev.get("quote"))
        seg = doc.segment(ev["segment"]) if doc is not None else None
        if seg is not None and out["reason"] != "ARTIFACT_MISMATCH":
            loc = key.location(seg.id)
            self.segments.setdefault(loc, {"artifact": doc.sha256, "case_id": key.case_id, "position": key.position,
                                           "parser_version": key.parser_version, "kind": doc.kind,
                                           "segment": seg.id, "text": seg.text, "locator": seg.locator})
            out["location"] = loc
        if out["reason"] is None:
            out["status"] = "resolved"
        return out


def _origin(payload: dict, path: str) -> int | None:
    """The revision that made the choice a payload path sits in (choices carry it), else None."""
    m = re.match(r"^(selections|corrections|acceptances|line_edits)\[(\d+)\]", path)
    if not m:
        return None
    choice = payload.get(m.group(1), [])[int(m.group(2))]
    return choice.get("revision") if isinstance(choice, dict) else None


def case_evidence(database_url: str, case_id: str, *, scope: str, revision: int | None = None) -> dict:
    with connect(database_url) as conn:
        if conn.execute("SELECT 1 FROM cases WHERE id = %s AND scope = %s", (case_id, scope)).fetchone() is None:
            raise EvidenceRefused(404, "NOT_FOUND", "No such case.")
        head = conn.execute("SELECT max(number) AS n FROM revisions WHERE case_id = %s", (case_id,)).fetchone()["n"]
        number = head if revision is None else revision
        rev = None if number is None else conn.execute(
            "SELECT id, number, payload, extraction_result_id FROM revisions WHERE case_id = %s AND number = %s",
            (case_id, number)).fetchone()
        if rev is None:
            if revision is not None:
                raise EvidenceRefused(404, "NO_SUCH_REVISION", f"This case has no revision {revision}.")
            return {"case_id": case_id, "revision": None, "current_revision": None, "artifacts": [],
                    "segments": {}, "references": [], "summary": summarize([])}
        r = _Resolver(conn, case_id, rev)
        refs: list[dict] = []
        n = rev["number"]

        for path, ev in walk(rev["payload"]):
            origin = _origin(rev["payload"], path)
            refs.append(r.reference(ev, section="revision", path=path, cases=[case_id],
                                    grants_up_to=origin if origin is not None else n, origin_revision=origin))

        report = conn.execute("SELECT id, report FROM validation_reports WHERE revision_id = %s ORDER BY id DESC "
                              "LIMIT 1", (rev["id"],)).fetchone()
        if report is not None:
            for path, ev in walk(report["report"]):
                refs.append(r.reference(ev, section="validation", path=path, cases=[case_id], grants_up_to=n,
                                        report_id=report["id"]))

        decisions = conn.execute(
            "SELECT id, decision, case_id, logical_case_id, evidence FROM case_link_decisions "
            "WHERE (case_id = %s AND case_revision_id = %s) OR (logical_case_id = %s AND logical_revision_id = %s) "
            "ORDER BY id", (case_id, rev["id"], case_id, rev["id"])).fetchall()
        for d in decisions:
            parties = [str(d["case_id"]), str(d["logical_case_id"])]
            for path, ev in walk(d["evidence"]):
                refs.append(r.reference(ev, section="decisions", path=f"decisions[{d['id']}]{path}", cases=parties,
                                        grants_up_to=None, decision_id=d["id"], decision=d["decision"]))

        for g in r.grants:
            key = ParseKey(str(g["source_case_id"]), g["position"], g["parser_version"])
            for seg in g["segments"]:
                ref = r.reference({"artifact": g["artifact_sha256"].strip(), "segment": seg,
                                   "source": {"case_id": key.case_id, "position": key.position,
                                              "parser_version": key.parser_version}},
                                  section="inherited", path=f"inherited[{g['id']}]", cases=[], grants_up_to=None,
                                  decision_id=g["decision_id"], origin_revision=g["revision"])
                ref["provenance"] = "inherited"
                refs.append(ref)

        own = conn.execute(
            "SELECT ca.position, ca.filename, a.sha256, a.media_type, a.size_bytes, a.pages FROM case_artifacts ca "
            "JOIN artifacts a ON a.sha256 = ca.artifact_sha256 WHERE ca.case_id = %s ORDER BY ca.position",
            (case_id,)).fetchall()
        artifacts = [{"sha256": a["sha256"].strip(), "via": "own", "case_id": case_id, "position": a["position"],
                      "filename": a["filename"], "media_type": a["media_type"], "size_bytes": a["size_bytes"],
                      "pages": a["pages"]} for a in own]
        seen = {a["sha256"] for a in artifacts}
        for g in r.grants:
            sha = g["artifact_sha256"].strip()
            if sha in seen:
                continue
            seen.add(sha)
            a = conn.execute(
                "SELECT ca.filename, a.media_type, a.size_bytes, a.pages FROM case_artifacts ca JOIN artifacts a "
                "ON a.sha256 = ca.artifact_sha256 WHERE ca.case_id = %s AND ca.position = %s",
                (g["source_case_id"], g["position"])).fetchone()
            artifacts.append({"sha256": sha, "via": "inherited", "case_id": str(g["source_case_id"]),
                              "position": g["position"], "filename": a["filename"], "media_type": a["media_type"],
                              "size_bytes": a["size_bytes"], "pages": a["pages"],
                              "granted_by_decision": g["decision_id"], "granted_at_revision": g["revision"]})
    return {"case_id": case_id, "revision": n, "current_revision": head, "artifacts": artifacts,
            "segments": r.segments, "references": refs, "summary": summarize(refs)}
