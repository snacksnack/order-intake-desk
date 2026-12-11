"""Read-only data for the review screen (RC1-760, ADR 0026): reference display fields as an allow-list, and the
originals a correction may quote, own (transcription) versus granted by an amendment (instruction only)."""
# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)

import dataclasses

from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.reference import load_reference
from tests.integration.conftest import SAME_ORIGIN
from tests.integration.test_link_decisions import (  # noqa: F401
    approver_settings,
    case,
    client,
    pair,
    qty_instruction,
    sha,
)
from tests.integration.test_link_decisions import post as decide
from tests.integration.test_worker import empty_queue, paste  # noqa: F401  (autouse fixture)

PRODUCT_KEYS = {"sku", "description", "status", "base_unit", "units", "price_unit", "replaced_by"}
CUSTOMER_KEYS = {"id", "name", "account_number", "addresses"}
ADDRESS_KEYS = {"id", "label", "lines", "city", "state", "postal_code", "ship_to_ref"}


def keys(node, found=None) -> set[str]:
    found = set() if found is None else found
    if isinstance(node, dict):
        for k, v in node.items():
            found.add(k)
            keys(v, found)
    elif isinstance(node, list):
        for v in node:
            keys(v, found)
    return found


def test_reference_display_is_an_explicit_allow_list_with_no_prices(client):
    r = client.get("/api/reference/v1")
    assert r.status_code == 200
    body = r.json()
    ref = load_reference("v1")
    assert body["version"] == "v1"
    assert len(body["products"]) == len(ref.products) and len(body["customers"]) == len(ref.customers)
    assert all(set(p) == PRODUCT_KEYS for p in body["products"])
    assert all(set(u) == {"unit", "base_units"} for p in body["products"] for u in p["units"])
    assert all(set(c) == CUSTOMER_KEYS for c in body["customers"])
    assert all(set(a) == ADDRESS_KEYS for c in body["customers"] for a in c["addresses"])
    # No price of any kind, and nothing the models hold beyond the list (aliases, sender domains, segments).
    assert {k for k in keys(body) if "price" in k} == {"price_unit"}
    assert not keys(body) & {"list_price", "aliases", "sender_domains", "segment", "input_format", "fine_price"}
    discontinued = {p.sku for p in ref.products if p.status == "discontinued"}
    assert {p["sku"] for p in body["products"] if p["status"] == "discontinued"} == discontinued


def test_reference_versions_are_named_exactly_and_reading_needs_sign_in(client, settings):
    for bad in ("v9", "v1.1", "..", "v1%2F..%2Fv1", "V1"):
        assert client.get(f"/api/reference/{bad}").status_code == 404, bad
    viewer = TestClient(create_app(dataclasses.replace(settings, dev_roles=("viewer",))), headers=SAME_ORIGIN)
    assert viewer.get("/api/reference/v1").status_code == 200
    nobody = TestClient(create_app(dataclasses.replace(settings, auth_mode="")), headers=SAME_ORIGIN)
    assert nobody.get("/api/reference/v1").status_code == 401


def test_sources_list_own_originals_for_transcription_and_granted_ones_for_instructions_only(client, settings, store):
    a, b = pair(client, settings, store)
    own = client.get(f"/api/cases/{a}/sources").json()["sources"]
    assert len(own) == 1 and own[0]["own"] and own[0]["transcription_allowed"] and own[0]["case_id"] == a
    assert own[0]["segments"] and {"id", "text", "locator"} == set(own[0]["segments"][0])
    assert decide(client, settings, b, "apply_amendment", corrections=[qty_instruction(client, b)]).status_code == 201
    after = client.get(f"/api/cases/{a}/sources").json()["sources"]
    granted = [s for s in after if not s["own"]]
    assert [s["sha256"] for s in after if s["own"]] == [own[0]["sha256"]]
    assert len(granted) == 1 and granted[0]["sha256"] == sha(client, b) and granted[0]["case_id"] == b
    assert granted[0]["transcription_allowed"] is False


def test_sources_of_an_unknown_case_look_absent(client):
    assert client.get("/api/cases/0b6f2d4e-3c1a-4f7e-9a2b-5d8c7e6f1a20/sources").status_code == 404
