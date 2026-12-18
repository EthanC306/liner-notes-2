"""Every external metadata call lives here, so a source can be swapped if an API changes.

Last.fm: artist genres (top tags), similar artists, artist top tracks.  Needs LASTFM_API_KEY.
MusicBrainz: track release year.  No key; at most 1 request per second (their rule).
Results are cached in artist_info / track_info / artist_top_tracks, so each lookup happens once for everyone.

Profile enrichment runs on ONE background worker thread per process, fed by a queue, never on the request thread
pool: a burst of uploads queues work instead of tying up the threads that serve pages. MusicBrainz turns are booked
in the database (wait_for_musicbrainz), so it sees one request per second from the whole deployment, however many
server processes and uploads there are.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
from sqlalchemy import func, select

from config import settings
from db import ArtistInfo, ArtistTopTracks, Play, SessionLocal, TrackInfo, reserve_slot, upsert, utcnow
from validation import clean_text, year_of

log = logging.getLogger("linernotes.enrich")

JUNK_TAGS = {"seen live", "favorites", "favourite", "love", "awesome", "beautiful", "albums i own"}
MUSICBRAINZ_INTERVAL = 1.1  # seconds between MusicBrainz request starts, across all server processes


def _user_agent() -> dict[str, str]:
    # MusicBrainz asks every client to identify itself with a way to reach its operator.
    contact = settings.public_url or "https://github.com/EthanC306/liner-notes-2"
    return {"User-Agent": f"LinerNotes/1.0 (+{contact})"}


LASTFM_NOT_FOUND = 6  # "The artist you supplied could not be found": a real answer, safe to cache as empty
_lastfm_errors_logged: set[int] = set()


def _lastfm(method: str, **params):
    """The decoded answer, {} when Last.fm doesn't know the artist, or None when the request failed (a bad or
    suspended key, a rate limit, an outage), which callers must not cache."""
    if not settings.lastfm_api_key:
        return None
    try:
        r = httpx.get("https://ws.audioscrobbler.com/2.0/", timeout=10, headers=_user_agent(),
                      params={"method": method, "api_key": settings.lastfm_api_key, "format": "json", **params})
        data = r.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if "error" in data:  # Last.fm reports errors in the body, with a 200 or a 4xx status
        if data["error"] == LASTFM_NOT_FOUND:
            return {}
        if data["error"] not in _lastfm_errors_logged:  # once per code, not once per artist
            _lastfm_errors_logged.add(data["error"])
            log.warning("Last.fm %s failed: error %s, %s", method, data["error"], data.get("message"))
        return None
    return data if r.status_code == 200 else None


def _names(items, limit: int) -> list[str]:
    """Clean names out of a Last.fm list, skipping anything malformed."""
    out = []
    for item in items if isinstance(items, list) else []:
        name = clean_text(item.get("name") if isinstance(item, dict) else None, 300)
        if name:
            out.append(name)
        if len(out) >= limit:
            break
    return out


def lookup_artist(name: str) -> tuple[str, str] | None:
    """(genres, similar artists), or None if Last.fm couldn't be asked: don't cache that, try again next time."""
    tags = _lastfm("artist.gettoptags", artist=name)
    if tags is None:
        return None
    genres = [t.lower() for t in _names((tags.get("toptags") or {}).get("tag"), 8)
              if t.lower() not in JUNK_TAGS and not t.isdigit() and "," not in t and "|" not in t][:4]
    sim = _lastfm("artist.getsimilar", artist=name, limit=15)
    if sim is None:
        return None
    similar = [a for a in _names((sim.get("similarartists") or {}).get("artist"), 15) if "|" not in a]
    return ",".join(genres), "|".join(similar)


def _lucene_phrase(text: str) -> str:
    """Quote text for a Lucene phrase query: only the backslash and the quote are special inside quotes."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def wait_for_musicbrainz(interval: float | None = None) -> None:
    """Wait until this process may send its next MusicBrainz request. Turns are booked in the database
    (db.reserve_slot), so all server processes together stay at one request per MUSICBRAINZ_INTERVAL, not one each."""
    gap = timedelta(seconds=MUSICBRAINZ_INTERVAL if interval is None else interval)
    with SessionLocal() as s:
        start = reserve_slot(s, "musicbrainz", gap)
        s.commit()
    wait = (start - utcnow()).total_seconds()
    if wait > 0:
        time.sleep(wait)


NO_YEAR = 0  # lookup_release_year's answer when MusicBrainz was asked and has no year: safe to cache


def lookup_release_year(artist: str, track: str) -> int | None:
    """The earliest release year, NO_YEAR when MusicBrainz has none, or None when it couldn't be asked (a timeout,
    a rate limit, an outage), which callers must not cache: the next run asks again."""
    if not settings.musicbrainz_enabled:
        return None
    query = f"recording:{_lucene_phrase(track)} AND artist:{_lucene_phrase(artist)}"
    wait_for_musicbrainz()
    try:
        r = httpx.get("https://musicbrainz.org/ws/2/recording", headers=_user_agent(), timeout=10,
                      params={"query": query, "fmt": "json", "limit": 5})
        if r.status_code != 200:  # MusicBrainz answers a rate limit with 503 and an error body
            return None
        recordings = r.json().get("recordings")
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    if not isinstance(recordings, list):
        return None
    years = [year for rec in recordings
             if isinstance(rec, dict) and (year := year_of(rec.get("first-release-date")))]
    return min(years) if years else NO_YEAR


def _fetch_top_tracks(artist: str) -> list[str] | None:
    """None means the request failed (don't cache); [] means Last.fm has nothing."""
    data = _lastfm("artist.gettoptracks", artist=artist, limit=5)
    if not isinstance(data, dict) or not isinstance(data.get("toptracks"), dict):
        return None
    return [t for t in _names(data["toptracks"].get("track"), 5) if "|" not in t]


def top_tracks_many(s, artists: list[str]) -> dict[str, list[str]]:
    """Top tracks for many artists at once: one cache query, then any misses fetched in parallel and saved."""
    artists = list(dict.fromkeys(a for a in artists if a))
    if not artists:
        return {}
    out = {r.artist: [t for t in r.tracks.split("|") if t]
           for r in s.scalars(select(ArtistTopTracks).where(ArtistTopTracks.artist.in_(artists)))}
    misses = [a for a in artists if a not in out]
    if misses and settings.lastfm_api_key:
        found = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for artist, tracks in zip(misses, pool.map(_fetch_top_tracks, misses), strict=True):
                if tracks is not None:
                    found[artist] = tracks
        out.update(found)
        # The caches below are shared by everyone, and other requests (and the other workers' enrichment
        # threads) may be saving the same artist right now: upsert, never read-then-insert.
        upsert(s, ArtistTopTracks, [{"artist": a, "tracks": "|".join(t)} for a, t in found.items()])
        s.commit()
    return {a: out.get(a, []) for a in artists}


def artist_top_tracks(s, artist: str, limit: int = 5) -> list[str]:
    return top_tracks_many(s, [artist])[artist][:limit]


def enrich_profile(profile_id: int, max_tracks: int = 150) -> None:
    """Fill artist genres and release years for this profile's most-played music. Runs on the worker thread."""
    with SessionLocal() as s:
        if settings.lastfm_api_key:
            artists = [a for (a,) in s.execute(
                select(Play.artist).where(Play.profile_id == profile_id)
                .group_by(Play.artist).order_by(func.count().desc()).limit(200))]
            for a in artists:
                info = s.get(ArtistInfo, a)
                if info and info.looked_up:
                    continue
                found = lookup_artist(a)
                if found is None:  # a failed request isn't "no genres": leave it unlooked-up so it's retried
                    continue
                genres, similar = found
                upsert(s, ArtistInfo, [{"artist": a, "genres": genres, "similar": similar, "looked_up": True}])
                s.commit()

        if not settings.musicbrainz_enabled:
            return
        tracks = s.execute(
            select(Play.artist, Play.track).where(Play.profile_id == profile_id)
            .group_by(Play.artist, Play.track).order_by(func.count().desc()).limit(max_tracks)).all()
        for artist, track in tracks:
            key = f"{artist}\t{track}"
            info = s.get(TrackInfo, key)
            if info and info.looked_up:
                continue
            year = lookup_release_year(artist, track)
            if year is None:  # a failed request isn't "no year": leave it unlooked-up so it's retried
                continue
            upsert(s, TrackInfo, [{"key": key, "release_year": year or None, "looked_up": True}])
            s.commit()


# ---------- the worker ----------
_queue: queue.Queue[int] = queue.Queue()
_queued: set[int] = set()  # profiles waiting in the queue, so a burst of uploads queues each profile once
_lock = threading.Lock()
_worker: threading.Thread | None = None


def schedule(profile_id: int) -> None:
    """Enrich a profile in the background. Cheap and non-blocking; duplicates of a queued profile are dropped."""
    global _worker
    if not settings.enrichment_enabled:
        return
    with _lock:
        if profile_id in _queued:
            return
        _queued.add(profile_id)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, name="enrichment", daemon=True)
            _worker.start()
    _queue.put(profile_id)


def _work() -> None:
    while True:
        profile_id = _queue.get()
        with _lock:
            _queued.discard(profile_id)  # an upload arriving mid-run queues the profile again: nothing is missed
        try:
            enrich_profile(profile_id)
        except Exception:
            log.exception("Enriching profile %s failed", profile_id)
        finally:
            _queue.task_done()


def pending() -> int:
    """Profiles waiting for enrichment (for health checks and tests)."""
    return _queue.unfinished_tasks
