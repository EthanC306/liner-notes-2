"""Log in with Spotify and quick setup: the OAuth 2.0 authorization code flow with PKCE, checked against RFC 6749,
RFC 7636 and RFC 9700 (OAuth 2.0 Security Best Current Practice).

Spotify is replaced by FakeSpotify, which records every call. That lets the tests check what the app sent (the PKCE
verifier, the redirect URI) and, for every refused callback, that the authorization code was never redeemed.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from sqlalchemy import String, func, or_, select

import middleware
import security
import spotify
from config import settings
from conftest import PASSWORD, unique_email
from db import (Account, ArtistImage, AuthSession, Base, OAuthState, PlaylistTrack, Profile, RecentPlay, SessionLocal,
                SpotifyLogin, SpotifySnapshot, SpotifyToken, delete_profile, utcnow)
from helpers import basic_rows, upload_files

REDIRECT = "http://testserver/api/spotify/callback"
CONNECTED = "/home?spotify=connected"


def failed(code: str) -> str:
    """Where a refused callback sends the browser: a fixed page and a fixed code, nothing from the request."""
    return f"/?spotify_error={code}"


class FakeSpotify:
    """Spotify's token endpoint and Web API, in memory. Each instance is a different Spotify user."""

    def __init__(self):
        self.me = {"id": f"sp{uuid.uuid4().hex[:16]}", "display_name": "Spotify Listener"}
        song = {"name": "Song", "artists": [{"name": "Band"}], "uri": "spotify:track:" + "a" * 22,
                "album": {"name": "Album", "release_date": "2019-04-01",
                          "images": [{"url": "https://i.scdn.co/image/big"}, {"url": "https://i.scdn.co/image/small"}]}}
        self.tracks = [song]
        self.artists = [{"name": "Band", "genres": ["indie"], "images": [{"url": "https://i.scdn.co/image/band"}]}]
        self.recent = [{"played_at": "2024-05-01T10:00:00.000Z", "track": song}]
        self.playlists: list = []
        self.pages: dict = {}  # "/playlists/<id>/items" -> one page of items
        self.exchanges: list = []  # (code, redirect_uri, code_verifier) of every token request
        self.calls: list = []  # (token, path, params) of every Web API request
        self.exchange_error: Exception | None = None
        self.api_error: Exception | None = None
        self.refreshes: list = []  # refresh tokens used by the background sync
        self.refresh_error: Exception | None = None

    def exchange_code(self, code: str, redirect_uri: str, code_verifier: str) -> spotify.Tokens:
        self.exchanges.append((code, redirect_uri, code_verifier))
        if self.exchange_error:
            raise self.exchange_error
        return spotify.Tokens(f"access-token-for-{code}", f"refresh-token-{len(self.exchanges)}")  # stored: unlike the code

    def refresh_access(self, refresh_token: str) -> spotify.Tokens:
        self.refreshes.append(refresh_token)
        if self.refresh_error:
            raise self.refresh_error
        return spotify.Tokens(f"access-from-{refresh_token}", None)

    def api_get(self, token: str, path: str, **params) -> dict:
        self.calls.append((token, path, params))
        if self.api_error:
            raise self.api_error
        if path == "/me":
            return dict(self.me)
        if path.startswith("/playlists/"):
            return self.pages.get(path, {"items": []})
        lists = {"/me/top/tracks": self.tracks, "/me/top/artists": self.artists,
                 "/me/player/recently-played": self.recent, "/me/playlists": self.playlists}
        assert path in lists, f"unexpected Spotify call {path}"
        return {"items": lists[path]}


@pytest.fixture
def fake(monkeypatch):
    """Spotify configured as with real keys, and answered by a FakeSpotify."""
    monkeypatch.setattr(settings, "spotify_client_id", "test-client-id")
    monkeypatch.setattr(settings, "spotify_client_secret", "test-client-secret")
    monkeypatch.setattr(settings, "spotify_redirect_uri", REDIRECT)
    monkeypatch.setattr(settings, "spotify_fake", False)
    double = FakeSpotify()
    monkeypatch.setattr(spotify, "exchange_code", double.exchange_code)
    monkeypatch.setattr(spotify, "api_get", double.api_get)
    monkeypatch.setattr(spotify, "refresh_access", double.refresh_access)
    return double


def authorize(client) -> dict:
    """Start a login. Returns the query of the Spotify authorize URL the page would open."""
    r = client.post("/api/spotify/start")
    assert r.status_code == 200, r.text
    url = urlsplit(r.json()["url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "accounts.spotify.com", "/authorize")
    return dict(parse_qsl(url.query, strict_parsing=True))


def come_back(client, **query) -> str:
    """Spotify sends the browser back to the callback. Returns where the app redirects it."""
    r = client.get("/api/spotify/callback", params=query, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.headers["location"]


def log_in(client, code: str = "the-code") -> str:
    return come_back(client, state=authorize(client)["state"], code=code)


def plant(client, name: str, value: str) -> None:
    """Put a cookie in a client's jar, replacing any cookie of that name."""
    client.cookies.delete(name)
    client.cookies.set(name, value)


def pending(state: str) -> OAuthState | None:
    with SessionLocal() as s:
        return s.get(OAuthState, security.digest(state))


def count(model, *where) -> int:
    with SessionLocal() as s:
        return s.scalar(select(func.count()).select_from(model).where(*where))


# ---------- configuration ----------
def test_off_unless_configured(client, caplog):
    assert client.get("/api/spotify/status").json() == {"configured": False, "fake": False}
    r = client.post("/api/spotify/start")
    assert (r.status_code, r.json()) == (503, {"detail": "Spotify connection isn't available right now."})
    assert "SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET" in caplog.text


def test_status_when_configured(client, fake):
    assert client.get("/api/spotify/status").json() == {"configured": True, "fake": False}


def test_redirect_uri_is_never_taken_from_the_host_header_in_production(client, fake, monkeypatch):
    monkeypatch.setattr(settings, "spotify_redirect_uri", None)
    assert authorize(client)["redirect_uri"] == REDIRECT  # development: this server
    monkeypatch.setattr(settings, "public_url", "https://linernotes.example.com")
    assert authorize(client)["redirect_uri"] == "https://linernotes.example.com/api/spotify/callback"
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "public_url", None)
    assert client.post("/api/spotify/start").status_code == 503


@pytest.mark.parametrize("uri, guidance", [
    ("https://old.example.com/api/spotify/callback", "HTTPS PUBLIC_URL"),
    ("https://linernotes.example.com/wrong", "with no query or fragment"),
    ("https://linernotes.example.com/api/spotify/callback?debug=1", "with no query or fragment"),
    ("https://linernotes.example.com/api/spotify/callback#fragment", "with no query or fragment"),
    ("http://localhost:8000/api/spotify/callback", "loopback IP"),
    ("https://linernotes.example.com:bad/api/spotify/callback", "valid callback URL"),
])
def test_invalid_callback_config_is_reported_before_leaving_app(client, fake, monkeypatch, uri, guidance, caplog):
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "public_url", "https://linernotes.example.com")
    monkeypatch.setattr(settings, "spotify_redirect_uri", uri)
    pending_before = count(OAuthState)
    r = client.post("/api/spotify/start")
    assert r.status_code == 503
    assert r.json() == {"detail": "Spotify connection isn't available right now."}
    assert guidance in caplog.text
    assert uri not in caplog.text
    assert uri not in r.text
    assert "set-cookie" not in r.headers
    assert count(OAuthState) == pending_before


def test_corrected_production_callback_starts_auth(client, fake, monkeypatch):
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "public_url", "https://linernotes.example.com")
    monkeypatch.setattr(settings, "spotify_redirect_uri", "https://linernotes.example.com:443/api/spotify/callback")
    q = authorize(client)
    assert q["redirect_uri"] == settings.spotify_redirect_uri  # the registered URI remains byte-for-byte intact


# ---------- the authorization request (RFC 6749 §4.1.1, RFC 7636 §4.3) ----------
def test_authorize_url(client, fake):
    q = authorize(client)
    assert set(q) == {"client_id", "response_type", "scope", "redirect_uri", "state", "code_challenge_method",
                      "code_challenge"}
    assert (q["client_id"], q["response_type"], q["redirect_uri"]) == ("test-client-id", "code", REDIRECT)
    assert q["scope"] == spotify.SCOPES and all("-read" in scope for scope in q["scope"].split())  # read-only
    assert q["code_challenge_method"] == "S256"  # never "plain" (RFC 9700 §2.1.1)
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", q["code_challenge"])  # BASE64URL(SHA-256(verifier)), unpadded
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", q["state"])  # 256 random bits


def test_pending_logins_are_stored_as_digests(client, fake):
    q = authorize(client)
    nonce = client.cookies.get("ln_oauth")
    row = pending(q["state"])
    assert row is not None and row.profile_id is None  # logged out: this is a log-in or sign-up
    assert row.browser_hash == security.digest(nonce)
    stored = " ".join(str(getattr(row, c.name)) for c in OAuthState.__table__.columns)
    assert q["state"] not in stored and nonce not in stored
    # The verifier never leaves the server; Spotify only saw its S256 hash (RFC 7636 §4.1-4.2).
    assert re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", row.code_verifier)
    assert security.pkce_challenge(row.code_verifier) == q["code_challenge"]
    assert timedelta(minutes=9) < row.expires_at - utcnow() <= spotify.STATE_TTL


def test_binding_cookie(client, fake):
    (cookie,) = client.post("/api/spotify/start").headers.get_list("set-cookie")
    attrs = [a.strip().lower() for a in cookie.split(";")]
    assert cookie.startswith("ln_oauth=")
    # Lax, not Strict: the callback is a top-level navigation from accounts.spotify.com, which Strict would strip.
    assert {"httponly", "path=/", "samesite=lax", "max-age=600"} <= set(attrs)


def test_every_login_is_fresh(client, fake):
    first, second = authorize(client), authorize(client)
    assert first["state"] != second["state"] and first["code_challenge"] != second["code_challenge"]
    # Starting again replaces the binding cookie, so only the latest login in a browser can finish.
    assert come_back(client, state=first["state"], code="c") == failed("browser")


def test_starting_logins_is_rate_limited(client, fake):
    codes = [client.post("/api/spotify/start").status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]


def test_rate_limited_callback_returns_to_app_without_consuming_login(client, fake, monkeypatch):
    import main

    for _ in range(10):
        q = authorize(client)

    def unexpected_auth():
        pytest.fail("The limiter should stop the callback before loading authentication.")

    monkeypatch.setitem(main.app.dependency_overrides, spotify.optional_auth, unexpected_auth)
    r = client.get("/api/spotify/callback", params={"state": q["state"], "code": "the-code"}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, failed("rate_limited"))
    assert int(r.headers["retry-after"]) > 0
    assert q["state"] not in r.headers["location"]
    assert pending(q["state"]) is not None
    assert fake.exchanges == []
    page = client.get(r.headers["location"])
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")


# ---------- the whole login ----------
def test_log_in_with_spotify(client, fake):
    q = authorize(client)
    verifier = pending(q["state"]).code_verifier
    r = client.get("/api/spotify/callback", params={"state": q["state"], "code": "the-code"}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, CONNECTED)
    # The token request carried this login's verifier and the same redirect URI (RFC 6749 §4.1.3, RFC 7636 §4.5).
    assert fake.exchanges == [("the-code", REDIRECT, verifier)]
    assert {token for token, _, _ in fake.calls} == {"access-token-for-the-code"}
    cookies = r.headers.get_list("set-cookie")
    assert any(c.startswith("ln_oauth=") and "max-age=0" in c.lower() for c in cookies)  # binding cleared
    assert any(c.startswith("ln_session=") for c in cookies)
    me = client.get("/api/me").json()
    assert (me["name"], me["spotify_login"], me["spotify"], me["email"]) == ("Spotify Listener", True, True, None)
    assert not me["is_guest"] and not me["is_demo"]
    assert pending(q["state"]) is None  # spent
    with SessionLocal() as s:
        profile_id = s.get(SpotifyLogin, fake.me["id"]).profile_id
        kinds = s.scalars(select(AuthSession.kind).where(AuthSession.profile_id == profile_id)).all()
    assert kinds == ["account"]  # it can log back in, so it gets the account lifetime


def test_access_tokens_and_codes_are_never_stored(client, fake):
    assert log_in(client, code="code-4f9e1c") == CONNECTED
    needles = ("access-token-for-code-4f9e1c", "code-4f9e1c")
    with SessionLocal() as s:
        for table in Base.metadata.sorted_tables:
            columns = [c for c in table.columns if isinstance(c.type, String)]
            if columns:
                hits = s.scalar(select(func.count()).select_from(table).where(
                    or_(*(c.contains(n, autoescape=True) for c in columns for n in needles))))
                assert hits == 0, table.name


def test_logging_in_again_opens_the_same_profile(new_client, fake):
    phone, laptop = new_client(), new_client()
    assert log_in(phone) == CONNECTED and log_in(laptop) == CONNECTED
    assert phone.get("/api/me").json()["share_code"] == laptop.get("/api/me").json()["share_code"]
    assert count(SpotifyLogin, SpotifyLogin.spotify_id == fake.me["id"]) == 1


def test_racing_tabs_finish_one_login(new_client, fake):
    starter = new_client()
    q = authorize(starter)
    nonce = starter.cookies.get("ln_oauth")
    tabs = [new_client() for _ in range(6)]
    for tab in tabs:
        plant(tab, "ln_oauth", nonce)
    barrier = threading.Barrier(len(tabs))

    def finish(tab):
        barrier.wait()
        return come_back(tab, state=q["state"], code="c")

    with ThreadPoolExecutor(len(tabs)) as pool:
        results = list(pool.map(finish, tabs))
    assert sorted(results) == [failed("expired")] * 5 + [CONNECTED]
    assert len(fake.exchanges) == 1 and count(SpotifyLogin, SpotifyLogin.spotify_id == fake.me["id"]) == 1


# ---------- refused callbacks never reach Spotify ----------
def test_a_state_works_once(client, fake):
    q = authorize(client)
    nonce = client.cookies.get("ln_oauth")
    assert come_back(client, state=q["state"], code="c") == CONNECTED
    plant(client, "ln_oauth", nonce)  # even with the binding cookie back, a replayed callback URL does nothing
    assert come_back(client, state=q["state"], code="c") == failed("expired")
    assert len(fake.exchanges) == 1


@pytest.mark.parametrize("state", ["", "not-a-state", "A" * 43, "x" * 129, "' OR '1'='1", chr(0)])
def test_unknown_states(client, fake, state):
    authorize(client)  # a real login is waiting in this browser; these just aren't its state
    assert come_back(client, state=state, code="c") == failed("expired")
    assert fake.exchanges == []


def test_states_expire(client, fake):
    q = authorize(client)
    with SessionLocal() as s:
        s.get(OAuthState, security.digest(q["state"])).expires_at = utcnow() - timedelta(seconds=1)
        s.commit()
    assert come_back(client, state=q["state"], code="c") == failed("expired")
    assert fake.exchanges == [] and pending(q["state"]) is None


def test_login_csrf_is_refused(new_client, fake):
    """An attacker starts a login with their own Spotify account and gets the victim to open the callback link,
    hoping to sign the victim into the attacker's account (RFC 9700 §4.7). The link only works in the browser
    that started the login."""
    attacker, victim = new_client(), new_client()
    q = authorize(attacker)
    assert come_back(victim, state=q["state"], code="attackers-code") == failed("browser")
    assert victim.get("/api/me").status_code == 401
    assert fake.exchanges == []  # the attacker's code was never redeemed
    assert come_back(attacker, state=q["state"], code="attackers-code") == failed("expired")  # and it's spent


@pytest.mark.parametrize("value", [None, "wrong", "x" * 129])
def test_the_binding_cookie_must_match(client, fake, value):
    q = authorize(client)
    client.cookies.delete("ln_oauth")
    if value is not None:
        plant(client, "ln_oauth", value)
    assert come_back(client, state=q["state"], code="c") == failed("browser")
    assert fake.exchanges == []


def test_https_needs_the_host_prefixed_cookie(new_client, fake):
    c = new_client(https=True)
    r = c.post("/api/spotify/start")
    (cookie,) = r.headers.get_list("set-cookie")
    attrs = {a.strip().lower() for a in cookie.split(";")}
    assert cookie.startswith("__Host-ln_oauth=") and {"secure", "path=/"} <= attrs
    assert not any(a.startswith("domain=") for a in attrs)
    # A plain-named cookie (which a sibling subdomain or a plain-http page could plant) isn't accepted over https.
    state = dict(parse_qsl(urlsplit(r.json()["url"]).query))["state"]
    nonce = c.cookies.get("__Host-ln_oauth")
    c.cookies.delete("__Host-ln_oauth")
    plant(c, "ln_oauth", nonce)
    assert come_back(c, state=state, code="c") == failed("browser")
    assert log_in(c) == CONNECTED  # with the real cookie it works


@pytest.mark.parametrize("error,code", [("access_denied", "cancelled"), ("server_error", "denied"),
                                        ("<script>alert(1)</script>", "denied")])
def test_spotify_errors_become_fixed_codes(client, fake, error, code):
    q = authorize(client)
    assert come_back(client, state=q["state"], error=error) == failed(code)
    assert fake.exchanges == []


@pytest.mark.parametrize("code", ["", "c" * 2049])
def test_missing_or_oversized_codes(client, fake, code):
    q = authorize(client)
    assert come_back(client, state=q["state"], code=code) == failed("failed")
    assert fake.exchanges == []


@pytest.mark.parametrize("where,error,code", [
    ("exchange", spotify.SpotifyError("failed"), "failed"),
    ("exchange", spotify.SpotifyError("no such code"), "failed"),  # unknown codes collapse to "failed"
    ("exchange", httpx.ConnectError("down"), "unreachable"),
    ("api", spotify.SpotifyError("denied"), "denied"),  # Development Mode: not on the app's allowlist
    ("api", spotify.SpotifyError("rate_limited"), "rate_limited"),
    ("api", httpx.ReadTimeout("slow"), "unreachable"),
    ("api", json.JSONDecodeError("bad", "", 0), "unreachable"),
])
def test_spotify_failures(client, fake, where, error, code):
    setattr(fake, f"{where}_error", error)
    profiles = count(Profile)
    assert log_in(client) == failed(code)
    assert client.get("/api/me").status_code == 401
    assert count(Profile) == profiles  # no half-made account


@pytest.mark.parametrize("me", [{"display_name": "No id"}, {"id": 12345}, {"id": ""}, {"id": "x" * 256}])
def test_a_login_needs_a_spotify_id(client, fake, me):
    fake.me = me
    assert log_in(client) == failed("identity")
    assert client.get("/api/me").status_code == 401


# ---------- connecting Spotify to a profile ----------
def test_connect_spotify_to_an_account(client, user, fake, new_client):
    before = client.cookies.get("ln_session")
    q = authorize(client)
    assert pending(q["state"]).profile_id is not None  # bound to this profile
    assert come_back(client, state=q["state"], code="c") == CONNECTED
    me = client.get("/api/me").json()
    assert me["email"] == user["email"] and me["spotify"] and me["spotify_login"]
    assert client.cookies.get("ln_session") == before  # an account session is kept as it is
    quick = client.get("/api/spotify/quick").json()
    assert quick["top"]["long_term"]["tracks"][0]["track"] == "Song" and quick["fetched_at"]
    other = new_client()
    assert log_in(other) == CONNECTED  # next time, "Log in with Spotify" opens this account
    assert other.get("/api/me").json()["email"] == user["email"]


def test_connecting_needs_the_same_login_at_the_end(client, user, fake):
    q = authorize(client)
    client.post("/api/auth/logout")
    assert come_back(client, state=q["state"], code="c") == failed("session")
    assert fake.exchanges == []


def test_connecting_refuses_a_different_account(client, user, fake):
    q = authorize(client)
    client.post("/api/auth/logout")
    client.post("/api/auth/signup", json={"email": unique_email(), "password": PASSWORD})
    assert come_back(client, state=q["state"], code="c") == failed("session")
    assert fake.exchanges == [] and not client.get("/api/me").json()["spotify"]


def test_connecting_an_account_erased_meanwhile_never_links_a_newer_profile(client, user, fake, new_client,
                                                                             monkeypatch):
    """The account is erased (from another tab) while Spotify is being asked for the snapshot, and someone else
    starts a profile before the callback stores it. SQLite used to give the newcomer the erased profile's id, so
    the callback linked the erased user's Spotify login to the newcomer's profile: their next "Log in with
    Spotify" opened a stranger's data. Profile ids are never reused now, on either database."""
    with SessionLocal() as s:
        pid = s.scalar(select(Account.profile_id).where(Account.email == user["email"]))
        assert pid == s.scalar(select(func.max(Profile.id)))  # the newest profile: the id SQLite used to reuse
    newcomer = {}
    real_exchange = fake.exchange_code

    def exchange_then_erase_then_someone_new(code, redirect_uri, code_verifier):
        token = real_exchange(code, redirect_uri, code_verifier)
        with SessionLocal() as s:
            delete_profile(s, pid)
            s.commit()
            someone = Profile(name="Newcomer", share_code=security.new_token(16))
            s.add(someone)
            s.commit()
            newcomer.update(id=someone.id, share_code=someone.share_code)
        return token

    q = authorize(client)
    monkeypatch.setattr(spotify, "exchange_code", exchange_then_erase_then_someone_new)
    assert come_back(client, state=q["state"], code="c") == failed("session")  # not a 500, not "connected"
    sid = fake.me["id"]
    assert count(SpotifyLogin, SpotifyLogin.profile_id == newcomer["id"]) == 0, \
        "the erased user's Spotify login was linked to someone else's profile"
    assert count(SpotifySnapshot, SpotifySnapshot.profile_id == newcomer["id"]) == 0
    assert count(PlaylistTrack, PlaylistTrack.profile_id == newcomer["id"]) == 0
    assert newcomer["id"] != pid
    assert count(SpotifyLogin, SpotifyLogin.spotify_id == sid) == 0  # the erased profile's link didn't survive
    monkeypatch.setattr(spotify, "exchange_code", real_exchange)
    other = new_client()
    assert log_in(other) == CONNECTED  # logging in with that Spotify account later starts a profile of its own
    assert other.get("/api/me").json()["share_code"] != newcomer["share_code"]


def test_a_guest_who_links_spotify_can_log_back_in(client, fake, new_client):
    assert client.post("/api/upload", files=upload_files(basic_rows(30))).status_code == 200
    assert client.get("/api/me").json()["is_guest"]
    guest_token = client.cookies.get("ln_session")
    assert log_in(client) == CONNECTED
    me = client.get("/api/me").json()
    assert not me["is_guest"] and me["spotify_login"] and me["has_plays"]
    assert client.cookies.get("ln_session") != guest_token  # rotated into an account session...
    stale = new_client()
    plant(stale, "ln_session", guest_token)
    assert stale.get("/api/me").status_code == 401  # ...and the guest token is gone
    laptop = new_client()
    assert log_in(laptop) == CONNECTED
    assert laptop.get("/api/me").json()["share_code"] == me["share_code"]  # uploads and all


def test_a_spotify_user_links_to_one_profile(new_client, fake):
    first = new_client()
    assert log_in(first) == CONNECTED  # profile A, linked to this Spotify user
    second = new_client()
    second.post("/api/auth/signup", json={"email": unique_email(), "password": PASSWORD})
    assert log_in(second) == CONNECTED  # account B connects the same Spotify user
    me_b = second.get("/api/me").json()
    assert me_b["spotify"] and not me_b["spotify_login"]  # B gets the snapshot, but not the login link
    third = new_client()
    assert log_in(third) == CONNECTED
    assert third.get("/api/me").json()["share_code"] == first.get("/api/me").json()["share_code"]


def test_the_demo_logs_in_instead_of_connecting(client, demo, fake):
    q = authorize(client)
    assert pending(q["state"]).profile_id is None  # never bound to the shared demo profile
    assert come_back(client, state=q["state"], code="c") == CONNECTED
    me = client.get("/api/me").json()
    assert not me["is_demo"] and me["spotify_login"]
    with SessionLocal() as s:
        demo_ids = s.scalars(select(Profile.id).where(Profile.demo_role.is_not(None))).all()
    assert demo_ids
    assert count(SpotifySnapshot, SpotifySnapshot.profile_id.in_(demo_ids)) == 0
    assert count(SpotifyLogin, SpotifyLogin.profile_id.in_(demo_ids)) == 0


def test_quick_view_needs_a_snapshot(client, user):
    assert client.get("/api/spotify/quick").status_code == 404


def test_fake_mode(client, monkeypatch):
    monkeypatch.setattr(settings, "spotify_fake", True)
    assert client.get("/api/spotify/status").json() == {"configured": True, "fake": True}
    url = client.post("/api/spotify/start").json()["url"]
    assert url.startswith("/api/spotify/callback?")  # skips Spotify's page, but keeps the state and the binding
    assert client.get(url, follow_redirects=False).headers["location"] == CONNECTED
    me = client.get("/api/me").json()
    assert me["name"] == "Sample Spotify listener" and me["spotify"]
    quick = client.get("/api/spotify/quick").json()
    assert set(quick["top"]) == set(spotify.RANGES) and quick["genres"] and quick["decades"]


# ---------- what Spotify returns is checked before it's stored ----------
def test_spotify_data_is_cleaned(client, fake):
    sid, good = fake.me["id"], "https://i.scdn.co/image/good"
    fake.me["display_name"] = "N" * 500 + chr(0x202E)
    fake.artists = [
        {"name": "Good", "genres": ["indie", 42, "x" * 500, "", "a", "b", "c"], "images": [{"url": good}]},
        {"name": "Evil host", "images": [{"url": "https://evil.example/x.jpg"}]},
        {"name": "Plain http", "images": [{"url": "http://i.scdn.co/image/x"}]},
        {"name": "Userinfo", "images": [{"url": "https://i.scdn.co@evil.example/x"}]},
        {"name": "Script", "images": [{"url": "javascript:alert(1)"}]},
        {"name": "Not a list", "images": "https://i.scdn.co/image/x"},
        {"name": None, "genres": "rock"},
    ]
    superscript_year = "".join(map(chr, (0xB2, 0x2070, 0xB2, 0x2074)))  # str.isdigit() is True; int() refuses it
    fake.tracks = [
        {"name": "Fine", "artists": [{"name": "Good"}], "uri": "spotify:track:" + "b" * 22,
         "album": {"release_date": "2001"}},
        {"name": "Odd", "artists": [{"name": "Good"}], "uri": "javascript:alert(1)",
         "album": {"release_date": superscript_year}},
        {"name": "No artist", "artists": "Good", "album": "x"},
        {"name": ["not", "text"]},
    ]
    fake.recent = [{"played_at": "2024-05-01T10:00:00.000Z", "track": fake.tracks[0]},
                   {"played_at": "x" * 41, "track": fake.tracks[0]}, {"played_at": "2024", "track": "nope"}, "junk"]
    fake.playlists = [
        {"id": "mine1", "name": "Mine", "owner": {"id": sid}},
        {"id": "../../me/following", "name": "Traversal", "owner": {"id": sid}},
        {"id": "theirs1", "name": "Theirs", "owner": {"id": "someone-else"}},
        {"id": "collab1", "name": "Collab", "owner": {"id": "someone-else"}, "collaborative": True},
        {"id": "truthy1", "name": "Truthy", "owner": {"id": "someone-else"}, "collaborative": "yes"},
    ]
    fake.pages = {
        "/playlists/mine1/items": {"items": [{"item": {"name": "In mine", "type": "track",
                                                       "artists": [{"name": "Good"}]}},
                                             {"item": {"name": "An episode", "type": "episode"}}]},
        "/playlists/collab1/items": {"items": [{"track": {"name": "In collab", "artists": [{"name": "Good"}]}}]},
    }
    assert log_in(client) == CONNECTED
    # Only playlists the user owns or collaborates on, and only well-formed ids reach a URL path.
    assert [path for _, path, _ in fake.calls if path.startswith("/playlists/")] == \
        ["/playlists/mine1/items", "/playlists/collab1/items"]
    with SessionLocal() as s:
        profile_id = s.get(SpotifyLogin, sid).profile_id
        snap = json.loads(s.get(SpotifySnapshot, profile_id).data)
        stored = sorted(s.scalars(select(PlaylistTrack.track).where(PlaylistTrack.profile_id == profile_id)))
        evil_cached = s.get(ArtistImage, "Evil host")
    assert snap["name"] == "N" * 80  # trimmed to the column, bidi override removed
    artists = snap["top"]["long_term"]["artists"]
    assert [a["artist"] for a in artists] == ["Good", "Evil host", "Plain http", "Userinfo", "Script", "Not a list"]
    assert {a["image"] for a in artists} == {good, None} and evil_cached is None
    assert artists[0]["genres"] == ["indie", "x" * 100, "a", "b"]
    tracks = snap["top"]["long_term"]["tracks"]
    assert [(t["track"], t["artist"], t["uri"], t["year"]) for t in tracks] == [
        ("Fine", "Good", "spotify:track:" + "b" * 22, 2001), ("Odd", "Good", None, None),
        ("No artist", "Unknown", None, None)]
    assert [(r["track"], r["played_at"]) for r in snap["recent"]] == [("Fine", "2024-05-01T10:00:00.000Z")]
    assert stored == ["In collab", "In mine"]
    assert snap["playlists"] == [{"name": "Mine", "tracks": 1}, {"name": "Collab", "tracks": 1}]


def test_spotify_calls_are_bounded(client, fake):
    sid = fake.me["id"]
    fake.playlists = [{"id": f"p{i}", "name": f"P{i}", "owner": {"id": sid}} for i in range(40)]
    endless = {"items": [{"track": {"name": "x", "artists": [{"name": "y"}]}}], "next": "more"}
    fake.pages = {"/playlists/p0/items": endless}
    assert log_in(client) == CONNECTED
    paths = [path for _, path, _ in fake.calls if path.startswith("/playlists/")]
    assert len(set(paths)) == spotify.MAX_PLAYLISTS
    pages = [params for _, path, params in fake.calls if path == "/playlists/p0/items"]
    assert pages == [{"limit": 100}] + [{"limit": 100, "offset": n} for n in (100, 200, 300, 400)]


@pytest.mark.parametrize("url,ok", [
    ("https://i.scdn.co/image/ab67616d0000b273", True),
    ("https://mosaic.scdn.co/640/ab67", True),
    ("https://image-cdn-ak.spotifycdn.com/image/ab67", True),
    ("https://e-cdns-images.dzcdn.net/images/artist/5d2f/250x250-000000-80-0-0.jpg", True),
    ("http://i.scdn.co/image/x", False),  # not https
    ("https://scdn.co/x", False),  # the CSP allows subdomains only
    ("https://evilscdn.co/x", False),
    ("https://i.scdn.co.evil.example/x", False),
    ("https://evil.example/#.scdn.co", False),
    ("https://evil.example?.scdn.co", False),
    ("https://user:pw@i.scdn.co/x", False),
    ("https://@i.scdn.co/x", False),
    ("https://i.scdn.co@evil.example/x", False),
    ("https://i.scdn.co\\@evil.example/x", False),
    ("https://i.scdn.co:8443/x", False),
    ("https://I.SCDN.CO/x", False),
    ("https://evil.example%2f.scdn.co/x", False),
    ("https://[::1]/x.scdn.co", False),
    ("https://i.scdn.co/x\n", False),
    ("https://i.scdn.co/x y", False),
    ("https://i.scdn.co/" + "a" * 500, False),
    ("javascript:alert(1)", False),
    ("data:image/png;base64,AAAA", False),
    ("//i.scdn.co/x", False),
    (None, False), (42, False), (["https://i.scdn.co/x"], False),
])
def test_safe_image_url(url, ok):
    assert spotify.safe_image_url(url) == (url if ok else None)


def test_image_hosts_match_the_content_security_policy():
    assert {h.removeprefix("https://*") for h in middleware.IMAGE_HOSTS} == set(spotify.IMAGE_HOST_SUFFIXES)


def test_error_codes_are_a_closed_set():
    assert spotify.SpotifyError("rate_limited").code == "rate_limited"
    assert spotify.SpotifyError("<script>").code == "failed"


# ---------- the HTTP requests themselves ----------
class Recorder:
    """Stands in for httpx.get / httpx.post: records each call and answers with a fixed response."""

    def __init__(self, status: int = 200, body=None, text: str | None = None):
        self.status, self.body, self.text, self.requests = status, body, text, []

    def __call__(self, url, **kwargs):
        self.requests.append((url, kwargs))
        if self.text is not None:
            return httpx.Response(self.status, text=self.text)
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def live(monkeypatch):
    """The real HTTP helpers (not FakeSpotify), with Spotify configured."""
    monkeypatch.setattr(settings, "spotify_client_id", "cid")
    monkeypatch.setattr(settings, "spotify_client_secret", "secret")
    monkeypatch.setattr(settings, "spotify_fake", False)
    monkeypatch.setattr(spotify, "_app_token", None)


def test_token_request(live, monkeypatch):
    post = Recorder(200, {"access_token": "tok", "token_type": "Bearer", "expires_in": 3600})
    monkeypatch.setattr(spotify.httpx, "post", post)
    assert spotify.exchange_code("the-code", REDIRECT, "the-verifier") == ("tok", None)
    ((url, kwargs),) = post.requests
    assert url == spotify.TOKEN_URL and 0 < kwargs["timeout"] <= 30
    assert kwargs["data"] == {"grant_type": "authorization_code", "code": "the-code", "redirect_uri": REDIRECT,
                              "client_id": "cid", "code_verifier": "the-verifier"}


@pytest.mark.parametrize("status,body", [(400, {"error": "invalid_grant"}), (500, None), (200, {}),
                                         (200, {"access_token": ""}), (200, {"access_token": 42}),
                                         (200, ["access_token"]), (200, "tok")])
def test_token_request_failures(live, monkeypatch, status, body):
    monkeypatch.setattr(spotify.httpx, "post", Recorder(status, body))
    with pytest.raises(spotify.SpotifyError) as e:
        spotify.exchange_code("c", REDIRECT, "v")
    assert e.value.code == "failed"


def test_api_requests_send_the_token_only_in_a_header(live, monkeypatch):
    get = Recorder(200, {"id": "x"})
    monkeypatch.setattr(spotify.httpx, "get", get)
    assert spotify.api_get("tok", "/me/top/tracks", time_range="short_term", limit=50) == {"id": "x"}
    ((url, kwargs),) = get.requests
    assert url == "https://api.spotify.com/v1/me/top/tracks" and kwargs["headers"] == {"Authorization": "Bearer tok"}
    assert kwargs["params"] == {"time_range": "short_term", "limit": 50} and 0 < kwargs["timeout"] <= 30


@pytest.mark.parametrize("status,body,code", [(403, {}, "denied"), (429, {}, "rate_limited"), (401, {}, "failed"),
                                              (500, {}, "failed"), (200, ["a list"], "failed")])
def test_api_errors(live, monkeypatch, status, body, code):
    monkeypatch.setattr(spotify.httpx, "get", Recorder(status, body))
    with pytest.raises(spotify.SpotifyError) as e:
        spotify.api_get("tok", "/me")
    assert e.value.code == code


def test_app_token_is_cached(live, monkeypatch):
    post = Recorder(200, {"access_token": "t", "expires_in": 3600})
    monkeypatch.setattr(spotify.httpx, "post", post)
    assert spotify.app_token() == "t" and spotify.app_token() == "t"
    ((url, kwargs),) = post.requests
    assert kwargs["headers"] == {"Authorization": "Basic " + base64.b64encode(b"cid:secret").decode()}
    assert kwargs["data"] == {"grant_type": "client_credentials"}


@pytest.mark.parametrize("recorder", [Recorder(200, ["list"]), Recorder(200, "text"), Recorder(200, {"access_token": 5}),
                                      Recorder(200, {"access_token": "t", "expires_in": "soon"}),
                                      Recorder(401, {"error": "invalid_client"}), Recorder(200, text="<html>")])
def test_app_token_survives_odd_answers(live, monkeypatch, recorder):
    monkeypatch.setattr(spotify.httpx, "post", recorder)
    assert spotify.app_token() is None


@pytest.mark.parametrize("body", [
    {"artists": {"items": [{"name": "Band", "images": 5}]}},
    {"artists": {"items": [{"name": "Band", "images": {"url": "https://i.scdn.co/a"}}]}},
    {"artists": {"items": [{"name": "Band", "images": [{"url": "https://i.scdn.co/a", "width": "wide"}]}]}},
    {"artists": {"items": [{"name": "Band", "images": [None, "x", {"url": None}]}]}},
    {"artists": ["Band"]}, {"artists": None}, [], "text",
])
def test_artist_search_survives_odd_answers(live, monkeypatch, body):
    monkeypatch.setattr(spotify.httpx, "get", Recorder(200, body))
    ok, url = spotify.search_artist_image("tok", "Band")
    assert url in (None, "https://i.scdn.co/a")


def test_artist_search_picks_a_thumbnail_of_the_exact_artist(live, monkeypatch):
    images = [{"url": f"https://i.scdn.co/{w}", "width": w} for w in (640, 320, 160, 64)]
    body = {"artists": {"items": [{"name": "Band Tribute", "images": [{"url": "https://i.scdn.co/wrong"}]},
                                  {"name": "band", "images": images + [{"url": "https://evil.example/1", "width": 200}]}]}}
    monkeypatch.setattr(spotify.httpx, "get", Recorder(200, body))
    assert spotify.search_artist_image("tok", "Band") == (True, "https://i.scdn.co/160")
    monkeypatch.setattr(spotify.httpx, "get", Recorder(200, {"artists": {"items": [{"name": "Band Tribute"}]}}))
    assert spotify.search_artist_image("tok", "Band") == (True, None)  # a near miss would show the wrong person


def _catalog(name="Song", artist="Band", track_id="T" * 22, artist_id="A" * 22, album_id="L" * 22, **extra):
    """One /v1/search track result, as Spotify returns it."""
    return {"name": name, "id": track_id, "artists": [{"name": "Guest", "id": "G" * 22}, {"name": artist, "id": artist_id}],
            "album": {"name": "Album", "id": album_id, "images": [{"url": f"https://i.scdn.co/{w}", "width": w}
                                                                  for w in (640, 300, 64)]}, **extra}


def test_track_search_finds_the_exact_song_with_its_ids_and_cover(live, monkeypatch):
    rec = Recorder(200, {"tracks": {"items": [_catalog(name="Song (Live)"), _catalog(artist="Band Tribute"),
                                              _catalog(name="song", artist="band")]}})
    monkeypatch.setattr(spotify.httpx, "get", rec)
    assert spotify.search_track("tok", "Band", "Song") == (True, {
        "track_id": "T" * 22, "track": "song", "artist_id": "A" * 22, "artist": "band", "album_id": "L" * 22,
        "album": "Album", "image": "https://i.scdn.co/300"})
    url, kwargs = rec.requests[0]
    assert url == f"{spotify.API}/search" and kwargs["headers"] == {"Authorization": "Bearer tok"}
    assert kwargs["params"] == {"q": 'track:"Song" artist:"Band"', "type": "track", "limit": 10}


def test_track_search_tells_no_match_from_a_failed_request(live, monkeypatch):
    monkeypatch.setattr(spotify.httpx, "get", Recorder(200, {"tracks": {"items": [_catalog(name="Song 2")]}}))
    assert spotify.search_track("tok", "Band", "Song") == (True, None)
    monkeypatch.setattr(spotify.httpx, "get", Recorder(429, {}))
    assert spotify.search_track("tok", "Band", "Song") == (False, None)
    assert spotify.search_track(None, "Band", "Song") == (False, None)  # no app token: nothing is asked


@pytest.mark.parametrize("item", [
    _catalog(track_id="short"), _catalog(album_id=None), _catalog(artist_id="../../x" + "A" * 15),
    {**_catalog(), "album": "x"}, {**_catalog(), "artists": "Band"}, _catalog(name=None), None, "x",
])
def test_track_search_skips_malformed_results(live, monkeypatch, item):
    monkeypatch.setattr(spotify.httpx, "get", Recorder(200, {"tracks": {"items": [item]}}))
    assert spotify.search_track("tok", "Band", "Song") == (True, None)


def test_track_search_drops_unsafe_covers_and_quotes(live, monkeypatch):
    item = _catalog()
    item["album"]["images"] = [{"url": "https://evil.example/a.jpg", "width": 300}]
    rec = Recorder(200, {"tracks": {"items": [item]}})
    monkeypatch.setattr(spotify.httpx, "get", rec)
    assert spotify.search_track("tok", "Band", "Song")[1]["image"] is None
    spotify.search_track("tok", 'Ba"nd', "Song")
    assert rec.requests[-1][1]["params"]["q"] == 'track:"Song" artist:"Ba nd"'


def test_fake_track_search_is_stable(monkeypatch):
    monkeypatch.setattr(settings, "spotify_fake", True)
    ok, a = spotify.search_track(None, "Band", "Song")
    assert ok and a == spotify.search_track(None, "Band", "Song")[1]
    assert a["album_id"] == spotify.search_track(None, "Band", "Other")[1]["album_id"]  # one album per artist
    assert all(spotify._CATALOG_ID.fullmatch(a[k]) for k in ("track_id", "artist_id", "album_id"))


def test_deezer_silhouettes_are_skipped(live, monkeypatch):
    blank = "https://e-cdns-images.dzcdn.net/images/artist//250x250-000000-80-0-0.jpg"
    monkeypatch.setattr(spotify.httpx, "get", Recorder(200, {"data": [{"name": "Band", "picture_medium": blank}]}))
    assert spotify.deezer_artist_image("Band") == (True, None)
    monkeypatch.setattr(spotify.httpx, "get", Recorder(200, {"error": {"code": 4}}))
    assert spotify.deezer_artist_image("Band") == (False, None)  # a failure, so the miss isn't cached


def test_artist_photos_are_looked_up_once(client, user, monkeypatch):
    asked = []

    def deezer(url, **kwargs):
        name = kwargs["params"]["q"]
        asked.append(name)
        return httpx.Response(200, json={"data": [{"name": name, "picture_medium":
                                                   f"https://e-cdns-images.dzcdn.net/images/artist/{len(asked)}f/a.jpg"}]})

    monkeypatch.setattr(spotify.httpx, "get", deezer)
    names = [f"Photo Test {uuid.uuid4().hex[:8]}" for _ in range(45)]
    first = client.get("/api/spotify/artist-images", params={"names": names}).json()
    assert len(first) == spotify.MAX_IMAGE_NAMES == len(asked)  # at most 40 names per request
    assert all(url.startswith("https://e-cdns-images.dzcdn.net/") for url in first.values())
    again = client.get("/api/spotify/artist-images", params={"names": names[:40]}).json()
    assert again == first and len(asked) == 40  # answered from the cache


# ---------- guess your top artists ----------
def plays_by(*artists: str, hours_ago: int = 1) -> list[dict]:
    """Recently-played items, newest first, one an hour, ending `hours_ago` hours ago."""
    now = utcnow()
    return [{"played_at": (now - timedelta(hours=hours_ago + i)).isoformat(timespec="milliseconds") + "Z",
             "track": {"name": f"Song {i}", "artists": [{"name": a}], "album": {"name": "LP"}}}
            for i, a in enumerate(artists)]


def guess(client, *artists: str):
    return client.post("/api/spotify/guess", json={"artists": list(artists)})


def test_recent_plays_build_up_across_reconnects_and_rank_the_last_30_days(client, fake):
    """Spotify only ever returns the last 50 plays, so each connect adds the new ones to what's kept; plays seen by
    two fetches count once, and plays older than 30 days don't count."""
    fake.recent = plays_by("Mitski", "Mitski", "Clairo", hours_ago=30) + \
        [{"played_at": (utcnow() - timedelta(days=40)).isoformat() + "Z",
          "track": {"name": "Old", "artists": [{"name": "Old Band"}], "album": {}}}]
    assert log_in(client) == CONNECTED
    fake.recent = plays_by("Clairo", "Clairo", "Mitski") + fake.recent[:2]  # overlaps the first fetch
    assert log_in(client, "second-code") == CONNECTED

    status = client.get("/api/spotify/guess").json()
    assert status["plays"] == 6 and status["window_days"] == 30 and status["max_guesses"] == 5
    assert "Mitski" not in json.dumps(status)  # the status never gives the answer away

    r = guess(client, "Clairo", "Mitski")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["plays"] == 6 and body["artists"] == 2
    # A tie shares its rank and lists whoever was played most recently first.
    assert [(a["rank"], a["artist"], a["plays"]) for a in body["actual"]] == [(1, "Clairo", 3), (1, "Mitski", 3)]
    # Tied for first, so both guesses are in the right spot.
    assert [(g["artist"], g["in_top"], g["exact"]) for g in body["guesses"]] == [("Clairo", True, True),
                                                                                 ("Mitski", True, True)]
    assert (body["in_top"], body["exact"]) == (2, 2)
    with SessionLocal() as s:
        profile_id = s.get(SpotifyLogin, fake.me["id"]).profile_id
        assert s.scalar(select(func.count()).select_from(RecentPlay).where(RecentPlay.profile_id == profile_id)) == 7


def test_guesses_are_scored_by_rank_and_matched_loosely(client, fake):
    fake.recent = plays_by(*["The Weeknd"] * 4, *["Beyoncé"] * 3, *["SZA"] * 2, "Lorde", "Lorde", "Phoebe Bridgers")
    log_in(client)
    body = guess(client, "beyonce", "weeknd", "  Lorde ", "Taylor Swift").json()
    rows = [(g["guess"], g["artist"], g["rank"], g["plays"], g["in_top"], g["exact"]) for g in body["guesses"]]
    assert rows == [
        ("beyonce", "Beyoncé", 2, 3, True, False),  # accents and case don't matter; 2nd, not 1st
        ("weeknd", "The Weeknd", 1, 4, True, False),  # nor a leading "the"
        ("Lorde", "Lorde", 3, 2, True, True),  # tied with SZA for 3rd, so 3rd is right
        ("Taylor Swift", None, None, 0, False, False),  # not played lately
    ]
    assert (body["in_top"], body["exact"]) == (3, 1)
    assert [a["artist"] for a in body["actual"]][:2] == ["The Weeknd", "Beyoncé"]
    assert [a["rank"] for a in body["actual"]] == [1, 2, 3, 3, 5]


def test_guess_needs_spotify_and_sensible_input(client, fake, user):
    assert guess(client, "Anyone").status_code == 404  # an account without Spotify connected
    assert client.get("/api/spotify/guess").status_code == 404
    assert log_in(client) == CONNECTED
    assert guess(client).status_code == 422
    assert guess(client, "   ", "").status_code == 422
    assert guess(client, "A", "B", "C", "D", "E", "F").status_code == 422
    r = guess(client, "Mitski", "mitski!")
    assert r.status_code == 422 and "twice" in r.json()["detail"]
    assert guess(client, "x" * 1001).status_code == 422


def test_guess_needs_a_session(client):
    assert guess(client, "A").status_code == 401


# ---------- background sync of recent plays ----------
def _profile_of(fake) -> int:
    with SessionLocal() as s:
        return s.get(SpotifyLogin, fake.me["id"]).profile_id


def _age_sync(profile_id: int, minutes: int) -> None:
    with SessionLocal() as s:
        s.get(SpotifyToken, profile_id).synced_at = utcnow() - timedelta(minutes=minutes)
        s.commit()


def test_recent_plays_keep_syncing_after_login(client, fake):
    """Spotify only returns the last 50 plays, so plays between logins used to be lost: an album played the day
    after logging in never showed up. Now the refresh token from login keeps pulling them in."""
    fake.recent = plays_by("Title Fight", hours_ago=30)
    assert log_in(client) == CONNECTED
    pid = _profile_of(fake)
    with SessionLocal() as s:
        refresh = s.get(SpotifyToken, pid).refresh_token
    assert refresh.startswith("refresh-token-")

    fake.recent = plays_by(*["Free Throw"] * 10)  # the whole album, played after logging in
    assert spotify.sync_due() == 0  # just synced at login: not due yet
    _age_sync(pid, 11)
    assert spotify.sync_due() >= 1
    assert fake.refreshes[-1] == refresh
    body = guess(client, "Free Throw").json()
    assert body["guesses"][0]["plays"] == 10 and body["guesses"][0]["rank"] == 1
    assert body["auto_sync"] is True

    # The guessing page also pulls first when the last sync is a few minutes old.
    fake.recent = plays_by("Mom Jeans.", "Mom Jeans.", hours_ago=0) + fake.recent
    _age_sync(pid, 3)
    assert client.get("/api/spotify/guess").json()["plays"] == 13

    as_of = client.get("/api/me").json()["data_as_of"]
    assert as_of["spotify_auto_sync"] is True and as_of["spotify_synced"] and as_of["history_until"] is None


def test_a_revoked_token_is_dropped(client, fake):
    assert log_in(client) == CONNECTED
    pid = _profile_of(fake)
    _age_sync(pid, 60)
    fake.refresh_error = spotify.SpotifyError("failed")  # a hiccup: keep the token and try again later
    assert spotify.sync_recent(pid) is False
    with SessionLocal() as s:
        assert s.get(SpotifyToken, pid) is not None
    fake.refresh_error = spotify.SpotifyError("denied")  # access revoked in Spotify's settings
    assert spotify.sync_recent(pid) is False
    with SessionLocal() as s:
        assert s.get(SpotifyToken, pid) is None
    assert client.get("/api/me").json()["data_as_of"]["spotify_auto_sync"] is False


def test_token_refresh_request(live, monkeypatch):
    post = Recorder(200, {"access_token": "new", "refresh_token": "rotated"})
    monkeypatch.setattr(spotify.httpx, "post", post)
    assert spotify.refresh_access("old") == ("new", "rotated")
    ((url, kwargs),) = post.requests
    assert kwargs["data"] == {"grant_type": "refresh_token", "refresh_token": "old", "client_id": "cid"}
    monkeypatch.setattr(spotify.httpx, "post", Recorder(400, {"error": "invalid_grant"}))
    with pytest.raises(spotify.SpotifyError) as e:
        spotify.refresh_access("old")
    assert e.value.code == "denied"


def test_guesses_forgive_small_typos():
    ranking = [{"rank": 1, "artist": "Title Fight", "plays": 13, "last": 1},
               {"rank": 2, "artist": "Pierce The Veil", "plays": 3, "last": 2},
               {"rank": 3, "artist": "Muse", "plays": 2, "last": 3},
               {"rank": 4, "artist": "Brand New", "plays": 1, "last": 5},
               {"rank": 4, "artist": "Grand Now", "plays": 1, "last": 5}]
    by_guess = {g["guess"]: g["artist"] for g in spotify.score_guesses(
        ranking, ["Piece the Veil", "Titel Fight", "Mute", "Brand Mew", "Taylor Swift"])}
    assert by_guess == {"Piece the Veil": "Pierce The Veil",  # one letter off
                        "Titel Fight": "Title Fight",  # two swapped letters
                        "Mute": None,  # short names must be exact
                        "Brand Mew": "Brand New",  # closer to Brand New than to Grand Now
                        "Taylor Swift": None}
    tie = [{"rank": 1, "artist": "Bandaa", "plays": 1, "last": 2}, {"rank": 1, "artist": "Bandbb", "plays": 1, "last": 2}]
    assert spotify.score_guesses(tie, ["Bandab"])[0]["artist"] is None  # equally close to both: no guess made for you
