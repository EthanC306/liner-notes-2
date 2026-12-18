"""HTTP-level defenses: security headers on every kind of response, CSRF on every state-changing route, body
size limits, error containment, request IDs, health checks and the global per-IP limit."""
import json
import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

import main
import middleware
import ratelimit
from conftest import PASSWORD, make_client, unique_email
from helpers import api_operations

PATH_PARAMS = {"{slug}": "abcdefgh", "{tag_id}": "1"}


def fill(path: str) -> str:
    for name, value in PATH_PARAMS.items():
        path = path.replace(name, value)
    return path


UNSAFE = [(method, fill(path)) for method, path in api_operations() if method != "GET"]


def parse_csp(value: str) -> dict[str, list[str]]:
    directives = {}
    for part in value.split(";"):
        name, *sources = part.split()
        directives[name] = sources
    return directives


# ---------- CSRF ----------
def test_route_inventory_is_complete():
    assert len(UNSAFE) >= 20  # a sanity check that the inventory below really covers the API
    assert ("POST", "/api/auth/login") in UNSAFE and ("POST", "/api/spotify/start") in UNSAFE


def test_api_routes_are_all_documented():
    """The route inventories come from the OpenAPI schema, so no /api route may be hidden from it."""
    hidden = [r.path for r in main.app.routes
              if isinstance(r, APIRoute) and r.path.startswith("/api/") and not r.include_in_schema]
    for included in (r for r in main.app.routes if type(r).__name__ == "_IncludedRouter"):
        hidden += [r.path for r in included.original_router.routes
                   if isinstance(r, APIRoute) and not r.include_in_schema]
    assert hidden == []


@pytest.mark.parametrize("method,path", UNSAFE)
def test_every_state_changing_route_needs_the_app_header(anon, method, path):
    """A cross-site form post or a script on another site can't set X-Requested-With: every unsafe route
    refuses before doing anything, logged in or not."""
    r = anon.request(method, path, json={})
    assert r.status_code == 403, (method, path, r.status_code)
    assert "didn't come from the Liner Notes app" in r.json()["detail"]


@pytest.mark.parametrize("headers,allowed", [
    ({"Origin": "https://evil.example"}, False),
    ({"Origin": "null"}, False),
    ({"Origin": "http://testserver.evil.example"}, False),
    ({"Origin": "https://testserver"}, False),  # right host, wrong scheme
    ({"Sec-Fetch-Site": "cross-site"}, False),
    ({"Sec-Fetch-Site": "same-site"}, False),  # a sibling subdomain is a different party
    ({"Origin": "http://testserver"}, True),
    ({"Origin": "http://TESTSERVER:80"}, True),
    ({"Sec-Fetch-Site": "same-origin"}, True),
    ({"Sec-Fetch-Site": "none"}, True),
    ({}, True),
])
def test_origin_and_fetch_metadata_checks(client, headers, allowed):
    r = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "x" * 20}, headers=headers)
    assert (r.status_code != 403) == allowed, (headers, r.status_code)


def test_public_url_origin_is_accepted(client, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "public_url", "https://linernotes.example.com")
    r = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "x" * 20},
                    headers={"Origin": "https://linernotes.example.com"})
    assert r.status_code == 401


def test_safe_methods_pass_without_the_header(anon):
    assert anon.get("/api/spotify/status").status_code == 200
    assert anon.head("/").status_code in (200, 405)


# ---------- security headers ----------
PATHS = ["/", "/stats/top", "/static/app.js", "/static/vendor/chart.umd.min.js", "/static/styles.css",
         "/api/me", "/api/spotify/status", "/api/nope", "/healthz", "/nope/nope", "/static/missing.js"]


@pytest.mark.parametrize("path", PATHS)
def test_security_headers_on_every_response(client, path):
    r = client.get(path)
    h = r.headers
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
    assert h["referrer-policy"] == "no-referrer"
    assert h["cross-origin-opener-policy"] == "same-origin"
    assert h["cross-origin-resource-policy"] == "same-origin"
    assert "camera=()" in h["permissions-policy"] and "geolocation=()" in h["permissions-policy"]
    assert re.fullmatch(r"[0-9a-f]{32}", h["x-request-id"])
    assert "strict-transport-security" not in h  # only over HTTPS
    csp = parse_csp(h["content-security-policy"])
    assert csp["default-src"] == ["'self'"] and csp["script-src"] == ["'self'"]
    assert csp["object-src"] == csp["frame-ancestors"] == csp["base-uri"] == ["'none'"]
    assert csp["form-action"] == ["'self'"] and csp["connect-src"] == ["'self'"]
    flat = " ".join(" ".join(v) for v in csp.values())
    assert "'unsafe-eval'" not in flat and "*" not in csp["img-src"]
    assert "'unsafe-inline'" not in csp["script-src"] + csp["style-src"]


def test_cache_control(client):
    assert client.get("/api/spotify/status").headers["cache-control"] == "no-store"
    assert client.get("/api/me").headers["cache-control"] == "no-store"
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"


def test_hsts_over_https():
    with make_client(https=True) as c:
        value = c.get("/").headers["strict-transport-security"]
    assert value == "max-age=63072000; includeSubDomains"


def test_static_files_have_the_right_types(client):
    assert client.get("/static/app.js").headers["content-type"].startswith(("text/javascript", "application/javascript"))
    assert client.get("/static/styles.css").headers["content-type"].startswith("text/css")
    assert client.get("/static/vendor/fonts/fraunces-latin-opsz-normal.woff2").headers["content-type"] == "font/woff2"


# ---------- errors ----------
def test_unhandled_errors_leak_nothing(client, user, monkeypatch):
    import auth

    def boom(*_args, **_kwargs):
        raise RuntimeError("SELECT secret FROM internals -- /srv/app/config.py line 42")
    monkeypatch.setattr(auth, "profile_summary", boom)
    r = client.get("/api/me")
    assert r.status_code == 500
    assert "secret" not in r.text and "Traceback" not in r.text and "config.py" not in r.text
    assert r.headers["x-request-id"] in r.json()["detail"]  # a reference to find the log line by
    assert r.headers["x-content-type-options"] == "nosniff"  # headers survive the crash


def test_validation_errors_do_not_echo_input(client):
    secret = "my-very-secret-password-" * 60
    r = client.post("/api/auth/login", json={"email": "a@example.com", "password": secret})
    assert r.status_code == 422
    assert "my-very-secret" not in r.text
    body = r.json()
    assert isinstance(body["detail"], str) and "password" in body["detail"]
    assert all("input" not in e for e in body["errors"])


def test_malformed_json_is_a_clean_400_level_error(client):
    r = client.post("/api/auth/login", content=b"{not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 422 and "detail" in r.json()


def test_json_body_limit(client):
    big = json.dumps({"email": "a@example.com", "password": "x" * (1024 * 1024 + 10)})
    r = client.post("/api/auth/login", content=big, headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_export_route_allows_a_bigger_body(client):
    tracks = [{"track": f"Song {i} " + "x" * 200, "artist": "Artist " + "y" * 30, "uri": None} for i in range(8000)]
    body = json.dumps({"tracks": tracks})
    assert 1024 * 1024 < len(body) < 4 * 1024 * 1024
    r = client.post("/api/actions/export", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 200 and r.text.count("\n") >= 8000


def test_not_found_and_wrong_method(client):
    assert client.get("/api/definitely-not-here").status_code == 404
    assert client.get("/api/auth/login").status_code == 405
    assert client.get("/docs").status_code == 404 and client.get("/redoc").status_code == 404
    assert client.get("/api/openapi.json").status_code == 200  # outside production only


@pytest.mark.parametrize("path", ["/static/../backend/config.py", "/static/%2e%2e/backend/config.py",
                                  "/static/..%2fbackend%2fconfig.py", "/static/%2e%2e%2f.env", "/static//etc/passwd"])
def test_static_files_cannot_escape_their_folder(client, path):
    r = client.get(path)
    assert r.status_code == 404
    assert "load_settings" not in r.text and "SPOTIFY" not in r.text and "root:" not in r.text


def test_app_pages_and_unknown_sections(client):
    for path in ("/home", "/stats", "/stats/top", "/social/you", "/explore/anything-goes"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), path
    assert client.get("/admin").status_code == 404
    r = client.get("/stats/<script>alert(1)</script>")
    assert "<script>alert(1)</script>" not in r.text  # the page is static; nothing from the URL is echoed


def test_guess_pages_load_on_refresh(client):
    for path in ("/guess", "/guess/artists"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html"), path


# ---------- request IDs ----------
def test_request_ids(client):
    assert client.get("/healthz", headers={"X-Request-ID": "abc-123.x_y"}).headers["x-request-id"] == "abc-123.x_y"
    for bad in ("a" * 65, "has space", "semi;colon", "slash/es"):
        rid = client.get("/healthz", headers={"X-Request-ID": bad}).headers["x-request-id"]
        assert rid != bad and re.fullmatch(r"[0-9a-f]{32}", rid)


# ---------- health ----------
def test_health_checks(client, monkeypatch):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}
    monkeypatch.setenv("RENDER_GIT_COMMIT", "1fe54a2" * 5)  # on Render: the commit it runs, for the deploy job
    assert client.get("/healthz").json() == {"status": "ok", "version": "1fe54a2" * 5}

    class DeadEngine:
        def connect(self):
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))
    monkeypatch.setattr(main, "engine", DeadEngine())
    r = client.get("/readyz")
    assert r.status_code == 503 and r.json() == {"status": "unavailable"} and "refused" not in r.text


# ---------- global per-IP API limit ----------
def test_global_api_limit_per_ip(monkeypatch):
    monkeypatch.setitem(ratelimit.LIMITS, "api", ratelimit.Limit(5, 60))
    with make_client(ip="198.51.100.20") as c:
        codes = [c.get("/api/spotify/status").status_code for _ in range(6)]
        assert codes == [200] * 5 + [429]
        r = c.get("/api/spotify/status")
        assert int(r.headers["retry-after"]) >= 1 and r.json()["detail"].startswith("Too many requests")
        assert c.get("/").status_code == 200  # pages and static files aren't counted
    with make_client(ip="198.51.100.21") as other:
        assert other.get("/api/spotify/status").status_code == 200  # another address has its own budget


def test_ipv6_clients_share_a_budget_per_64(monkeypatch):
    monkeypatch.setitem(ratelimit.LIMITS, "api", ratelimit.Limit(3, 60))
    for i in range(3):
        with make_client(ip=f"2001:db8:aa:bb::{i + 1}") as c:
            assert c.get("/api/spotify/status").status_code == 200
    with make_client(ip="2001:db8:aa:bb:ffff::99") as c:  # same /64, new address: no fresh budget
        assert c.get("/api/spotify/status").status_code == 429
    with make_client(ip="2001:db8:aa:cc::1") as c:  # a different /64
        assert c.get("/api/spotify/status").status_code == 200


# ---------- per-profile write limit ----------
def test_mixtape_and_local_tag_writes_share_a_per_profile_limit(monkeypatch, client, user, new_client):
    """Saving and deleting mixtapes and local tags count against one per-profile budget ("write"). Reads don't,
    and other profiles keep their own budget."""
    monkeypatch.setitem(ratelimit.LIMITS, "write", ratelimit.Limit(4, 60))
    tag = {"artist": "Band", "city": "Athens"}
    mix = {"title": "Mix", "tracks": [{"track": "Song", "artist": "Band"}]}
    tag_id = client.post("/api/local", json=tag).json()[0]["id"]
    slug = client.post("/api/mixtape", json=mix).json()["slug"]
    assert client.delete(f"/api/local/{tag_id}").status_code == 200
    assert client.delete(f"/api/mixtape/{slug}").status_code == 200
    for r in (client.post("/api/local", json=tag), client.post("/api/mixtape", json=mix),
              client.delete(f"/api/mixtape/{slug}"), client.delete(f"/api/local/{tag_id}")):
        assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
    assert client.get("/api/mixtapes").status_code == 200  # reads aren't counted
    other = new_client()
    other.post("/api/auth/signup", json={"email": unique_email("other"), "password": PASSWORD, "name": "Other"})
    assert other.post("/api/local", json=tag).status_code == 200


# ---------- canonical host (development only) ----------
def test_canonical_host_redirect_is_dev_only_and_not_open(monkeypatch):
    from fastapi import FastAPI
    from config import settings
    inner = FastAPI()

    @inner.get("/{path:path}")
    def anything(path: str):
        return {"path": path}

    monkeypatch.setattr(settings, "spotify_redirect_uri", "http://127.0.0.1:8000/api/spotify/callback")
    monkeypatch.setattr(settings, "env", "development")
    with TestClient(middleware.CanonicalHostMiddleware(inner), base_url="http://localhost:8000") as c:
        r = c.get("/stats/top?x=1", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "http://127.0.0.1:8000/stats/top?x=1"
        assert c.get("/api/me", follow_redirects=False).status_code == 200  # API calls are never redirected
        assert c.get("/", headers={"Host": "evil.example:8000"}, follow_redirects=False).status_code == 200
        assert c.get("/", headers={"Host": "localhost:9999"}, follow_redirects=False).status_code == 200
    monkeypatch.setattr(settings, "env", "production")
    with TestClient(middleware.CanonicalHostMiddleware(inner), base_url="http://localhost:8000") as c:
        assert c.get("/stats", follow_redirects=False).status_code == 200
