"""Original artifacts in S3, keyed by our own SHA-256.

- The key is the content hash, so a key never holds two different bodies.
- Writes are create-only (If-None-Match: *) and carry a SHA-256 checksum the store verifies, so an existing
  original is never overwritten and a corrupted upload is refused.
- Postgres stores object keys, never URLs. Reviewers get presigned GET URLs with a 120 s signed lifetime
  (RC1-762, ADR 0025), minted only after harbor.originals has checked scope and membership.
- A key is derived from the content, so it is guessable for content someone already has. Privacy rests on the bucket
  being private and on authorization before signing, never on key secrecy.
"""

import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from harbor import diagnostics, logging_policy
from harbor.settings import Settings

# Before any client exists: botocore's signer must never log a presigned URL's credential (ADR 0025), and botocore's
# request logging never carries an original's bytes (ADR 0032).
logging_policy.install()
diagnostics.install()

LINK_SECONDS = 120   # the signed lifetime of a presigned GET (ADR 0025); see SignedLink for what it does not promise

# The extension of a download name, by the stored media type (parameters such as charset ignored).
_EXTENSIONS = {"application/pdf": "pdf", "text/plain": "txt", "message/rfc822": "eml",
               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx"}


def object_key(sha256: str) -> str:
    return f"originals/sha256/{sha256[:2]}/{sha256}"


def download_name(case_id: str, position: int, media_type: str) -> str:
    """A server-made filename: the uploaded name is untrusted text and never goes into a response header."""
    ext = _EXTENSIONS.get(media_type.split(";")[0].strip().lower(), "bin")
    return f"case-{str(case_id)[:8]}-{position}.{ext}"


@dataclass(frozen=True)
class SignedLink:
    """A presigned GET. `signed_at` is the X-Amz-Date in the signature (our clock); `expires_at` is signed_at plus
    LINK_SECONDS. The store judges both against its own clock, so if ours runs fast the store accepts the URL until
    its own clock reaches expires_at: the 120 s is the signed lifetime, and it bounds availability only while the
    clocks agree (ADR 0025)."""
    url: str
    signed_at: datetime
    expires_at: datetime


READY_TIMEOUT_S = 2.0   # each readiness probe call is bounded: this connect/read timeout, no retries (RC1-863)


class ObjectStore:
    def __init__(self, settings: Settings, client=None):
        self.bucket = settings.s3_bucket
        self.client = client or boto3.client(
            "s3", region_name=settings.s3_region, endpoint_url=settings.s3_endpoint_url,
            config=Config(signature_version="s3v4", retries={"max_attempts": 3, "mode": "standard"}))
        # Readiness never shares the data client: with the data client's defaults (60 s timeouts, 3 retries)
        # an unreachable store would stall every /readyz for minutes instead of failing it promptly.
        self._ready_client = client or boto3.client(
            "s3", region_name=settings.s3_region, endpoint_url=settings.s3_endpoint_url,
            config=Config(signature_version="s3v4", connect_timeout=READY_TIMEOUT_S,
                          read_timeout=READY_TIMEOUT_S, retries={"max_attempts": 0}))
        # Signing is for the address the BROWSER will request (RC1-865): v4 signatures cover the Host header, so
        # a URL must be signed for the exact external host/port and never rewritten afterward. With no public
        # endpoint the browser uses the data endpoint and nothing changes. Signing is local: this client never
        # sends a request, and data operations never use it. Path-style keeps the signed host exactly the
        # configured one (virtual-hosted style would move the bucket into the hostname).
        if settings.s3_public_endpoint_url and client is None:
            self._signing_client = boto3.client(
                "s3", region_name=settings.s3_region, endpoint_url=settings.s3_public_endpoint_url,
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"}))
        else:
            self._signing_client = self.client

    def put_original(self, data: bytes, sha256: str, media_type: str) -> str:
        """Store the bytes under their hash. Idempotent: an existing object with the same hash is kept."""
        key = object_key(sha256)
        checksum = base64.b64encode(bytes.fromhex(sha256)).decode()
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=media_type,
                                   ChecksumSHA256=checksum, IfNoneMatch="*")
        except ClientError as exc:
            if exc.response["Error"]["Code"] not in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise
            head = self.client.head_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
            if head.get("ChecksumSHA256") != checksum or head["ContentLength"] != len(data):
                raise RuntimeError(f"object {key} exists with different content") from exc
        return key

    def presign_get(self, key: str, media_type: str, filename: str) -> SignedLink:
        """Sign a GET locally (no call to the store). The signature covers the key and both response overrides, so
        the stored content type and an attachment disposition are forced; changing either breaks the signature."""
        url = self._signing_client.generate_presigned_url(
            "get_object", ExpiresIn=LINK_SECONDS,
            Params={"Bucket": self.bucket, "Key": key, "ResponseContentType": media_type,
                    "ResponseContentDisposition": f'attachment; filename="{filename}"'})
        stamp = parse_qs(urlsplit(url).query)["X-Amz-Date"][0]
        signed_at = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        return SignedLink(url, signed_at, signed_at + timedelta(seconds=LINK_SECONDS))

    def link_origin(self) -> str:
        """The origin a presigned GET points at (RC1-760): the screen's CSP allows fetches to it and nothing else.
        Computed by signing a dummy key locally, so it is exact for a local endpoint and for AWS addressing alike."""
        parts = urlsplit(self._signing_client.generate_presigned_url(
            "get_object", ExpiresIn=1, Params={"Bucket": self.bucket, "Key": "csp-probe"}))
        return f"{parts.scheme}://{parts.netloc}"

    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def ready(self) -> bool:
        """Bounded and silent: a transport failure (not a ClientError) must become False, never an exception,
        so a readiness response carries no endpoint or credential detail (RC1-863, ADR 0032)."""
        try:
            self._ready_client.head_bucket(Bucket=self.bucket)
            return True
        except (BotoCoreError, ClientError):
            return False
