"""Quick setup through the Spotify Web API.

The user connects Spotify once; we fetch a snapshot (top tracks and artists for three time ranges, the last 50 plays,
and the songs in playlists they own) and store it. Access tokens are used for that one fetch and never saved.

Development Mode limits (Feb 2026): at most 5 users, each added in the Spotify developer dashboard, and the app owner
needs Premium. The redirect URI must match one registered in the dashboard exactly (Spotify rejects "localhost";
use http://127.0.0.1:8000/api/spotify/callback for local runs).
"""
import base64
import json
import os
import secrets
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select

from db import ArtistImage, PlaylistTrack, Profile, SessionLocal, SpotifyLogin, SpotifySnapshot

router = APIRouter(prefix="/api/spotify")

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
SCOPES = "user-top-read user-read-recently-played playlist-read-private playlist-read-collaborative"
RANGES = {"short_term": "Last 4 weeks", "medium_term": "Last 6 months", "long_term": "Last year"}
MAX_PLAYLISTS = 30
STATE_TTL = 600

# state -> (profile id or None for "sign up / log in with Spotify", redirect uri, expiry).
# One server process, so memory is enough for a 10-minute login hop.
_pending: dict[str, tuple[int | None, str, float]] = {}
# one-time login code -> (profile key, expiry). Keeps the key itself out of the redirect URL and browser history.
_logins: dict[str, tuple[str, float]] = {}
LOGIN_TTL = 120


class SpotifyError(Exception):
    pass


def db():
    with SessionLocal() as s:
        yield s


def fake_mode() -> bool:
    """SPOTIFY_FAKE=1: no Spotify app needed. Connect skips Spotify's login and uses a built-in sample snapshot,
    so the quick-setup flow can be tried and demoed without keys."""
    return os.getenv("SPOTIFY_FAKE", "").lower() in ("1", "true", "yes")


def _creds():
    if fake_mode():
        return ("fake", "fake")
    cid, secret = os.getenv("SPOTIFY_CLIENT_ID"), os.getenv("SPOTIFY_CLIENT_SECRET")
    return (cid, secret) if cid and secret else None


def _redirect_uri(request: Request) -> str:
    return os.getenv("SPOTIFY_REDIRECT_URI") or f"{str(request.base_url).rstrip('/')}/api/spotify/callback"


# ---------- HTTP (kept small so tests can replace them) ----------
def exchange_code(code: str, redirect_uri: str) -> str:
    if fake_mode():
        return "fake-token"
    cid, secret = _creds()
    auth = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    r = httpx.post(TOKEN_URL, timeout=15, headers={"Authorization": f"Basic {auth}"},
                   data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri})
    if r.status_code != 200:
        raise SpotifyError("Spotify didn't accept the login. Try connecting again.")
    return r.json()["access_token"]


def api_get(token: str, path: str, **params) -> dict:
    if fake_mode():
        return _fake_get(path, params)
    r = httpx.get(f"{API}{path}", params=params, timeout=15, headers={"Authorization": f"Bearer {token}"})
    if r.status_code == 403:
        raise SpotifyError("Spotify refused access. While the app is in Development Mode, your Spotify account "
                           "has to be added as a user in the app's Spotify developer dashboard (5 users max).")
    if r.status_code == 429:
        raise SpotifyError("Spotify is rate limiting us. Wait a minute and connect again.")
    r.raise_for_status()
    return r.json()


# ---------- Fake Spotify (SPOTIFY_FAKE=1) ----------
def _fake_track(name, artist, year):
    return {"name": name, "type": "track", "uri": None, "artists": [{"name": artist}],
            "album": {"name": "", "release_date": f"{year}-01-01", "images": []}}


_FAKE_SONGS = [("Motion Sickness", "Phoebe Bridgers", 2017), ("Pink Pony Club", "Chappell Roan", 2020),
               ("Nights", "Frank Ocean", 2016), ("Bags", "Clairo", 2019), ("Dreams", "Fleetwood Mac", 1977),
               ("Kyoto", "Phoebe Bridgers", 2020), ("Seventeen", "Sharon Van Etten", 2019), ("Ivy", "Frank Ocean", 2016),
               ("Cherry Wine", "Hozier", 2016), ("Heroes", "David Bowie", 1977), ("Silver Springs", "Fleetwood Mac", 1976),
               ("Good Luck, Babe!", "Chappell Roan", 2024)]
_FAKE_ARTISTS = [("Phoebe Bridgers", ["indie folk", "indie pop"]), ("Chappell Roan", ["pop", "indie pop"]),
                 ("Frank Ocean", ["r&b", "neo soul"]), ("Fleetwood Mac", ["soft rock", "classic rock"]),
                 ("Clairo", ["bedroom pop", "indie pop"]), ("Hozier", ["irish singer-songwriter", "indie folk"]),
                 ("David Bowie", ["glam rock", "art rock"]), ("Sharon Van Etten", ["indie folk", "chamber pop"])]


def _fake_get(path: str, params: dict) -> dict:
    if path == "/me":
        return {"id": "fake-user", "display_name": "Sample Spotify listener"}
    if path == "/me/top/tracks":  # shuffle the order a little per range so the range buttons visibly change
        shift = list(RANGES).index(params["time_range"]) * 3
        return {"items": [_fake_track(*x) for x in _FAKE_SONGS[shift:] + _FAKE_SONGS[:shift]]}
    if path == "/me/top/artists":
        shift = list(RANGES).index(params["time_range"]) * 2
        return {"items": [{"name": a, "genres": g, "images": []} for a, g in _FAKE_ARTISTS[shift:] + _FAKE_ARTISTS[:shift]]}
    if path == "/me/player/recently-played":
        return {"items": [{"track": _fake_track(*_FAKE_SONGS[i % len(_FAKE_SONGS)]),
                           "played_at": f"2026-11-{14 - i // 4:02d}T{20 - i % 4 * 3:02d}:15:00Z"} for i in range(20)]}
    if path == "/me/playlists":
        return {"items": [{"id": "fake1", "name": "Late night", "owner": {"id": "fake-user"}},
                          {"id": "fake2", "name": "Someone else's mix", "owner": {"id": "other"}}]}
    if path == "/playlists/fake1/items":
        return {"items": [{"item": _fake_track(*x)} for x in _FAKE_SONGS[2:8]], "next": None}
    raise SpotifyError(f"Fake Spotify has no data for {path}")


# ---------- Artist photos (app-only token, no user login needed) ----------
_app_token: tuple[str, float] | None = None  # (token, expiry)
MAX_IMAGE_NAMES = 40


def app_token() -> str | None:
    """Client-credentials token for public catalog lookups. Cached until shortly before it expires."""
    global _app_token
    creds = _creds()
    if not creds or fake_mode():
        return None
    if _app_token and _app_token[1] > time.time():
        return _app_token[0]
    auth = base64.b64encode(f"{creds[0]}:{creds[1]}".encode()).decode()
    try:
        r = httpx.post(TOKEN_URL, timeout=10, headers={"Authorization": f"Basic {auth}"},
                       data={"grant_type": "client_credentials"})
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    body = r.json()
    _app_token = (body["access_token"], time.time() + body.get("expires_in", 3600) - 60)
    return _app_token[0]


def search_artist_image(token: str, name: str) -> tuple[bool, str | None]:
    """(ok, url). ok=False means the request failed, so the miss isn't cached."""
    try:
        r = httpx.get(f"{API}/search", timeout=10, headers={"Authorization": f"Bearer {token}"},
                      params={"q": name, "type": "artist", "limit": 5})
    except httpx.HTTPError:
        return False, None
    if r.status_code != 200:
        return False, None
    items = [a for a in r.json().get("artists", {}).get("items", []) if a]
    match = next((a for a in items if a.get("name", "").casefold() == name.casefold()), None)
    if not match:
        return True, None  # don't guess: a near-miss would show the wrong person
    imgs = sorted(match.get("images") or [], key=lambda i: i.get("width") or 0)
    pick = next((i for i in imgs if (i.get("width") or 0) >= 160), imgs[-1] if imgs else None)
    return True, pick["url"] if pick else None


DEEZER_SEARCH = "https://api.deezer.com/search/artist"


def deezer_artist_image(name: str) -> tuple[bool, str | None]:
    """Fallback photo source: Deezer's public search needs no key and works in demo mode too."""
    try:
        r = httpx.get(DEEZER_SEARCH, timeout=10, params={"q": name, "limit": 5})
    except httpx.HTTPError:
        return False, None
    if r.status_code != 200 or "error" in r.json():
        return False, None
    items = r.json().get("data") or []
    match = next((a for a in items if a.get("name", "").casefold() == name.casefold()), None)
    url = (match or {}).get("picture_medium") or ""
    # Deezer serves a generic silhouette for artists without a photo; its path has an empty hash.
    return True, url if url and "/artist//" not in url else None


def find_artist_image(token: str | None, name: str) -> tuple[bool, str | None]:
    ok, url = search_artist_image(token, name) if token else (True, None)
    if url:
        return True, url
    ok2, url = deezer_artist_image(name)
    return ok and ok2, url


def artist_images(s, names: list[str]) -> dict[str, str | None]:
    names = list(dict.fromkeys(n for n in names if n))[:MAX_IMAGE_NAMES]
    if not names:
        return {}
    # url "" = checked every source, nothing found. None rows predate the Deezer fallback, so retry them.
    out = {r.artist: r.url for r in s.scalars(select(ArtistImage).where(ArtistImage.artist.in_(names)))
           if r.url is not None}
    misses = [n for n in names if n not in out]
    if misses:
        token = app_token()
        with ThreadPoolExecutor(max_workers=6) as pool:
            for name, (ok, url) in zip(misses, pool.map(lambda n: find_artist_image(token, n), misses)):
                if ok:
                    out[name] = url or ""
                    s.merge(ArtistImage(artist=name, url=url or ""))
        s.commit()
    return {n: out.get(n) or None for n in names}


# ---------- Snapshot ----------
def _track(t: dict) -> dict:
    album = t.get("album") or {}
    return {"track": t["name"][:300], "artist": (t.get("artists") or [{}])[0].get("name", "Unknown")[:300],
            "album": album.get("name", "")[:300], "uri": t.get("uri"),
            "year": int(album["release_date"][:4]) if (album.get("release_date") or "")[:4].isdigit() else None,
            "image": next((i["url"] for i in album.get("images", [])[-1:]), None)}


def fetch_snapshot(token: str) -> tuple[dict, list[dict]]:
    """Returns (snapshot, playlist_tracks) for one connected user."""
    me = api_get(token, "/me")
    top = {}
    for rng in RANGES:
        tracks = api_get(token, "/me/top/tracks", time_range=rng, limit=50)["items"]
        artists = api_get(token, "/me/top/artists", time_range=rng, limit=50)["items"]
        top[rng] = {"tracks": [_track(t) for t in tracks],
                    "artists": [{"artist": a["name"], "genres": a.get("genres", [])[:4],
                                 "image": next((i["url"] for i in a.get("images", [])[-1:]), None)} for a in artists]}
    recent = [{**_track(i["track"]), "played_at": i["played_at"]}
              for i in api_get(token, "/me/player/recently-played", limit=50)["items"] if i.get("track")]

    # Playlist songs are only readable for playlists the user owns or collaborates on.
    playlist_tracks, playlists = [], []
    for pl in api_get(token, "/me/playlists", limit=50)["items"][:MAX_PLAYLISTS]:
        if not pl or ((pl.get("owner") or {}).get("id") != me.get("id") and not pl.get("collaborative")):
            continue
        rows = []
        path, params = f"/playlists/{pl['id']}/items", {"limit": 100}
        for _ in range(5):  # up to 500 songs per playlist
            page = api_get(token, path, **params)
            for it in page.get("items", []):
                t = it.get("item") or it.get("track")
                if t and t.get("type", "track") == "track" and t.get("name"):
                    tr = _track(t)
                    rows.append({"playlist": pl["name"][:300], "track": tr["track"], "artist": tr["artist"],
                                 "album": tr["album"], "uri": tr["uri"]})
            if not page.get("next"):
                break
            params = {"limit": 100, "offset": params.get("offset", 0) + 100}
        playlists.append({"name": pl["name"], "tracks": len(rows)})
        playlist_tracks += rows
    return {"name": me.get("display_name") or "", "spotify_id": me.get("id"), "top": top, "recent": recent, "playlists": playlists}, playlist_tracks


def quick_view(snapshot: dict) -> dict:
    """What the quick pages show: top lists per range plus genre and decade breakdowns."""
    long = snapshot["top"].get("long_term") or snapshot["top"].get("medium_term") or {"tracks": [], "artists": []}
    genres = Counter()
    for i, a in enumerate(long["artists"]):
        for g in a["genres"][:2]:
            genres[g] += 50 - i  # higher-ranked artists count more
    decades = Counter(f"{t['year'] // 10 * 10}s" for t in long["tracks"] if t.get("year"))
    return {"ranges": RANGES, "top": snapshot["top"], "recent": snapshot["recent"], "playlists": snapshot["playlists"],
            "genres": genres.most_common(15), "decades": sorted(decades.items())}


# ---------- Routes ----------
@router.get("/status")
def status():
    return {"configured": _creds() is not None, "fake": fake_mode()}


@router.post("/start")
def start(request: Request, x_profile_key: str | None = Header(None), s=Depends(db)):
    """With a profile key: connect Spotify to that profile. Without: sign up or log in with Spotify."""
    if not _creds():
        raise HTTPException(503, "Spotify isn't set up on this server (SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET).")
    pid = None
    if x_profile_key:
        pid = s.scalar(select(Profile.id).where(Profile.secret == x_profile_key))
        if not pid:
            raise HTTPException(401, "Unknown profile key")
    now = time.time()
    for store in (_pending, _logins):
        for k in [k for k, v in store.items() if v[-1] < now]:
            del store[k]
    state, redirect_uri = secrets.token_urlsafe(24), _redirect_uri(request)
    _pending[state] = (pid, redirect_uri, now + STATE_TTL)
    if fake_mode():  # skip Spotify's login page and come straight back, as if the user had approved
        return {"url": "/api/spotify/callback?" + urlencode({"state": state, "code": "fake"})}
    return {"url": f"{AUTH_URL}?" + urlencode({"client_id": _creds()[0], "response_type": "code", "scope": SCOPES,
                                               "redirect_uri": redirect_uri, "state": state})}


@router.get("/callback")
def callback(state: str = "", code: str = "", error: str = "", s=Depends(db)):
    pending = _pending.pop(state, None)
    if error or not pending or pending[2] < time.time():
        msg = "Spotify connection was cancelled." if error else "That Spotify login expired. Try connecting again."
        return RedirectResponse("/?" + urlencode({"spotify_error": msg}), status_code=303)
    pid, redirect_uri, _ = pending
    try:
        snapshot, playlist_tracks = fetch_snapshot(exchange_code(code, redirect_uri))
    except SpotifyError as e:
        return RedirectResponse("/?" + urlencode({"spotify_error": str(e)}), status_code=303)
    except httpx.HTTPError:
        return RedirectResponse("/?" + urlencode({"spotify_error": "Couldn't reach Spotify. Try again."}), status_code=303)
    sid = snapshot.get("spotify_id")
    linked = s.scalar(select(SpotifyLogin).where(SpotifyLogin.spotify_id == sid)) if sid else None
    login_code = None
    if pid is None:  # signing up or logging in with Spotify
        if not sid:
            return RedirectResponse("/?" + urlencode({"spotify_error": "Spotify didn't say who you are. Try again."}), status_code=303)
        if linked:
            pid = linked.profile_id
        else:
            p = Profile(name=(snapshot["name"] or "Listener")[:80], secret=secrets.token_urlsafe(24))
            s.add(p); s.flush()
            pid = p.id
            s.add(SpotifyLogin(spotify_id=sid, profile_id=pid))
        login_code = secrets.token_urlsafe(24)
        _logins[login_code] = (s.get(Profile, pid).secret, time.time() + LOGIN_TTL)
    elif sid and not linked and not s.scalar(select(SpotifyLogin).where(SpotifyLogin.profile_id == pid)):
        s.add(SpotifyLogin(spotify_id=sid, profile_id=pid))  # lets them log in with Spotify next time
    s.merge(SpotifySnapshot(profile_id=pid, data=json.dumps(snapshot)))
    # The snapshot already has artist photos; seed the shared cache. The same artist usually appears in several
    # time ranges, so collect one image per artist first: merging the same key twice in one session fails on commit.
    images = {a["artist"]: a["image"] for top in snapshot["top"].values() for a in top["artists"] if a.get("image")}
    for artist, url in images.items():
        s.merge(ArtistImage(artist=artist, url=url))
    if playlist_tracks:  # same table the export fills; a later export upload replaces these
        s.execute(delete(PlaylistTrack).where(PlaylistTrack.profile_id == pid))
        s.add_all(PlaylistTrack(profile_id=pid, **t) for t in playlist_tracks)
    s.commit()
    if login_code:
        return RedirectResponse("/home?" + urlencode({"spotify": "connected", "spotify_login": login_code}), status_code=303)
    return RedirectResponse("/home?spotify=connected", status_code=303)


@router.post("/login")
def claim_login(body: dict, s=Depends(db)):
    """Trade the one-time code from the Spotify redirect for the profile key."""
    entry = _logins.pop(str(body.get("code", "")), None)
    if not entry or entry[1] < time.time():
        raise HTTPException(400, "That Spotify login expired. Try connecting again.")
    p = s.scalar(select(Profile).where(Profile.secret == entry[0]))
    if not p:
        raise HTTPException(400, "That account no longer exists.")
    return {"key": p.secret, "name": p.name}


@router.get("/artist-images")
def images(names: list[str] = Query(default=[]), x_profile_key: str = Header(...), s=Depends(db)):
    if not s.scalar(select(Profile.id).where(Profile.secret == x_profile_key)):
        raise HTTPException(401, "Unknown profile key")
    return artist_images(s, names)


@router.get("/quick")
def quick(x_profile_key: str = Header(...), s=Depends(db)):
    p = s.scalar(select(Profile).where(Profile.secret == x_profile_key))
    if not p:
        raise HTTPException(401, "Unknown profile key")
    snap = s.get(SpotifySnapshot, p.id)
    if not snap:
        raise HTTPException(404, "Spotify isn't connected for this profile.")
    return {**quick_view(json.loads(snap.data)), "fetched_at": snap.fetched_at.isoformat()}
