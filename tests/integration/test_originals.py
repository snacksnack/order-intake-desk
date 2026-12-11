"""Originals through presigned GET URLs and evidence locators (RC1-762, ADR 0025) against real Postgres and the local
S3 stand-in (VersityGW). Clock behavior is tested at botocore's signing clock (botocore.auth.get_current_datetime), so
no test sleeps through the 120 s lifetime.
"""
# ruff: noqa: F811  (pytest fixtures imported from other test modules are parameters here by design)
import dataclasses
import json
import subprocess
import sys
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boto3
import botocore.auth
import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from harbor import originals
from harbor.api.app import create_app
from harbor.db import connect
from harbor.evidence import _Resolver
from harbor.originals import RATE_LIMIT, OriginalRefused, mint_link
from harbor.parsing import PARSER_VERSION
from harbor.storage import LINK_SECONDS, ObjectStore, object_key
from scripts import bucket_cors
from tests.integration.conftest import S3_ENDPOINT, SAME_ORIGIN
from tests.integration.test_corrections import Live, drain
from tests.integration.test_corrections import text_for as two_line_text
from tests.integration.test_link_decisions import (  # noqa: F401
    approver_settings,
    case,
    client,
    pair,
    qty_instruction,
    sha,
    view,
)
from tests.integration.test_link_decisions import post as decide
from tests.integration.test_reject import q
from tests.integration.test_worker import empty_queue, paste  # noqa: F401  (autouse fixture)

ORIGIN = "http://localhost:8001"
ROOT = Path(__file__).resolve().parent.parent.parent


def link(client, case_id, artifact):
    return client.post(f"/api/cases/{case_id}/originals/{artifact}/link")


def mint(settings, store, case_id, artifact, actor=None, **kw):
    return mint_link(settings.database_url, store, case_id, artifact, scope=settings.scope,
                     actor=actor or f"okta:test-{uuid.uuid4().hex[:8]}", **kw)


def accesses(settings, case_id=None, actor=None) -> list[dict]:
    if actor is not None:
        return q(settings, "SELECT * FROM artifact_access WHERE actor = %s ORDER BY id", actor)
    return q(settings, "SELECT * FROM artifact_access WHERE case_id = %s ORDER BY id", case_id)


@pytest.fixture
def signing_clock(monkeypatch):
    """Shift botocore's signing clock (the clock that writes X-Amz-Date) by whole `seconds` from the next whole second.

    X-Amz-Date drops fractional seconds, so an unrounded clock signs up to 1 s earlier than the shift says: -119 left
    0 to 1 s to fetch in, and a busy CI runner spent it (RC1-771). Rounded up first, -119 leaves 1 to 2 s and -121 is
    still past expiry. Rounding down would change nothing: it is the same truncation. `shift.readings` records what
    the clock returned, so a test can check nothing was dropped."""
    real = botocore.auth.get_current_datetime
    readings = []

    def shift(seconds: int):
        def clock(*a, **k):
            now = real(*a, **k)
            whole = now.replace(microsecond=0) + timedelta(seconds=1 if now.microsecond else 0)
            readings.append(whole + timedelta(seconds=seconds))
            return readings[-1]
        monkeypatch.setattr(botocore.auth, "get_current_datetime", clock)
    shift.readings = readings
    return shift


@pytest.fixture
def cors_bucket(settings):
    """A throwaway bucket holding one original, with the repo's CORS rules set by the test itself (setup through the
    S3 API, not through `apply`: CI only checks)."""
    s3 = boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1")
    name = f"harbor-cors-{uuid.uuid4().hex[:8]}"
    s3.create_bucket(Bucket=name)
    s3.put_bucket_cors(Bucket=name, CORSConfiguration={"CORSRules": bucket_cors.render(ORIGIN)})
    yield s3, name
    for obj in s3.list_objects_v2(Bucket=name).get("Contents", []):
        s3.delete_object(Bucket=name, Key=obj["Key"])
    s3.delete_bucket(Bucket=name)


# --- the link ---------------------------------------------------------------------------------------------------------

def test_a_link_serves_the_original_with_the_stored_type_as_an_attachment_and_is_audited_first(client, settings, store,
                                                                                                  case):
    art = view(client, case)["artifacts"][0]
    assert "object_key" not in art
    r = link(client, case, art["sha256"])
    assert r.status_code == 200, r.text
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
    out = r.json()
    assert (out["via"], out["source_case_id"], out["position"], out["sha256"]) == ("own", case, 1, art["sha256"])
    assert out["lifetime_seconds"] == LINK_SECONDS == 120

    got = httpx.get(out["url"])
    assert got.status_code == 200 and got.content == store.get(object_key(art["sha256"]))
    assert got.headers["content-type"] == art["media_type"] == "text/plain; charset=utf-8"
    assert got.headers["content-disposition"] == f'attachment; filename="case-{case[:8]}-1.txt"'

    # The audit row was committed with the signing time; the URL and its signature are stored nowhere.
    [row] = accesses(settings, case)
    assert (row["actor"], row["via"], str(row["source_case_id"]), row["position"]) == ("dev:local", "own", case, 1)
    assert row["expires_at"] - row["signed_at"] == timedelta(seconds=120)
    assert row["signed_at"].isoformat() == out["signed_at"] and row["id"] == out["access_id"]
    signature = parse_qs(urlsplit(out["url"]).query)["X-Amz-Signature"][0]
    assert signature not in json.dumps({k: str(v) for k, v in row.items()})
    assert row["request_id"] == r.headers["x-request-id"]


def test_the_client_never_reaches_another_object_by_tampering(client, settings, store, case):
    mine = view(client, case)["artifacts"][0]["sha256"]
    other_case = paste(client, two_line_text(f"WM-{uuid.uuid4().hex[:8]}"))
    theirs = view(client, other_case)["artifacts"][0]["sha256"]
    assert theirs != mine

    # Another case's bytes through this case, an unknown hash, an unknown case: all look absent. A bad shape is 422.
    for case_id, artifact in ((case, theirs), (case, "ab" * 32), (str(uuid.uuid4()), mine)):
        r = link(client, case_id, artifact)
        assert (r.status_code, r.json()["error"]["code"]) == (404, "NOT_FOUND")
    for bad in ("ABC", mine.upper(), mine[:-1] + "g", "../" + mine[3:]):
        r = link(client, case, bad)
        assert r.status_code in (404, 422), bad      # "../" never routes; the rest are refused by shape
    assert link(client, case, mine.upper()).json()["error"]["code"] == "BAD_ARTIFACT"

    # Another scope: the same case id answers 404 there.
    elsewhere = TestClient(create_app(dataclasses.replace(settings, scope="elsewhere"), store), headers=SAME_ORIGIN)
    assert link(elsewhere, case, mine).status_code == 404
    assert accesses(settings, case) == []

    # A minted URL cannot be bent to another key or another response type.
    url = link(client, case, mine).json()["url"]
    assert httpx.get(url).status_code == 200
    for tampered in (url.replace(mine, theirs), url.replace("text%2Fplain", "text%2Fhtml"),
                     url.replace("attachment", "inline"), url.split("&response-content")[0]):
        assert tampered != url
        assert httpx.get(tampered).status_code == 403


def test_shared_bytes_are_reached_only_through_a_case_that_holds_them(client, settings, store):
    """Content addressing puts identical bytes from two scopes in one object. Each scope reaches it only through its
    own case; the URL reveals no other holder."""
    text = two_line_text(f"WM-{uuid.uuid4().hex[:8]}")
    here = paste(client, text, unique=False)
    elsewhere = TestClient(create_app(dataclasses.replace(settings, scope="elsewhere"), store), headers=SAME_ORIGIN)
    there = paste(elsewhere, text, unique=False)
    assert here != there
    artifact = view(client, here)["artifacts"][0]["sha256"]
    a, b = link(client, here, artifact).json(), link(elsewhere, there, artifact).json()
    assert urlsplit(a["url"]).path == urlsplit(b["url"]).path        # one object
    assert link(client, there, artifact).status_code == 404 and link(elsewhere, here, artifact).status_code == 404
    assert accesses(settings, here)[0]["scope"] == "harbor" and accesses(settings, there)[0]["scope"] == "elsewhere"


def test_the_signed_lifetime_is_120_seconds_at_the_stores_clock(settings, store, case, signing_clock):
    artifact = q(settings, "SELECT artifact_sha256 FROM case_artifacts WHERE case_id = %s", case)[0]["artifact_sha256"]
    key, media = object_key(artifact.strip()), "text/plain; charset=utf-8"

    def fetch(shift):
        signing_clock(shift)
        signed = store.presign_get(key, media, "x.txt")
        assert signed.expires_at - signed.signed_at == timedelta(seconds=120)
        # X-Amz-Date is the instant the clock gave, with no fraction dropped: the shift is the margin, exactly.
        assert signing_clock.readings[-1] == signed.signed_at.replace(tzinfo=None)
        r = httpx.get(signed.url)
        return r.status_code, r.text

    assert fetch(-119)[0] == 200
    status, text = fetch(-121)
    assert status == 403 and "Request has expired" in text
    # Accepted skew: a URL signed by a clock running 600 s fast is accepted, so it stays usable until the store's
    # clock reaches its expiry, up to 720 s after issue. 120 s is the signed lifetime, not a bound on availability
    # when clocks disagree (ADR 0025 records the clock-synchronization assumption). Far enough ahead, it is refused.
    assert fetch(600)[0] == 200
    status, text = fetch(3600)
    assert status == 403 and "not yet valid" in text


def test_the_minted_expiry_is_the_signatures(settings, store, case, signing_clock):
    artifact = q(settings, "SELECT artifact_sha256 FROM case_artifacts WHERE case_id = %s", case)[0]["artifact_sha256"]
    signing_clock(-121)
    out = mint(settings, store, case, artifact.strip())
    assert httpx.get(out["url"]).status_code == 403
    date = parse_qs(urlsplit(out["url"]).query)["X-Amz-Date"][0]
    row = q(settings, "SELECT signed_at, expires_at FROM artifact_access WHERE id = %s", out["access_id"])[0]
    assert row["signed_at"].strftime("%Y%m%dT%H%M%SZ") == date


# --- the browser path -------------------------------------------------------------------------------------------------

def test_a_browser_reads_a_range_of_the_original_from_the_public_origin_only(settings, cors_bucket):
    s3, bucket = cors_bucket
    data = bytes(range(256)) * 8
    s3.put_object(Bucket=bucket, Key="originals/sha256/aa/x", Body=data, ContentType="application/pdf")
    store = ObjectStore(dataclasses.replace(settings, s3_bucket=bucket))
    url = store.presign_get("originals/sha256/aa/x", "application/pdf", "case-1.pdf").url
    target = f"{S3_ENDPOINT}/{bucket}/originals/sha256/aa/x"

    # The flow a PDF viewer uses: preflight for GET with Range, then a ranged GET.
    pre = httpx.options(target, headers={"Origin": ORIGIN, "Access-Control-Request-Method": "GET",
                                         "Access-Control-Request-Headers": "range"})
    assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == ORIGIN
    assert pre.headers["access-control-allow-methods"] == "GET"
    assert pre.headers["access-control-allow-headers"].lower() == "range"
    r = httpx.get(url, headers={"Origin": ORIGIN, "Range": "bytes=100-163"})
    assert r.status_code == 206 and r.content == data[100:164]
    assert r.headers["content-range"] == f"bytes 100-163/{len(data)}"
    assert r.headers["access-control-allow-origin"] == ORIGIN
    exposed = {h.strip().lower() for h in r.headers["access-control-expose-headers"].split(",")}
    assert {"content-range", "content-length", "accept-ranges", "content-type", "content-disposition"} <= exposed
    assert r.headers["content-type"] == "application/pdf" and r.headers["content-disposition"].startswith("attachment")

    # Not from another origin, not with another method or header.
    for origin, method, headers in ((("https://evil.example"), "GET", "range"), (ORIGIN, "PUT", ""),
                                    (ORIGIN, "GET", "x-amz-acl")):
        h = {"Origin": origin, "Access-Control-Request-Method": method}
        if headers:
            h["Access-Control-Request-Headers"] = headers
        assert httpx.options(target, headers=h).status_code == 403
    # A link is signed for GET: HEAD with it is refused, which is why the rules allow GET only.
    assert httpx.head(url).status_code == 403
    # CORS is not access control: without a valid signature the bucket answers 403 whatever the origin.
    assert httpx.get(target, headers={"Origin": ORIGIN}).status_code == 403


def run_cors(*args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "scripts/bucket_cors.py", *args, "--endpoint-url", S3_ENDPOINT],
                          cwd=ROOT, capture_output=True, text=True, timeout=60)


def test_the_cors_check_reports_drift_red_and_never_fixes_it(cors_bucket):
    s3, bucket = cors_bucket
    ok = run_cors("check", "--bucket", bucket, "--origin", ORIGIN)
    assert ok.returncode == 0 and "in sync" in ok.stdout

    wider = bucket_cors.render(ORIGIN) + [{"AllowedOrigins": ["*"], "AllowedMethods": ["GET", "PUT"]}]
    s3.put_bucket_cors(Bucket=bucket, CORSConfiguration={"CORSRules": wider})
    red = run_cors("check", "--bucket", bucket, "--origin", ORIGIN)
    assert red.returncode == 1 and "DRIFT" in red.stdout and '"*"' in red.stdout
    assert len(s3.get_bucket_cors(Bucket=bucket)["CORSRules"]) == 2          # still drifted: check never writes

    other = run_cors("check", "--bucket", bucket, "--origin", "https://orders.example")   # the rule's origin differs
    assert other.returncode == 1
    s3.delete_bucket_cors(Bucket=bucket)
    missing = run_cors("check", "--bucket", bucket, "--origin", ORIGIN)
    assert missing.returncode == 1 and '"actual": null' in missing.stdout
    for bad in ("*", "https://orders.example/app", "http://orders.example"):
        assert run_cors("check", "--bucket", bucket, "--origin", bad).returncode == 2


# --- rate limit and audit: one transaction ----------------------------------------------------------------------------

def seed_window(settings, case_id, artifact, actor, n):
    with connect(settings.database_url) as conn:
        for _ in range(n):
            conn.execute("INSERT INTO artifact_access (case_id, scope, actor, artifact_sha256, via, source_case_id, "
                         "position, signed_at, expires_at) VALUES (%s, 'harbor', %s, %s, 'own', %s, 1, now(), "
                         "now() + interval '120 seconds')", (case_id, actor, artifact, case_id))


def test_simultaneous_requests_at_the_limit_pass_exactly_up_to_it(settings, store, case):
    artifact = q(settings, "SELECT artifact_sha256 FROM case_artifacts WHERE case_id = %s", case)[0]["artifact_sha256"]
    actor = f"okta:rate-{uuid.uuid4().hex[:8]}"
    seed_window(settings, case, artifact, actor, RATE_LIMIT - 3)
    start = threading.Barrier(10)
    results: list[object] = []
    lock = threading.Lock()

    def one():
        start.wait()
        try:
            out = mint(settings, store, case, artifact.strip(), actor=actor,
                       hook=lambda p: time.sleep(0.05) if p == "mint_rate_locked" else None)
        except OriginalRefused as exc:
            out = exc
        with lock:
            results.append(out)

    threads = [threading.Thread(target=one) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    ok = [r for r in results if isinstance(r, dict)]
    refused = [r for r in results if isinstance(r, OriginalRefused)]
    assert (len(ok), len(refused)) == (3, 7)
    assert {(r.status, r.code) for r in refused} == {(429, "RATE_LIMITED")}
    assert all(1 <= r.retry_after <= 60 for r in refused)
    assert len(accesses(settings, actor=actor)) == RATE_LIMIT
    # Other actors are not limited by this one.
    assert mint(settings, store, case, artifact.strip())["url"]


def test_the_api_answers_429_with_retry_after(client, settings, case, monkeypatch):
    # The limit is lowered rather than the shared dev:local window filled, so later tests are not throttled.
    monkeypatch.setattr(originals, "RATE_LIMIT", 0)
    r = link(client, case, view(client, case)["artifacts"][0]["sha256"])
    assert (r.status_code, r.json()["error"]["code"]) == (429, "RATE_LIMITED")
    assert 1 <= int(r.headers["retry-after"]) <= 60


class BrokenSigner(ObjectStore):
    def presign_get(self, *a, **k):
        raise RuntimeError("signing failed")


@pytest.mark.parametrize("point", ["sign", "mint_signed", "mint_before_commit"])
def test_no_url_without_a_committed_audit_row(settings, store, case, point):
    artifact = q(settings, "SELECT artifact_sha256 FROM case_artifacts WHERE case_id = %s", case)[0]["artifact_sha256"]
    actor = f"okta:fail-{uuid.uuid4().hex[:8]}"
    signer = BrokenSigner(settings) if point == "sign" else store

    def hook(p):
        if p == point:
            raise RuntimeError(f"failure at {p}")

    with pytest.raises(RuntimeError):
        mint(settings, signer, case, artifact.strip(), actor=actor, hook=hook)
    assert accesses(settings, actor=actor) == []


def test_the_audit_table_refuses_rows_naming_originals_the_case_may_not_see(client, settings, case):
    other = paste(client, two_line_text(f"WM-{uuid.uuid4().hex[:8]}"))
    theirs = view(client, other)["artifacts"][0]["sha256"]
    sql = ("INSERT INTO artifact_access (case_id, scope, actor, artifact_sha256, via, source_case_id, position, "
           "signed_at, expires_at) VALUES (%s, %s, 'dev:local', %s, 'own', %s, 1, now(), now() + interval '120 s')")
    for args in ((case, "harbor", theirs, case), (case, "elsewhere", theirs, other)):
        with pytest.raises(psycopg.errors.CheckViolation), connect(settings.database_url) as conn:
            conn.execute(sql, args)
    with connect(settings.database_url) as conn:
        conn.execute(sql, (other, "harbor", theirs, other))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE artifact_access SET actor = 'okta:x' WHERE case_id = %s", (other,))


# --- inherited originals ----------------------------------------------------------------------------------------------

def test_an_applied_amendment_lets_the_logical_case_open_the_secondarys_original_and_nothing_else(client, settings,
                                                                                                   store):
    a, b = pair(client, settings, store)
    b_sha = sha(client, b)
    assert link(client, a, b_sha).status_code == 404                     # nothing granted yet
    assert decide(client, settings, b, "apply_amendment",
                  corrections=[qty_instruction(client, b)]).status_code == 201
    r = link(client, a, b_sha)
    assert r.status_code == 200 and (r.json()["via"], r.json()["source_case_id"]) == ("inherited", b)
    assert httpx.get(r.json()["url"]).status_code == 200
    row = accesses(settings, a)[-1]
    assert row["via"] == "inherited" and row["inherited_source_id"] is not None
    # The closed secondary still serves its own original, as history.
    assert view(client, b)["status"] == "linked_closed"
    assert link(client, b, b_sha).json()["via"] == "own"


def test_a_dismissed_amendment_grants_nothing(client, settings, store):
    a, b = pair(client, settings, store)
    assert decide(client, settings, b, "dismiss_amendment", reason="Sent by mistake").status_code == 201
    assert link(client, a, sha(client, b)).status_code == 404
    assert link(client, b, sha(client, b)).status_code == 200


# --- evidence ---------------------------------------------------------------------------------------------------------

def evidence(client, case_id, revision=None):
    r = client.get(f"/api/cases/{case_id}/evidence", params={"revision": revision} if revision is not None else None)
    return r


def test_every_reference_of_the_current_revision_resolves_to_a_locator(client, settings, case):
    drain(settings, Live())
    r = evidence(client, case)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/json" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store" and "X-Amz-Signature" not in r.text   # no URLs here
    out = r.json()
    assert out["revision"] == out["current_revision"] == 1
    assert out["summary"]["unresolved"] == 0 and out["summary"]["references"] > 20
    assert {ref["section"] for ref in out["references"]} == {"revision", "validation"}
    for ref in out["references"]:
        assert ref["provenance"] == "extraction" and ref["status"] == "resolved"
        seg = out["segments"][ref["location"]]
        assert (seg["case_id"], seg["position"], seg["parser_version"]) == (case, 1, PARSER_VERSION)
        assert isinstance(seg["text"], str) and isinstance(seg["locator"], dict)
        assert " ".join(ref["quote"].split()) in " ".join(seg["text"].split())
    [art] = out["artifacts"]
    assert art["via"] == "own" and "object_key" not in art


def test_new_evidence_records_its_parse_and_copies_keep_the_originating_revision(client, settings, case):
    art = view(client, case)["artifacts"][0]["sha256"]
    fix = {"kind": "set_field", "basis": "transcription", "line": 2, "field": "amount", "value": "50.00",
           "reason": "misread", "evidence": [{"artifact": art, "segment": "a1.l6", "quote": "PAP-1001 @ 50.00"}]}
    assert client.post(f"/api/cases/{case}/revisions", json={"revision": 1, "corrections": [fix]}).status_code == 201
    note = {"kind": "set_field", "basis": "instruction", "field": "requested_date", "value": "2027-01-15",
            "reason": "buyer asked", "evidence": [{"artifact": art, "segment": "a1.l3", "quote": "PO Number"}]}
    assert client.post(f"/api/cases/{case}/revisions", json={"revision": 2, "corrections": [note]}).status_code == 201

    stored = view(client, case)["revision"]["corrections"]
    assert stored[0]["evidence"][0]["source"] == {"case_id": case, "position": 1, "parser_version": PARSER_VERSION}
    out = evidence(client, case).json()
    assert out["revision"] == 3 and out["summary"]["unresolved"] == 0
    by_path = {ref["path"]: ref for ref in out["references"]}
    first = by_path["corrections[0].evidence[0]"]
    assert (first["provenance"], first["origin_revision"], first["status"]) == ("recorded", 2, "resolved")
    assert by_path["corrections[1].evidence[0]"]["origin_revision"] == 3
    assert "PAP-1001 @ 50.00" in out["segments"][first["location"]]["text"]

    # History: revision 1 has no corrections; a missing revision is 404.
    old = evidence(client, case, 1).json()
    assert old["revision"] == 1 and old["current_revision"] == 3
    assert not any(ref["path"].startswith("corrections") for ref in old["references"])
    assert evidence(client, case, 9).json()["error"]["code"] == "NO_SUCH_REVISION"
    assert evidence(client, case, 0).status_code == 422


def test_implicit_references_stay_on_the_extraction_parse_and_legacy_ambiguity_is_unresolved(client, settings, case):
    art = view(client, case)["artifacts"][0]["sha256"]
    legacy = {"artifact": art, "segment": "a1.l6", "quote": "PAP-1001 @ 50.00"}    # written before RC1-762: no source

    def resolve(ev):
        with connect(settings.database_url) as conn:
            rev = conn.execute("SELECT id, number, payload, extraction_result_id FROM revisions WHERE case_id = %s "
                               "AND number = 1", (case,)).fetchone()
            return _Resolver(conn, case, rev).reference(ev, section="revision", path="t", cases=[case],
                                                         grants_up_to=1)

    one = resolve(legacy)
    assert (one["provenance"], one["status"]) == ("legacy_inferred", "resolved")

    # A later parse of the same original, with different text: drift.
    with connect(settings.database_url) as conn:
        doc = conn.execute("SELECT document, input_hash FROM parsed_documents WHERE case_id = %s", (case,)
                           ).fetchone()
        drifted = {**doc["document"], "segments": [{**s, "text": "drifted"} for s in doc["document"]["segments"]]}
        conn.execute("INSERT INTO parsed_documents (case_id, position, parser_version, input_hash, document) "
                     "VALUES (%s, 1, '9.9.9-test', %s, %s)", (case, doc["input_hash"], Jsonb(drifted)))

    two = resolve(legacy)
    assert (two["provenance"], two["status"], two["reason"]) == ("legacy_inferred", "unresolved",
                                                                  "PROVENANCE_AMBIGUOUS")
    recorded = resolve({**legacy, "source": {"case_id": case, "position": 1, "parser_version": PARSER_VERSION}})
    assert (recorded["provenance"], recorded["status"]) == ("recorded", "resolved")
    drift = resolve({**legacy, "source": {"case_id": case, "position": 1, "parser_version": "9.9.9-test"}})
    assert (drift["status"], drift["reason"]) == ("unresolved", "QUOTE_NOT_IN_SEGMENT")
    # The extracted draft still resolves against the parse its extraction read, not the newest one.
    out = evidence(client, case).json()
    assert out["summary"]["unresolved"] == 0
    assert {out["segments"][r["location"]]["parser_version"] for r in out["references"]} == {PARSER_VERSION}


def test_decisions_and_inherited_sources_belong_to_the_revisions_they_name(client, settings, store):
    a, b = pair(client, settings, store)
    assert decide(client, settings, b, "apply_amendment",
                  corrections=[qty_instruction(client, b)],
                  evidence=[{"artifact": sha(client, b), "segment": "a1.l5", "quote": "3 carton"}]).status_code == 201
    [d] = q(settings, "SELECT id, evidence FROM case_link_decisions WHERE case_id = %s", b)
    assert d["evidence"][0]["source"] == {"case_id": b, "position": 1, "parser_version": PARSER_VERSION}

    # L revision 1 is the one the decision compared: the decision is listed there, the grant is not yet.
    r1 = evidence(client, a, 1).json()
    assert {ref["section"] for ref in r1["references"]} >= {"revision", "decisions"}
    assert not any(ref["section"] == "inherited" for ref in r1["references"])
    assert [ref["decision_id"] for ref in r1["references"] if ref["section"] == "decisions"] == [d["id"]]

    # L revision 2 (the amendment): the grant and the amendment's own instruction, recorded against S's parse. The
    # decision is not this revision's evidence.
    r2 = evidence(client, a).json()
    assert r2["revision"] == 2 and r2["summary"]["unresolved"] == 0
    assert not any(ref["section"] == "decisions" for ref in r2["references"])
    [inh] = [ref for ref in r2["references"] if ref["section"] == "inherited"]
    assert (inh["provenance"], inh["status"], inh["segment"], inh["origin_revision"]) == (
        "inherited", "resolved", "a1.l5", 2)
    [instr] = [ref for ref in r2["references"] if ref["path"].startswith("corrections")]
    assert instr["provenance"] == "recorded" and r2["segments"][instr["location"]]["case_id"] == b
    assert [x["via"] for x in r2["artifacts"]] == ["own", "inherited"]

    # S (closed) still lists the decision against its own revision.
    s = evidence(client, b).json()
    assert [ref["decision_id"] for ref in s["references"] if ref["section"] == "decisions"] == [d["id"]]


def test_evidence_is_scoped(client, settings, store, case):
    elsewhere = TestClient(create_app(dataclasses.replace(settings, scope="elsewhere"), store), headers=SAME_ORIGIN)
    assert evidence(elsewhere, case).status_code == 404
    assert evidence(client, str(uuid.uuid4())).status_code == 404
