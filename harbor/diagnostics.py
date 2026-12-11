"""Diagnostics carry identifiers, never values (RC1-775, ADR 0032).

A log-record factory, installed once when harbor.db is imported, rewrites every record at creation: before any
handler, formatter, filter or propagation sees it, so it holds for every logger, every handler and every thread.

- Exceptions: `exc_info` is replaced by a value-free rendering: the class names of the exception and its chain,
  Postgres SQLSTATE and constraint, and the frames (file:line function). The exception messages are never rendered,
  so Postgres's DETAIL ("Key (...)=(...)", "Failing row contains (...)") and any message quoting a value cannot reach
  a log. The structured parts are kept on the record (`error_type`, `error_sqlstate`, `error_constraint`,
  `error_frames`) for a structured log handler.
- Libraries that log payloads below WARNING (the model SDK logs the prompt, botocore the uploaded original): those
  records keep their logger name and level, but the message is withheld. Chosen by logger, not by content.

Harbor's own log calls pass ids, codes and counts; the factory does not inspect their arguments. The AT-35 suite
(tests/integration/telemetry) holds both.
"""

import logging
import re
import sys
import threading
import traceback

import psycopg

WITHHELD = "third-party diagnostic withheld"
PAYLOAD_LOGGERS = ("anthropic", "botocore", "boto3", "s3transfer", "urllib3", "httpcore")
_MAX_FRAMES = 30
_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,39}$")
_installed = threading.Lock()


def field_path(loc, error_type: str | None = None) -> list:
    """A validation error location (pydantic `loc`) with only field names and indexes. The key of an unexpected-key
    error, and any part that is not a lower-case field name, came from the input itself, so it is shown as <key>."""
    parts = [p if isinstance(p, int) or (isinstance(p, str) and _NAME.match(p)) else "<key>" for p in loc]
    if error_type == "extra_forbidden" and parts:
        parts[-1] = "<key>"
    return parts


def _payload_logger(name: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in PAYLOAD_LOGGERS)


def describe(exc: BaseException) -> dict:
    """The value-free parts of an exception: type, SQLSTATE and constraint (Postgres), frames, and the chain's types."""
    out = {"type": f"{type(exc).__module__}.{type(exc).__qualname__}", "sqlstate": None, "constraint": None}
    if isinstance(exc, psycopg.Error):
        out["sqlstate"] = exc.sqlstate
        out["constraint"] = exc.diag.constraint_name
    frames = traceback.extract_tb(exc.__traceback__)[-_MAX_FRAMES:]
    out["frames"] = [f"{f.filename}:{f.lineno} {f.name}" for f in frames]
    chain, seen, link = [], {id(exc)}, exc.__cause__ or exc.__context__
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        chain.append(f"{type(link).__module__}.{type(link).__qualname__}")
        link = link.__cause__ or link.__context__
    out["chain"] = chain
    return out


def render(parts: dict) -> str:
    head = parts["type"]
    if parts["sqlstate"]:
        head += f" sqlstate={parts['sqlstate']}"
    if parts["constraint"]:
        head += f" constraint={parts['constraint']}"
    lines = ["Traceback (exception messages withheld):", *(f"  {f}" for f in parts["frames"]), head]
    lines += [f"  from {t}" for t in parts["chain"]]
    return "\n".join(lines)


def scrub(record: logging.LogRecord) -> logging.LogRecord:
    exc = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
    if exc is not None:
        parts = describe(exc)
        record.error_type, record.error_sqlstate = parts["type"], parts["sqlstate"]
        record.error_constraint, record.error_frames = parts["constraint"], parts["frames"]
        record.exc_info, record.exc_text = None, render(parts)
    if record.levelno < logging.WARNING and _payload_logger(record.name):
        record.msg, record.args = WITHHELD, None
    return record


def _wrap(previous):
    def factory(*args, **kwargs):
        return scrub(previous(*args, **kwargs))
    factory.harbor_diagnostics = True
    factory.previous = previous
    return factory


def install() -> None:
    """Idempotent: wraps the current record factory once."""
    with _installed:
        current = logging.getLogRecordFactory()
        if not getattr(current, "harbor_diagnostics", False):
            logging.setLogRecordFactory(_wrap(current))


def install_excepthooks(log: logging.Logger) -> None:
    """For a long-running process (the worker): an uncaught exception is logged through the factory, not printed with
    its message by the interpreter. The process still exits as before."""
    def hook(exc_type, exc, tb):
        log.critical("uncaught exception; exiting", exc_info=(exc_type, exc, tb))

    def thread_hook(args):
        if args.exc_value is not None:
            log.critical("uncaught exception in thread %s", args.thread.name if args.thread else "?",
                         exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = hook
    threading.excepthook = thread_hook
