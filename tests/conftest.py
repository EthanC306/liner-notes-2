"""Shared test setup. The environment is fixed here, before the app is imported, so every test sees:

* APP_ENV=test: the repo's .env (with real keys) is never read, mail goes to an in-memory outbox, and the
  background threads (maintenance, metadata lookups) stay off unless a test starts them.
* A throwaway database: SQLite in a temp folder, or Postgres when TEST_DATABASE_URL is set (CI runs both).
  The schema is built by the real migrations, the same way production builds it.
* No network: a test that tries to reach the internet fails at once instead of being slow and flaky.
  Loopback stays open for the live-server tests and local Postgres.

Run: pytest            (everything except the slow stress suite; see pytest.ini)
     pytest -m stress  (concurrency and load against a real uvicorn server)
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="linernotes-tests-"))

os.environ.update({
    "APP_ENV": "test",
    "DATABASE_URL": os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{TMP / 'test.db'}",
    "ANTHROPIC_API_KEY": "",  # never call Claude...
    "CLAUDE_LOCAL": "",  # ...or the local Claude Code CLI
    "SPOTIFY_FAKE": "", "SPOTIFY_CLIENT_ID": "", "SPOTIFY_CLIENT_SECRET": "", "SPOTIFY_REDIRECT_URI": "",
    "PUBLIC_URL": "", "ALLOWED_HOSTS": "", "SMTP_HOST": "", "MAIL_BACKEND": "memory",
    "MAINTENANCE_ENABLED": "0", "ENRICHMENT_ENABLED": "0", "MUSICBRAINZ_ENABLED": "0", "RATE_LIMITS_ENABLED": "1",
})
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tests"))

# ---------- no network ----------
_LOOPBACK = {"127.0.0.1", "::1", "localhost", "testserver"}
_real_connect, _real_connect_ex = socket.socket.connect, socket.socket.connect_ex


def _check_address(sock: socket.socket, address) -> None:
    if sock.family == getattr(socket, "AF_UNIX", None):
        return
    host = address[0] if isinstance(address, tuple) else address
    if host not in _LOOPBACK:
        raise RuntimeError(f"Tests must not reach the network (tried to connect to {address!r}). Mock it.")


def _guarded_connect(self, address):
    _check_address(self, address)
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    _check_address(self, address)
    return _real_connect_ex(self, address)


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex


# ---------- the database and the demo data ----------
@pytest.fixture(scope="session", autouse=True)
def _demo_data():
    """Generate the sample exports into the temp folder (never into the working tree) and seed the shared
    metadata cache the stats rely on. Seeding runs init_db(), so this also proves the migrations build a
    working schema from nothing."""
    script = ROOT / "scripts" / "make_sample_export.py"
    subprocess.run([sys.executable, str(script), "--seed-db"], cwd=TMP, check=True, env=os.environ,
                   capture_output=True)
    subprocess.run([sys.executable, str(script), "--friend"], cwd=TMP, check=True, env=os.environ,
                   capture_output=True)
    import main
    main.ROOT = TMP  # where the demo endpoint looks for the sample exports
    yield


@pytest.fixture(autouse=True)
def _fresh_state():
    """Each test starts with empty rate-limit buckets, AI answer cache and outbox."""
    import mailer
    import ratelimit
    import recommend
    ratelimit.limiter.reset()
    recommend.answers.clear()
    mailer.outbox.clear()
    yield


# ---------- clients ----------
APP_HEADERS = {"X-Requested-With": "LinerNotes"}  # what app.js sends with every request


def make_client(*, https: bool = False, headers: dict | None = None, ip: str = "testclient"):
    from fastapi.testclient import TestClient

    import main
    return TestClient(main.app, base_url="https://testserver" if https else "http://testserver",
                      headers={**APP_HEADERS, **(headers or {})}, client=(ip, 50000))


@pytest.fixture
def client():
    """A browser: its own cookie jar, sending the app's CSRF header like app.js does."""
    with make_client() as c:
        yield c


@pytest.fixture
def new_client():
    """A factory for extra browsers in one test (two users, an attacker, ...)."""
    made = []

    def factory(**kwargs):
        c = make_client(**kwargs)
        c.__enter__()
        made.append(c)
        return c
    yield factory
    for c in made:
        c.__exit__(None, None, None)


@pytest.fixture
def anon():
    """A client that does NOT send the CSRF header: a plain cross-site form, or a script on another site."""
    from fastapi.testclient import TestClient

    import main
    with TestClient(main.app) as c:
        yield c


# ---------- isolated databases ----------
@pytest.fixture(params=["sqlite", "postgresql"])
def blank_url(request, tmp_path):
    """An empty database of each kind, for tests that need exact control of every row. The Postgres case runs only
    when TEST_DATABASE_URL points at a server; its database is created here and dropped afterwards."""
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'test.db'}"
        return
    admin_url = os.environ.get("TEST_DATABASE_URL", "")
    if not admin_url.startswith("postgresql"):
        pytest.skip("set TEST_DATABASE_URL to a Postgres server to run this on Postgres too")
    name = f"ln_test_{uuid.uuid4().hex[:12]}"  # generated here, so safe to put in the statement below
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    try:
        yield sa.make_url(admin_url).set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


# ---------- data ----------
PASSWORD = "amber falcon over quiet dunes"  # 29 characters, no common base: passes the policy


def unique_email(prefix: str = "user") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


@pytest.fixture
def user(client):
    """A logged-in account on `client`: {"email", "password", "profile"}."""
    email = unique_email()
    r = client.post("/api/auth/signup", json={"email": email, "password": PASSWORD, "name": "Tester"})
    assert r.status_code == 200, r.text
    return {"email": email, "password": PASSWORD, "profile": r.json()}


@pytest.fixture
def demo(client):
    """`client` opened the shared demo. Returns the /api/demo response (with the demo friend's share code)."""
    r = client.post("/api/demo")
    assert r.status_code == 200, r.text
    return r.json()
