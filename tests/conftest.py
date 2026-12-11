import json
import os
from pathlib import Path

import pytest

from harbor.reference import load_reference

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def ref():
    return load_reference("v1")


def canonical_cases() -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((ROOT / "eval" / "canonical").glob("*.json"))]


def pytest_ignore_collect(collection_path, config):
    """The review screen's browser tests (RC1-760) run only in their own job, with HARBOR_BROWSER=1; the browser job
    fails if none run (tests/browser/conftest.py)."""
    if collection_path.name == "browser" and collection_path.parent == ROOT / "tests":
        return os.environ.get("HARBOR_BROWSER") != "1"
    return None
