"""Runtime configuration from the environment. Names are documented in .env.example; values never live in git."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    s3_bucket: str
    s3_region: str
    s3_endpoint_url: str | None   # unset in AWS; set for the local S3 stand-in
    auth_mode: str                # "dev-local" or anything else (refuse every API call)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.environ["HARBOR_DATABASE_URL"],
            s3_bucket=os.environ["HARBOR_S3_BUCKET"],
            s3_region=os.environ.get("HARBOR_S3_REGION", "us-east-1"),
            s3_endpoint_url=os.environ.get("HARBOR_S3_ENDPOINT_URL") or None,
            auth_mode=os.environ.get("HARBOR_AUTH_MODE", ""),
        )
