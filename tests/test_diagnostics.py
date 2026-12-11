"""The diagnostics record factory (RC1-775, ADR 0032): exceptions are rendered without their messages, payload loggers
below WARNING are withheld, field paths never carry an input key, and an uncaught exception is logged the same way."""

import logging
import sys
import threading

import psycopg
import pytest

from harbor import diagnostics

SECRET = "ZQXDIAGNOSTICSECRET0001"


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    def text(self) -> str:
        fmt = logging.Formatter("%(name)s %(message)s")
        return "\n".join(fmt.format(r) + repr(vars(r)) for r in self.records)


@pytest.fixture
def capture():
    diagnostics.install()
    root = logging.getLogger()
    saved = root.level
    c = Capture()
    root.addHandler(c)
    root.setLevel(logging.DEBUG)
    yield c
    root.removeHandler(c)
    root.setLevel(saved)


def _raise_chain():
    try:
        raise KeyError(SECRET)
    except KeyError as inner:
        raise ValueError(f"bad value {SECRET}") from inner


def test_an_exception_is_rendered_by_type_and_frame_never_by_message(capture):
    try:
        _raise_chain()
    except ValueError:
        logging.getLogger("harbor.test").exception("failed")
    [record] = capture.records
    assert record.exc_info is None and record.error_type == "builtins.ValueError"
    assert "builtins.KeyError" in record.exc_text and "_raise_chain" in record.exc_text
    assert SECRET not in capture.text()


def test_a_postgres_error_keeps_its_sqlstate_and_constraint_not_its_detail(capture):
    exc = psycopg.errors.UniqueViolation(f'duplicate key\nDETAIL:  Key (po)=({SECRET}) already exists.')
    logging.getLogger("harbor.test").error("write failed", exc_info=exc)
    assert SECRET not in capture.text() and "psycopg.errors.UniqueViolation" in capture.text()


@pytest.mark.parametrize("name", ["anthropic._base_client", "botocore.endpoint", "boto3.resources", "httpcore.http11"])
def test_payload_loggers_are_withheld_below_warning(capture, name):
    logging.getLogger(name).debug("Request options: %s", {"messages": [SECRET]})
    logging.getLogger(name).info("body %s", SECRET)
    assert SECRET not in capture.text()
    assert {r.name for r in capture.records} == {name} and {r.getMessage() for r in capture.records} == {
        diagnostics.WITHHELD}


def test_other_loggers_and_payload_warnings_keep_their_messages(capture):
    logging.getLogger("harbor.worker").info("case %s held", "c-1")
    logging.getLogger("anthropic").warning("retrying")
    assert [r.getMessage() for r in capture.records] == ["case c-1 held", "retrying"]


def test_install_is_idempotent():
    diagnostics.install()
    first = logging.getLogRecordFactory()
    diagnostics.install()
    assert logging.getLogRecordFactory() is first and first.harbor_diagnostics


def test_field_paths_keep_names_and_indexes_only():
    assert diagnostics.field_path(("body", "corrections", 0, "value")) == ["body", "corrections", 0, "value"]
    assert diagnostics.field_path(("body", SECRET)) == ["body", "<key>"]
    assert diagnostics.field_path(("body", "lowercase_key"), "extra_forbidden") == ["body", "<key>"]


def test_an_uncaught_exception_is_logged_without_its_message(capture, monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    diagnostics.install_excepthooks(logging.getLogger("harbor.worker"))
    try:
        _raise_chain()
    except ValueError:
        sys.excepthook(*sys.exc_info())
    t = threading.Thread(target=_raise_chain, name="worker-thread")
    t.start()
    t.join()
    assert [r.levelname for r in capture.records] == ["CRITICAL", "CRITICAL"]
    assert SECRET not in capture.text() and "builtins.ValueError" in capture.text()
