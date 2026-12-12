"""The held-out runner's unbilled parts (RC1-751, ADR 0034 section 4), on development cases with a stubbed model.

The billed run (tests/integration/paid/test_heldout_run.py) sends documents through these same functions; here they
are exercised without spend: an unsupported format is refused and recorded, the copied app record holds what the
scorer reads, and a config that does not match the code is refused before anything is sent.
"""

import json

import pytest

from harbor.worker import work_one
from scripts.heldout_score import score_case
from tests.conftest import ROOT
from tests.integration.paid.test_heldout_run import app_record, frozen_config, intake, live_versions
from tests.integration.test_corrections import validate_next
from tests.integration.test_worker import BUDGET, SNAPSHOT, empty_queue, stub  # noqa: F401  (autouse fixture)
from tests.test_extraction import payload, response

DEV = {c["case_id"]: c for c in json.loads((ROOT / "eval" / "manifests" / "dev.json").read_text())["cases"]}
# Case IDs and artifact paths only, as the runner reads them; never the answers.
HELDOUT_2 = json.loads((ROOT / "eval" / "manifests" / "heldout-2.json").read_text())["cases"]


def test_an_unsupported_format_is_refused_at_intake_with_no_case(client):
    status, body = intake(client, DEV["SD-01"])
    assert status == 415 and body["error"]["code"] == "UNSUPPORTED_FORMAT"


def test_the_copied_record_holds_what_the_scorer_reads(client, settings, store):
    status, body = intake(client, DEV["DG-01"])            # .eml goes in as pasted text, as in the run
    assert status == 201
    case_id = body["case"]["case_id"]
    assert work_one(settings, store, stub(response(payload())), BUDGET, SNAPSHOT)
    validate_next(settings, SNAPSHOT)
    rec = json.loads(json.dumps(app_record(settings, case_id), default=str))   # as written to the results file
    assert set(rec) == {"case", "extraction", "revision_1", "report_1", "model_calls"}
    assert rec["report_1"]["report"]["order"]["lines"] and rec["model_calls"][0]["prompt_version"]
    entry = {"state": "recorded", "delivered_as": "pasted text", "case_id": case_id, "record": rec}
    scored = score_case("DG-01", entry, json.loads((ROOT / "eval" / "canonical" / "DG-01.json").read_text()))
    assert scored["fields"] == {"scorable": False,
                                "reason": "no extraction gold for email cases outside development"}
    assert scored["intake_to_review_s"] >= 0 and scored["calls_sent"] == 1


def test_a_config_that_does_not_match_the_code_is_refused(tmp_path):
    cfg = {"code_commit": "HEAD", "versions": {**live_versions(), "prompt_version": "0000000000000000"},
           "manifest": {"path": "eval/manifests/dev.json", "sha256": "0" * 64}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    with pytest.raises(AssertionError) as refused:
        frozen_config(path)
    assert "prompt_version: frozen '0000000000000000'" in str(refused.value)
    assert "the manifest does not match its frozen hash" in str(refused.value)


@pytest.mark.parametrize("case", HELDOUT_2, ids=lambda c: c["case_id"])
def test_every_heldout_2_document_passes_intake(client, case):
    """R2 preflight (RC1-800): each document enters the app the way the billed run sends it, with no model call.
    A refusal found here costs nothing; found mid-run, it costs a scored case."""
    status, body = intake(client, case)
    assert status == 201, body
