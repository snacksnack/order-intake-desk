import json
from pathlib import Path

import pytest

from harbor.reference import load_reference

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def ref():
    return load_reference("v1")


def canonical_cases() -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted((ROOT / "eval" / "canonical").glob("*.json"))]
