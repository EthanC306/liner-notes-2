"""Swipe: liking and passing on recommended songs, and how that changes recommendations (taste.py).

Each test builds its own little world of artists with unique names: one seed artist the listener plays, four
similar artists Last.fm "knows" (the candidates), and their top tracks. Nothing reaches Last.fm or Spotify.
"""
from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from sqlalchemy import select

import recommend
import taste
from db import Account, ArtistInfo, ArtistTopTracks, RecentPlay, SessionLocal, Swipe, upsert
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


# ---------- the swipe stack and API ----------
def deal(client, n: int = 20) -> list[dict]:
    r = client.get("/api/swipe/next", params={"n": n})
    assert r.status_code == 200, r.text
    return r.json()["cards"]


def send(client, card: dict, direction: str):
    return client.post("/api/swipe", json={"track": card["track"], "artist": card["artist"], "direction": direction})


def keys(cards: list[dict]) -> set[str]:
    return {taste.track_key(c["artist"], c["track"]) for c in cards}


def test_cards_come_from_the_recommendations_one_artist_at_a_time(client, world):
    cards = deal(client, 6)
    assert [c["artist"] for c in cards] == [*world.cands, *world.cands[:2]]  # round-robin, best artist first
    assert [c["track"] for c in cards[:4]] == [world.tracks(a)[0] for a in world.cands]
    assert cards[0]["because"] == [world.seed] and cards[0]["genre"] == world.genre and cards[2]["genre"] is None
    assert cards[0]["image"] is None and cards[0]["track_id"] is None  # until Spotify track search is wired in


def test_swipes_are_saved(client, world):
    card = deal(client, 1)[0]
    r = client.post("/api/swipe", json={"track": card["track"], "artist": card["artist"], "album": "An Album",
                                        "direction": "like", "genre": "made up by the page"})
    assert r.status_code == 200 and r.json() == {"saved": True}
    with SessionLocal() as s:
        rows = s.scalars(select(Swipe).where(Swipe.profile_id == world.pid)).all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.track, row.artist, row.album, row.direction) == (card["track"], card["artist"], "An Album", "like")
    assert row.genre == world.genre  # from the shared cache, never from the request
    assert row.track_key == taste.track_key(card["artist"], card["track"]) and row.swiped_at is not None
    assert send(client, deal(client, 1)[0], "pass").json() == {"saved": True}
    with SessionLocal() as s:
        assert sorted(s.scalars(select(Swipe.direction).where(Swipe.profile_id == world.pid))) == ["like", "pass"]


def test_a_song_is_saved_once(client, world):
    card = deal(client, 1)[0]
    assert send(client, card, "like").json() == {"saved": True}
    assert send(client, card, "pass").json() == {"saved": False}  # a second tab, a double click
    with SessionLocal() as s:
        assert s.scalars(select(Swipe.direction).where(Swipe.profile_id == world.pid)).all() == ["like"]


def test_swiped_songs_never_come_back(client, world):
    swiped: set[str] = set()
    for i in range(len(world.cands) * 4):  # every song in this world, liked and passed in turn
        cards = deal(client)
        assert cards and not keys(cards) & swiped
        assert send(client, cards[0], "like" if i % 2 else "pass").status_code == 200
        swiped |= keys(cards[:1])
    r = client.get("/api/swipe/next").json()
    assert r == {"cards": [], "reason": "done"}


def test_songs_from_listening_history_never_show_up(client, world):
    a, b = world.cands[:2]
    with SessionLocal() as s:  # heard on Spotify lately (a different spelling, even)
        s.add(RecentPlay(profile_id=world.pid, played_at=datetime(2024, 3, 1, 9), track=world.tracks(a)[0].upper(),
                         artist=a.lower()))
        s.commit()
    rows = [{"endTime": "2024-02-01 10:00", "artistName": b, "trackName": world.tracks(b)[1], "msPlayed": 200_000}]
    assert client.post("/api/upload", files=upload_files(rows)).status_code == 200  # in the uploaded history
    cards = deal(client)
    assert taste.track_key(a, world.tracks(a)[0]) not in keys(cards)
    assert taste.track_key(a, world.tracks(a)[1]) in keys(cards)
    assert b not in {c["artist"] for c in cards}  # an artist you play isn't a recommendation at all


def test_swipes_reorder_the_stack(client, world):
    d = world.cands[3]
    send(client, next(c for c in deal(client) if c["artist"] == d), "like")
    assert deal(client, 1)[0]["artist"] == d


def test_empty_stack_says_why(client, user):
    assert client.get("/api/swipe/next").json() == {"cards": [], "reason": "no_history"}
    rows = [{"endTime": "2024-02-01 10:00", "artistName": f"Unknown {uuid.uuid4().hex}", "trackName": "x",
             "msPlayed": 200_000}]
    client.post("/api/upload", files=upload_files(rows))
    assert client.get("/api/swipe/next").json() == {"cards": [], "reason": "no_data"}  # no similar-artist data


def test_the_demo_can_look_but_not_save(client, demo):
    assert client.get("/api/swipe/next").status_code == 200
    r = client.post("/api/swipe", json={"track": "Song", "artist": "Someone", "direction": "like"})
    assert r.status_code == 403


@pytest.mark.parametrize("body", [
    {"track": "Song", "artist": "A", "direction": "maybe"},
    {"track": "", "artist": "A", "direction": "like"},
    {"track": "Song", "artist": "A", "direction": "like", "track_id": "not/an id"},
    {"track": "Song", "direction": "like"},
])
def test_bad_swipes_are_refused(client, user, body):
    assert client.post("/api/swipe", json=body).status_code == 422


def test_swipes_are_capped(client, world, monkeypatch):
    import swipe
    monkeypatch.setattr(swipe, "MAX_SWIPES", 2)
    cards = deal(client, 3)
    assert [send(client, c, "pass").status_code for c in cards] == [200, 200, 409]
