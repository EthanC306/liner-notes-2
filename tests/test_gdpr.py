"""Data subject rights (GDPR): access and portability (Art. 15 and 20: GET /api/me/export), erasure (Art. 17:
DELETE /api/me), and rectification of uploaded history (POST /api/me/reset).

Coverage is checked against the schema itself: every table with a profile_id column must be exported (or be
listed here with the reason it isn't) and must be emptied by erasure. A table added later fails these tests until
someone decides how it is exported and erased.
"""
from __future__ import annotations

import json
import uuid
from datetime import date

import pytest
from sqlalchemy import func, select

import main
import spotify
from config import settings
from conftest import PASSWORD, unique_email
from db import PROFILE_TABLES, Account, AuthSession, Base, Profile, SessionLocal, SongOfTheDay
from helpers import EXTENDED_NAME, extended_rows, upload_files

# Where each table holding a profile's rows appears in the export.
EXPORTED = {"profiles": "profile", "accounts": "account", "plays": "plays", "playlist_tracks": "playlist_tracks",
            "local_tags": "local_tags", "mixtapes": "mixtapes", "spotify_snapshots": "spotify_snapshot",
            "spotify_logins": "spotify_linked", "sessions": "sessions",
            "spotify_recent_plays": "spotify_recent_plays", "song_of_the_day": "songs_of_the_day", "swipes": "swipes"}
# Tables deliberately left out of the export, and why.
NOT_EXPORTED = {"oauth_states": "a Spotify login in progress: a ten-minute handshake, not data about the person",
                "spotify_tokens": "a credential (the plays it pulls in are exported as spotify_recent_plays)"}
PERSONAL_TABLES = {t.name for t in Base.metadata.sorted_tables if "profile_id" in t.c} | {"profiles"}


def test_every_personal_table_is_exported_or_explained():
    assert PERSONAL_TABLES == set(EXPORTED) | set(NOT_EXPORTED)


def test_every_personal_table_is_erased():
    """delete_profile() deletes rows explicitly (it doesn't rely on ON DELETE CASCADE), so its list must be whole."""
    assert {m.__tablename__ for m in PROFILE_TABLES} | {"profiles"} == PERSONAL_TABLES


def rows_for(profile_id: int) -> dict[str, int]:
    """How many rows each personal table holds for one profile."""
    with SessionLocal() as s:
        out = {t.name: s.scalar(select(func.count()).select_from(t).where(t.c.profile_id == profile_id))
               for t in Base.metadata.sorted_tables if "profile_id" in t.c}
        out["profiles"] = s.scalar(select(func.count()).select_from(Profile).where(Profile.id == profile_id))
    return out


@pytest.fixture
def full_profile(client, user, monkeypatch, new_client):
    """An account with a row in every personal table: history, playlists, a tag, a mixtape, a Spotify snapshot
    and login, a second device, a pending Spotify login and a pending password reset."""
    monkeypatch.setattr(settings, "spotify_fake", True)
    sample = spotify._fake_get  # built-in sample data, as a Spotify user of this test's own
    spotify_id = f"fake-{uuid.uuid4().hex[:12]}"
    monkeypatch.setattr(spotify, "_fake_get", lambda path, params: {"id": spotify_id, "display_name": "Fake"}
                        if path == "/me" else sample(path, params))
    playlist = {"playlists": [{"name": "Mine", "items": [{"track": {"trackName": "Song 1", "artistName": "Artist"}}]}]}
    files = upload_files(extended_rows(60, skip_every=5), EXTENDED_NAME) + upload_files(
        json.dumps(playlist).encode(), "Playlist1.json")
    assert client.post("/api/upload", files=files).status_code == 200
    slug = client.post("/api/mixtape", json={"title": "Keep", "tracks": [
        {"track": "Song 1", "artist": "Artist", "uri": "spotify:track:" + "A" * 21 + "1", "era": "2024",
         "note": "n"}]}).json()["slug"]
    assert client.post("/api/local", json={"artist": "Artist", "city": "Athens"}).status_code == 200
    assert client.post("/api/swipe", json={"track": "Song 9", "artist": "Someone New", "direction": "like"}).json()["saved"]
    url = client.post("/api/spotify/start").json()["url"]
    assert client.get(url, follow_redirects=False).headers["location"] == "/home?spotify=connected"
    client.post("/api/spotify/start")  # started again and abandoned: a pending login stays behind
    phone = new_client()
    assert phone.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD}).status_code == 200
    assert new_client().post("/api/auth/forgot", json={"email": user["email"]}).status_code == 200
    with SessionLocal() as s:
        profile_id = s.scalar(select(Account.profile_id).where(Account.email == user["email"]))
        s.add(SongOfTheDay(profile_id=profile_id, day=date(2026, 12, 1), track_id="T" * 22, artist_id="A" * 22,
                           album_id="L" * 22, track="New Song", artist="New Artist", album="New Album"))
        s.commit()
    counts = rows_for(profile_id)
    assert all(counts.values()), counts  # the fixture really did fill every table
    return {"id": profile_id, "slug": slug, "phone": phone, **user}


# ---------- access and portability ----------
def test_export_has_everything_but_credentials(client, full_profile):
    r = client.get("/api/me/export")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    assert r.headers["content-disposition"] == 'attachment; filename="liner-notes-export.json"'
    assert r.headers["cache-control"] == "no-store"
    data = r.json()
    assert data["format"] == "liner-notes-export/1"
    assert set(EXPORTED.values()) <= set(data)
    counts = rows_for(full_profile["id"])
    assert len(data["plays"]) == counts["plays"] == 60
    assert sum(p["skipped"] is True for p in data["plays"]) == 12
    assert len(data["playlist_tracks"]) == counts["playlist_tracks"]
    assert data["account"]["email"] == full_profile["email"] and data["spotify_linked"] is True
    assert data["mixtapes"][0]["slug"] == full_profile["slug"] and data["local_tags"] == [
        {"artist": "Artist", "city": "Athens"}]
    assert data["spotify_snapshot"]["top"] and len(data["sessions"]) == counts["sessions"] == 2
    assert [(w["track"], w["artist"], w["direction"]) for w in data["swipes"]] == [("Song 9", "Someone New", "like")]
    assert [(d["day"], d["track"], d["track_id"]) for d in data["songs_of_the_day"]] == [
        ("2026-12-01", "New Song", "T" * 22)]
    # No credential, in any form: password hash, token digests, reset or legacy key hashes.
    with SessionLocal() as s:
        account = s.scalar(select(Account).where(Account.profile_id == full_profile["id"]))
        secrets = [account.password_hash, account.reset_token_hash,
                   *s.scalars(select(AuthSession.token_hash).where(AuthSession.profile_id == full_profile["id"]))]
    assert all(secrets)
    assert not [x for x in secrets if x in r.text]
    assert not {"password_hash", "token_hash", "reset_token_hash", "legacy_key_hash", "code_verifier"} & keys_in(data)
    assert "argon2" not in r.text


def keys_in(value) -> set[str]:
    """Every object key anywhere in a JSON document."""
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in keys_in(v)}
    if isinstance(value, list):
        return {k for v in value for k in keys_in(v)}
    return set()


def test_export_streams_in_pieces_and_stays_valid_json(client, full_profile, monkeypatch):
    monkeypatch.setattr(main, "EXPORT_FLUSH_BYTES", 512)  # small pieces, so 60 plays span many
    whole = client.get("/api/me/export").json()
    with client.stream("GET", "/api/me/export") as r:
        pieces = list(r.iter_raw())
    assert len(pieces) > 5
    streamed = json.loads(b"".join(pieces))
    assert {k: v for k, v in streamed.items() if k != "exported_at"} == \
        {k: v for k, v in whole.items() if k != "exported_at"}


def test_exports_are_rate_limited(client, user):
    codes = [client.get("/api/me/export").status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


def test_an_empty_guest_export(client):
    assert client.post("/api/upload", files=upload_files(extended_rows(3), EXTENDED_NAME)).status_code == 200
    data = client.get("/api/me/export").json()
    assert data["account"] is None and data["spotify_linked"] is False and len(data["plays"]) == 3


# ---------- erasure ----------
def test_erasure_removes_every_row(client, full_profile, new_client):
    r = client.delete("/api/me")
    assert r.json() == {"deleted": True}
    assert any(c.startswith("ln_session=") and "max-age=0" in c.lower() for c in r.headers.get_list("set-cookie"))
    assert rows_for(full_profile["id"]) == dict.fromkeys(PERSONAL_TABLES, 0)
    # Nothing still points at it: other devices, the shared mixtape link, the share code.
    assert full_profile["phone"].get("/api/me").status_code == 401
    assert new_client().get(f"/api/mixtape/{full_profile['slug']}").status_code == 404
    # The address is free again, and the old password opens nothing.
    assert new_client().post("/api/auth/login", json={"email": full_profile["email"],
                                                      "password": PASSWORD}).status_code == 401
    again = new_client().post("/api/auth/signup", json={"email": full_profile["email"], "password": PASSWORD})
    assert again.status_code == 200 and not again.json()["has_plays"]


def test_erasure_leaves_other_profiles_alone(client, full_profile, new_client):
    other = new_client()
    other.post("/api/auth/signup", json={"email": unique_email("bystander"), "password": PASSWORD})
    other.post("/api/upload", files=upload_files(extended_rows(10), EXTENDED_NAME))
    code = other.get("/api/me").json()["share_code"]
    with SessionLocal() as s:
        bystander = s.scalar(select(Profile.id).where(Profile.share_code == code))
    before = rows_for(bystander)
    client.delete("/api/me")
    assert rows_for(bystander) == before


# ---------- rectification: replacing uploaded history ----------
def test_reset_history_keeps_the_account(client, full_profile):
    assert client.post("/api/me/reset").status_code == 200
    counts = rows_for(full_profile["id"])
    assert counts["plays"] == 0 and counts["playlist_tracks"] == 0
    assert counts["accounts"] == 1 and counts["mixtapes"] == 1 and counts["local_tags"] == 1
    assert counts["song_of_the_day"] == 1  # past picks survive, so a re-upload can't bring one back
    me = client.get("/api/me").json()
    assert not me["has_plays"] and not me["extended"] and me["email"] == full_profile["email"]
