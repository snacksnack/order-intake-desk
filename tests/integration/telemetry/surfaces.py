"""The surfaces AT-35 checks (RC1-775, ADR 0032 section 6). Each is named, and is operational or authorized.

A surface collects `(where, text)` pairs; a probe asks every surface whether the canary appears. RC1-754 adds its
Datadog surfaces (spans, span tags, metric tags, logs) to the probe without changing a scenario or an assertion.
"""

import json
import logging
import threading
import traceback
from collections.abc import Iterable
from dataclasses import dataclass, field

import psycopg

from harbor.cost_telemetry import Config, flush
from tests.integration.telemetry.columns import AUTHORIZED

OPERATIONAL, AUTHORIZED_KIND = "operational", "authorized"
# The destination's own diagnostics: it legitimately holds the order (ADR 0032 section 3). Excluded by name.
DESTINATION_LOGGERS = ("sandbox_erp",)
_RECORD_FIELDS = set(vars(logging.LogRecord("x", 0, "", 0, "", None, None)))


@dataclass(frozen=True)
class Hit:
    surface: str
    kind: str
    where: str


class Surface:
    name: str
    kind: str = OPERATIONAL

    def collect(self) -> Iterable[tuple[str, str]]:
        raise NotImplementedError

    def find(self, canary: str) -> list[Hit]:
        needle = canary.casefold()
        return [Hit(self.name, self.kind, where) for where, text in self.collect() if needle in text.casefold()]


# --- logs -----------------------------------------------------------------------------------------------------------

class Capture(logging.Handler):
    """Every record, at DEBUG, from every logger: formatted message, exception text and every extra attribute."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[tuple[str, str, str]] = []
        self._lock = threading.Lock()

    def emit(self, record):
        if record.name.split(".")[0] in DESTINATION_LOGGERS:
            return
        extras = {k: v for k, v in vars(record).items() if k not in _RECORD_FIELDS}
        # What any handler would print: the exception as a formatter renders it, when the record still carries one.
        rendered = "".join(traceback.format_exception(*record.exc_info)) if record.exc_info else ""
        text = "\n".join([record.getMessage(), record.exc_text or "", rendered, repr(extras)])
        with self._lock:
            self.records.append((record.name, record.levelname, text))


class Logs(Surface):
    """Python logs, minus the loggers another surface names."""

    def __init__(self, capture: Capture, name: str, keep):
        self.capture, self.name, self.keep = capture, name, keep

    def collect(self):
        return [(f"{n} {lvl}", t) for n, lvl, t in list(self.capture.records) if self.keep(n, t)]


REQUEST_LOGGERS = ("uvicorn.access",)
ERROR_LOGGERS = ("uvicorn.error", "uvicorn")


def log_surfaces(capture: Capture) -> list[Surface]:
    return [
        Logs(capture, "request logs", lambda n, t: n in REQUEST_LOGGERS),
        Logs(capture, "server error logs", lambda n, t: n in ERROR_LOGGERS),
        Logs(capture, "alerts", lambda n, t: t.startswith("ALERT")),
        Logs(capture, "application logs",
             lambda n, t: n not in REQUEST_LOGGERS + ERROR_LOGGERS and not t.startswith("ALERT")),
    ]


@dataclass
class LogLevels:
    """Root and every existing logger at DEBUG and propagating, for one test; restored afterwards."""
    capture: Capture = field(default_factory=Capture)
    saved: list = field(default_factory=list)

    def __enter__(self):
        root = logging.getLogger()
        self.saved = [(root, root.level, root.propagate)]
        for lg in [logging.getLogger(n) for n in list(logging.root.manager.loggerDict)]:
            self.saved.append((lg, lg.level, lg.propagate))
            lg.setLevel(logging.DEBUG)
            lg.propagate = True
        root.setLevel(logging.DEBUG)
        root.addHandler(self.capture)
        return self.capture

    def __exit__(self, *exc):
        logging.getLogger().removeHandler(self.capture)
        for lg, level, propagate in self.saved:
            lg.setLevel(level)
            lg.propagate = propagate


# --- responses ------------------------------------------------------------------------------------------------------

class Responses:
    """Every answer the scenario's API client received, recorded by an httpx response hook."""

    def __init__(self):
        self.answers: list[tuple[str, int, str]] = []

    def hook(self, response):
        response.read()
        self.answers.append((f"{response.request.method} {response.request.url.path}", response.status_code,
                             response.text))


class ErrorBodies(Surface):
    """Error and exception response bodies. The one named authorized refusal (STALE_REVISION, ADR 0032 Q1) is its
    own surface."""
    name = "error response bodies"

    def __init__(self, responses: Responses):
        self.responses = responses

    def collect(self):
        return [(f"{w} {s}", t) for w, s, t in self.responses.answers if s >= 400 and not stale_revision(s, t)]


class StaleRevisionDiffs(Surface):
    name, kind = "409 STALE_REVISION diff", AUTHORIZED_KIND

    def __init__(self, responses: Responses):
        self.responses = responses

    def collect(self):
        return [(f"{w} {s}", t) for w, s, t in self.responses.answers if stale_revision(s, t)]


class CaseResponses(Surface):
    """Successful answers: the case views, evidence, sources, approval preview and new revisions. All need auth."""
    name, kind = "case responses", AUTHORIZED_KIND

    def __init__(self, responses: Responses):
        self.responses = responses

    def collect(self):
        return [(f"{w} {s}", t) for w, s, t in self.responses.answers if s < 400]


def stale_revision(status: int, text: str) -> bool:
    return status == 409 and '"STALE_REVISION"' in text


# --- the database ---------------------------------------------------------------------------------------------------

TEXT_COLUMNS = ("SELECT c.table_name, c.column_name FROM information_schema.columns c "
                "JOIN information_schema.tables t USING (table_schema, table_name) "
                "WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE' AND (c.data_type IN "
                "('text', 'jsonb', 'json', 'character varying', 'character') OR c.udt_name IN ('_text', '_varchar')) "
                "ORDER BY 1, 2")


def text_columns(database_url: str) -> list[str]:
    with psycopg.connect(database_url) as conn:
        return [f"{t}.{c}" for t, c in conn.execute(TEXT_COLUMNS).fetchall()]


class Columns(Surface):
    """Rows of named columns that hold the canary, as `table.column ctid`."""

    def __init__(self, database_url: str, name: str, kind: str, columns):
        self.database_url, self.name, self.kind, self.columns = database_url, name, kind, columns

    def find(self, canary: str) -> list[Hit]:
        hits = []
        with psycopg.connect(self.database_url) as conn:
            for col in self.columns(self.database_url):
                table, column = col.split(".")
                rows = conn.execute(f'SELECT ctid::text FROM "{table}" WHERE "{column}"::text ILIKE %s',
                                    (f"%{canary}%",)).fetchall()
                hits += [Hit(self.name, self.kind, f"{col} {r[0]}") for r in rows]
        return hits


JOB_COLUMNS = ("jobs.hold_reason", "extraction_results.hold_reason", "submission_resumes.hold_reason",
               "submission_attempt_outcomes.detail", "submission_attempt_outcomes.classification",
               "submission_attempt_outcomes.retry_after_problem", "submission_lookup_outcomes.detail",
               "submission_lookup_outcomes.classification", "dataset_fence_holds.disposition",
               "dispatch_pause_holds.disposition")


def database_surfaces(database_url: str) -> list[Surface]:
    return [
        Columns(database_url, "job and hold columns", OPERATIONAL, lambda url: JOB_COLUMNS),
        Columns(database_url, "model_calls rows", OPERATIONAL,
                lambda url: [c for c in text_columns(url) if c.startswith("model_calls.")]),
        Columns(database_url, "whole-database sweep", OPERATIONAL,
                lambda url: [c for c in text_columns(url) if c not in AUTHORIZED]),
        Columns(database_url, "stored evidence", AUTHORIZED_KIND,
                lambda url: [c for c in text_columns(url) if c in AUTHORIZED]),
    ]


# --- Datadog (RC1-754, ADR 0033 section 8) --------------------------------------------------------------------------

class DatadogCapture:
    """A Writer: everything the cost sender would hand to Datadog. Collecting flushes every emission not yet sent
    through it, so whatever the scenario's cases recorded is captured exactly as it would leave."""

    def __init__(self, database_url: str):
        self.database_url = database_url
        self.sent: list[tuple[str, dict]] = []

    def send(self, kind: str, body: dict) -> None:
        self.sent.append((kind, body))

    def payloads(self, *kinds: str) -> list[dict]:
        flush(self.database_url, self, Config(env="test", version="telemetry-canary"))
        return [b for k, b in self.sent if k in kinds]


class DatadogSurface(Surface):
    def __init__(self, capture: DatadogCapture):
        self.capture = capture


class DatadogSpans(DatadogSurface):
    """Each span as sent, minus its tags: name, ids, meta (no input or output is allowed there) and metrics."""
    name = "Datadog spans"

    def collect(self):
        return [(f"span {s['name']} {s['span_id']}", json.dumps({k: v for k, v in s.items() if k != "tags"}))
                for b in self.capture.payloads("spans") for s in b["data"]["attributes"]["spans"]]


class DatadogSpanTags(DatadogSurface):
    name = "Datadog span tags"

    def collect(self):
        out = []
        for b in self.capture.payloads("spans"):
            attrs = b["data"]["attributes"]
            out.append(("trace tags", json.dumps(attrs["tags"])))
            out += [(f"span tags {s['span_id']}", json.dumps(s["tags"])) for s in attrs["spans"]]
        return out


class DatadogMetricTags(DatadogSurface):
    """Metric names, tag keys and values, and the points, as serialized for the metrics intakes."""
    name = "Datadog metric tags"

    def collect(self):
        return [(f"metric {series['metric']}", json.dumps(series))
                for b in self.capture.payloads("distribution", "series") for series in b["series"]]


class DatadogLogs(DatadogSurface):
    """Nothing ships logs to Datadog today (ADR 0033 section 8): this is checked the day a log path appears."""
    name = "Datadog logs"

    def collect(self):
        return [("log", json.dumps(b)) for b in self.capture.payloads("logs")]


def datadog_surfaces(database_url: str) -> list[Surface]:
    capture = DatadogCapture(database_url)
    return [DatadogSpans(capture), DatadogSpanTags(capture), DatadogMetricTags(capture), DatadogLogs(capture)]


# --- the probe ------------------------------------------------------------------------------------------------------

@dataclass
class Probe:
    surfaces: list[Surface]

    def hits(self, canary: str) -> list[Hit]:
        return [h for s in self.surfaces for h in s.find(canary)]

    def assert_clean(self, canary: str) -> list[Hit]:
        """The canary is on no operational surface. Returns the authorized hits."""
        hits = self.hits(canary)
        leaks = [h for h in hits if h.kind == OPERATIONAL]
        assert not leaks, "source content on operational surfaces:\n" + "\n".join(
            f"  {h.surface}: {h.where}" for h in leaks)
        return [h for h in hits if h.kind == AUTHORIZED_KIND]
