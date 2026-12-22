"""RC1-875: browser document reads and authorization checks against the DEPLOYED endpoints. The presigned URL
is signed for the configured public store origin (RC1-865) - here the runner's versitygw port-forward, two
names for one listener, exactly as a kind operator would have it - so range requests, CORS and the
never-rewrite rule are exercised on the real deployment."""

import hashlib

import httpx

from tests.kubernetes import harness
from tests.kubernetes.conftest import S3_PORT

PUBLIC_STORE = f"http://localhost:{S3_PORT}"


def test_document_fetch_range_cors_and_csp(cluster, api, runner_settings, harbor_dsn):
    # prepare_cases, not a bare intake: every intake is stub-extracted with the workers down, so no extract
    # job is ever left for a deployed worker (whose dummy model key would hold the case).
    (case,) = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 1)
    sha = hashlib.sha256(case["pdf"]).hexdigest()

    link = api.post(f"/api/cases/{case['case_id']}/originals/{sha}/link")
    assert link.status_code == 200, link.text
    url = link.json()["url"]
    assert url.startswith(PUBLIC_STORE), url   # signed for the exact browser-facing origin

    whole = httpx.get(url)
    assert whole.status_code == 200
    assert whole.content == case["pdf"]
    assert whole.headers["content-type"] == "application/pdf"
    assert whole.headers["content-disposition"].startswith("attachment")

    ranged = httpx.get(url, headers={"Range": "bytes=0-7"})
    assert ranged.status_code == 206
    assert ranged.content == case["pdf"][:8]

    # CORS on the deployed bucket (deploy.sh bucket applied it): the screen's origin may read, with Range.
    cors = httpx.get(url, headers={"Origin": cluster.public_origin, "Range": "bytes=0-7"})
    assert cors.status_code == 206
    assert cors.headers.get("access-control-allow-origin") == cluster.public_origin

    # Never rewritten: the same URL at another name for the same listener fails its signature check.
    tampered = url.replace(f"localhost:{S3_PORT}", f"127.0.0.1:{S3_PORT}", 1)
    assert httpx.get(tampered).status_code == 403

    # The deployed screen's CSP names exactly that store origin for the browser's fetches.
    screen = api.get("/")
    assert f"connect-src 'self' {PUBLIC_STORE}" in screen.headers["content-security-policy"]


def test_cross_site_write_is_refused(cluster, api, runner_settings, harbor_dsn):
    (case,) = harness.prepare_cases(cluster, api, runner_settings, harbor_dsn, 1)
    r = api.post(f"/api/cases/{case['case_id']}/revalidate", headers={"Origin": "http://evil.example"})
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "CROSS_SITE"
