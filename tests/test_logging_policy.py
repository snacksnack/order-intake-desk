"""Presigning never logs the credential (RC1-762, ADR 0025): with every logger at DEBUG, no record carries a URL's
signature, session token or signed query. Dummy credentials; the endpoint is never contacted (signing is local)."""

import logging
import threading
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest

from harbor import logging_policy
from harbor.settings import Settings
from harbor.storage import ObjectStore

TOKEN = "IQoJb3JpZ2luX2VjEDummySessionToken0123456789"


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []
        self._lock = threading.Lock()

    def emit(self, record):
        text = self.format(record)
        with self._lock:
            self.lines.append(f"{record.name} {text}")


@pytest.fixture
def debug_everywhere(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIADUMMYKEYID000000")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "dummy-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", TOKEN)
    # boto3's default session caches the credentials it resolved first; start a fresh one that reads these.
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    root, botocore = logging.getLogger(), logging.getLogger("botocore")
    saved = (root.level, botocore.level, list(botocore.handlers))
    capture = Capture()
    root.addHandler(capture)
    root.setLevel(logging.DEBUG)
    boto3.set_stream_logger("botocore", logging.DEBUG)     # the usual "turn on boto debugging" switch
    yield capture
    root.removeHandler(capture)
    root.setLevel(saved[0])
    botocore.setLevel(saved[1])
    botocore.handlers[:] = saved[2]


def store() -> ObjectStore:
    return ObjectStore(Settings(database_url="", s3_bucket="harbor-originals", s3_region="us-east-1",
                                s3_endpoint_url="http://127.0.0.1:1", auth_mode=""))


def secrets_of(url: str) -> list[str]:
    query = parse_qs(urlsplit(url).query)
    assert query["X-Amz-Security-Token"] == [TOKEN]
    return [query["X-Amz-Signature"][0], TOKEN, urlsplit(url).query]


def test_no_signature_or_session_token_reaches_any_log_at_debug(debug_everywhere):
    s = store()
    urls: list[str] = []
    lock = threading.Lock()

    def sign(n):
        url = s.presign_get(f"originals/sha256/ab/{n:064x}", "application/pdf", f"case-{n}.pdf").url
        with lock:
            urls.append(url)

    threads = [threading.Thread(target=sign, args=(n,)) for n in range(8)]   # the policy holds for every thread
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(urls) == 8
    assert debug_everywhere.lines, "DEBUG capture saw nothing: the test would prove nothing"
    logged = "\n".join(debug_everywhere.lines)
    for url in urls:
        for secret in secrets_of(url):
            assert secret not in logged
    assert "X-Amz-Signature" not in logged and "X-Amz-Security-Token" not in logged
    assert not any(line.startswith(logging_policy.SIGNING_LOGGER + " ") for line in debug_everywhere.lines)


def test_the_capture_does_see_the_leak_without_the_policy(debug_everywhere):
    """Control: the same capture finds the signature when the filter is absent, so the test above is not vacuous.
    The diagnostics record factory (ADR 0032) also withholds third-party DEBUG; both layers are lifted here."""
    auth = logging.getLogger(logging_policy.SIGNING_LOGGER)
    installed = [f for f in auth.filters if isinstance(f, logging_policy.SigningDiagnosticsFilter)]
    assert len(installed) == 1
    factory = logging.getLogRecordFactory()
    assert getattr(factory, "harbor_diagnostics", False)
    auth.removeFilter(installed[0])
    logging.setLogRecordFactory(factory.previous)
    try:
        url = store().presign_get("originals/sha256/ab/cd", "application/pdf", "x.pdf").url
    finally:
        logging.setLogRecordFactory(factory)
        logging_policy.install()
    logged = "\n".join(debug_everywhere.lines)
    assert parse_qs(urlsplit(url).query)["X-Amz-Signature"][0] in logged and TOKEN in logged
    assert len([f for f in auth.filters if isinstance(f, logging_policy.SigningDiagnosticsFilter)]) == 1


def test_install_is_idempotent_and_warnings_are_redacted(debug_everywhere):
    logging_policy.install()
    logging_policy.install()
    auth = logging.getLogger(logging_policy.SIGNING_LOGGER)
    assert len([f for f in auth.filters if isinstance(f, logging_policy.SigningDiagnosticsFilter)]) == 1
    sig = "f" * 64
    auth.warning("odd request %s", f"https://b/k?X-Amz-Signature={sig}&X-Amz-Security-Token={TOKEN}&x=1")
    auth.error("Signature:\n%s", sig)
    logged = "\n".join(debug_everywhere.lines)
    assert sig not in logged and TOKEN not in logged
    assert "X-Amz-Signature=[REDACTED]" in logged and "x=1" in logged
