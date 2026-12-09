"""Original artifacts in S3, keyed by our own SHA-256.

- The key is the content hash, so a key never holds two different bodies.
- Writes are create-only (If-None-Match: *) and carry a SHA-256 checksum the store verifies, so an existing
  original is never overwritten and a corrupted upload is refused.
- Postgres stores object keys, never URLs. Reviewers get short-lived presigned URLs (RC1-746).
"""

import base64

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from harbor.settings import Settings


def object_key(sha256: str) -> str:
    return f"originals/sha256/{sha256[:2]}/{sha256}"


class ObjectStore:
    def __init__(self, settings: Settings, client=None):
        self.bucket = settings.s3_bucket
        self.client = client or boto3.client(
            "s3", region_name=settings.s3_region, endpoint_url=settings.s3_endpoint_url,
            config=Config(retries={"max_attempts": 3, "mode": "standard"}))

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

    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def ready(self) -> bool:
        try:
            self.client.head_bucket(Bucket=self.bucket)
            return True
        except ClientError:
            return False
