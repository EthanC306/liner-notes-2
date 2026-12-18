"""Song of the Day: one song a day that the listener has never heard, the same song all day.

Where the songs come from: recommend.recommend(use_ai=False), the similar-artist list Discover shows (artists you
have never played, each with its most popular songs on Last.fm), taken in its order: best-matching artist first,
then that artist's most popular song first. Claude isn't asked to rerank: the pick is stored for the whole day, so
reordering would cost money and seconds for nothing.

A song is skipped when:
* it is anywhere in the listener's history: uploaded plays, Spotify recent plays, the Spotify snapshot (top tracks
  and recent plays) or their playlists. Matched by Spotify track id and by artist + title, ignoring case and
  punctuation;
* it was their song of the day before, on any day;
* its artist was picked within ARTIST_GAP_DAYS days of this day, or its album within ALBUM_GAP_DAYS. "Within N days"
  includes day N: an artist picked on the 1st is blocked through the 8th and can come back on the 9th.

Each song that passes the name checks is looked up on Spotify (spotify.search_track) for its ids, album and cover,
then checked again by id. At most MAX_LOOKUPS lookups per pick, LOOKUP_BATCH at a time, so the first visit of the day
stays quick. If they run out without a match the day has no song, and a warning logs how the lookups went, so it
shows whether exact title matching is too strict.

The pick is saved with INSERT ... ON CONFLICT DO NOTHING and read back (the same statement on SQLite and Postgres),
so two tabs asking at once get the same song. A day without a pick saves nothing; the next visit tries again.
"""
from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

import recommend
import spotify
import stats
from config import settings
from db import Play, PlaylistTrack, RecentPlay, SongOfTheDay, SpotifySnapshot, utcnow

log = logging.getLogger("linernotes.song_of_the_day")

ARTIST_GAP_DAYS = 7
ALBUM_GAP_DAYS = 14
MAX_LOOKUPS = 10
LOOKUP_BATCH = 5

# Why a day has no song (the page shows a message for each).
NEEDS_HISTORY = "needs_history"  # no uploaded plays: recommendations are built from them (quick mode too)
SPOTIFY_UNAVAILABLE = "spotify_unavailable"  # this server has no Spotify app keys to look songs up with
NO_CANDIDATES = "no_candidates"  # nothing left that is new, unrepeated and varied enough


def _key(text: object) -> str:
    """How names are compared: case, punctuation and spacing don't count."""
    return " ".join(re.sub(r"[^\w]+", " ", str(text or "").casefold()).split())


def _song(artist: object, track: object) -> tuple[str, str]:
    return _key(artist), _key(track)


def heard(s, pid: int) -> tuple[set[tuple[str, str]], set[str]]:
    """Every song anywhere in the listener's history, as (artist, title) keys and as Spotify track ids."""
    songs: set[tuple[str, str]] = set()
    ids: set[str] = set()

    def add(artist, track, uri) -> None:
        songs.add(_song(artist, track))
        if isinstance(uri, str) and uri.startswith("spotify:track:"):
            ids.add(uri.rsplit(":", 1)[1])

    for model in (Play, RecentPlay, PlaylistTrack):
        for artist, track, uri in s.execute(select(model.artist, model.track, model.uri)
                                            .where(model.profile_id == pid).distinct()):
            add(artist, track, uri)
    snap = s.get(SpotifySnapshot, pid)
    data = json.loads(snap.data) if snap else {}
    top = data.get("top") if isinstance(data.get("top"), dict) else {}
    tracks = [t for rng in top.values() if isinstance(rng, dict) for t in rng.get("tracks") or []]
    for t in tracks + list(data.get("recent") or []):
        if isinstance(t, dict):
            add(t.get("artist"), t.get("track"), t.get("uri"))
    return songs, ids


def for_day(s, pid: int, day: date) -> dict:
    """The listener's song for `day` (their own calendar date), picking and saving one if the day has none yet."""
    row = _saved(s, pid, day)
    if row is None:
        if not stats.last_played(s, pid):
            return _empty(day, NEEDS_HISTORY)
        if not settings.spotify_configured:
            return _empty(day, SPOTIFY_UNAVAILABLE)
        found = choose(s, pid, day)
        row = _save(s, pid, day, found) if found else None
    return _shown(day, row) if row else _empty(day, NO_CANDIDATES)


def choose(s, pid: int, day: date) -> dict | None:
    """The first recommended song that passes every rule, as spotify.search_track describes it; None if none does."""
    songs, ids = heard(s, pid)
    past = s.scalars(select(SongOfTheDay).where(SongOfTheDay.profile_id == pid)).all()
    past_ids = {p.track_id for p in past}
    past_songs = {_song(p.artist, p.track) for p in past}
    recent_artists = [p for p in past if abs((p.day - day).days) <= ARTIST_GAP_DAYS]
    artist_ids, artist_keys = {p.artist_id for p in recent_artists}, {_key(p.artist) for p in recent_artists}
    album_ids = {p.album_id for p in past if abs((p.day - day).days) <= ALBUM_GAP_DAYS}
    known_ids, known_songs = ids | past_ids, songs | past_songs

    # Name checks first: they cost nothing, and every song they rule out saves a Spotify lookup.
    queue, queued = [], set()
    for c in recommend.recommend(s, pid, use_ai=False)["items"]:
        for track in c.get("tracks") or []:
            key = _song(c["artist"], track)
            if key not in queued and key not in known_songs and key[0] not in artist_keys:
                queued.add(key)
                queue.append((c["artist"], track))

    def allowed(found: dict) -> bool:
        """The same rules again, now that Spotify has said exactly which song, artist and album this is."""
        return not (found["track_id"] in known_ids or _song(found["artist"], found["track"]) in known_songs
                    or found["artist_id"] in artist_ids or _key(found["artist"]) in artist_keys
                    or found["album_id"] in album_ids)

    token = spotify.app_token()
    to_look_up = queue[:MAX_LOOKUPS]
    no_match = failed = rejected = 0
    with ThreadPoolExecutor(max_workers=LOOKUP_BATCH) as pool:
        for start in range(0, len(to_look_up), LOOKUP_BATCH):
            batch = to_look_up[start:start + LOOKUP_BATCH]
            for ok, found in pool.map(lambda song: spotify.search_track(token, *song), batch):  # in order
                if not ok:
                    failed += 1
                elif found is None:
                    no_match += 1
                elif not allowed(found):
                    rejected += 1
                else:
                    return found
    log.warning("No song of the day for profile %s on %s: %d candidates, %d looked up (%d no exact match on Spotify, "
                "%d failed requests, %d broke a rule once identified), %d not looked up (cap %d)",
                pid, day.isoformat(), len(queue), len(to_look_up), no_match, failed, rejected,
                len(queue) - len(to_look_up), MAX_LOOKUPS)
    return None


def _saved(s, pid: int, day: date) -> SongOfTheDay | None:
    return s.scalar(select(SongOfTheDay).where(SongOfTheDay.profile_id == pid, SongOfTheDay.day == day))


def _save(s, pid: int, day: date, found: dict) -> SongOfTheDay | None:
    """Save the day's pick unless the day already has one (another tab got there first), then return whichever pick
    the day now has. None if the profile was erased meanwhile."""
    table = SongOfTheDay.__table__
    insert = (pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert)(table)
    try:
        s.execute(insert.values(**found, profile_id=pid, day=day, created_at=utcnow()).on_conflict_do_nothing())
        s.commit()
    except IntegrityError:  # the profile is gone (its foreign key no longer holds)
        s.rollback()
        return None
    return _saved(s, pid, day)


def _shown(day: date, row: SongOfTheDay) -> dict:
    return {"date": day.isoformat(), "reason": None, "pick": {
        "track": row.track, "artist": row.artist, "album": row.album, "image": spotify.safe_image_url(row.image),
        "url": f"https://open.spotify.com/track/{row.track_id}"}}


def _empty(day: date, reason: str) -> dict:
    return {"date": day.isoformat(), "reason": reason, "pick": None}
