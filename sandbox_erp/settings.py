"""Sandbox ERP settings. Tokens are required: with either unset, the matching API refuses every call."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class SandboxSettings:
    database_url: str
    api_token: str          # the order desk's service credential
    admin_token: str        # reset, faults and the fault log; never given to the order desk
    faults_enabled: bool    # off by default: the fault controls do not exist unless this is set
    # RC1-774 (ADR 0031 section 1): the one owner that may reset this sandbox, and the reset-only credential that
    # owner holds. With an owner set, only its compare-and-set reset changes the current dataset. (The sandbox's
    # identity is a row in its database, not a setting.)
    reset_owner: str = ""
    reset_token: str = ""

    @classmethod
    def from_env(cls) -> "SandboxSettings":
        return cls(database_url=os.environ["SANDBOX_DATABASE_URL"],
                   api_token=os.environ.get("SANDBOX_API_TOKEN", ""),
                   admin_token=os.environ.get("SANDBOX_ADMIN_TOKEN", ""),
                   faults_enabled=os.environ.get("SANDBOX_FAULTS_ENABLED") == "1",
                   reset_owner=os.environ.get("SANDBOX_RESET_OWNER", ""),
                   reset_token=os.environ.get("SANDBOX_RESET_TOKEN", ""))
