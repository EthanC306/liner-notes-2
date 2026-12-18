"""Song of the Day: one never-heard song a day, the same all day, never repeated, varied by artist and album.

Listeners are built straight in the database, and the recommendations they get come from the real recommend.py
fed by the shared Last.fm caches (similar artists, top tracks), seeded here with names unique to each test. Spotify's
catalog is a fake (Catalog) that knows every song unless told otherwise and records each lookup.
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import func, select

import auth
import song_of_the_day as sotd
import spotify
from config import settings
from db import (ArtistInfo, ArtistTopTracks, Play, PlaylistTrack, Profile, RecentPlay, SessionLocal, SongOfTheDay,
                SpotifySnapshot, delete_profile, upsert, utcnow)
from helpers import EXTENDED_NAME, extended_rows, upload_files

DAY = date(2026, 12, 17)


def fake_id(*parts: str) -> str:
    return hashlib.sha256("\t".join(parts).encode()).hexdigest()[:22]


class Catalog:
    """Stands in for spotify.search_track. Every song exists, each on an album of its own unless `albums` says
    otherwise; songs in `missing` have no exact match; `failing` makes every request fail."""

    def __init__(self):
        self.lookups: list[tuple[str, str]] = []
        self.albums: dict[tuple[str, str], str] = {}
        self.missing: set[tuple[str, str]] = set()
        self.failing = False

    def __call__(self, token, artist, track):
        assert token == "app-token"
        self.lookups.append((artist, track))
        if self.failing:
            return False, None
        if (artist, track) in self.missing:
            return True, None
        return True, {"track_id": self.track_id(artist, track), "track": track, "artist_id": fake_id("artist", artist),
                      "artist": artist, "album_id": self.albums.get((artist, track), fake_id("album", artist, track)),
                      "album": f"{artist} LP", "image": "https://i.scdn.co/image/cover"}

    @staticmethod
    def track_id(artist: str, track: str) -> str:
        return fake_id("track", artist, track)


@pytest.fixture
def catalog(monkeypatch):
    cat = Catalog()
    monkeypatch.setattr(settings, "spotify_client_id", "cid")
    monkeypatch.setattr(settings, "spotify_client_secret", "secret")
    monkeypatch.setattr(settings, "spotify_fake", False)
    monkeypatch.setattr(spotify, "app_token", lambda: "app-token")
    monkeypatch.setattr(spotify, "search_track", cat)
    return cat


class Listener:
    """A profile whose recent plays are all by one seed artist, whose similar artists (in order) and their top songs
    are given. Artist and song names get a suffix unique to the test, so the shared caches never collide."""

    def __init__(self, similar: dict[str, list[str]], *, plays: bool = True):
        tag = uuid.uuid4().hex[:8]
        self.seed = f"Seed {tag}"
        self.names = {a: f"{a} {tag}" for a in similar}
        with SessionLocal() as s:
            profile = Profile(name="Listener", share_code=auth.new_share_code())
            s.add(profile)
            s.flush()
            self.id = profile.id
            if plays:
                when = datetime(2026, 11, 1, 12)
                s.add_all(Play(profile_id=self.id, played_at=when + timedelta(minutes=5 * i), track=f"Old {i}",
                               artist=self.seed, ms_played=200_000) for i in range(5))
            upsert(s, ArtistInfo, [{"artist": self.seed, "genres": "", "looked_up": True,
                                    "similar": "|".join(self.names.values())}])
            upsert(s, ArtistTopTracks, [{"artist": self.names[a], "tracks": "|".join(songs)}
                                        for a, songs in similar.items()])
            s.commit()

    def artist(self, short: str) -> str:
        return self.names[short]

    def pick(self, day: date = DAY) -> dict:
        with SessionLocal() as s:
            return sotd.for_day(s, self.id, day)

    def song(self, day: date = DAY) -> tuple[str, str] | None:
        """(artist, title) of the day's pick, with the test's suffix taken off the artist; None if there is none."""
        pick = self.pick(day)["pick"]
        return (pick["artist"].rsplit(" ", 1)[0], pick["track"]) if pick else None

    def add(self, *rows) -> None:
        with SessionLocal() as s:
            for row in rows:
                row.profile_id = self.id
                s.add(row)
            s.commit()

    def saved(self) -> list[SongOfTheDay]:
        with SessionLocal() as s:
            return list(s.scalars(select(SongOfTheDay).where(SongOfTheDay.profile_id == self.id)
                                  .order_by(SongOfTheDay.day)))


# ---------- the same song all day ----------
def test_the_same_song_all_day(catalog):
    me = Listener({"A": ["a1", "a2"], "B": ["b1"]})
    first = me.pick()
    assert first == {"date": "2026-12-17", "reason": None, "pick": {
        "track": "a1", "artist": me.artist("A"), "album": f"{me.artist('A')} LP", "image": "https://i.scdn.co/image/cover",
        "url": f"https://open.spotify.com/track/{Catalog.track_id(me.artist('A'), 'a1')}"}}
    looked_up = len(catalog.lookups)
    for _ in range(3):
        assert me.pick() == first
    assert len(catalog.lookups) == looked_up  # read back, not picked again
    assert len(me.saved()) == 1


def test_a_new_song_the_next_day(catalog):
    me = Listener({"A": ["a1"], "B": ["b1"]})
    assert me.song(DAY) == ("A", "a1")
    assert me.song(DAY + timedelta(days=1)) == ("B", "b1")
    assert me.song(DAY) == ("A", "a1")  # yesterday's song is still yesterday's


def test_a_day_that_already_has_a_song_keeps_it(catalog):
    """Two tabs picking at the same moment: the second save finds the day taken and both get the first song."""
    me = Listener({"A": ["a1"], "B": ["b1"]})
    with SessionLocal() as s:
        first, second = (catalog("app-token", me.artist(a), t)[1] for a, t in (("A", "a1"), ("B", "b1")))
        assert sotd._save(s, me.id, DAY, first).track == "a1"
        assert sotd._save(s, me.id, DAY, second).track == "a1"
    assert [r.track for r in me.saved()] == ["a1"]


# ---------- never a song from the listener's history ----------
@pytest.mark.parametrize("source", ["plays by id", "recent plays", "playlists", "snapshot top", "snapshot recent",
                                    "different case and punctuation"])
def test_never_a_song_from_the_history(catalog, source):
    me = Listener({"A": ["Heard It!", "a2"], "B": ["b1"]})
    artist, heard_id = me.artist("A"), Catalog.track_id(me.artist("A"), "Heard It!")
    when = datetime(2026, 12, 1)
    if source == "plays by id":  # filed under another name, but the same Spotify track
        me.add(Play(played_at=when, track="Heard it (2019 remaster)", artist="Somebody", ms_played=1000,
                    uri=f"spotify:track:{heard_id}"))
    elif source == "recent plays":
        me.add(RecentPlay(played_at=when, track="Heard It!", artist=artist))
    elif source == "playlists":
        me.add(PlaylistTrack(playlist="Mine", track="Heard It!", artist=artist))
    elif source in ("snapshot top", "snapshot recent"):
        song = {"track": "Heard It!", "artist": artist, "uri": None}
        data = {"top": {"short_term": {"tracks": [song], "artists": []}}, "recent": []} if source == "snapshot top" \
            else {"top": {}, "recent": [{**song, "played_at": "2026-12-01T00:00:00Z"}]}
        me.add(SpotifySnapshot(data=json.dumps(data)))
    else:
        me.add(RecentPlay(played_at=when, track="heard  it", artist=artist.upper()))
    assert me.song() == ("A", "a2")
    if source != "plays by id":  # known by name: ruled out before spending a Spotify lookup on it
        assert (artist, "Heard It!") not in catalog.lookups


def test_the_history_is_checked_again_once_spotify_names_the_song(catalog):
    """Last.fm and the history can spell a song differently; the Spotify id still catches it."""
    me = Listener({"A": ["a1", "a2"]})
    me.add(PlaylistTrack(playlist="Mine", track="something else", artist="x",
                         uri=f"spotify:track:{Catalog.track_id(me.artist('A'), 'a1')}"))
    assert me.song() == ("A", "a2")


def test_artists_the_listener_already_plays_are_never_candidates(catalog):
    me = Listener({"A": ["a1"], "B": ["b1"]})
    me.add(Play(played_at=datetime(2026, 11, 2), track="anything", artist=me.artist("A"), ms_played=1000))
    assert me.song() == ("B", "b1")


# ---------- never a repeat ----------
def test_never_a_past_pick(catalog):
    me = Listener({"A": ["a1", "a2"], "B": ["b1"]})
    long_ago = DAY - timedelta(days=400)  # outside every variety window: only the no-repeat rule applies
    assert me.song(long_ago) == ("A", "a1")
    assert me.song() == ("A", "a2")


def test_a_past_pick_under_another_name_is_still_a_repeat(catalog):
    me = Listener({"A": ["a1", "a2"]})
    me.add(SongOfTheDay(day=DAY - timedelta(days=400), track_id=Catalog.track_id(me.artist("A"), "a1"),
                        artist_id="X" * 22, album_id="Y" * 22, track="A1 (2011 Remaster)", artist="Someone"))
    assert me.song() == ("A", "a2")


def test_a_month_of_picks_has_no_repeats(catalog):
    me = Listener({k: [f"{k.lower()}{i}" for i in range(1, 4)] for k in "ABCDEFGHIJKLMNOP"})
    picks = [me.pick(DAY + timedelta(days=i))["pick"] for i in range(30)]
    assert all(picks)
    assert len({p["url"] for p in picks}) == 30
    rows = me.saved()
    for i, a in enumerate(rows):  # and the variety rules held across the whole month
        for b in rows[i + 1:]:
            assert a.artist_id != b.artist_id or (b.day - a.day).days > sotd.ARTIST_GAP_DAYS
            assert a.album_id != b.album_id or (b.day - a.day).days > sotd.ALBUM_GAP_DAYS


def test_the_database_refuses_a_repeat(catalog):
    me = Listener({"A": ["a1"]})
    me.pick()
    found = catalog("app-token", me.artist("A"), "a1")[1]
    with SessionLocal() as s:
        assert sotd._save(s, me.id, DAY + timedelta(days=30), found) is None  # the day stays empty
    assert len(me.saved()) == 1


# ---------- variety ----------
def test_no_artist_twice_within_seven_days(catalog):
    me = Listener({"A": ["a1", "a2"], "B": ["b1", "b2"], "C": ["c1", "c2"]})
    assert me.song(DAY) == ("A", "a1")
    assert me.song(DAY + timedelta(days=7)) == ("B", "b1")  # day 7 is still within the week
    assert me.song(DAY + timedelta(days=8)) == ("A", "a2")  # day 8 is not
    assert me.song(DAY - timedelta(days=3)) == ("B", "b2")  # later picks count too: A's is 3 days on, B's 10


def test_the_artist_rule_goes_by_spotify_id_too(catalog):
    """Last.fm and Spotify can spell an artist differently ("Beyonce", "Beyoncé"): the same id is the same artist."""
    me = Listener({"A": ["a1"], "B": ["b1"]})
    me.add(SongOfTheDay(day=DAY - timedelta(days=1), track_id="T" * 22, artist_id=fake_id("artist", me.artist("A")),
                        album_id="Y" * 22, track="Old pick", artist="A, spelled differently"))
    assert me.song() == ("B", "b1")


def test_no_album_twice_within_fourteen_days(catalog):
    me = Listener({"A": ["a1"], "B": ["b1"], "C": ["c1", "c2"]})
    compilation = fake_id("album", "a compilation")
    catalog.albums = {(me.artist("A"), "a1"): compilation, (me.artist("B"), "b1"): compilation}
    assert me.song(DAY) == ("A", "a1")
    assert me.song(DAY + timedelta(days=14)) == ("C", "c1")  # B's song is on the same album, 14 days later
    assert me.song(DAY + timedelta(days=15)) == ("B", "b1")


def test_the_example_that_must_never_happen(catalog):
    """Five songs from one album by the top artist: never that album (or artist) five days running."""
    me = Listener({"A": ["m1", "m2", "m3", "m4", "m5"], "B": ["b1"], "C": ["c1"]})
    catalog.albums = {(me.artist("A"), m): fake_id("album", "the one album") for m in ("m1", "m2", "m3", "m4", "m5")}
    week = [me.song(DAY + timedelta(days=i)) for i in range(5)]
    assert week[:3] == [("A", "m1"), ("B", "b1"), ("C", "c1")] and week[3:] == [None, None]


# ---------- empty states ----------
def test_no_history_means_no_song(catalog):
    me = Listener({"A": ["a1"]}, plays=False)
    me.add(RecentPlay(played_at=datetime(2026, 12, 1), track="x", artist="y"))  # quick mode only
    assert me.pick() == {"date": "2026-12-17", "reason": sotd.NEEDS_HISTORY, "pick": None}
    assert catalog.lookups == []


def test_no_spotify_keys_means_no_song(catalog, monkeypatch):
    monkeypatch.setattr(settings, "spotify_client_id", None)
    me = Listener({"A": ["a1"]})
    assert me.pick()["reason"] == sotd.SPOTIFY_UNAVAILABLE and catalog.lookups == []


def test_nothing_new_left_is_an_empty_day(catalog):
    me = Listener({"A": ["a1"]})
    assert me.song(DAY - timedelta(days=100)) == ("A", "a1")
    assert me.pick() == {"date": "2026-12-17", "reason": sotd.NO_CANDIDATES, "pick": None}
    assert len(me.saved()) == 1  # an empty day stores nothing, so the next visit tries again


def test_no_similar_artists_is_an_empty_day(catalog):
    me = Listener({})
    assert me.pick()["reason"] == sotd.NO_CANDIDATES and catalog.lookups == []


def test_lookups_stop_at_the_cap_and_are_logged(catalog, caplog):
    me = Listener({k: [f"{k.lower()}1", f"{k.lower()}2"] for k in "ABCDEFGH"})  # 16 songs, none found
    catalog.missing = {(me.artist(k), f"{k.lower()}{i}") for k in "ABCDEFGH" for i in (1, 2)}
    with caplog.at_level(logging.WARNING, logger="linernotes.song_of_the_day"):
        assert me.pick()["reason"] == sotd.NO_CANDIDATES
    assert len(catalog.lookups) == sotd.MAX_LOOKUPS == 10
    assert catalog.lookups == [(me.artist(k), f"{k.lower()}{i}") for k in "ABCDE" for i in (1, 2)]  # best first
    [record] = caplog.records
    assert "16 candidates, 10 looked up (10 no exact match on Spotify, 0 failed requests, 0 broke a rule" \
           in record.getMessage() and "6 not looked up" in record.getMessage()


def test_failed_lookups_are_counted_apart(catalog, caplog):
    me = Listener({"A": ["a1", "a2"]})
    catalog.failing = True
    with caplog.at_level(logging.WARNING, logger="linernotes.song_of_the_day"):
        assert me.pick()["reason"] == sotd.NO_CANDIDATES
    assert "2 looked up (0 no exact match on Spotify, 2 failed requests" in caplog.records[0].getMessage()


def test_a_song_found_after_a_miss(catalog):
    me = Listener({"A": ["a1"], "B": ["b1"]})
    catalog.missing = {(me.artist("A"), "a1")}
    assert me.song() == ("B", "b1")


def test_erasing_the_listener_erases_the_picks(catalog):
    me = Listener({"A": ["a1"]})
    me.pick()
    with SessionLocal() as s:
        delete_profile(s, me.id)
        s.commit()
        assert s.scalar(select(func.count()).select_from(SongOfTheDay).where(SongOfTheDay.profile_id == me.id)) == 0


# ---------- GET /api/song-of-the-day ----------
@pytest.fixture
def listener(client, user, catalog):
    """The logged-in `client`, with an uploaded history by one seed artist whose similar artists have songs."""
    tag = uuid.uuid4().hex[:8]
    seed, names = f"Api Seed {tag}", {k: f"Api {k} {tag}" for k in "AB"}
    assert client.post("/api/upload", files=upload_files(extended_rows(10, artist=seed), EXTENDED_NAME)).status_code == 200
    with SessionLocal() as s:
        upsert(s, ArtistInfo, [{"artist": seed, "genres": "", "similar": "|".join(names.values()), "looked_up": True}])
        upsert(s, ArtistTopTracks, [{"artist": n, "tracks": f"{k.lower()}1|{k.lower()}2"} for k, n in names.items()])
        s.commit()
    return names


def test_the_route_needs_a_login(client):
    assert client.get("/api/song-of-the-day").status_code == 401


def test_the_route_gives_the_same_song_all_day(client, listener):
    today = utcnow().date()
    first = client.get("/api/song-of-the-day", params={"date": today.isoformat()}).json()
    assert first["date"] == today.isoformat() and first["reason"] is None
    assert (first["pick"]["artist"], first["pick"]["track"]) == (listener["A"], "a1")
    assert client.get("/api/song-of-the-day", params={"date": today.isoformat()}).json() == first
    assert client.get("/api/song-of-the-day").json() == first  # no date: the server's UTC date


@pytest.mark.parametrize("offset", [-1, 1])
def test_the_listeners_own_date_may_be_a_day_either_side_of_utc(client, listener, offset):
    day = (utcnow().date() + timedelta(days=offset)).isoformat()
    r = client.get("/api/song-of-the-day", params={"date": day})
    assert r.status_code == 200 and r.json()["date"] == day and r.json()["pick"]


@pytest.mark.parametrize("value", ["2", "-2", "not-a-date", "2026-13-01"])
def test_other_dates_are_refused(client, listener, value):
    day = (utcnow().date() + timedelta(days=int(value))).isoformat() if value.lstrip("-").isdigit() else value
    assert client.get("/api/song-of-the-day", params={"date": day}).status_code == 422
    with SessionLocal() as s:
        assert not s.scalar(select(func.count()).select_from(SongOfTheDay)
                            .where(SongOfTheDay.artist.in_(listener.values())))  # nothing was picked


def test_the_route_explains_an_empty_day(client, user, catalog):
    r = client.get("/api/song-of-the-day")
    assert r.status_code == 200
    assert r.json() == {"date": utcnow().date().isoformat(), "reason": "needs_history", "pick": None}
