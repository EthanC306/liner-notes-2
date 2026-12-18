"""Swipe: liking and passing on recommended songs, and how that changes recommendations (taste.py).

Each test builds its own little world of artists with unique names: one seed artist the listener plays, four
similar artists Last.fm "knows" (the candidates), and their top tracks. Nothing reaches Last.fm or Spotify.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

import recommend
import taste
from db import Account, ArtistInfo, ArtistTopTracks, SessionLocal, Swipe, upsert
from helpers import basic_rows, upload_files


# ---------- the weights ----------
def test_no_swipes_change_nothing():
    assert taste.multiplier() == 1.0


def test_one_pass_is_free_and_more_passes_cost():
    assert taste.multiplier(passes=1) == 1.0
    assert taste.multiplier(passes=2) < 1.0
    assert taste.multiplier(passes=3) < taste.multiplier(passes=2)


def test_passes_never_ban_and_likes_have_a_ceiling():
    assert taste.multiplier(passes=1000) == taste.FLOOR > 0
    assert taste.multiplier(likes=1000) == taste.CEILING


def test_likes_raise_and_genres_count_less_than_artists():
    assert taste.multiplier(likes=1) > taste.multiplier(genre_likes=1) > 1.0
    assert taste.multiplier(genre_passes=1) < 1.0


def test_track_keys_ignore_case_and_spacing():
    assert taste.track_key("The  Band", "Song One ") == taste.track_key("the band", "song one")
    assert taste.track_key("A", "B") != taste.track_key("A", "C")


# ---------- a listener with recommendations ----------
class World:
    def __init__(self, pid: int, seed: str, cands: list[str], genre: str):
        self.pid, self.seed, self.cands, self.genre = pid, seed, cands, genre

    def tracks(self, artist: str) -> list[str]:
        return [f"{artist} song {i}" for i in range(4)]

    def swipe(self, artist: str, track: str, direction: str) -> None:
        with SessionLocal() as s:
            genres = s.scalar(select(ArtistInfo.genres).where(ArtistInfo.artist == artist)) or ""
            s.add(Swipe(profile_id=self.pid, track=track, artist=artist, track_key=taste.track_key(artist, track),
                        genre=genres.split(",")[0] or None, direction=direction))
            s.commit()

    def scores(self) -> dict[str, int]:
        with SessionLocal() as s:
            return {c["artist"]: c["score"] for c in recommend.candidates(s, self.pid)}


@pytest.fixture
def world(client, user) -> World:
    """The listener plays one seed artist. Last.fm says A, B, C and D are similar, in that order; A and B share a
    genre, C and D have none."""
    u = uuid.uuid4().hex[:8]
    seed, genre = f"Seed {u}", f"genre-{u}"
    cands = [f"Cand {x} {u}" for x in "ABCD"]
    with SessionLocal() as s:
        upsert(s, ArtistInfo, [{"artist": seed, "genres": "", "similar": "|".join(cands), "looked_up": True}]
               + [{"artist": a, "genres": genre if a in cands[:2] else "", "similar": "", "looked_up": True}
                  for a in cands])
        pid = s.scalar(select(Account.profile_id).where(Account.email == user["email"]))
        w = World(pid, seed, cands, genre)
        upsert(s, ArtistTopTracks, [{"artist": a, "tracks": "|".join(w.tracks(a))} for a in cands])
        s.commit()
    assert client.post("/api/upload", files=upload_files(basic_rows(30, artist=seed))).status_code == 200
    return w


def test_similarity_alone_decides_without_swipes(world):
    a, b, c, d = world.cands
    scores = world.scores()
    assert list(scores) == [a, b, c, d]


def test_a_like_raises_the_artist(world):
    a, _, _, d = world.cands
    before = world.scores()
    world.swipe(d, world.tracks(d)[0], "like")
    after = world.scores()
    assert after[d] > before[d]
    assert list(after)[0] == d  # one like lifts the last pick above the first


def test_a_like_raises_the_genre(world):
    a, b, c, _ = world.cands
    before = world.scores()
    world.swipe(a, world.tracks(a)[0], "like")
    after = world.scores()
    assert after[b] > before[b]  # same genre as the liked song
    assert after[c] == before[c]  # no genre in common: untouched


def test_passes_lower_the_genre(world):
    a, b, c, _ = world.cands
    before = world.scores()
    world.swipe(a, world.tracks(a)[0], "pass")
    world.swipe(a, world.tracks(a)[1], "pass")
    after = world.scores()
    assert after[a] < before[a] and after[b] < before[b]
    assert after[c] == before[c]


def test_one_pass_does_not_demote_an_artist(world):
    _, _, c, _ = world.cands
    before = world.scores()
    world.swipe(c, world.tracks(c)[0], "pass")
    assert world.scores()[c] == before[c]


def test_repeated_passes_push_an_artist_down_but_never_out(world):
    a, b, c, d = world.cands
    for t in world.tracks(c)[:3]:
        world.swipe(c, t, "pass")
    scores = world.scores()
    assert list(scores)[-1] == c  # below D, which Last.fm ranked lower
    for i in range(30):  # far more passes than the floor needs
        world.swipe(c, f"another song {i}", "pass")
    scores = world.scores()
    assert c in scores and scores[c] > 0


def test_passed_songs_are_never_recommended_again(world):
    a = world.cands[0]
    first, second = world.tracks(a)[:2]
    world.swipe(a, second, "pass")
    with SessionLocal() as s:
        items = recommend.recommend(s, world.pid, use_ai=False)["items"]
    tracks = next(c["tracks"] for c in items if c["artist"] == a)
    assert first in tracks and second not in tracks
