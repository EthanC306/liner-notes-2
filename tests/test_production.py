"""Production mode.

1. The settings the app refuses to start with in production (config.load_settings, in-process).
2. A real uvicorn server started the way the container starts it, with APP_ENV=production, checked from outside:
   host allowlist, HTTPS-only cookies and HSTS even when the proxy doesn't say "https", CSRF, body limits, no API
   docs, no Server header, and logs that hold no passwords, session tokens or OAuth codes.

The server runs from a copy of backend/ and frontend/ in a temp folder, so it never reads the repo's .env (which
outside tests would be loaded) and never touches the real database.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from pathlib import Path

import pytest

import config
from conftest import PASSWORD, make_client
from helpers import live_server

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = "https://linernotes.example.com"
HOST = "linernotes.example.com"
CONFIG_VARS = set(re.findall(r'_(?:raw|str|bool|int|choice|hosts)\("([A-Z0-9_]+)"', (ROOT / "backend" / "config.py")
                             .read_text()))


# ---------- settings the app refuses ----------
@pytest.fixture
def production(monkeypatch):
    """A minimal production environment for config.load_settings(): nothing set but the essentials."""
    for name in CONFIG_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("PUBLIC_URL", PUBLIC)
    return monkeypatch


def test_config_vars_were_found():
    assert {"APP_ENV", "PUBLIC_URL", "DATABASE_URL", "SPOTIFY_FAKE", "CLAUDE_LOCAL", "SMTP_SECURITY"} <= CONFIG_VARS


def test_minimal_production_settings(production):
    s = config.load_settings()
    assert s.is_production and s.https_only and s.public_origin == PUBLIC
    assert s.allowed_hosts == (HOST, "localhost", "127.0.0.1")  # the public name, plus loopback for health checks
    assert s.mail_backend == "disabled" and s.rate_limits_enabled and s.maintenance_enabled
    assert s.hsts_max_age == 63_072_000 and s.sqlite_backup_before_migrate
    assert not s.spotify_fake and not s.claude_local


def test_upload_defaults_fit_a_512_mb_host(production):
    """Render's free plan has 512 MB. A 64 MB file, a 256 MB upload or two exports parsed at once ran it out of
    memory (#47, #28); at these defaults one upload peaks around 410 MB. A real full export still fits: about
    100 MB of JSON, no file over ~12.3 MB."""
    mib = 1024 * 1024
    s = config.load_settings()
    assert s.max_concurrent_uploads == 1
    assert s.max_upload_bytes == 110 * mib
    assert s.max_json_bytes == 24 * mib
    assert s.max_total_json_bytes == 160 * mib
    assert s.max_json_bytes > 13 * mib and s.max_upload_bytes > 100 * mib


@pytest.mark.parametrize("env,message", [
    ({"PUBLIC_URL": None}, "PUBLIC_URL is required"),
    ({"PUBLIC_URL": "http://linernotes.example.com"}, "must use https"),
    ({"PUBLIC_URL": "linernotes.example.com"}, "must look like"),
    ({"PUBLIC_URL": "javascript:alert(1)"}, "must look like"),
    ({"SPOTIFY_FAKE": "1"}, "SPOTIFY_FAKE"),
    ({"CLAUDE_LOCAL": "1"}, "CLAUDE_LOCAL"),
    ({"MAIL_BACKEND": "console"}, "console"),
    ({"MAIL_BACKEND": "memory"}, "memory"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "smtp.example.com"}, "SMTP_FROM"),
    ({"MAIL_BACKEND": "smtp", "SMTP_HOST": "smtp.example.com", "SMTP_FROM": "a@example.com",
      "SMTP_SECURITY": "none"}, "SMTP_SECURITY=none"),
    ({"SPOTIFY_REDIRECT_URI": "http://linernotes.example.com/api/spotify/callback"}, "must use https"),
    ({"SPOTIFY_REDIRECT_URI": "/api/spotify/callback"}, "full URL"),
    ({"APP_ENV": "staging"}, "APP_ENV must be one of"),
    ({"RATE_LIMITS_ENABLED": "maybe"}, "true or false"),
    ({"SESSION_IDLE_DAYS": "0"}, "between"),
    ({"SESSION_IDLE_DAYS": "ten"}, "whole number"),
    ({"MAX_UPLOAD_MB": "100000"}, "between"),
    ({"HSTS_MAX_AGE": "-1"}, "between"),
])
def test_refused_in_production(production, env, message):
    for name, value in env.items():
        if value is None:
            production.delenv(name, raising=False)
        else:
            production.setenv(name, value)
    with pytest.raises(config.ConfigError, match=re.escape(message)):
        config.load_settings()


@pytest.mark.parametrize("env", [
    {"MAIL_BACKEND": "smtp", "SMTP_HOST": "localhost", "SMTP_FROM": "a@example.com", "SMTP_SECURITY": "none"},
    {"PUBLIC_URL": "http://localhost:8000"},  # trying production mode on your own machine
    {"MAIL_BACKEND": "smtp", "SMTP_HOST": "smtp.example.com", "SMTP_FROM": "a@example.com", "SMTP_SECURITY": "ssl"},
])
def test_allowed_in_production(production, env):
    for name, value in env.items():
        production.setenv(name, value)
    config.load_settings()


@pytest.mark.parametrize("given, expected", [
    ("postgres://u:p@db.example:5432/ln", "postgresql+psycopg://u:p@db.example:5432/ln"),
    ("postgresql://u:p@db.example/ln", "postgresql+psycopg://u:p@db.example/ln"),
    ("postgresql+psycopg://u:p@db.example/ln", "postgresql+psycopg://u:p@db.example/ln"),
    ("sqlite:////data/linernotes.db", "sqlite:////data/linernotes.db"),
])
def test_hosted_postgres_urls_use_psycopg(production, monkeypatch, given, expected):
    """Render and friends hand out postgres:// URLs; SQLAlchemy would read them as psycopg2, which isn't installed."""
    monkeypatch.setenv("DATABASE_URL", given)
    assert config.load_settings().database_url == expected


# ---------- a database that would vanish on the next deploy (issue #26) ----------
EPHEMERAL = "SQLite on an ephemeral disk"


@pytest.mark.parametrize("env,warned", [
    ({"RENDER": "true"}, True),  # Render, no DATABASE_URL: the default SQLite file
    ({"RENDER": "true", "DATABASE_URL": "sqlite:////data/linernotes.db"}, True),  # the image's default
    ({"EPHEMERAL_DISK": "1", "DATABASE_URL": "sqlite:////data/linernotes.db"}, True),  # any other wiped disk
    ({"RENDER": "true", "DATABASE_URL": "postgres://u:p@db.example/ln"}, False),  # the live site today
    ({"RENDER": "true", "EPHEMERAL_DISK": "0", "DATABASE_URL": "sqlite:////data/linernotes.db"}, False),  # a Disk
    ({"DATABASE_URL": "sqlite:////data/linernotes.db"}, False),  # docker run on your own machine, CI's smoke run
    ({"APP_ENV": "development", "RENDER": "true"}, False),
])
def test_sqlite_on_an_ephemeral_disk_is_flagged(production, env, warned):
    for name, value in env.items():
        production.setenv(name, value)
    warning = config.load_settings().database_warning
    assert (warning is not None and EPHEMERAL in warning and "EPHEMERAL_DISK=0" in warning) == warned, warning


def test_sqlite_on_an_ephemeral_disk_logs_an_error_at_startup_and_shows_in_readyz(production, monkeypatch, caplog):
    import main

    production.setenv("RENDER", "true")
    production.setenv("DATABASE_URL", "sqlite:////data/linernotes.db")
    monkeypatch.setattr(main.settings, "database_warning", config.load_settings().database_warning)
    with caplog.at_level(logging.ERROR, logger="linernotes"), make_client() as c:  # `with` runs the startup
        body = c.get("/readyz").json()
    assert body["status"] == "ready" and EPHEMERAL in body["warning"]
    assert any(r.levelno == logging.ERROR and EPHEMERAL in r.getMessage() for r in caplog.records)


def test_local_http_production_is_not_https_only(production):
    production.setenv("PUBLIC_URL", "http://localhost:8000")
    assert not config.load_settings().https_only


# ---------- a real production server ----------
@pytest.fixture(scope="module")
def server(tmp_path_factory):
    env = {"APP_ENV": "production", "PUBLIC_URL": PUBLIC, "MAX_UPLOAD_MB": "1"}
    with live_server(tmp_path_factory.mktemp("production"), env, host=HOST) as srv:
        assert not (srv.root / ".env").exists()
        yield srv


APP = {"X-Requested-With": "LinerNotes", "Origin": PUBLIC}


def test_only_its_own_host_names(server):
    with server.client() as c:
        assert c.get("/").status_code == 200
        assert c.get("/", headers={"Host": "evil.example"}).status_code == 400
        assert c.get("/healthz", headers={"Host": "127.0.0.1"}).status_code == 200  # container health check


def test_https_headers_without_a_forwarded_proto(server):
    with server.client() as c:
        r = c.get("/")
    assert r.headers["strict-transport-security"] == "max-age=63072000; includeSubDomains"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["referrer-policy"] == "no-referrer"
    assert "server" not in r.headers and re.fullmatch(r"[0-9a-f]{32}", r.headers["x-request-id"])


@pytest.mark.parametrize("path", ["/api/openapi.json", "/docs", "/redoc", "/api/docs"])
def test_no_api_docs(server, path):
    with server.client() as c:
        assert c.get(path).status_code == 404


def test_cookies_are_host_prefixed_and_secure(server):
    email = f"prod-{uuid.uuid4().hex[:10]}@example.com"
    with server.client(**APP) as c:
        r = c.post("/api/auth/signup", json={"email": email, "password": PASSWORD})
        assert r.status_code == 200, r.text
        (cookie,) = r.headers.get_list("set-cookie")
        attrs = {a.strip().lower() for a in cookie.split(";")[1:]}
        assert cookie.startswith("__Host-ln_session=")
        assert {"secure", "httponly", "path=/", "samesite=lax"} <= attrs
        assert not any(a.startswith("domain") for a in attrs)
        token = cookie.split(";")[0].split("=", 1)[1]
        assert c.get("/api/me", headers={"Cookie": f"__Host-ln_session={token}"}).json()["email"] == email
        # The plain cookie name is never accepted on an HTTPS site (it could have been planted).
        assert c.get("/api/me", headers={"Cookie": f"ln_session={token}"}).status_code == 401


@pytest.mark.parametrize("headers,status", [
    ({}, 403),  # no app header: a plain cross-site form
    ({"X-Requested-With": "LinerNotes", "Origin": "https://evil.example"}, 403),
    ({"X-Requested-With": "LinerNotes", "Origin": "http://linernotes.example.com"}, 403),  # wrong scheme
    ({"X-Requested-With": "LinerNotes", "Sec-Fetch-Site": "cross-site"}, 403),
    (APP, 401),  # gets past CSRF; then it's just a wrong password
])
def test_csrf(server, headers, status):
    with server.client() as c:
        r = c.post("/api/auth/login", json={"email": "nobody@example.com", "password": "x" * 20}, headers=headers)
        assert r.status_code == status


def test_body_limits(server):
    with server.client(**APP) as c:
        big = b"x" * (1024 * 1024 + 4096)
        r = c.post("/api/upload", files=[("files", ("StreamingHistory_music_0.json", big, "application/json"))])
        assert r.status_code == 413
        assert c.post("/api/auth/login", content=b"{" + b" " * (1024 * 1024) + b"}",  # over the 1 MiB JSON limit
                      headers={"Content-Type": "application/json"}).status_code == 413


def test_logs_hold_no_secrets(server):
    email = f"logs-{uuid.uuid4().hex[:10]}@example.com"
    state, code = "STATE" + uuid.uuid4().hex, "CODE" + uuid.uuid4().hex
    with server.client(**APP) as c:
        r = c.post("/api/auth/signup", json={"email": email, "password": PASSWORD})
        token = r.headers["set-cookie"].split(";")[0].split("=", 1)[1]
        c.post("/api/auth/login", json={"email": email, "password": "wrong " + PASSWORD})
        c.post("/api/auth/forgot", json={"email": email})
        c.get("/api/spotify/callback", params={"state": state, "code": code})
        c.get("/no-such-page", params={"token": "TOK" + token})
    time.sleep(0.5)  # let the access log flush
    logs = server.logs()
    assert "/api/spotify/callback" in logs  # the access log is on...
    for secret in (PASSWORD, token, state, code, email):
        assert secret not in logs, secret[:12]  # ...but holds none of these
