"""Requested dates (RC1-801, RC1-802, ADR 0036): reading a stated date, and finding delivery timing in a document.

- `read_requested_date` turns the text extraction copied (as written) into a calendar date, or refuses it. It accepts
  only a value that is wholly a date: ISO, "January 17, 2027", "Jan. 17 2027", "17 January 2027", ordinals, and any of
  these after a weekday that agrees with the date. Numeric forms other than ISO, dates without a year, two-digit
  years, relative dates, ranges, times and surrounding wording are refused: a person reads them.
- `delivery_cues` finds the segments of a parsed document that state delivery timing, so a `missing` requested date
  can be told apart from a document that states none. It reads only the parse, never the model's output, and is
  versioned (`CUE_VERSION`). The result is stored with the extraction and carried in every revision's payload.
"""

import re
from dataclasses import dataclass
from datetime import date

from harbor.parsing import ParsedDocument, Segment

CUE_VERSION = "date-cues-1"

_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4, "may": 5,
    "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_WEEKDAYS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2, "thursday": 3, "thu": 3,
    "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6,
}
_MONTH = r"(?P<month>[a-z]+)\.?"
_DAY = r"(?P<day>\d{1,2})(?P<suffix>st|nd|rd|th)?"
_YEAR = r"(?P<year>\d{4})"
_WEEKDAY = r"(?:(?P<weekday>[a-z]+)\.?,?\s+)?"
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")
_WRITTEN = (
    re.compile(rf"{_WEEKDAY}{_MONTH}\s+{_DAY},?\s+{_YEAR}"),     # [Friday,] January 15[th][,] 2027
    re.compile(rf"{_WEEKDAY}{_DAY}\s+{_MONTH},?\s+{_YEAR}"),     # [Friday,] 15[th] January[,] 2027
)


@dataclass(frozen=True)
class DateReading:
    date: date | None
    form: str | None = None        # iso | written, when read
    refused: str | None = None     # why not, when not read


def _suffix_ok(day: int, suffix: str | None) -> bool:
    if suffix is None:
        return True
    want = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return suffix == want


def read_requested_date(text: str | None) -> DateReading:
    value = " ".join((text or "").split())
    if _ISO.fullmatch(value):
        try:
            return DateReading(date.fromisoformat(value), "iso")
        except ValueError:
            return DateReading(None, refused="not a calendar date")
    folded = value.casefold()
    for pattern in _WRITTEN:
        m = pattern.fullmatch(folded)
        if m is None:
            continue
        month = _MONTHS.get(m["month"])
        weekday = m["weekday"]
        if month is None or (weekday is not None and weekday not in _WEEKDAYS):
            continue
        day = int(m["day"])
        if not _suffix_ok(day, m["suffix"]):
            return DateReading(None, refused="not a calendar date")
        try:
            when = date(int(m["year"]), month, day)
        except ValueError:
            return DateReading(None, refused="not a calendar date")
        if weekday is not None and _WEEKDAYS[weekday] != when.weekday():
            return DateReading(None, refused=f"{when.isoformat()} is not a {weekday.capitalize()}")
        return DateReading(when, "written")
    return DateReading(None, refused="not an unambiguous calendar date")


# --- delivery cues -------------------------------------------------------------------------------------------------

# Timing stated by the word itself.
_SELF = re.compile(r"\b(asap|rush|urgent)\b")
# Timing terms that need stated content after them, in the same line.
_TIMING = re.compile(r"\b(?:needed\s+on|need\s+on|(?:needed|need)(?:\s+\S+){0,3}?\s+by|ship\s+by|no\s+later\s+than|"
                     r"requested\s+date|arrive|arrival)\b")
_DUE = re.compile(r"\bdue\b")
_NOT_DELIVERY_DUE = re.compile(r"\b(payment|amount|balance|invoice|total|net)\s+(is\s+)?due\b"
                               r"|\bdue\s+(upon|on\s+receipt|in\s+\d+\s+days)")
# Delivery terms: content after them counts unless it only says where ("deliver to the Westside office").
_DELIVERY = re.compile(r"\b(deliver|delivery|delivered)\b")
_PLACE_ONLY = re.compile(r"^[\s:,-]*(to|at|address)\b")
_WHEN = re.compile(r"\b(by|on|before|until|within|no\s+later\s+than)\b")
# Lines that carry a message's own header, not its content.
_MESSAGE_HEADER = re.compile(r"^(>\s*)*(from|sent|date|to|cc):", re.IGNORECASE)
_ATTRIBUTION = re.compile(r"^(>\s*)*on\s.+\swrote:\s*$", re.IGNORECASE)
_HAS_CONTENT = re.compile(r"[0-9a-z]")
_PDF_LINE = re.compile(r"^(?P<line>.+\.p\d+\.l\d+)\.c\d+$")
_XLSX_CELL = re.compile(r"^(?P<sheet>.+!)(?P<col>[A-Z]+)(?P<row>\d+)$")


def _after(m: re.Match, text: str) -> str:
    return text[m.end():]


def _states_timing(text: str) -> bool:
    t = " ".join(text.split()).casefold()
    if _SELF.search(t):
        return True
    if any(_HAS_CONTENT.search(_after(m, t)) for m in _TIMING.finditer(t)):
        return True
    if not _NOT_DELIVERY_DUE.search(t) and any(_HAS_CONTENT.search(_after(m, t)) for m in _DUE.finditer(t)):
        return True
    for m in _DELIVERY.finditer(t):
        rest = _after(m, t)
        if not _HAS_CONTENT.search(rest):
            continue
        if not _PLACE_ONLY.match(rest) or _WHEN.search(rest):
            return True
    return False


def cue_units(doc: ParsedDocument) -> list[list[Segment]]:
    """The units a cue is read in: a printed line (all columns of a PDF line), a spreadsheet cell with its column's
    header, or one line of text. A label alone ("Requested Date" over blank cells) has nothing after it."""
    if doc.kind == "pdf":
        lines: dict[str, list[Segment]] = {}
        for s in doc.segments:
            m = _PDF_LINE.match(s.id)
            lines.setdefault(m["line"] if m else s.id, []).append(s)
        return list(lines.values())
    if doc.kind == "xlsx":
        by_id = {s.id: s for s in doc.segments}
        out = []
        for s in doc.segments:
            m = _XLSX_CELL.match(s.id)
            header = by_id.get(f"{m['sheet']}{m['col']}1") if m and m["row"] != "1" else None
            out.append([header, s] if header is not None else [s])
        return out
    return [[s] for s in doc.segments
            if not (doc.kind == "eml" and ".h." in s.id)
            and not _MESSAGE_HEADER.match(s.text) and not _ATTRIBUTION.match(s.text)]


def delivery_cues(doc: ParsedDocument) -> dict:
    """{"version", "cues": [{"evidence": [{"segment", "quote"}]}]}: every unit of the document stating delivery
    timing, in document order. An empty list means the scan ran and found none."""
    cues = []
    for group in cue_units(doc):
        if _states_timing(": ".join(s.text for s in group)):
            cues.append({"evidence": [{"segment": s.id, "quote": s.text} for s in group]})
    return {"version": CUE_VERSION, "cues": cues}
