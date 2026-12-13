"""Requested dates (RC1-801, RC1-802, ADR 0036): reading a stated date, and finding delivery timing in a document.

- `read_requested_date` turns the text extraction copied (as written) into a calendar date, or refuses it. It accepts
  only a value that is wholly a date: ISO, "January 17, 2027", "Jan. 17 2027", "17 January 2027", ordinals in digits
  or words ("June first, 2027", "the fourteenth of January, 2027": RC1-811, ADR 0043), and any of these after a
  weekday that agrees with the date. Numeric forms other than ISO, dates without a year, two-digit years, spelled
  cardinals, relative dates, ranges, times and surrounding wording are refused: a person reads them.
- `delivery_cues` finds the segments of a parsed document that state delivery timing, so a `missing` requested date
  can be told apart from a document that states none. It reads only the parse, never the model's output, and is
  versioned (`CUE_VERSION`). The result is stored with the extraction and carried in every revision's payload.
  `date-cues-2` (ADR 0043) adds timing stated without a delivery word, in two tiers: strong wording is a cue on its
  own; weak wording ("tomorrow", "that week") only beside a delivery or arrival word.
- `note_timing` reads the quoted fragments of the model's own note on a `missing` date with the same reader: the
  validator's backstop (`validate-1.7`).
"""

import re
from dataclasses import dataclass
from datetime import date

from harbor.parsing import ParsedDocument, Segment

CUE_VERSION = "date-cues-2"

_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3, "april": 4, "apr": 4, "may": 5,
    "june": 6, "jun": 6, "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_WEEKDAYS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2, "thursday": 3, "thu": 3,
    "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6,
}
_ORDINAL_UNITS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
                  "eighth": 8, "ninth": 9}
_ORDINAL_WORDS = {**_ORDINAL_UNITS, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14,
                  "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18, "nineteenth": 19,
                  "twentieth": 20, "thirtieth": 30,
                  **{f"twenty {w}": 20 + n for w, n in _ORDINAL_UNITS.items()}, "thirty first": 31}
_MONTH = r"(?P<month>[a-z]+)\.?"
_DAY = r"(?P<day>\d{1,2})(?P<suffix>st|nd|rd|th)?"
_DAYWORD = r"(?P<dayword>(?:twenty|thirty)?\s?[a-z]+)"
_YEAR = r"(?P<year>\d{4})"
_WEEKDAY = r"(?:(?P<weekday>" + "|".join(sorted(_WEEKDAYS, key=len, reverse=True)) + r")\.?,?\s+)?"
_THE = r"(?P<the>the\s+)?"
_OF = r"(?P<of>of\s+)?"
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")
_COMPOUND = re.compile(r"\b(twenty|thirty)-(?=[a-z])")
_WRITTEN = (
    re.compile(rf"{_WEEKDAY}{_MONTH}\s+{_DAY},?\s+{_YEAR}"),                     # [Friday,] January 15[th][,] 2027
    re.compile(rf"{_WEEKDAY}{_THE}{_DAY}\s+{_OF}{_MONTH},?\s+{_YEAR}"),          # [the] 15th [of] January[,] 2027
    re.compile(rf"{_WEEKDAY}{_MONTH}\s+{_DAYWORD},?\s+{_YEAR}"),                 # June first[,] 2027
    re.compile(rf"{_WEEKDAY}{_THE}{_DAYWORD}\s+{_OF}{_MONTH},?\s+{_YEAR}"),      # [the] fourteenth [of] January 2027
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


def _day(m: re.Match) -> int | None:
    """The day a match names: digits with an agreeing suffix, or a spelled ordinal. "the" and "of" need an ordinal
    ("the 14 of January" is not a form anyone writes). None when the words are not an ordinal day."""
    groups = m.groupdict()
    if groups.get("dayword") is not None:
        return _ORDINAL_WORDS.get(" ".join(groups["dayword"].split()))
    day = int(groups["day"])
    if (groups.get("the") or groups.get("of")) and groups["suffix"] is None:
        return None
    return day if _suffix_ok(day, groups["suffix"]) else -1


def read_requested_date(text: str | None) -> DateReading:
    value = " ".join((text or "").split())
    if _ISO.fullmatch(value):
        try:
            return DateReading(date.fromisoformat(value), "iso")
        except ValueError:
            return DateReading(None, refused="not a calendar date")
    folded = _COMPOUND.sub(r"\1 ", value.casefold())     # "twenty-first" reads as "twenty first"
    for pattern in _WRITTEN:
        m = pattern.fullmatch(folded)
        if m is None:
            continue
        month = _MONTHS.get(m["month"])
        weekday = m["weekday"]
        if month is None or (weekday is not None and weekday not in _WEEKDAYS):
            continue
        day = _day(m)
        if day is None:
            continue
        if day == -1:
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
# Timing terms that need stated content after them, in the same line. date-cues-2 adds the "target date" label and
# arrival phrasings ("get here", "get it to us", "show up").
_TIMING = re.compile(r"\b(?:needed\s+on|need\s+on|(?:needed|need)(?:\s+\S+){0,3}?\s+by|ship\s+by|no\s+later\s+than|"
                     r"requested\s+date|target\s+date|date\s+needed|arrive|arrival|"
                     r"get\s+(?:(?:it|them|this|these|those|everything|the\s+order)\s+)?(?:here|to\s+us)|shows?\s+up)\b")
_DUE = re.compile(r"\bdue\b")
_NOT_DELIVERY_DUE = re.compile(r"\b(payment|amount|balance|invoice|total|net)\s+(is\s+)?due\b"
                               r"|\bdue\s+(upon|on\s+receipt|in\s+\d+\s+days)")
# Delivery terms: content after them counts unless it only says where ("deliver to the Westside office", "deliver it
# there": date-cues-2 allows an object and there/here).
_DELIVERY = re.compile(r"\b(deliver|delivery|delivered)\b")
_OBJECT = r"(?:it|them|this|these|those|everything|all\s+of\s+it|all|the\s+order|our\s+order)"
_PLACE_ONLY = re.compile(rf"^[\s:,-]*(?:{_OBJECT}"
                         r"\s+)?(to|at|address|there|here)\b")
_WHEN = re.compile(r"\b(by|on|before|until|within|no\s+later\s+than)\b")

# date-cues-2 (ADR 0043): timing stated without a delivery word. Written from the rule, not from held-out text.
_MONTH_NAMES = r"(?:january|february|april|june|july|august|september|october|november|december)"
_WEEKDAY_NAMES = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
# "May" and "March" are also verbs: they count only next to a day number or a year.
_VERB_MONTHS = r"(?:(?:may|march)\s+(?:the\s+)?\d|\d{1,2}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:may|march)\b)"
_HOLIDAY = (r"(?:the\s+)?(?:holidays?|holiday\s+break|christmas|thanksgiving|new\s+year'?s?(?:\s+day)?|easter|"
            r"presidents'?\s+day|memorial\s+day|labou?r\s+day|independence\s+day|columbus\s+day|veterans'?\s+day|"
            r"(?:martin\s+luther\s+king(?:\s+jr\.?)?|mlk)\s+day|valentine'?s\s+day|july\s+4th|fourth\s+of\s+july)")
_STRONG = re.compile("|".join((
    r"\b(?:whenever|sometime|earliest\s+convenience|as\s+soon\s+as)\b",
    r"\bwithin\s+(?:\d+|a|one|two|three|four|five|six|seven|eight|nine|ten|a\s+couple\s+of|a\s+few)\s+"
    r"(?:business\s+|working\s+)?(?:days?|weeks?)\b",
    r"\bend\s+of\s+(?:the\s+|this\s+|next\s+)?(?:fiscal\s+)?(?:week|month|quarter|year)\b",
    r"\b(?:(?:first|second|third|fourth|last)\s+)?week\s+of\b",
    rf"\bnext\s+(?:week|month|{_WEEKDAY_NAMES})\b",
    rf"\b(?:early|mid|late)[\s-]+(?:{_MONTH_NAMES}|may|march)\b",   # "late May" is not the verb
    rf"\b(?:before|after|by|until)\s+{_HOLIDAY}(?![a-z])",   # not for/over: "closed for the holidays"
)))
_CALENDAR = re.compile(rf"\b(?:{_WEEKDAY_NAMES}|{_MONTH_NAMES})\b|{_VERB_MONTHS}")
_REQUEST = re.compile(r"\b(?:works|work\s+for|is\s+fine|would\s+be\s+great|ideally|please|if\s+possible|need|needs|"
                      r"needed|get\s+(?:it|them|this|these))\b")
# A deadline for something other than delivery ("may be returned within 30 days", "payable by the end of the month"),
# the same class as payment "due": with no delivery or arrival word in the unit, strong and calendar wording is not a
# cue there. Found by the RC1-811 replay on a PDF terms clause; written as the class, not the clause.
_OTHER_OBLIGATION = re.compile(r"\b(?:return|returns|returned|refunds?|payments?|payable|paid|pay|invoices?|invoiced|"
                               r"claims?|warranty|net\s+\d+|credit|cancel(?:led|lation)?)\b")
# Weak wording: timing only beside a delivery or arrival word. "send" and "ship" do not anchor ("Could you send:").
_WEAK = re.compile(r"\b(?:today|tomorrow|this\s+week|that\s+week|this\s+month|mornings?|afternoons?)\b")
_ANCHOR = re.compile(r"\b(?:deliver|delivery|delivered|arrive|arrival)\b|\bget\s+(?:\S+\s+)?(?:here|to\s+us)\b"
                     r"|\bshows?\s+up\b")
# Lines that carry a message's own header, not its content.
_MESSAGE_HEADER = re.compile(r"^(>\s*)*(from|sent|date|to|cc):", re.IGNORECASE)
_ATTRIBUTION = re.compile(r"^(>\s*)*on\s.+\swrote:\s*$", re.IGNORECASE)
_HAS_CONTENT = re.compile(r"[0-9a-z]")
_PDF_LINE = re.compile(r"^(?P<line>.+\.p\d+\.l\d+)\.c\d+$")
_XLSX_CELL = re.compile(r"^(?P<sheet>.+!)(?P<col>[A-Z]+)(?P<row>\d+)$")
# A fragment quoted in a model note: quote marks at word edges, so "Presidents' Day" and "we're" are not quotes.
_QUOTED = re.compile(r"(?:^|(?<=[\s(:]))['\"\u2018\u201c](.+?)['\"\u2019\u201d](?=[\s.,;:!?)]|$)")


def _after(m: re.Match, text: str) -> str:
    return text[m.end():]


def _states_timing(text: str) -> bool:
    t = " ".join(text.split()).casefold().replace("\u2019", "'")
    if _SELF.search(t):
        return True
    other_deadline = _OTHER_OBLIGATION.search(t) and not _ANCHOR.search(t)
    if not other_deadline and (_STRONG.search(t) or (_CALENDAR.search(t) and _REQUEST.search(t))):
        return True
    if _WEAK.search(t) and _ANCHOR.search(t):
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


def note_timing(note: str | None) -> str | None:
    """The first fragment the model quoted in its note that states timing, read as a cue would be; None otherwise.
    Only quoted text counts, so a note like "No delivery date is specified" never does."""
    for m in _QUOTED.finditer(note or ""):
        if _states_timing(m.group(1)):
            return m.group(1)
    return None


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
