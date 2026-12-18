"""How swipes change recommendations.

recommend.candidates scores each similar artist from Last.fm similarity, then multiplies that score by
`Taste.multiplier`. A like raises the artist (and, a little, every candidate in the same genre); a pass lowers them.
Everything is a multiplier around 1.0, so a listener who never swipes gets exactly the old ranking.

Tweak the weights below. FREE_PASSES keeps one pass from demoting an artist (you may just not like that one song),
and FLOOR keeps any number of passes from removing them: they sink, but stay on the list.
Songs themselves are never shown again once swiped (see swipe.py), and passed songs never come back anywhere.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from sqlalchemy import select

from db import Swipe

# ---------- the weights ----------
LIKE_ARTIST = 0.30    # each like: +30% for that artist
PASS_ARTIST = 0.20    # each pass after the free one: -20%
FREE_PASSES = 1       # one pass never lowers an artist
LIKE_GENRE = 0.10     # each like in a genre: +10% for candidates tagged with it
PASS_GENRE = 0.05     # each pass in a genre: -5%
FLOOR, CEILING = 0.25, 3.0   # pushed down, never banned; likes can't drown out similarity
GENRES_PER_ARTIST = 2  # how many of a candidate's top tags count toward the genre effect


def track_key(artist: str, track: str) -> str:
    """How a song is recognised everywhere swipes are compared: case and spacing don't matter."""
    def norm(text: str) -> str:
        return " ".join((text or "").casefold().split())
    return f"{norm(artist)}\t{norm(track)}"


def multiplier(likes: int = 0, passes: int = 0, genre_likes: int = 0, genre_passes: int = 0) -> float:
    """What a candidate's similarity score is multiplied by, given the swipes on its artist and its genres."""
    artist_effect = LIKE_ARTIST * likes - PASS_ARTIST * max(0, passes - FREE_PASSES)
    genre_effect = LIKE_GENRE * genre_likes - PASS_GENRE * genre_passes
    return min(CEILING, max(FLOOR, 1.0 + artist_effect + genre_effect))


@dataclass
class Taste:
    """One listener's swipes, counted. Artist counts are keyed by the caller's normalized name."""
    likes: Counter = field(default_factory=Counter)
    passes: Counter = field(default_factory=Counter)
    genre_likes: Counter = field(default_factory=Counter)
    genre_passes: Counter = field(default_factory=Counter)
    swiped: set[str] = field(default_factory=set)   # track keys of every song swiped either way
    passed: set[str] = field(default_factory=set)   # track keys of songs passed on

    def __bool__(self) -> bool:
        return bool(self.swiped)

    def multiplier(self, artist_key: str, genres: Iterable[str] = ()) -> float:
        genres = list(genres)[:GENRES_PER_ARTIST]
        return multiplier(self.likes[artist_key], self.passes[artist_key],
                          sum(self.genre_likes[g] for g in genres), sum(self.genre_passes[g] for g in genres))


def load(s, pid: int, artist_key: Callable[[str], str] = str) -> Taste:
    """Every swipe this profile has made, counted per artist (by `artist_key`) and per genre."""
    taste = Taste()
    for artist, genre, direction, key in s.execute(
            select(Swipe.artist, Swipe.genre, Swipe.direction, Swipe.track_key).where(Swipe.profile_id == pid)):
        liked = direction == "like"
        (taste.likes if liked else taste.passes)[artist_key(artist)] += 1
        if genre:
            (taste.genre_likes if liked else taste.genre_passes)[genre] += 1
        taste.swiped.add(key)
        if not liked:
            taste.passed.add(key)
    return taste
