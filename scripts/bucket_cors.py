"""Check or apply the originals bucket's CORS rules (RC1-762, ADR 0025). The rules live in config/bucket-cors.json.

    uv run python scripts/bucket_cors.py check  [--bucket B] [--origin O] [--endpoint-url URL]
    uv run python scripts/bucket_cors.py apply  [--bucket B] [--origin O] [--endpoint-url URL]
    uv run python scripts/bucket_cors.py render [--origin O]

Defaults come from HARBOR_S3_BUCKET, HARBOR_PUBLIC_ORIGIN and HARBOR_S3_ENDPOINT_URL.

- `check` reads the bucket's rules and compares them with the rendered file. It never writes. Exit 0 in sync, 1 on
  drift (including no rules at all, or extra rules) with both sides printed, 2 on a usage or access error.
- `apply` is for an operator, by hand: it prints the rules before, writes the rendered rules, then checks. Nothing
  runs it automatically: not CI, not the app, not a deploy. Drift is reported red and fixed by a person.

CORS only tells browsers which pages may read a response. It is not access control: the presigned signature is.
"""

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

CONFIG = Path(__file__).resolve().parent.parent / "config" / "bucket-cors.json"
PLACEHOLDER = "${HARBOR_PUBLIC_ORIGIN}"


class UsageError(Exception):
    pass


def check_origin(origin: str | None) -> str:
    """A bare origin, https except for localhost. Never a wildcard."""
    if not origin:
        raise UsageError("give --origin or set HARBOR_PUBLIC_ORIGIN")
    parts = urlsplit(origin)
    if "*" in origin or parts.scheme not in ("http", "https") or not parts.hostname:
        raise UsageError(f"{origin!r} is not an origin (scheme://host[:port], no wildcard)")
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise UsageError(f"{origin!r} is not a bare origin: scheme://host[:port] only")
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1"):
        raise UsageError("http is allowed only for a localhost origin")
    return origin


def render(origin: str) -> list[dict]:
    rules = json.loads(CONFIG.read_text())["CORSRules"]
    origin = check_origin(origin)
    text = json.dumps(rules).replace(json.dumps(PLACEHOLDER)[1:-1], origin)
    return json.loads(text)


def normalize(rules: list[dict]) -> list[dict]:
    """Order-insensitive form: list fields sorted, header names case-folded, absent fields as empty."""
    out = []
    for r in rules:
        out.append({
            "AllowedOrigins": sorted(r.get("AllowedOrigins", [])),
            "AllowedMethods": sorted(m.upper() for m in r.get("AllowedMethods", [])),
            "AllowedHeaders": sorted(h.lower() for h in r.get("AllowedHeaders", [])),
            "ExposeHeaders": sorted(h.lower() for h in r.get("ExposeHeaders", [])),
            "MaxAgeSeconds": r.get("MaxAgeSeconds"),
            **({"ID": r["ID"]} if r.get("ID") else {}),
        })
    return sorted(out, key=lambda r: json.dumps(r, sort_keys=True))


def client(endpoint_url: str | None):
    return boto3.client("s3", endpoint_url=endpoint_url or None,
                        region_name=os.environ.get("HARBOR_S3_REGION", "us-east-1"),
                        config=Config(retries={"max_attempts": 3, "mode": "standard"}))


def live(s3, bucket: str) -> list[dict] | None:
    """The bucket's rules, or None when it has none."""
    try:
        return s3.get_bucket_cors(Bucket=bucket)["CORSRules"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "NoSuchCORSConfiguration":
            return None
        raise


def drift(expected: list[dict], actual: list[dict] | None) -> dict | None:
    """None when in sync, else both sides (normalized)."""
    want = normalize(expected)
    have = None if actual is None else normalize(actual)
    return None if have == want else {"expected": want, "actual": have}


def check(s3, bucket: str, origin: str) -> int:
    d = drift(render(origin), live(s3, bucket))
    if d is None:
        print(f"bucket {bucket}: CORS in sync with {CONFIG.name} for {origin}")
        return 0
    print(f"bucket {bucket}: CORS DRIFT (not fixed; an operator runs `apply` after review)")
    print(json.dumps(d, indent=2))
    return 1


def apply(s3, bucket: str, origin: str) -> int:
    rules = render(origin)
    print(f"bucket {bucket}: before: {json.dumps(live(s3, bucket))}")
    s3.put_bucket_cors(Bucket=bucket, CORSConfiguration={"CORSRules": rules})
    print(f"bucket {bucket}: wrote {json.dumps(rules)}")
    return check(s3, bucket, origin)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("check", "apply", "render"))
    parser.add_argument("--bucket", default=os.environ.get("HARBOR_S3_BUCKET"))
    parser.add_argument("--origin", default=(os.environ.get("HARBOR_PUBLIC_ORIGIN") or "").rstrip("/") or None)
    parser.add_argument("--endpoint-url", default=os.environ.get("HARBOR_S3_ENDPOINT_URL"))
    args = parser.parse_args(argv)
    try:
        if args.command == "render":
            print(json.dumps(render(args.origin), indent=2))
            return 0
        if not args.bucket:
            raise UsageError("give --bucket or set HARBOR_S3_BUCKET")
        s3 = client(args.endpoint_url)
        return (check if args.command == "check" else apply)(s3, args.bucket, args.origin)
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (ClientError, BotoCoreError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
