"""A browser-facing store endpoint distinct from the app's (RC1-865): presigned GETs are signed for the exact
external host and never rewritten; data operations and readiness stay on the internal endpoint.

The local stand-in gives a faithful two-address setup: the app reaches VersityGW at 127.0.0.1:57070 while the
"public" address is localhost:57070 — the same listener under another name, as a kind port-forward would be.
"""

import dataclasses
import hashlib
from urllib.parse import urlsplit

import httpx
import pytest

from harbor.storage import ObjectStore
from tests.integration.conftest import S3_ENDPOINT

PUBLIC_S3 = "http://localhost:57070"


@pytest.fixture()
def public_store(settings):
    return ObjectStore(dataclasses.replace(settings, s3_public_endpoint_url=PUBLIC_S3))


def test_unset_public_endpoint_preserves_the_data_endpoint(settings, store):
    link = store.presign_get("csp-probe", "application/pdf", "a.pdf")
    assert f"{urlsplit(link.url).scheme}://{urlsplit(link.url).netloc}" == S3_ENDPOINT
    assert store._signing_client is store.client


def test_presigned_urls_carry_the_exact_public_host(public_store):
    link = public_store.presign_get("csp-probe", "application/pdf", "a.pdf")
    parts = urlsplit(link.url)
    assert f"{parts.scheme}://{parts.netloc}" == PUBLIC_S3
    assert public_store.link_origin() == PUBLIC_S3, "the screen's CSP must name the origin the browser fetches"


def test_data_and_readiness_stay_on_the_internal_endpoint(settings, public_store):
    assert public_store.client.meta.endpoint_url == settings.s3_endpoint_url
    assert public_store._ready_client.meta.endpoint_url == settings.s3_endpoint_url
    assert public_store._signing_client.meta.endpoint_url == PUBLIC_S3
    assert public_store.ready()


def test_a_url_signed_for_the_public_host_verifies_there(public_store):
    """End to end: stored through the internal endpoint, fetched through the public one. The v4 signature covers
    the Host header, so this passes only because the URL was signed for the host the request actually uses."""
    data = b"%PDF-1.4 public endpoint fixture"
    key = public_store.put_original(data, hashlib.sha256(data).hexdigest(), "application/pdf")
    link = public_store.presign_get(key, "application/pdf", "original.pdf")
    assert urlsplit(link.url).netloc == "localhost:57070"

    whole = httpx.get(link.url)
    assert whole.status_code == 200
    assert whole.content == data
    assert whole.headers["content-type"] == "application/pdf"
    assert whole.headers["content-disposition"] == 'attachment; filename="original.pdf"'

    ranged = httpx.get(link.url, headers={"Range": "bytes=0-7"})
    assert ranged.status_code == 206
    assert ranged.content == data[:8]

    tampered = link.url.replace("localhost:57070", "127.0.0.1:57070", 1)
    assert httpx.get(tampered).status_code == 403, "the same URL at another host must fail: never rewrite one"
