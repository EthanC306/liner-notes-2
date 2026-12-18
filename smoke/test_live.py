"""Checks against the deployed site, run by CI right after each deploy to Render:

    LIVE_URL=https://<your app>.onrender.com pytest smoke -q

First read-only checks (it's up, the database answers, the page and its files load, the security headers are on),
then one throwaway account that signs up, uploads a small made-up export, reads its stats and erases itself.
With EXPECTED_VERSION set (the commit just deployed), /healthz must report that commit.

This folder is outside tests/ on purpose: tests/conftest.py blocks every connection that isn't to this machine.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta

import httpx
import pytest

BASE = os.environ.get("LIVE_URL", "").rstrip("/")
EXPECTED_VERSION = os.environ.get("EXPECTED_VERSION", "")
PLAYS = 300

pytestmark = pytest.mark.skipif(not BASE, reason="set LIVE_URL to the deployed site's address")


@pytest.fixture(scope="module")
def site():
    # The app's own requests carry X-Requested-With and the site's Origin (its CSRF check); so do these.
    with httpx.Client(base_url=BASE, timeout=60, headers={"X-Requested-With": "LinerNotes", "Origin": BASE}) as c:
        yield c


def call(client: httpx.Client, method: str, path: str, **kw) -> httpx.Response:
    """A request that waits out a 503 (the server is waking up, or busy), as its Retry-After says, a few times."""
    for _ in range(5):
        r = client.request(method, path, **kw)
        if r.status_code != 503:
            return r
        time.sleep(min(10.0, float(r.headers.get("retry-after", 2))))
    return r


# ---------- read-only ----------
def test_it_runs_the_commit_just_deployed(site):
    body = call(site, "GET", "/healthz").json()
    assert body["status"] == "ok"
    if EXPECTED_VERSION:
        assert body.get("version") == EXPECTED_VERSION, body


def test_the_database_answers(site):
    r = call(site, "GET", "/readyz")
    assert r.status_code == 200 and r.json() == {"status": "ready"}, r.text


def test_the_page_loads_with_its_security_headers(site):
    r = call(site, "GET", "/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "Liner Notes" in r.text
    assert "default-src" in r.headers.get("content-security-policy", "")
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"
    if BASE.startswith("https://"):  # production mode behind HTTPS (APP_ENV=production, an https PUBLIC_URL)
        assert "max-age=" in r.headers.get("strict-transport-security", "")


def test_every_file_the_page_needs_loads(site):
    page = call(site, "GET", "/").text
    assets = sorted(set(re.findall(r'(?:src|href)="(/static/[^"]+)"', page)))
    assert assets, "the page links no /static files"
    broken = {path: r.status_code for path in assets if (r := call(site, "GET", path)).status_code != 200}
    assert not broken, broken


@pytest.mark.skipif(not BASE.startswith("https://"), reason="the site isn't served over HTTPS")
def test_plain_http_is_sent_to_https():
    with httpx.Client(timeout=60) as c:
        r = c.get("http://" + BASE.removeprefix("https://") + "/")
    assert r.status_code in (301, 302, 307, 308) and r.headers["location"].startswith("https://"), r.status_code


# ---------- one throwaway account, erased at the end ----------
def export_file() -> tuple:
    start = datetime(2024, 1, 1, 12)
    rows = [{"endTime": (start + timedelta(hours=7 * i)).strftime("%Y-%m-%d %H:%M"), "artistName": "Smoke Test Band",
             "trackName": f"Check {i % 9}", "msPlayed": 200_000} for i in range(PLAYS)]
    return ("files", ("StreamingHistory_music_0.json", json.dumps(rows).encode(), "application/json"))


def test_sign_up_upload_read_and_erase(site):
    email = f"smoke-{secrets.token_hex(6)}@example.com"
    r = call(site, "POST", "/api/auth/signup", json={"email": email, "password": secrets.token_urlsafe(24)})
    assert r.status_code == 200, r.text
    try:
        if BASE.startswith("https://"):  # a production session cookie: __Host- prefix, Secure, HttpOnly
            cookie = next(c for c in r.headers.get_list("set-cookie") if "ln_session=" in c)
            assert cookie.startswith("__Host-ln_session=") and "secure" in cookie.lower(), cookie.split("=")[0]
            assert "httponly" in cookie.lower()

        r = call(site, "POST", "/api/upload", files=[export_file()])
        assert r.status_code == 200, r.text
        assert r.json()["plays_parsed"] == PLAYS and r.json()["new_profile"] is False

        overview = call(site, "GET", "/api/stats/overview").json()
        assert overview["plays"] == PLAYS and overview["artists"] == 1, overview
        top = call(site, "GET", "/api/stats/top").json()
        assert "Smoke Test Band" in json.dumps(top)
    finally:
        r = call(site, "DELETE", "/api/me")
        assert r.status_code == 200 and r.json() == {"deleted": True}, f"the smoke account {email} wasn't erased"
    assert call(site, "GET", "/api/me").status_code == 401  # logged out, and nothing left to open
