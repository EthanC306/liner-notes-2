"""Concurrent writers, on the database the suite runs on (SQLite, or Postgres with TEST_DATABASE_URL; CI runs both).

Each test releases its writers at the same instant (a barrier) and repeats a few rounds, so an interleaving that
breaks things shows up reliably. Every case here failed before the fix it guards:

* Uploads to one profile are stored one at a time (db.lock_profile). On Postgres, two uploads with overlapping
  plays deadlocked (a 500), and two uploads with different plays both kept their copy of the playlists.
* The shared caches (artist photos, top tracks, genres, release years) are written with an upsert. Session.merge()
  reads, then inserts, so two people caching the same artist at once made one request fail (a 500, either database).
* Erasing an account while an upload was being stored deadlocked on Postgres (so the erasure failed) and failed
  the upload with a foreign-key error on SQLite. Now the upload either finishes first and is erased along with
  the rest, or gets a clean 409.
* SQLite gave an erased profile's id to the next new profile, so an upload that had looked up the erased profile
  was stored in a stranger's (and a Spotify login linked to it). Profile ids are never reused now.
* Per-profile caps (mixtapes, local tags) hold exactly when many saves arrive at once.
* MusicBrainz turns are booked in the database, so several server processes together send one request per
  interval. Each process used to pace only itself, so N processes sent N.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from itertools import pairwise
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

import auth
import enrich
import main
import spotify
from config import settings
from db import (Account, ArtistImage, ArtistInfo, ArtistTopTracks, LocalTag, Mixtape, Play, PlaylistTrack, Profile,
                SessionLocal, TrackInfo, delete_profile)
from helpers import BASIC_NAME, basic_rows, upload_files
from parser import parse_export

ROUNDS = 4
PHOTO = "https://i.scdn.co/image/ab6761610000e5eb0123456789abcdef01234567"


# ---------- helpers ----------
def race(*jobs) -> list[BaseException]:
    """Run each job(barrier) in its own thread; they wait at the barrier and go together. Returns what they raised."""
    barrier, errors = threading.Barrier(len(jobs)), []

    def run(job):
        try:
            job(barrier)
        except BaseException as e:  # collected for the test's assertion
            errors.append(e)

    threads = [threading.Thread(target=run, args=(job,)) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert not any(t.is_alive() for t in threads), "a writer is stuck"
    return errors


def new_profile() -> int:
    with SessionLocal() as s:
        profile = Profile(name="Racer", share_code=auth.new_share_code())
        s.add(profile)
        s.commit()
        return profile.id


def count(model, **where) -> int:
    with SessionLocal() as s:
        return s.scalar(select(func.count()).select_from(model).filter_by(**where))


def plays(n: int, *, artist: str = "Band", start: datetime = datetime(2024, 1, 1)) -> list[dict]:
    """`n` different plays, as parse_export returns them."""
    parsed, _, _ = parse_export([(BASIC_NAME, json.dumps(basic_rows(n, artist=artist, start=start, songs=n)).encode())])
    assert len(parsed) == n
    return parsed


PLAYLISTS = [{"playlist": "Road trip", "track": f"Song {i}", "artist": "Band", "album": "", "uri": None}
             for i in range(300)]


def store(pid: int, rows: list[dict], playlists: list[dict] = (), *, extended: bool = False):
    """A job that stores an upload into profile `pid`, the way POST /api/upload does once the files are parsed."""
    def job(barrier):
        with SessionLocal() as s:
            profile = s.get(Profile, pid)
            s.commit()  # like _ingest: no transaction is held while the files are parsed
            barrier.wait()
            main.store_history(s, profile, rows, list(playlists), extended)
            s.commit()
    return job


def state(pid: int) -> tuple[int, int, bool]:
    """(plays, playlist tracks, has_extended) of a profile."""
    with SessionLocal() as s:
        return count(Play, profile_id=pid), count(PlaylistTrack, profile_id=pid), bool(s.get(Profile, pid).has_extended)


# ---------- uploads ----------
def test_overlapping_uploads_to_one_profile_merge_without_deadlocking():
    rows = plays(3000)
    for _ in range(ROUNDS):
        pid = new_profile()
        assert race(store(pid, rows), store(pid, rows[::-1])) == []
        assert count(Play, profile_id=pid) == 3000  # merged: none lost, none twice


def test_concurrent_uploads_replace_the_playlists_rather_than_doubling_them():
    for _ in range(ROUNDS):
        pid = new_profile()
        first, second = plays(1500), plays(1500, start=datetime(2022, 1, 1))  # different plays, same playlists
        assert race(store(pid, first, PLAYLISTS), store(pid, second, PLAYLISTS)) == []
        assert count(PlaylistTrack, profile_id=pid) == len(PLAYLISTS)
        assert count(Play, profile_id=pid) == 3000


def test_erasing_an_account_while_its_upload_is_stored():
    """Either order is fine; a deadlock, a foreign-key error or rows left behind is not."""
    for _ in range(ROUNDS * 2):
        pid = new_profile()
        store(pid, plays(500), PLAYLISTS)(threading.Barrier(1))

        def erase(barrier, pid=pid):
            with SessionLocal() as s:
                barrier.wait()
                delete_profile(s, pid)
                s.commit()

        errors = race(store(pid, plays(4000, start=datetime(2021, 1, 1)), PLAYLISTS), erase)
        assert all(isinstance(e, HTTPException) and e.status_code == 409 for e in errors), errors
        assert count(Profile, id=pid) == count(Play, profile_id=pid) == count(PlaylistTrack, profile_id=pid) == 0


@pytest.mark.parametrize("again", [True, False], ids=["same-export-again", "new-plays"])
def test_reset_and_upload_at_once_leave_a_consistent_profile(again):
    """As if one ran after the other: the (extended) upload is all there, or all gone.

    Interleaved, the same export uploaded again deadlocked with the reset on Postgres (the upload waited on plays
    the reset was deleting, the reset on the profile row the upload held), and a reset could leave the upload's
    plays in place while marking the profile as having no extended history."""
    rows = plays(2000)
    for _ in range(ROUNDS):
        pid = new_profile()
        store(pid, rows if again else plays(300, start=datetime(2020, 1, 1)), PLAYLISTS, extended=again)(
            threading.Barrier(1))

        def reset(barrier, pid=pid):
            with SessionLocal() as s:
                profile = s.get(Profile, pid)
                s.commit()
                barrier.wait()
                main.reset_history(profile=profile, s=s)

        assert race(store(pid, rows, PLAYLISTS, extended=True), reset) == []
        assert state(pid) in {(0, 0, False), (2000, 300, True)}


def test_a_spotify_snapshot_and_an_upload_at_once_replace_the_playlists_once():
    """Both replace the profile's playlists; interleaved, both copies survived."""
    snapshot = {"top": {}, "recent": [], "playlists": []}
    from_spotify = [{**t, "playlist": "From Spotify"} for t in PLAYLISTS]
    for _ in range(ROUNDS * 3):
        pid = new_profile()

        def connect(barrier, pid=pid):
            with SessionLocal() as s:
                barrier.wait()
                spotify._save_snapshot(s, pid, snapshot, from_spotify)
                s.commit()

        # A small upload, so both reach their playlist replacement at about the same moment.
        assert race(store(pid, plays(5), PLAYLISTS), connect) == []
        assert count(PlaylistTrack, profile_id=pid) == len(PLAYLISTS)


def test_an_upload_reports_extended_history_another_upload_just_added():
    """The flag is read again under the lock, so the answer reflects the profile, not the request's first look."""
    pid = new_profile()
    with SessionLocal() as s:
        profile = s.get(Profile, pid)  # loaded before the other upload finishes
        s.commit()
        store(pid, plays(10), extended=True)(threading.Barrier(1))
        main.store_history(s, profile, plays(10, start=datetime(2022, 1, 1)), [], False)
        s.commit()
        assert profile.has_extended
    assert state(pid) == (20, 0, True)


def test_an_upload_to_an_account_erased_meanwhile_gets_a_clean_409(client, user, monkeypatch):
    """Through the API: the account is erased (from another tab, say) while the upload is being parsed."""
    with SessionLocal() as s:
        pid = s.scalar(select(Account.profile_id).where(Account.email == user["email"]))
    real_parse = main.parse_export

    def parse_then_erase(blobs, *args):
        parsed = real_parse(blobs, *args)
        with SessionLocal() as s:
            delete_profile(s, pid)
            s.commit()
        return parsed

    monkeypatch.setattr(main, "parse_export", parse_then_erase)
    r = client.post("/api/upload", files=upload_files(basic_rows(50)))
    assert r.status_code == 409 and "deleted" in r.json()["detail"]
    assert count(Profile, id=pid) == count(Play, profile_id=pid) == 0
    assert client.get("/api/me").status_code == 401  # its sessions went with it


def test_an_upload_to_an_erased_account_never_lands_in_a_newer_profile(client, user, monkeypatch):
    """As above, but someone else starts a profile between the erasure and the upload being stored. On SQLite, a
    table without AUTOINCREMENT hands out the highest id again once its row is deleted, so the newcomer got the
    erased profile's id: the upload's lock (by id) matched the newcomer's row, and the erased user's history was
    stored in a stranger's profile with a 200. Profile ids are never reused now, on either database."""
    with SessionLocal() as s:
        pid = s.scalar(select(Account.profile_id).where(Account.email == user["email"]))
        assert pid == s.scalar(select(func.max(Profile.id)))  # the newest profile: the id SQLite used to reuse
    real_parse = main.parse_export
    newcomer = {}

    def parse_then_erase_then_someone_new(blobs, *args):
        parsed = real_parse(blobs, *args)
        with SessionLocal() as s:
            delete_profile(s, pid)
            s.commit()
        newcomer["id"] = new_profile()
        return parsed

    monkeypatch.setattr(main, "parse_export", parse_then_erase_then_someone_new)
    r = client.post("/api/upload", files=upload_files(basic_rows(50)))
    assert count(Play, profile_id=newcomer["id"]) == 0, "the erased user's upload went into someone else's profile"
    assert r.status_code == 409 and "deleted" in r.json()["detail"]
    assert newcomer["id"] != pid


# ---------- shared caches ----------
@pytest.fixture
def lookups(monkeypatch):
    """Every outside lookup answered at once, the same way each time."""
    monkeypatch.setattr(spotify, "app_token", lambda: "token")
    monkeypatch.setattr(spotify, "find_artist_image", lambda token, name: (True, PHOTO))
    monkeypatch.setattr(settings, "lastfm_api_key", "test-key")
    monkeypatch.setattr(settings, "musicbrainz_enabled", True)
    monkeypatch.setattr(enrich, "_fetch_top_tracks", lambda artist: ["Hit", "Deep cut"])
    monkeypatch.setattr(enrich, "lookup_artist", lambda name: ("indie rock", "Someone Else"))
    monkeypatch.setattr(enrich, "lookup_release_year", lambda artist, track: 1999)


def snapshot_job(names):
    def job(barrier):
        pid = new_profile()
        snapshot = {"top": {"long_term": {"tracks": [], "artists": [{"artist": n, "image": PHOTO} for n in names]}},
                    "recent": [], "playlists": []}
        with SessionLocal() as s:
            barrier.wait()
            spotify._save_snapshot(s, pid, snapshot, [])
            s.commit()
    return job


def photo_job(names):
    def job(barrier):
        with SessionLocal() as s:
            barrier.wait()
            assert spotify.artist_images(s, names) == dict.fromkeys(names, PHOTO)
    return job


def top_tracks_job(names):
    def job(barrier):
        with SessionLocal() as s:
            barrier.wait()
            assert enrich.top_tracks_many(s, names) == {n: ["Hit", "Deep cut"] for n in names}
    return job


def enrichment_job(names):
    def job(barrier):
        pid = new_profile()  # each racer enriches its own profile, which played the same music
        with SessionLocal() as s:
            rows = [p for n in names for p in plays(1, artist=n)]
            main.store_history(s, s.get(Profile, pid), rows, [], False)
            s.commit()
        barrier.wait()
        enrich.enrich_profile(pid)
    return job


@pytest.mark.parametrize("make_job,model,key", [
    (snapshot_job, ArtistImage, lambda n: {"artist": n}),  # Spotify logins seed the photo cache...
    (photo_job, ArtistImage, lambda n: {"artist": n}),  # ...and so do photo lookups for the charts
    (top_tracks_job, ArtistTopTracks, lambda n: {"artist": n}),  # recommendations
    (enrichment_job, ArtistInfo, lambda n: {"artist": n}),  # the background enricher: genres...
    (enrichment_job, TrackInfo, lambda n: {"key": f"{n}\tSong 0"}),  # ...and release years
], ids=["snapshot", "photos", "top-tracks", "genres", "years"])
def test_shared_caches_take_the_same_key_from_many_requests_at_once(lookups, make_job, model, key):
    for _ in range(ROUNDS):
        names = [f"Popular Artist {uuid.uuid4().hex[:8]}" for _ in range(25)]
        assert race(*(make_job(names) for _ in range(3))) == []
        assert [count(model, **key(n)) for n in names] == [1] * len(names)


@pytest.mark.parametrize("status,body,cached", [
    (403, {"error": 10, "message": "Invalid API key - You must be granted a valid key by last.fm"}, None),
    (200, {"error": 26, "message": "Suspended API key"}, None),
    (429, {"error": 29, "message": "Rate limit exceeded"}, None),
    (503, "<html>down</html>", None),
    (200, {"error": 6, "message": "The artist you supplied could not be found"}, ("", "")),
    (200, {"toptags": {"tag": [{"name": "Shoegaze"}]}, "similarartists": {"artist": [{"name": "Slowdive"}]}},
     ("shoegaze", "Slowdive")),
], ids=["bad-key", "suspended-key", "rate-limit", "outage", "unknown-artist", "ok"])
def test_failed_lastfm_lookups_are_not_cached_as_empty(monkeypatch, status, body, cached):
    """A broken key must not cache every artist as having no genres, which would outlast fixing the key."""
    monkeypatch.setattr(settings, "lastfm_api_key", "test-key")
    monkeypatch.setattr(settings, "musicbrainz_enabled", False)

    class Answer:
        status_code = status

        def json(self):
            if isinstance(body, str):
                raise ValueError("not JSON")
            return body

    monkeypatch.setattr(enrich.httpx, "get", lambda url, **_kwargs: Answer())
    artist = f"Some Band {uuid.uuid4().hex[:8]}"
    pid = new_profile()
    store(pid, plays(1, artist=artist))(threading.Barrier(1))
    enrich.enrich_profile(pid)
    with SessionLocal() as s:
        info = s.get(ArtistInfo, artist)
        if cached is None:
            assert info is None or not info.looked_up
        else:
            assert info.looked_up and (info.genres, info.similar) == cached



@pytest.mark.parametrize("status,body,cached", [
    (503, {"error": "Your requests are exceeding the allowable rate limit."}, None),
    (502, "<html>bad gateway</html>", None),
    (200, {"error": "Invalid query"}, None),
    ("timeout", None, None),
    (200, {"recordings": []}, (True, None)),
    (200, {"recordings": [{"first-release-date": "0000"}, {"title": "no date"}]}, (True, None)),
    (200, {"recordings": [{"first-release-date": "2004-05-01"}, {"first-release-date": "1999"}]}, (True, 1999)),
], ids=["rate-limit", "outage", "error-body", "timeout", "no-recordings", "no-year", "ok"])
def test_failed_musicbrainz_lookups_are_not_cached_as_no_year(monkeypatch, status, body, cached):
    """A timeout or rate limit must leave the track to be asked again, not record it as having no year forever;
    a real "MusicBrainz has no year" is cached like any answer."""
    monkeypatch.setattr(settings, "lastfm_api_key", "")
    monkeypatch.setattr(settings, "musicbrainz_enabled", True)
    monkeypatch.setattr(enrich, "MUSICBRAINZ_INTERVAL", 0)

    class Answer:
        status_code = status

        def json(self):
            if isinstance(body, str):
                raise ValueError("not JSON")
            return body

    def fake_get(url, **_kwargs):
        assert url.startswith("https://musicbrainz.org/")
        if status == "timeout":
            raise enrich.httpx.ReadTimeout("timed out")
        return Answer()

    monkeypatch.setattr(enrich.httpx, "get", fake_get)
    artist = f"Some Band {uuid.uuid4().hex[:8]}"
    pid = new_profile()
    store(pid, plays(1, artist=artist))(threading.Barrier(1))
    enrich.enrich_profile(pid)
    with SessionLocal() as s:
        info = s.get(TrackInfo, f"{artist}\tSong 0")
        if cached is None:
            assert info is None or not info.looked_up
        else:
            assert (info.looked_up, info.release_year) == cached


def test_shared_cache_rows_are_updated_in_place(lookups, monkeypatch):
    """An upsert updates a cached row; it doesn't fail on it or leave the old value."""
    names = [f"Cached Artist {uuid.uuid4().hex[:8]}"]
    snapshot_job(names)(threading.Barrier(1))
    newer = PHOTO.replace("0123", "4567")
    snapshot = {"top": {"long_term": {"tracks": [], "artists": [{"artist": names[0], "image": newer}]}},
                "recent": [], "playlists": []}
    with SessionLocal() as s:
        spotify._save_snapshot(s, new_profile(), snapshot, [])
        s.commit()
        assert s.get(ArtistImage, names[0]).url == newer


# ---------- per-profile caps ----------
def saver(pid: int, save):
    def job(barrier):
        with SessionLocal() as s:
            profile = s.get(Profile, pid)
            s.commit()
            barrier.wait()
            save(profile, s)
    return job


@pytest.mark.parametrize("cap,model,save", [
    ("MAX_MIXTAPES", Mixtape, lambda profile, s: main.mixtape_save(
        main.MixtapeIn(title="Mix", tracks=[{"track": "Song", "artist": "Band"}]), profile=profile, s=s)),
    ("MAX_LOCAL_TAGS", LocalTag, lambda profile, s: main.local_add(
        main.LocalIn(artist="Band", city="Athens"), profile=profile, s=s)),
], ids=["mixtapes", "local-tags"])
def test_per_profile_caps_hold_under_concurrent_saves(monkeypatch, cap, model, save):
    monkeypatch.setattr(main, cap, 5)
    for _ in range(ROUNDS):
        pid = new_profile()
        errors = race(*(saver(pid, save) for _ in range(12)))
        assert count(model, profile_id=pid) == 5
        assert len(errors) == 7 and all(isinstance(e, HTTPException) and e.status_code == 409 for e in errors), errors


# ---------- MusicBrainz pacing, shared by every server process ----------
BACKEND = Path(enrich.__file__).resolve().parent
BOOK_SLOTS = """
import sys
sys.path.insert(0, sys.argv[1])
from datetime import timedelta
from db import SessionLocal, reserve_slot
for _ in range(int(sys.argv[3])):
    with SessionLocal() as s:
        start = reserve_slot(s, sys.argv[2], timedelta(seconds=0.25))
        s.commit()
    print(start.isoformat())
"""


def test_request_slots_are_spaced_across_processes():
    """Four server processes booking turns for one service at the same moment get distinct start times, each at
    least the interval after the one before, so together they send one request per interval, not one each."""
    name = f"test-{uuid.uuid4().hex[:8]}"
    procs = [subprocess.Popen([sys.executable, "-c", BOOK_SLOTS, str(BACKEND), name, "5"], env=os.environ,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
    outs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), [err for _, err in outs]
    starts = sorted(datetime.fromisoformat(line) for out, _ in outs for line in out.split())
    assert len(starts) == 20
    gaps = [(later - earlier).total_seconds() for earlier, later in pairwise(starts)]
    assert min(gaps) >= 0.25 - 1e-6, gaps


def test_release_year_lookups_wait_their_turn(monkeypatch):
    """lookup_release_year books a turn before every MusicBrainz request, so lookups running at once (here
    threads; across processes the booking is the same) start at least MUSICBRAINZ_INTERVAL apart."""
    monkeypatch.setattr(settings, "musicbrainz_enabled", True)
    monkeypatch.setattr(enrich, "MUSICBRAINZ_INTERVAL", 0.2)
    sent = []

    class Answer:
        status_code = 200

        def json(self):
            return {"recordings": [{"first-release-date": "1999-04-01"}]}

    def fake_get(url, **_kwargs):
        assert url.startswith("https://musicbrainz.org/")
        sent.append(time.monotonic())
        return Answer()

    monkeypatch.setattr(enrich.httpx, "get", fake_get)
    years = []

    def lookup(barrier):
        barrier.wait()
        years.append(enrich.lookup_release_year("Band", "Song"))

    assert race(*(lookup for _ in range(4))) == []
    assert years == [1999] * 4
    sent.sort()
    assert sent[-1] - sent[0] >= 3 * 0.2 - 0.05, [round(t - sent[0], 3) for t in sent]
