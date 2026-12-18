"""Swipe: one recommended song at a time; like it or pass.

The songs come from the existing recommendations (recommend.candidates: Last.fm similar artists you've never
played, already re-ranked by your swipes, see taste.py) and their Last.fm top tracks. A song is left out if you've
swiped it either way, or if it's anywhere in your listening history (uploaded plays or Spotify recent plays).
Songs are dealt round-robin across artists, best artist first, so one artist never fills the stack.

Every swipe is saved (the swipes table) and feeds back into recommend.candidates, so Discover improves too.
"""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select, union
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

import enrich
import ratelimit
import recommend
import stats
import taste
from db import Play, Profile, RecentPlay, Swipe, lock_profile
from sessions import current_profile, get_db, writable_profile
from validation import clean_text

router = APIRouter(prefix="/api/swipe")

DECK_ARTISTS = 40  # candidate artists the stack draws from
TRACKS_PER_ARTIST = 5  # of each artist's Last.fm top tracks
MAX_SWIPES = 10_000  # per profile
SPOTIFY_ID = r"^[0-9A-Za-z]{1,64}$"


def find_track(artist: str, track: str) -> dict:
    """Spotify ids and album art for a song: {"track_id", "artist_id", "album_id", "album", "image"}, any of them
    missing when unknown. Nothing to ask yet, so cards show the artist's photo and swipes save no ids.

    TODO(swipe): once Song of the Day merges, return spotify.search_track(artist, track) here (mapped to these
    keys). The card and the saved swipe already carry whatever this returns."""
    return {}


def _heard(s, pid: int) -> set[str]:
    """Track keys of every song in this profile's listening history."""
    songs = union(select(Play.artist, Play.track).where(Play.profile_id == pid),
                  select(RecentPlay.artist, RecentPlay.track).where(RecentPlay.profile_id == pid))
    return {taste.track_key(a, t) for a, t in s.execute(songs)}


def next_cards(s, pid: int, n: int = 5) -> list[dict]:
    """The next `n` songs to swipe on, best first."""
    cands = recommend.candidates(s, pid, n=DECK_ARTISTS)
    if not cands:
        return []
    artists = [c["artist"] for c in cands]
    skip = taste.load(s, pid).swiped | _heard(s, pid)
    tops = enrich.top_tracks_many(s, artists)
    genres = stats._artist_genres(s, artists)
    queues = [(c, [t for t in tops[c["artist"]][:TRACKS_PER_ARTIST] if taste.track_key(c["artist"], t) not in skip])
              for c in cands]
    cards, depth = [], 0
    while len(cards) < n and any(len(tracks) > depth for _, tracks in queues):
        for c, tracks in queues:  # one song per artist per round, in score order
            if len(tracks) > depth and len(cards) < n:
                track = tracks[depth]
                cards.append({"track": track, "artist": c["artist"], "album": None, "image": None,
                              "genre": (genres.get(c["artist"]) or [None])[0], "because": c["because"][:2],
                              "track_id": None, "artist_id": None, "album_id": None,
                              **find_track(c["artist"], track)})
        depth += 1
    return cards


@router.get("/next")
def next_route(n: Annotated[int, Query(ge=1, le=20)] = 5, profile: Profile = Depends(current_profile),
               s=Depends(get_db)):
    """The next songs to swipe on. When there are none, `reason` says why: no history uploaded yet, no
    similar-artist data yet, or every song has been swiped."""
    cards = next_cards(s, profile.id, n)
    if cards:
        return {"cards": cards, "reason": None}
    if not stats.last_played(s, profile.id):
        reason = "no_history"
    elif not recommend.candidates(s, profile.id, n=1):
        reason = "no_data"
    else:
        reason = "done"
    return {"cards": [], "reason": reason}


class SwipeIn(BaseModel):
    track: Annotated[str, Field(min_length=1, max_length=1000)]
    artist: Annotated[str, Field(min_length=1, max_length=1000)]
    album: Annotated[str | None, Field(max_length=1000)] = None
    direction: Literal["like", "pass"]
    track_id: Annotated[str | None, Field(pattern=SPOTIFY_ID)] = None
    artist_id: Annotated[str | None, Field(pattern=SPOTIFY_ID)] = None
    album_id: Annotated[str | None, Field(pattern=SPOTIFY_ID)] = None


@router.post("")
def swipe_route(body: SwipeIn, profile: Profile = Depends(writable_profile), s=Depends(get_db)):
    """Save a like or a pass. A song is saved once: swiping it again (from another tab, say) changes nothing.
    The genre is the artist's top tag from the shared cache, not anything the page sends."""
    ratelimit.check("write", f"profile:{profile.id}")
    track, artist = clean_text(body.track, 300), clean_text(body.artist, 300)
    if not track or not artist:
        raise HTTPException(400, "A swipe needs a song and an artist.")
    if not lock_profile(s, profile.id):  # so the count below can't be overtaken by a swipe from another tab
        raise HTTPException(409, "This profile was deleted while your request was running.")
    if s.scalar(select(func.count()).select_from(Swipe).where(Swipe.profile_id == profile.id)) >= MAX_SWIPES:
        raise HTTPException(409, f"You've swiped {MAX_SWIPES:,} songs, the most there can be.")
    genre = (stats._artist_genres(s, [artist]).get(artist) or [None])[0]
    insert = (pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert)(Swipe)
    saved = s.execute(insert.values(
        profile_id=profile.id, track=track, artist=artist, album=clean_text(body.album, 300) or None,
        track_key=taste.track_key(artist, track), genre=genre[:100] if genre else None, direction=body.direction,
        spotify_track_id=body.track_id, spotify_artist_id=body.artist_id, spotify_album_id=body.album_id,
    ).on_conflict_do_nothing(index_elements=["profile_id", "track_key"]).returning(Swipe.id)).scalar()
    s.commit()  # RETURNING, not rowcount: Postgres drivers can report a skipped ON CONFLICT row as inserted
    return {"saved": saved is not None}
