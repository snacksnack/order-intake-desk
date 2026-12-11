"""Signing material never reaches a log (RC1-762, ADR 0025).

botocore's signer (logger `botocore.auth`) logs at DEBUG the canonical request (with X-Amz-Credential and, for
temporary credentials, X-Amz-Security-Token), the string to sign and the exact signature. For a presigned URL those
values are the bearer credential: they let anyone rebuild the URL. Measured 2026-12-10: no other botocore logger
carries them during presigning.

The policy is a filter on that logger, installed once when harbor.storage is imported and never toggled around a
call, so it holds for every thread at once. A logger's filters run in Logger.handle before the record reaches any
handler or propagates, so it also holds when someone turns on DEBUG for botocore (boto3.set_stream_logger) or for the
root logger. Records below WARNING from `botocore.auth` are dropped (they are all signing diagnostics); anything at
WARNING or above keeps its message with signing values redacted.

Limit: logging.config.dictConfig that configures `botocore.auth` itself replaces its filters. Harbor does not do
that; tests/test_logging_policy.py pins the policy.
"""

import logging
import re

SIGNING_LOGGER = "botocore.auth"
REDACTED = "[REDACTED]"
_SECRET_PARAMS = re.compile(r"(X-Amz-(?:Signature|Security-Token|Credential)=)[^&\s]+", re.IGNORECASE)
_SIGNATURE_LINE = re.compile(r"(Signature[:=]\s*)[0-9a-f]{64}", re.IGNORECASE)


def redact(text: str) -> str:
    return _SIGNATURE_LINE.sub(rf"\1{REDACTED}", _SECRET_PARAMS.sub(rf"\1{REDACTED}", text))


class SigningDiagnosticsFilter(logging.Filter):
    """Drop botocore's signing diagnostics; redact signing values from anything it logs at WARNING or above."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING:
            return False
        record.msg, record.args = redact(record.getMessage()), None
        return True


def install() -> None:
    """Idempotent. Called at import of harbor.storage, before any client can sign."""
    logger = logging.getLogger(SIGNING_LOGGER)
    if not any(isinstance(f, SigningDiagnosticsFilter) for f in logger.filters):
        logger.addFilter(SigningDiagnosticsFilter())
