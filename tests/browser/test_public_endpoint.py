"""The review screen against a store the browser reaches at a public address distinct from the app's
(RC1-865): the PDF original renders under the CSP, every store fetch goes to the public host, and the
internal address never reaches the browser."""

import dataclasses
import uuid

import boto3
import httpx
import pytest

from harbor.api.app import create_app
from harbor.storage import ObjectStore
from tests.browser.conftest import BOTH, Desk, _serve, goto_case, open_page, web_dist
from tests.integration.conftest import S3_ENDPOINT

PORT = 58762
ORIGIN = f"http://127.0.0.1:{PORT}"
PUBLIC_S3 = "http://localhost:57070"   # the same VersityGW as S3_ENDPOINT (127.0.0.1:57070), by its other name


@pytest.fixture(scope="module")
def public_settings(settings):
    s3 = boto3.client("s3", endpoint_url=S3_ENDPOINT, region_name="us-east-1")
    name = f"harbor-pub-{uuid.uuid4().hex[:8]}"
    s3.create_bucket(Bucket=name)
    s3.put_bucket_cors(Bucket=name, CORSConfiguration={"CORSRules": [{
        "AllowedOrigins": [ORIGIN], "AllowedMethods": ["GET"], "AllowedHeaders": ["Range"],
        "ExposeHeaders": ["Accept-Ranges", "Content-Disposition", "Content-Length", "Content-Range",
                          "Content-Type"],
        "MaxAgeSeconds": 600}]})
    return dataclasses.replace(settings, s3_bucket=name, s3_public_endpoint_url=PUBLIC_S3,
                               auth_mode="dev-local", dev_roles=BOTH, public_origin=ORIGIN,
                               web_dir=str(web_dist()))


@pytest.fixture(scope="module")
def public_server(public_settings):
    server, thread = _serve(create_app(public_settings, ObjectStore(public_settings)), PORT)
    yield
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture()
def public_desk(public_settings, public_server):
    with httpx.Client(base_url=ORIGIN, headers={"Origin": ORIGIN}, timeout=15) as api:
        yield Desk(public_settings, api)


@pytest.fixture()
def public_screen(browser, public_server):
    w = open_page(browser, ORIGIN)
    yield w
    w.page.context.close()


def test_the_pdf_renders_from_the_public_host_only(public_screen, public_desk):
    case = public_desk.upload_case()
    page = public_screen.page
    response = goto_case(public_screen, case["case_id"])
    assert "connect-src 'self' http://localhost:57070" in response.headers["content-security-policy"], \
        "the CSP must name the origin the browser actually fetches"
    # The PDF pane opens when a correction picks a source segment (as in test_pdf_under_csp).
    page.get_by_role("button", name="Correct Quantity on line 2").click()
    page.get_by_role("button", name="Choose a source segment").click()
    try:
        page.wait_for_selector(".pdf-page[data-painted='true']", timeout=15000)
    except Exception:
        pytest.fail("the PDF never painted; the page saw:\n"
                    + "\n".join(public_screen.console[-25:])
                    + "\nresponses: " + "\n".join(f"{s} {u}" for s, u in public_screen.responses)
                    + f"\nviolations: {public_screen.violations}")
    assert public_screen.errors == [], public_screen.errors
    assert public_screen.violations == [], public_screen.violations

    store_fetches = [(status, url) for status, url in public_screen.responses
                     if "localhost:57070" in url or "127.0.0.1:57070" in url]
    assert store_fetches, "the screen never fetched the original from the store"
    assert all(url.startswith("http://localhost:57070/") for _, url in store_fetches), store_fetches
    assert all(status in (200, 206) for status, _ in store_fetches), store_fetches
