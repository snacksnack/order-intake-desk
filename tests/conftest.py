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
    if collection_path.name == "paid" and collection_path.parent == ROOT / "tests" / "integration":
        # Billed model calls (RC1-754 P1): never in CI or a routine run, only when asked by name.
        return os.environ.get("HARBOR_PAID_RUN") != "1"
    if collection_path.name == "perf" and collection_path.parent == ROOT / "tests" / "integration":
        # NF-02 profiles (RC1-751): timing measures the machine, so never in CI or a routine run.
        return os.environ.get("HARBOR_PERF") != "1"
    if collection_path.name == "kubernetes" and collection_path.parent == ROOT / "tests":
        # Cluster tests (RC1-860) run only in their own workflow against a deployed installation, with
        # HARBOR_KUBERNETES=1; that job fails if any are skipped or none run (tests/kubernetes/conftest.py).
        return os.environ.get("HARBOR_KUBERNETES") != "1"
    if collection_path.name == "vcluster" and collection_path.parent == ROOT / "tests":
        # Virtual-cluster boundary and lifecycle tests (RC1-881) run only against two provisioned vCluster
        # evaluation environments on a local host cluster, with HARBOR_VCLUSTER=1; the job fails if any are
        # skipped or none run (tests/vcluster/conftest.py). Not in CI: docs/deployment/vcluster.md.
        return os.environ.get("HARBOR_VCLUSTER") != "1"
    return None


def pytest_runtest_setup(item):
    """A serial test restarts shared services, which would break every other xdist worker mid-test."""
    if item.get_closest_marker("serial") and os.environ.get("PYTEST_XDIST_WORKER"):
        pytest.fail("serial test under pytest-xdist: run it alone with -m serial", pytrace=False)
