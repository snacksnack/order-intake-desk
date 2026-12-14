"""Check presigned original links against a real S3 bucket (ADR 0025, RC1-757). Operator only, by hand.

    HARBOR_S3_BUCKET=... HARBOR_PUBLIC_ORIGIN=https://... uv run python scripts/check_s3_links.py

Signs with Harbor's ObjectStore. Writes one throwaway object under checks/rc1-757/ and deletes it at the end, so it
needs operator credentials (the app's key cannot delete). Checks: a fresh link serves the bytes with the forced type
and attachment; unsigned, expired, HEAD and tampered (key, type, disposition) requests are refused; a ranged GET from
the public origin gets 206 with the CORS grant, and another origin gets none. Also measures the store's tolerance for
a signature dated ahead of its clock (+600 s, +3600 s). Exit 0 only if every check passes.
"""

import hashlib
import os
import secrets
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import botocore.auth
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from harbor.storage import ObjectStore  # noqa: E402

BUCKET = os.environ["HARBOR_S3_BUCKET"]
ORIGIN = os.environ["HARBOR_PUBLIC_ORIGIN"]
OTHER_ORIGIN = "https://other.example"
NAME = "case-00000000-1.pdf"
results: list[bool] = []


def check(name: str, ok: bool, detail: object) -> None:
    results.append(ok)
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")


def error(r: httpx.Response) -> str:
    text = r.text
    code = text.split("<Code>")[1].split("</Code>")[0] if "<Code>" in text else ""
    message = text.split("<Message>")[1].split("</Message>")[0] if "<Message>" in text else ""
    return f"{r.status_code} {code} {message}".strip()


def with_query(url: str, **changes: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(query=urlencode({**dict(parse_qsl(parts.query)), **changes})))


def run(store: ObjectStore, key: str, body: bytes) -> None:
    link = store.presign_get(key, "application/pdf", NAME)
    r = httpx.get(link.url)
    check("fresh link serves the original", r.status_code == 200 and r.content == body, r.status_code)
    check("forced content type", r.headers.get("content-type") == "application/pdf", r.headers.get("content-type"))
    disposition = r.headers.get("content-disposition")
    check("forced attachment disposition", disposition == f'attachment; filename="{NAME}"', disposition)
    check("signed lifetime 120 s", link.expires_at - link.signed_at == timedelta(seconds=120),
          link.expires_at - link.signed_at)

    r = httpx.get(f"https://{BUCKET}.s3.amazonaws.com/{key}")
    check("unsigned GET refused", r.status_code == 403, error(r))

    short = store.client.generate_presigned_url("get_object", ExpiresIn=1, Params={"Bucket": BUCKET, "Key": key})
    time.sleep(3)
    r = httpx.get(short)
    check("expired link refused", r.status_code == 403 and "expired" in r.text, error(r))

    parts = urlsplit(link.url)
    swapped = key[:-1] + ("0" if key[-1] != "0" else "1")
    r = httpx.get(urlunsplit(parts._replace(path=parts.path.replace(key, swapped))))
    check("tampered key refused", r.status_code == 403, error(r))
    r = httpx.get(with_query(link.url, **{"response-content-type": "text/html"}))
    check("tampered content type refused", r.status_code == 403, error(r))
    r = httpx.get(with_query(link.url, **{"response-content-disposition": "inline"}))
    check("tampered disposition refused", r.status_code == 403, error(r))
    r = httpx.head(link.url)
    check("HEAD on a GET-signed link refused", r.status_code == 403, r.status_code)

    preflight = {"Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "range"}
    r = httpx.options(link.url, headers={"Origin": ORIGIN, **preflight})
    allow = r.headers.get("access-control-allow-origin")
    check("preflight from the public origin allowed", r.status_code == 200 and allow == ORIGIN,
          f"{r.status_code} {allow}")
    r = httpx.get(link.url, headers={"Origin": ORIGIN, "Range": "bytes=0-1023"})
    allow = r.headers.get("access-control-allow-origin")
    check("ranged GET from the public origin", r.status_code == 206 and len(r.content) == 1024 and allow == ORIGIN,
          f"{r.status_code} {r.headers.get('content-range')} allow={allow} "
          f"expose={r.headers.get('access-control-expose-headers')}")
    r = httpx.options(link.url, headers={"Origin": OTHER_ORIGIN, **preflight})
    check("preflight from another origin refused",
          r.status_code == 403 and "access-control-allow-origin" not in r.headers, r.status_code)
    r = httpx.get(link.url, headers={"Origin": OTHER_ORIGIN, "Range": "bytes=0-1023"})
    check("GET from another origin gets no CORS grant", "access-control-allow-origin" not in r.headers, r.status_code)

    for ahead in (600, 3600):
        shifted = datetime.now(UTC) + timedelta(seconds=ahead)
        clock = mock.Mock(wraps=datetime)
        clock.utcnow.return_value = shifted.replace(tzinfo=None)
        clock.now.return_value = shifted
        with mock.patch.object(botocore.auth.datetime, "datetime", clock):
            future = store.client.generate_presigned_url("get_object", ExpiresIn=120,
                                                         Params={"Bucket": BUCKET, "Key": key})
        stamp = dict(parse_qsl(urlsplit(future).query))["X-Amz-Date"]
        r = httpx.get(future)
        print(f"MEASURE  signature dated +{ahead} s ({stamp}): {'200 accepted' if r.status_code == 200 else error(r)}")


def main() -> int:
    settings = SimpleNamespace(s3_bucket=BUCKET, s3_region=os.environ.get("HARBOR_S3_REGION", "us-east-1"),
                               s3_endpoint_url=None)
    store = ObjectStore(settings)
    body = b"%PDF-1.4 synthetic check object " + secrets.token_bytes(64000)
    key = f"checks/rc1-757/{hashlib.sha256(body).hexdigest()}"
    store.client.put_object(Bucket=BUCKET, Key=key, Body=body, ContentType="application/pdf")
    try:
        run(store, key, body)
    finally:
        store.client.delete_object(Bucket=BUCKET, Key=key)
        print(f"deleted {key}")
    print(f"{sum(results)}/{len(results)} passed at {datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} against {BUCKET}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
