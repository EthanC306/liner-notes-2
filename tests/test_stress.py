"""Load and concurrency against a real server: pytest -m stress (left out of the default run).

Dozens of listeners at once, each from an address of their own (X-Forwarded-For through the trusted proxy), doing
what people do: sign up, upload an export, browse, make a mixtape, log out and in, download their data, delete the
account. Three uvicorn workers share one database, as a multi-worker deployment would, with rate limits on.
Nothing may fail with a server error, and nothing may be lost, duplicated or left behind.

With TEST_DATABASE_URL pointing at Postgres the server uses a fresh Postgres database; otherwise SQLite.
STRESS_USERS sets how many listeners run at once (default 48).
"""
from __future__ import annotations

import json
import os
import random
import statistics
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

from conftest import PASSWORD
from helpers import BASIC_NAME, basic_rows, live_server

pytestmark = pytest.mark.stress

PUBLIC = "https://linernotes.example.com"
USERS = int(os.environ.get("STRESS_USERS", "48"))
READS = ["/api/me", "/api/stats/overview", "/api/stats/top", "/api/stats/timeline", "/api/stats/clock",
         "/api/stats/decades", "/api/stats/repeats", "/api/stats/ghosts", "/api/stats/skips", "/api/mixtapes",
         "/api/artists?q=band"]
UPLOAD_ATTEMPTS = 12  # the per-address upload limit, so retrying never turns into a 429
AUTH_ATTEMPTS = 4  # signup and login share a limit of 10 a minute per address


@pytest.fixture(scope="module")
def database_url(tmp_path_factory):
    admin_url = os.environ.get("TEST_DATABASE_URL", "")
    if not admin_url.startswith("postgresql"):
        yield f"sqlite:///{tmp_path_factory.mktemp('stress-db') / 'stress.db'}"
        return
    name = f"ln_stress_{uuid.uuid4().hex[:12]}"  # generated here, so safe in the statement
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    try:
        yield sa.make_url(admin_url).set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="module")
def server(tmp_path_factory, database_url):
    env = {"APP_ENV": "production", "PUBLIC_URL": PUBLIC, "DATABASE_URL": database_url}
    with live_server(tmp_path_factory.mktemp("stress"), env, host="linernotes.example.com", workers=3) as srv:
        yield srv
        assert "Traceback" not in srv.logs(), srv.logs()[-5000:]


@pytest.fixture(scope="module")
def db(database_url):
    """A direct look at the server's database, to check what the API can't show (rows left behind)."""
    engine = sa.create_engine(database_url, poolclass=NullPool)
    yield engine
    engine.dispose()


class Listener:
    """One person: their own address and their own session cookie. The cookie is managed by hand because it's
    Secure (__Host-) and the test talks plain HTTP to the server, as a TLS-terminating proxy would."""

    def __init__(self, server, n: int):
        self.client = server.client(**{"X-Requested-With": "LinerNotes", "Origin": PUBLIC,
                                       "X-Forwarded-For": f"10.{n // 200}.{n % 200}.7", "X-Forwarded-Proto": "https"})
        self.token: str | None = None
        self.timings: list[tuple[str, int, float]] = []

    def call(self, method: str, path: str, *, step: str | None = None, **kw):
        headers = kw.pop("headers", {})
        if self.token:
            headers["Cookie"] = f"__Host-ln_session={self.token}"
        start = time.perf_counter()
        r = self.client.request(method, path, headers=headers, **kw)
        self.timings.append((step or path.split("?")[0], r.status_code, time.perf_counter() - start))
        for cookie in r.headers.get_list("set-cookie"):
            if cookie.startswith("__Host-ln_session="):
                self.token = cookie.split(";")[0].split("=", 1)[1].strip('"') or None
        return r

    def call_retrying(self, method: str, path: str, *, attempts: int, **kw):
        """call(), but while the server answers 503 (busy: uploads or password checks are queued to the brim), wait
        as its Retry-After says, with backoff and jitter and at most 4 s, then try again, like a patient person.
        At most `attempts` tries, which keeps the retries inside the rate limits."""
        for attempt in range(attempts):
            r = self.call(method, path, **kw)
            if r.status_code != 503:
                return r
            wait = min(4.0, float(r.headers["retry-after"]), 0.25 * 2 ** attempt)
            time.sleep(wait * random.uniform(0.5, 1.0))
        return r

    def sign_up(self, email: str):
        r = self.call_retrying("POST", "/api/auth/signup", attempts=AUTH_ATTEMPTS,
                               json={"email": email, "password": PASSWORD})
        assert r.status_code == 200, r.text
        return r

    def log_in(self, email: str):
        r = self.call_retrying("POST", "/api/auth/login", attempts=AUTH_ATTEMPTS,
                               json={"email": email, "password": PASSWORD})
        assert r.status_code == 200, r.text
        return r

    def upload(self, files: list[tuple]):
        return self.call_retrying("POST", "/api/upload", step="upload", attempts=UPLOAD_ATTEMPTS, files=files)


def history_file(rows: list[dict]) -> tuple:
    return ("files", (BASIC_NAME, json.dumps(rows).encode(), "application/json"))


def playlist_file(n: int) -> tuple:
    items = [{"track": {"trackName": f"Song {i}", "artistName": "Tab Band"}} for i in range(n)]
    return ("files", ("Playlist1.json", json.dumps({"playlists": [{"name": "Tabs", "items": items}]}).encode(),
                      "application/json"))


def report(listeners: list[Listener]) -> Counter:
    """Print status counts and per-step latency; return the status counts."""
    statuses, by_step = Counter(), {}
    for who in listeners:
        for step, status, seconds in who.timings:
            statuses[status] += 1
            by_step.setdefault(step, []).append(seconds)
    print(f"\n{sum(statuses.values())} requests: {dict(sorted(statuses.items()))}")
    for step, times in sorted(by_step.items()):
        times.sort()
        p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
        print(f"  {step:24} n={len(times):4}  p50={statistics.median(times) * 1000:6.0f} ms"
              f"  p95={p95 * 1000:6.0f} ms  max={times[-1] * 1000:6.0f} ms")
    return statuses


# ---------- many people at once ----------
def journey(server, n: int, export: list[dict]) -> Listener:
    me = Listener(server, n)
    email = f"stress-{n}-{uuid.uuid4().hex[:8]}@example.com"
    me.sign_up(email)
    r = me.upload([history_file(export)])
    assert r.status_code == 200 and r.json()["plays_parsed"] == len(export), r.text
    for path in READS:
        assert me.call("GET", path).status_code == 200, path
    slug = me.call("POST", "/api/mixtape", json={"title": f"Mix {n}", "tracks": [
        {"track": "Song 1", "artist": "Stress Band"}]}).json()["slug"]
    assert [m["slug"] for m in me.call("GET", "/api/mixtapes").json()] == [slug]
    assert me.call("POST", "/api/auth/logout").status_code == 200
    assert me.call("GET", "/api/me").status_code == 401
    me.log_in(email)
    data = json.loads(me.call("GET", "/api/me/export").content)
    assert len(data["plays"]) == len(export) and data["account"]["email"] == email  # every play, none twice
    assert me.call("DELETE", "/api/me").json() == {"deleted": True}
    assert me.call("GET", "/api/me").status_code == 401
    me.client.close()
    return me


def test_many_listeners_at_once(server, db):
    export = basic_rows(600, artist="Stress Band", songs=40)
    with ThreadPoolExecutor(USERS) as pool:
        listeners = list(pool.map(lambda n: journey(server, n, export), range(USERS)))
    statuses = report(listeners)
    assert not [s for s in statuses if s >= 500 and s != 503], statuses  # 503 = "busy, retry", by design
    with db.connect() as conn:  # every account was erased, and its history with it
        assert conn.execute(sa.text("SELECT count(*) FROM plays WHERE artist = 'Stress Band'")).scalar() == 0
        assert conn.execute(sa.text("SELECT count(*) FROM accounts WHERE email LIKE 'stress-%'")).scalar() == 0


def test_a_burst_of_reads(server):
    readers = [Listener(server, 10_000 + n) for n in range(20)]
    for n, who in enumerate(readers):
        who.sign_up(f"burst-{n}-{uuid.uuid4().hex[:6]}@example.com")

    def hammer(who):
        return [who.call("GET", "/api/me").status_code for _ in range(25)]

    with ThreadPoolExecutor(20) as pool:
        codes = [c for batch in pool.map(hammer, readers) for c in batch]
    report(readers)
    assert Counter(codes) == {200: 500}


# ---------- one person, many tabs ----------
def test_one_export_from_five_tabs_at_once_merges_cleanly(server):
    """The same plays, in five different orders, with the same playlist: before uploads to one profile were stored
    one at a time, this deadlocked on Postgres (a 500) and doubled the playlists."""
    owner = Listener(server, 9000)
    owner.sign_up(f"tabs-{uuid.uuid4().hex[:8]}@example.com")
    rows = basic_rows(800, artist="Tab Band", songs=800)
    orders = [rows, rows[::-1], rows[400:] + rows[:400], rows[::2] + rows[1::2], rows[::-2] + rows[-2::-2]]
    barrier = threading.Barrier(len(orders))

    def tab(k):
        who = Listener(server, 9001 + k)  # a tab per address, so the per-address upload limit stays out of it
        who.token = owner.token
        barrier.wait()
        return who.upload([history_file(orders[k]), playlist_file(40)]).status_code

    with ThreadPoolExecutor(len(orders)) as pool:
        assert list(pool.map(tab, range(len(orders)))) == [200] * len(orders)
    assert owner.call("GET", "/api/stats/overview").json()["plays"] == 800
    data = json.loads(owner.call("GET", "/api/me/export").content)
    assert len(data["plays"]) == 800 and len(data["playlist_tracks"]) == 40


def test_erasing_an_account_while_its_uploads_are_running(server, db):
    """Someone with history deletes their account while re-uploading their export from other tabs. Each upload
    either finished first (and is erased with the rest), was cut off by the erasure (409), or arrived after it, when
    its cookie no longer opened anything (so it starts a new guest profile, like any upload without a session).
    No 500s, and nothing of the erased profile left behind. (Before the erasure took the profile lock, it deadlocked
    with the re-upload on Postgres: each waited for rows the other had deleted or locked.)"""
    tables = ("plays", "playlist_tracks", "sessions", "accounts", "mixtapes", "local_tags", "spotify_snapshots")

    def history(k):
        return [history_file(basic_rows(3000, artist="Erase Band", start=datetime(2020 + k, 1, 1))), playlist_file(100)]

    for round_ in range(4):
        owner = Listener(server, 12_000 + round_)
        email = f"erase-{uuid.uuid4().hex[:8]}@example.com"
        owner.sign_up(email)
        assert owner.upload(history(1)).status_code == 200  # what they uploaded before
        with db.connect() as conn:
            pid = conn.execute(sa.text("SELECT profile_id FROM accounts WHERE email = :e"), {"e": email}).scalar()
        barrier = threading.Barrier(4)

        def tab(k, round_=round_, owner=owner, barrier=barrier):
            who = Listener(server, 12_100 + 10 * round_ + k)
            who.token = owner.token
            barrier.wait()
            if k == 0:
                time.sleep(0.05)  # let the uploads get going
                return who.call("DELETE", "/api/me").status_code, None
            r = who.upload(history(k))  # tab 1 sends the same export again
            return r.status_code, r.json().get("new_profile")

        with ThreadPoolExecutor(4) as pool:
            outcomes = list(pool.map(tab, range(4)))
        assert outcomes[0] == (200, None), outcomes
        assert {code for code, _ in outcomes[1:]} <= {200, 409}, outcomes
        with db.connect() as conn:
            assert conn.execute(sa.text("SELECT count(*) FROM profiles WHERE id = :p"), {"p": pid}).scalar() == 0
            for table in tables:
                assert conn.execute(sa.text(f"SELECT count(*) FROM {table} WHERE profile_id = :p"),
                                    {"p": pid}).scalar() == 0, table
                assert conn.execute(sa.text(f"SELECT count(*) FROM {table} "  # no orphans anywhere
                                            "WHERE profile_id NOT IN (SELECT id FROM profiles)")).scalar() == 0, table


# ---------- attackers ----------
def test_password_guessing_from_many_addresses_is_still_locked_out(server):
    """Spreading guesses over many IPs dodges the per-IP limit, but not the per-account lockout."""
    owner = Listener(server, 20_000)
    email = f"target-{uuid.uuid4().hex[:8]}@example.com"
    owner.sign_up(email)

    def guess(n):
        return Listener(server, 20_001 + n).call("POST", "/api/auth/login",
                                                 json={"email": email, "password": f"guess number {n} for you"})

    with ThreadPoolExecutor(10) as pool:
        codes = Counter(r.status_code for r in pool.map(guess, range(30)))
    assert codes[200] == 0 and codes[429] > 0, codes
    assert set(codes) <= {401, 429, 503}, codes  # 503: shed before any check, so not a guess either
