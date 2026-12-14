"""The approved baseline cannot change silently (docs/gate-0.md, ADR 0007).

These hashes pin the reference baseline and the seed corpus split. The generators keep files consistent with each
other; this test keeps them equal to what was approved. Changing a value here is a deliberate act: it needs a
change-log entry in docs/gate-0.md with the reason, and a business-rule change goes to reference/v2, not v1.
"""

from harbor.hashing import sha256_file
from tests.conftest import ROOT

BASELINE = {
    "reference/v1/MANIFEST.json": "46429a73c7bb4877adaf1e13835ba254bef8978fdea386540896906e471c3457",
    "eval/manifests/dev.json": "6637d7e9accc2bf5d3062c569fccdef1167364bf53e9b764496697e1a71b06ca",
    "eval/manifests/heldout.json": "f02e619036c4cbc186f3cf67f2078fe4229093a878df35b4f4678e1afda64e83",
    "eval/manifests/heldout-2.json": "f87dfb7fdff4077406ae769e9d9fa2719bf2e0ce91e0f9c27e83d1f352586726",
    "eval/manifests/heldout-3.json": "3aa680ebc1e93b130945a1f7c66a8cc4b78477f0cf1744b7ff416697a497b326",
    "eval/manifests/heldout-4.json": "3202172195b73939e6772bc098cec11696a7589a36c26f959b3e12b4bf94cef9",
}


def test_baseline_is_unchanged():
    assert {path: sha256_file(ROOT / path) for path in BASELINE} == BASELINE
