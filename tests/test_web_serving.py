"""The review screen served from the API's origin, and the headers every response carries (RC1-760, ADR 0026).
No services needed: nothing here reaches the database or the store (presigning is local)."""

import dataclasses
import os

import pytest
from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.api.web import API_CSP, screen_csp
from harbor.settings import Settings
from harbor.storage import ObjectStore

os.environ.setdefault("AWS_ACCESS_KEY_ID", "harbor")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "harbor-local-secret")
CASE = "0b6f2d4e-3c1a-4f7e-9a2b-5d8c7e6f1a20"


def settings(web_dir=None, endpoint="http://127.0.0.1:57070") -> Settings:
    return Settings(database_url="postgresql://unused", s3_bucket="originals", s3_region="us-east-1",
                    s3_endpoint_url=endpoint, auth_mode="", web_dir=web_dir)


@pytest.fixture
def dist(tmp_path):
    (tmp_path / "assets" / "pdfjs-6.5.438").mkdir(parents=True)
    (tmp_path / "index.html").write_text("<!doctype html><title>t</title>")
    (tmp_path / "assets" / "index-abc.js").write_text("export {}")
    (tmp_path / "assets" / "pdfjs-6.5.438" / "FoxitSerif.pfb").write_bytes(b"font")
    (tmp_path / "secret.txt").write_text("not an asset")
    return tmp_path


def client(s: Settings) -> TestClient:
    return TestClient(create_app(s, ObjectStore(s)))


def test_without_a_build_the_api_runs_alone_with_restrictive_headers():
    c = client(settings())
    assert c.get("/").status_code == 404 and c.get(f"/cases/{CASE}").status_code == 404
    r = c.get("/healthz")
    assert r.headers["content-security-policy"] == API_CSP
    assert r.headers["referrer-policy"] == "no-referrer" and r.headers["x-frame-options"] == "DENY"


def test_the_screen_routes_serve_index_uncached_under_the_screen_policy(dist):
    c = client(settings(str(dist)))
    for path in ("/", f"/cases/{CASE}"):
        r = c.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["content-security-policy"] == screen_csp("http://127.0.0.1:57070")
        assert r.headers["x-content-type-options"] == "nosniff"
    assert c.get("/cases/not-a-uuid").status_code == 422
    # API answers keep the API policy even when the screen is installed.
    assert c.get("/api/me").headers["content-security-policy"] == API_CSP


def test_assets_are_hashed_files_or_the_versioned_font_folder_and_nothing_else(dist):
    c = client(settings(str(dist)))
    r = c.get("/assets/index-abc.js")
    assert r.status_code == 200 and "immutable" in r.headers["cache-control"]
    assert r.headers["content-security-policy"].startswith("default-src 'none'; script-src 'self'")
    assert c.get("/assets/pdfjs-6.5.438/FoxitSerif.pfb").content == b"font"
    for path in ("/assets/../secret.txt", "/assets/%2e%2e/secret.txt", "/assets/missing.js", "/secret.txt",
                 "/assets/other/FoxitSerif.pfb", "/assets/pdfjs-6.5.438/..%2f..%2fsecret.txt", "/index.html"):
        assert c.get(path).status_code == 404, path


def test_the_policy_is_strict_and_names_the_buckets_presigned_origin_exactly():
    csp = screen_csp("https://originals.s3.us-east-1.amazonaws.com")
    directives = dict(d.split(" ", 1) for d in csp.split("; "))
    assert directives["default-src"] == "'none'" and directives["script-src"] == "'self'"
    assert directives["connect-src"] == "'self' https://originals.s3.us-east-1.amazonaws.com"
    assert directives["frame-ancestors"] == "'none'" and directives["object-src"] == "'none'"
    assert directives["require-trusted-types-for"] == "'script'"
    assert directives["trusted-types"] == "harbor-pdf-worker"   # one named policy; no default, no allow-duplicates
    assert "unsafe" not in csp and "*" not in csp and "data:" not in csp


@pytest.mark.parametrize("endpoint, origin", [
    ("http://127.0.0.1:57070", "http://127.0.0.1:57070"),
    (None, "https://originals.s3.amazonaws.com"),   # AWS: boto3's own addressing, computed by signing locally
])
def test_the_link_origin_is_where_presigned_urls_actually_point(endpoint, origin):
    s = settings(endpoint=endpoint)
    store = ObjectStore(s)
    url = store.presign_get("originals/sha256/ab/x", "application/pdf", "case-1.pdf").url
    assert url.startswith(store.link_origin() + "/") and store.link_origin() == origin


def test_an_old_hostname_redirects_to_the_public_origin_and_others_are_served():
    # RC1-822: the desk moved to its own domain; the fly.dev name answers 308 to the same path and query.
    s = dataclasses.replace(settings(), public_origin="https://orders.example",
                            redirect_hosts=("order-intake-desk.fly.dev",))
    c = TestClient(create_app(s, ObjectStore(s)), follow_redirects=False)
    r = c.post("/api/cases?state=draft_ready", headers={"host": "order-intake-desk.fly.dev:443"})
    assert r.status_code == 308 and r.headers["location"] == "https://orders.example/api/cases?state=draft_ready"
    assert c.get("/healthz", headers={"host": "orders.example"}).status_code == 200
    assert c.get("/healthz", headers={"host": "10.0.0.5:8080"}).status_code == 200
