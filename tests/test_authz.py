"""Authorization: what needs a login, what one user can do to another's data, the read-only demo, and what a
share code or mixtape link reveals."""
import pytest
from sqlalchemy import select

import main
from conftest import PASSWORD, unique_email
from db import Mixtape, SessionLocal
from helpers import api_operations, upload_files

# Every API route that works without a session, and why. Anything not listed here must answer 401 when logged
# out, so a new route can't ship unprotected by accident.
PUBLIC = {
    ("POST", "/api/auth/signup"), ("POST", "/api/auth/login"), ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/forgot"), ("POST", "/api/auth/reset"), ("POST", "/api/auth/legacy"),  # logging in
    ("POST", "/api/demo"),  # opens the shared, read-only demo
    ("POST", "/api/upload"),  # a first upload starts a guest profile
    ("GET", "/api/spotify/status"), ("POST", "/api/spotify/start"), ("GET", "/api/spotify/callback"),  # Spotify login
    ("GET", "/api/mixtape/{slug}"),  # a shared mixtape link
    ("POST", "/api/actions/export"),  # stateless text formatting, used by the shared mixtape page
}
FILL = {"{slug}": "abcdefgh", "{tag_id}": "1"}
QUERY = {"/api/compare": {"code": "A" * 22}}


ROUTES = api_operations()


def test_public_list_is_current():
    assert PUBLIC <= set(ROUTES), PUBLIC - set(ROUTES)


@pytest.mark.parametrize("method,path", [r for r in ROUTES if r not in PUBLIC])
def test_needs_a_session(client, method, path):
    url = path
    for name, value in FILL.items():
        url = url.replace(name, value)
    r = client.request(method, url, params=QUERY.get(path), json={})
    assert r.status_code == 401, (method, path, r.status_code, r.text[:200])


# ---------- one user can't reach another's data ----------
@pytest.fixture
def alice(new_client):
    c = new_client()
    c.post("/api/auth/signup", json={"email": unique_email("alice"), "password": PASSWORD, "name": "Alice"})
    rows = [{"endTime": f"2024-0{m}-01 10:00", "artistName": "Alice Band", "trackName": f"T{m}", "msPlayed": 200000}
            for m in range(1, 9)]
    c.post("/api/upload", files=upload_files(rows))
    return c


@pytest.fixture
def mallory(new_client):
    c = new_client()
    c.post("/api/auth/signup", json={"email": unique_email("mallory"), "password": PASSWORD, "name": "Mallory"})
    return c


def test_mixtapes_and_tags_are_private(alice, mallory):
    tracks = [{"track": "T1", "artist": "Alice Band", "uri": None, "era": "2024", "note": "hi"}]
    slug = alice.post("/api/mixtape", json={"title": "Alice's", "tracks": tracks}).json()["slug"]
    tag_id = alice.post("/api/local", json={"artist": "Alice Band", "city": "Athens"}).json()[0]["id"]

    assert mallory.get("/api/mixtapes").json() == []
    assert mallory.get("/api/local").json() == []
    assert mallory.delete(f"/api/mixtape/{slug}").json() == {"deleted": False}
    assert mallory.delete(f"/api/local/{tag_id}").json() == []
    assert [m["slug"] for m in alice.get("/api/mixtapes").json()] == [slug]
    assert [t["id"] for t in alice.get("/api/local").json()] == [tag_id]
    # Mallory's stats are her own (empty), whatever filters she sends.
    assert mallory.get("/api/stats/overview").json()["plays"] == 0
    assert mallory.get("/api/artists", params={"q": "alice"}).json() == []


def test_share_codes_reveal_only_a_comparison(alice, mallory):
    code = alice.get("/api/me").json()["share_code"]
    c = mallory.get("/api/compare", params={"code": code}).json()
    assert set(c) == {"a", "b", "compatibility", "shared", "shared_count", "only_a", "only_b", "intros",
                      "genres_a", "genres_b"}
    assert c["b"] == "Alice"
    # A share code is not a login: it opens nothing else.
    from fastapi.testclient import TestClient
    with TestClient(main.app, headers={"X-Requested-With": "LinerNotes", "X-Profile-Key": code}) as c2:
        assert c2.get("/api/me").status_code == 401


def test_rotating_the_share_code_revokes_the_old_one(alice, mallory):
    old = alice.get("/api/me").json()["share_code"]
    new = alice.post("/api/me/share-code").json()["share_code"]
    assert new != old and len(new) == 22
    assert mallory.get("/api/compare", params={"code": old}).status_code == 404
    assert mallory.get("/api/compare", params={"code": new}).status_code == 200


def test_shared_mixtape_shows_only_the_tracklist(alice, new_client):
    tracks = [{"track": "T1", "artist": "Alice Band", "uri": "spotify:track:" + "b" * 22, "era": "2024",
               "note": "hi", "days_gone": 300, "skip_rate": 0.1, "profile_id": 1}]
    slug = alice.post("/api/mixtape", json={"title": "Mine", "tracks": tracks}).json()["slug"]
    shared = new_client().get(f"/api/mixtape/{slug}").json()
    assert set(shared) == {"title", "by", "created", "tracks"}
    assert set(shared["tracks"][0]) == {"track", "artist", "uri", "era", "note"}
    with SessionLocal() as s:
        stored = s.scalar(select(Mixtape.tracks).where(Mixtape.slug == slug))
    assert "profile_id" not in stored and "days_gone" not in stored  # extra fields aren't even stored


def test_mixtape_slugs_are_unguessable(alice):
    tracks = [{"track": "T1", "artist": "Alice Band"}]
    slugs = {alice.post("/api/mixtape", json={"title": f"t{i}", "tracks": tracks}).json()["slug"] for i in range(5)}
    assert len(slugs) == 5 and all(len(s) == 22 for s in slugs)  # 128 random bits each


@pytest.mark.parametrize("slug", ["short", "x" * 65, "abc$defgh", "../../etc"])
def test_bad_mixtape_slugs(client, slug):
    assert client.get(f"/api/mixtape/{slug}").status_code in (404, 422)


# ---------- the shared demo is read-only ----------
def test_demo_cannot_change_anything(client, demo):
    tracks = [{"track": "x", "artist": "y"}]
    attempts = [
        ("DELETE", "/api/me", None), ("POST", "/api/me/reset", None), ("POST", "/api/me/share-code", None),
        ("POST", "/api/mixtape", {"title": "t", "tracks": tracks}), ("POST", "/api/local", {"artist": "a", "city": "b"}),
        ("DELETE", "/api/local/1", None), ("DELETE", "/api/mixtape/abcdefgh", None),
    ]
    for method, path, body in attempts:
        r = client.request(method, path, json=body)
        assert r.status_code == 403, (method, path, r.status_code)
    assert client.get("/api/me").json()["share_code"] == demo["share_code"]


def test_demo_logout_everywhere_only_ends_this_visit(client, demo, new_client):
    other = new_client()
    other.post("/api/demo")
    assert client.post("/api/auth/logout-all").json() == {"ok": True}
    assert client.get("/api/me").status_code == 401
    assert other.get("/api/me").status_code == 200  # someone else's demo visit is untouched


# ---------- deleting a profile ----------
def test_deleted_profile_sessions_stop_working(alice, new_client):
    me = alice.get("/api/me").json()
    other_device = new_client()
    other_device.post("/api/auth/login", json={"email": me["email"], "password": PASSWORD})
    assert alice.delete("/api/me").json() == {"deleted": True}
    assert alice.get("/api/me").status_code == 401
    assert other_device.get("/api/me").status_code == 401
    assert new_client().post("/api/auth/login", json={"email": me["email"], "password": PASSWORD}).status_code == 401
