"""Quick setup through the Spotify Web API, and "log in with Spotify".

The user connects Spotify once; we fetch a snapshot (top tracks and artists for three time ranges, the last 50
plays, and the songs in playlists they own) and store it. Access tokens are used for that one fetch and never saved.

The OAuth 2.0 authorization code flow follows RFC 9700 (OAuth 2.0 Security Best Current Practice):
* PKCE (RFC 7636, S256): an intercepted code is useless without the verifier, which never leaves the server.
* state: 256 bits, single use, valid for ten minutes, stored only as a SHA-256 digest.
* Browser binding: /start also sets an HttpOnly cookie holding a second random value, and the callback completes
  only in the browser that started the login. So a link to our callback carrying someone else's code and state
  (login CSRF: signing the victim into the attacker's account) fails.
* A "connect to my profile" login completes only if that same profile is still logged in in this browser.
* The redirect URI is fixed (SPOTIFY_REDIRECT_URI), and errors come back to the page as a short code
  (?spotify_error=expired) that the page turns into a message: no free text is ever reflected from the URL.
* Everything Spotify returns is type-checked and cleaned before it's stored; image URLs must be https on
  Spotify's or Deezer's CDNs (the same hosts the Content-Security-Policy allows).

Development Mode limits (Feb 2026): at most 5 users, each added in the Spotify developer dashboard, and the app owner
needs Premium. The redirect URI must match one registered in the dashboard exactly (Spotify rejects "localhost";
use http://127.0.0.1:8000/api/spotify/callback for local runs).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Annotated, NamedTuple
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, insert, select
from sqlalchemy.exc import IntegrityError

import auth
import ratelimit
import security
import sessions
from config import settings
from db import (ArtistImage, OAuthState, PlaylistTrack, Profile, RecentPlay, SessionLocal, SpotifyLogin,
                SpotifySnapshot, SpotifyToken, lock_profile, upsert, utcnow)
from sessions import Auth, current_profile, get_db, optional_auth
from validation import clean_text, track_uri, year_of

log = logging.getLogger("linernotes.spotify")
router = APIRouter(prefix="/api/spotify")

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"  # noqa: S105 - an endpoint URL, not a secret  # nosec B105
API = "https://api.spotify.com/v1"
SCOPES = "user-top-read user-read-recently-played playlist-read-private playlist-read-collaborative"
RANGES = {"short_term": "Last 4 weeks", "medium_term": "Last 6 months", "long_term": "Last year"}
MAX_PLAYLISTS = 30
PLAYLIST_PAGES = 5  # up to 500 songs per playlist
STATE_TTL = timedelta(minutes=10)
MAX_STATE_LENGTH = 128  # real states are 43 characters; bound what gets hashed
BROWSER_COOKIE, SECURE_BROWSER_COOKIE = "ln_oauth", "__Host-ln_oauth"
CALLBACK_PATH = "/api/spotify/callback"

# The page shows a message for each of these (see SPOTIFY_ERRORS in app.js).
ERROR_CODES = frozenset({"cancelled", "expired", "browser", "session", "denied", "rate_limited", "unreachable",
                         "failed", "identity"})

_SPOTIFY_ID = re.compile(r"[0-9A-Za-z]{1,64}")  # playlist ids are base62; checked with fullmatch
IMAGE_HOST_SUFFIXES = (".scdn.co", ".spotifycdn.com", ".dzcdn.net")  # keep in step with middleware.IMAGE_HOSTS
# A plain lowercase DNS name: no userinfo ("@"), port (":"), IP literal ("[") or percent-escape ("%").
_IMAGE_HOST = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
MAX_IMAGE_URL = 500


class SpotifyError(Exception):
    """A failed Spotify step. `code` is one of ERROR_CODES."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code if code in ERROR_CODES else "failed"


def _redirect_uri(request: Request) -> str | None:
    if settings.spotify_redirect_uri:
        return settings.spotify_redirect_uri
    base = settings.public_url or (None if settings.is_production else str(request.base_url).rstrip("/"))
    return f"{base}{CALLBACK_PATH}" if base else None


def _redirect_problem(redirect_uri: str) -> str | None:
    """Reject locally detectable callback problems before sending the browser to Spotify."""
    try:
        parts = urlsplit(redirect_uri)
        callback_origin = (parts.scheme, parts.hostname, parts.port or {"https": 443, "http": 80}.get(parts.scheme))
        public = urlsplit(settings.public_url or "")
        public_origin = (public.scheme, public.hostname, public.port or {"https": 443, "http": 80}.get(public.scheme))
    except ValueError:
        return "Set SPOTIFY_REDIRECT_URI to a valid callback URL."
    if (not parts.hostname or parts.scheme not in ("https", "http") or parts.username is not None
            or parts.path != CALLBACK_PATH or "?" in redirect_uri or "#" in redirect_uri
            or any(ch.isspace() for ch in redirect_uri)):
        return f"Set SPOTIFY_REDIRECT_URI to the site URL followed by {CALLBACK_PATH}, with no query or fragment."
    if parts.hostname == "localhost" or (parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "::1")
                                         and not settings.is_test):
        return "Spotify needs HTTPS, or a loopback IP such as http://127.0.0.1:8000 for local development."
    if settings.is_production and (parts.scheme != "https" or callback_origin != public_origin):
        return "Set SPOTIFY_REDIRECT_URI to the HTTPS PUBLIC_URL followed by the Spotify callback path."
    return None


def safe_image_url(url: object) -> str | None:
    """The URL if it's an https image on a CDN the page may load from; otherwise None.

    Strict on purpose, because the URL ends up in an <img src>: printable ASCII only (urlsplit silently drops tabs
    and newlines), and the whole authority must be a plain host name under IMAGE_HOST_SUFFIXES, so no userinfo
    ("https://i.scdn.co@evil.example"), port, IP literal or escape can change which server the browser contacts.
    """
    if not isinstance(url, str) or len(url) > MAX_IMAGE_URL or not url.isascii() or not url.isprintable() \
            or " " in url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = parts.netloc
    if parts.scheme != "https" or not _IMAGE_HOST.fullmatch(host) or not host.endswith(IMAGE_HOST_SUFFIXES):
        return None
    return url


def _smallest_image(images: object) -> str | None:
    """Spotify lists images largest first; thumbnails want the last usable one."""
    for img in reversed(images if isinstance(images, list) else []):
        url = safe_image_url(img.get("url")) if isinstance(img, dict) else None
        if url:
            return url
    return None


# ---------- HTTP (kept small so tests can replace them) ----------
class Tokens(NamedTuple):
    access: str
    refresh: str | None  # None when Spotify sent none (a refresh may keep the old one)


def _tokens(r: httpx.Response, what: str) -> Tokens:
    if r.status_code != 200:
        log.warning("Spotify refused the %s (HTTP %s)", what, r.status_code)
        # 400/401 on a refresh: the token was revoked or expired for good, so stop using it.
        raise SpotifyError("denied" if r.status_code in (400, 401) else "failed")
    data = r.json()
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise SpotifyError("failed")
    refresh = data.get("refresh_token")
    return Tokens(token, refresh if isinstance(refresh, str) and 0 < len(refresh) <= 1000 else None)


def exchange_code(code: str, redirect_uri: str, code_verifier: str) -> Tokens:
    """Trade the authorization code for tokens (the PKCE token request: client_id + code_verifier)."""
    if settings.spotify_fake:
        return Tokens("fake-token", "fake-refresh")
    r = httpx.post(TOKEN_URL, timeout=15, data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
        "client_id": settings.spotify_client_id, "code_verifier": code_verifier})
    try:
        return _tokens(r, "token exchange")
    except SpotifyError:
        raise SpotifyError("failed") from None  # at login a refusal is just a failed login


def refresh_access(refresh_token: str) -> Tokens:
    """A fresh access token from a stored refresh token (PKCE clients send client_id, no secret)."""
    if settings.spotify_fake:
        return Tokens("fake-token", None)
    r = httpx.post(TOKEN_URL, timeout=15, data={
        "grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": settings.spotify_client_id})
    return _tokens(r, "token refresh")


def api_get(token: str, path: str, **params) -> dict:
    if settings.spotify_fake:
        return _fake_get(path, params)
    r = httpx.get(f"{API}{path}", params=params, timeout=15, headers={"Authorization": f"Bearer {token}"})
    if r.status_code == 403:
        raise SpotifyError("denied")  # Development Mode: this Spotify user isn't on the app's allowlist
    if r.status_code == 429:
        raise SpotifyError("rate_limited")
    if r.status_code != 200:
        log.warning("Spotify API %s answered HTTP %s", path.split("/")[1] if "/" in path else path, r.status_code)
        raise SpotifyError("failed")
    data = r.json()
    if not isinstance(data, dict):
        raise SpotifyError("failed")
    return data


# ---------- Fake Spotify (SPOTIFY_FAKE=1; refused in production by config.py) ----------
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
    if path == "/me/player/recently-played":  # the last few days, so the guessing page always has plays to rank
        now = utcnow().replace(minute=15, second=0, microsecond=0)
        return {"items": [{"track": _fake_track(*_FAKE_SONGS[i * i % len(_FAKE_SONGS)]),
                           "played_at": (now - timedelta(hours=3 * i + 1)).isoformat() + "Z"} for i in range(20)]}
    if path == "/me/playlists":
        return {"items": [{"id": "fake1", "name": "Late night", "owner": {"id": "fake-user"}},
                          {"id": "fake2", "name": "Someone else's mix", "owner": {"id": "other"}}]}
    if path == "/playlists/fake1/items":
        return {"items": [{"item": _fake_track(*x)} for x in _FAKE_SONGS[2:8]], "next": None}
    raise SpotifyError("failed")


# ---------- Artist photos (app-only token, no user login needed) ----------
_app_token: tuple[str, float] | None = None  # (token, expiry)
_app_token_lock = threading.Lock()
MAX_IMAGE_NAMES = 40


def app_token() -> str | None:
    """Client-credentials token for public catalog lookups. Cached until shortly before it expires."""
    global _app_token
    if settings.spotify_fake or not (settings.spotify_client_id and settings.spotify_client_secret):
        return None
    with _app_token_lock:
        if _app_token and _app_token[1] > time.monotonic():
            return _app_token[0]
        basic = base64.b64encode(f"{settings.spotify_client_id}:{settings.spotify_client_secret}".encode()).decode()
        try:
            r = httpx.post(TOKEN_URL, timeout=10, headers={"Authorization": f"Basic {basic}"},
                           data={"grant_type": "client_credentials"})
            body = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(body, dict):
            return None
        token, ttl = body.get("access_token"), body.get("expires_in", 3600)
        if not isinstance(token, str) or not isinstance(ttl, int):
            return None
        _app_token = (token, time.monotonic() + max(ttl - 60, 0))
        return token


def _exact_match(items: object, name: str) -> dict | None:
    """The result whose name is exactly `name`, ignoring case. A near miss would show the wrong person."""
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].casefold() == name.casefold():
            return item
    return None


def search_artist_image(token: str, name: str) -> tuple[bool, str | None]:
    """(ok, url). ok=False means the request failed, so the miss isn't cached."""
    try:
        r = httpx.get(f"{API}/search", timeout=10, headers={"Authorization": f"Bearer {token}"},
                      params={"q": name, "type": "artist", "limit": 5})
        data = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False, None
    if not isinstance(data, dict):
        return False, None
    artists = data.get("artists")
    match = _exact_match(artists.get("items") if isinstance(artists, dict) else None, name)
    if not match:
        return True, None
    return True, _image_at_least(match.get("images"), 160)


def _image_at_least(listed: object, width: int) -> str | None:
    """The smallest safe image at least `width` pixels wide, else the largest one there is."""
    listed = listed if isinstance(listed, list) else []
    images = [i for i in listed if isinstance(i, dict) and safe_image_url(i.get("url"))]
    images.sort(key=_width)
    pick = next((i for i in images if _width(i) >= width), images[-1] if images else None)
    return pick["url"] if pick else None


def _width(image: dict) -> int:
    width = image.get("width")
    return width if isinstance(width, int) else 0


DEEZER_SEARCH = "https://api.deezer.com/search/artist"


def deezer_artist_image(name: str) -> tuple[bool, str | None]:
    """Fallback photo source: Deezer's public search needs no key and works in demo mode too."""
    try:
        r = httpx.get(DEEZER_SEARCH, timeout=10, params={"q": name, "limit": 5})
        data = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False, None
    if not isinstance(data, dict) or "error" in data:
        return False, None
    url = safe_image_url((_exact_match(data.get("data"), name) or {}).get("picture_medium"))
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
    # Cached URLs are checked again on the way out: rows saved by older versions weren't held to today's rules.
    out = {r.artist: safe_image_url(r.url) or "" for r in s.scalars(select(ArtistImage)
                                                                     .where(ArtistImage.artist.in_(names)))
           if r.url is not None}
    misses = [n for n in names if n not in out]
    if misses:
        token = app_token()
        found = {}
        with ThreadPoolExecutor(max_workers=6) as pool:
            for name, (ok, url) in zip(misses, pool.map(lambda n: find_artist_image(token, n), misses), strict=True):
                if ok:
                    found[name] = url or ""
        out.update(found)
        # An upsert: other people's requests may be caching the same artists right now.
        upsert(s, ArtistImage, [{"artist": name, "url": url} for name, url in found.items()])
        s.commit()
    return {n: out.get(n) or None for n in names}


# ---------- Track lookup (Song of the Day; app-only token, no user login needed) ----------
_CATALOG_ID = re.compile(r"[0-9A-Za-z]{22}")  # Spotify track, artist and album ids; checked with fullmatch
TRACK_SEARCH_LIMIT = 10  # Development Mode apps get at most 10 search results a page


def _search_phrase(text: str) -> str:
    """A quoted value for one of Spotify's search filters (track:"..."); a quote inside would end it early."""
    return '"' + text.replace('"', " ") + '"'


def _catalog_id(value: object) -> str | None:
    return value if isinstance(value, str) and _CATALOG_ID.fullmatch(value) else None


def _catalog_track(item: object, artist: str, track: str) -> dict | None:
    """A search result as {track_id, track, artist_id, artist, album_id, album, image}, if it is exactly `track` by
    `artist` (names compared ignoring case; the artist may be any of the song's artists) and every id is well formed."""
    if not isinstance(item, dict):
        return None
    album = item.get("album") if isinstance(item.get("album"), dict) else {}
    name, track_id, album_id = clean_text(item.get("name"), 300), _catalog_id(item.get("id")), _catalog_id(album.get("id"))
    if not (name and track_id and album_id) or name.casefold() != track.casefold():
        return None
    for a in item.get("artists") if isinstance(item.get("artists"), list) else []:
        a = a if isinstance(a, dict) else {}
        artist_name, artist_id = clean_text(a.get("name"), 300), _catalog_id(a.get("id"))
        if artist_name and artist_id and artist_name.casefold() == artist.casefold():
            return {"track_id": track_id, "track": name, "artist_id": artist_id, "artist": artist_name,
                    "album_id": album_id, "album": clean_text(album.get("name"), 300) or None,
                    "image": _image_at_least(album.get("images"), 160)}
    return None


def search_track(token: str | None, artist: str, track: str) -> tuple[bool, dict | None]:
    """(ok, match): Spotify's catalog entry for exactly this song by this artist, or match=None if no result matched
    exactly. ok=False means the request failed (or there is no token), so the caller can tell the two apart.

    Uses /v1/search with the app-only token, the same endpoint the artist photos use. None of the endpoints Spotify
    has closed to newer apps (recommendations, related artists, artist top tracks, audio features) is involved."""
    if settings.spotify_fake:
        return True, _fake_search_track(artist, track)
    if not token:
        return False, None
    try:
        r = httpx.get(f"{API}/search", timeout=10, headers={"Authorization": f"Bearer {token}"},
                      params={"q": f"track:{_search_phrase(track)} artist:{_search_phrase(artist)}", "type": "track",
                              "limit": TRACK_SEARCH_LIMIT})
        data = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False, None
    if not isinstance(data, dict):
        return False, None
    tracks = data.get("tracks")
    items = tracks.get("items") if isinstance(tracks, dict) else None
    for item in items if isinstance(items, list) else []:
        if found := _catalog_track(item, artist, track):
            return True, found
    return True, None


def _fake_search_track(artist: str, track: str) -> dict:
    """SPOTIFY_FAKE: every song exists, each artist has one album, and ids are made up from the names."""
    def fake_id(*parts: str) -> str:
        return hashlib.sha256("\t".join(parts).casefold().encode()).hexdigest()[:22]
    return {"track_id": fake_id("track", artist, track), "track": track, "artist_id": fake_id("artist", artist),
            "artist": artist, "album_id": fake_id("album", artist), "album": f"The best of {artist}", "image": None}


# ---------- Snapshot ----------
def _items(page: dict) -> list:
    items = page.get("items")
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _track(t: dict) -> dict:
    album = t.get("album") if isinstance(t.get("album"), dict) else {}
    artists = t.get("artists") if isinstance(t.get("artists"), list) else []
    first = artists[0] if artists and isinstance(artists[0], dict) else {}
    return {"track": clean_text(t.get("name"), 300), "artist": clean_text(first.get("name"), 300) or "Unknown",
            "album": clean_text(album.get("name"), 300), "uri": track_uri(t.get("uri")),
            "year": year_of(album.get("release_date")), "image": _smallest_image(album.get("images"))}


def _artist(a: dict) -> dict:
    genres = a.get("genres") if isinstance(a.get("genres"), list) else []
    return {"artist": clean_text(a.get("name"), 300), "genres": [g for g in (clean_text(x, 100) for x in genres) if g][:4],
            "image": _smallest_image(a.get("images"))}


def _played_at(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= 40 else None


def _recent_plays(token: str) -> list[dict]:
    recent = []
    for item in _items(api_get(token, "/me/player/recently-played", limit=50)):
        if isinstance(item.get("track"), dict) and (played_at := _played_at(item.get("played_at"))):
            track = _track(item["track"])
            if track["track"]:
                recent.append({**track, "played_at": played_at})
    return recent


def fetch_snapshot(token: str) -> tuple[dict, list[dict]]:
    """Returns (snapshot, playlist_tracks) for one connected user."""
    me = api_get(token, "/me")
    spotify_id = me.get("id") if isinstance(me.get("id"), str) and 0 < len(me["id"]) <= 255 else None
    top = {}
    for rng in RANGES:
        tracks = [_track(t) for t in _items(api_get(token, "/me/top/tracks", time_range=rng, limit=50))]
        artists = [_artist(a) for a in _items(api_get(token, "/me/top/artists", time_range=rng, limit=50))]
        top[rng] = {"tracks": [t for t in tracks if t["track"]], "artists": [a for a in artists if a["artist"]]}
    recent = _recent_plays(token)

    # Playlist songs are only readable for playlists the user owns or collaborates on.
    playlist_tracks, playlists = [], []
    for pl in _items(api_get(token, "/me/playlists", limit=50))[:MAX_PLAYLISTS]:
        owner = pl.get("owner") if isinstance(pl.get("owner"), dict) else {}
        pid = pl.get("id")
        if not isinstance(pid, str) or not _SPOTIFY_ID.fullmatch(pid):
            continue
        if owner.get("id") != spotify_id and pl.get("collaborative") is not True:
            continue
        name = clean_text(pl.get("name"), 300) or "Untitled"
        rows = []
        params = {"limit": 100}
        for _ in range(PLAYLIST_PAGES):
            page = api_get(token, f"/playlists/{pid}/items", **params)
            for it in _items(page):
                t = it.get("item") or it.get("track")
                if isinstance(t, dict) and t.get("type", "track") == "track":
                    tr = _track(t)
                    if tr["track"]:
                        rows.append({"playlist": name, "track": tr["track"], "artist": tr["artist"],
                                     "album": tr["album"], "uri": tr["uri"]})
            if not page.get("next"):
                break
            params = {"limit": 100, "offset": params.get("offset", 0) + 100}
        playlists.append({"name": name, "tracks": len(rows)})
        playlist_tracks += rows
    snapshot = {"name": clean_text(me.get("display_name"), 80), "spotify_id": spotify_id, "top": top,
                "recent": recent, "playlists": playlists}
    return snapshot, playlist_tracks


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


def _save_snapshot(s, profile_id: int, snapshot: dict, playlist_tracks: list[dict],
                   refresh_token: str | None = None) -> bool:
    """Store what Spotify sent; the caller commits. The profile is locked first (see db.lock_profile): the
    playlists are replaced, and two replacements running at once would both survive. Returns False, storing
    nothing, if the profile was erased meanwhile (from another tab, while Spotify answered)."""
    if not lock_profile(s, profile_id):
        return False
    upsert(s, SpotifySnapshot, [{"profile_id": profile_id, "data": json.dumps(snapshot), "fetched_at": utcnow()}])
    # The snapshot already has artist photos; seed the shared cache (other people's logins write to it too).
    upsert(s, ArtistImage, [{"artist": a["artist"], "url": a["image"]}
                            for top in snapshot["top"].values() for a in top["artists"] if a.get("image")])
    if playlist_tracks:  # same table the export fills; a later export upload replaces these
        s.execute(delete(PlaylistTrack).where(PlaylistTrack.profile_id == profile_id))
        s.execute(insert(PlaylistTrack), [{**t, "profile_id": profile_id} for t in playlist_tracks])
    _keep_recent(s, profile_id, snapshot["recent"])
    if refresh_token:  # lets sync_recent keep pulling plays after this login
        upsert(s, SpotifyToken, [{"profile_id": profile_id, "refresh_token": refresh_token, "synced_at": utcnow()}])
    return True


def _keep_recent(s, profile_id: int, recent: list[dict]) -> None:
    """Recent plays accumulate: each fetch only sees the last 50, so keep every one seen (the guessing page ranks
    them)."""
    upsert(s, RecentPlay, [{"profile_id": profile_id, "played_at": when, "track": t["track"], "artist": t["artist"],
                            "album": t["album"], "uri": t["uri"]}
                           for t in recent if (when := parse_played_at(t["played_at"]))])


# ---------- Background sync of recent plays ----------
SYNC_EVERY = timedelta(minutes=10)  # 50 plays is ~2.5 hours of music, so nothing is missed between syncs
SYNC_ON_VISIT = timedelta(minutes=2)  # the guessing page pulls first if the last sync is older than this
SYNC_BATCH = 50  # profiles per maintenance pass


def sync_recent(profile_id: int) -> bool:
    """Pull the latest recently-played list for one profile with its stored refresh token. Returns True if new
    data was stored. A token Spotify no longer accepts is deleted (the listener reconnects to start again)."""
    with SessionLocal() as s:
        row = s.get(SpotifyToken, profile_id)
        if row is None:
            return False
        refresh = row.refresh_token
    try:
        tokens = refresh_access(refresh)
        recent = _recent_plays(tokens.access)
    except SpotifyError as e:
        if e.code == "denied":
            with SessionLocal() as s:
                s.execute(delete(SpotifyToken).where(SpotifyToken.profile_id == profile_id,
                                                     SpotifyToken.refresh_token == refresh))
                s.commit()
        return False
    except (httpx.HTTPError, ValueError):
        return False
    with SessionLocal() as s:
        if not lock_profile(s, profile_id):
            return False
        _keep_recent(s, profile_id, recent)
        snap = s.get(SpotifySnapshot, profile_id)
        if snap is not None:  # the quick pages list recent plays from the snapshot
            data = json.loads(snap.data)
            data["recent"] = recent
            snap.data = json.dumps(data)
        s.execute(SpotifyToken.__table__.update().where(SpotifyToken.profile_id == profile_id).values(
            refresh_token=tokens.refresh or refresh, synced_at=utcnow()))
        s.commit()
    return True


def sync_due(now: datetime | None = None, limit: int = SYNC_BATCH) -> int:
    """Sync every profile whose last sync is older than SYNC_EVERY (the maintenance thread calls this). Returns
    how many were synced."""
    if not settings.spotify_configured:
        return 0
    cutoff = (now or utcnow()) - SYNC_EVERY
    with SessionLocal() as s:
        due = list(s.scalars(select(SpotifyToken.profile_id)
                             .where((SpotifyToken.synced_at.is_(None)) | (SpotifyToken.synced_at < cutoff))
                             .order_by(SpotifyToken.synced_at.nulls_first()).limit(limit)))
    return sum(sync_recent(pid) for pid in due)


def last_synced(s, profile_id: int) -> datetime | None:
    """When Spotify was last read for this profile: the later of the login snapshot and the background sync."""
    snap = s.get(SpotifySnapshot, profile_id)
    token = s.get(SpotifyToken, profile_id)
    times = [t for t in (snap.fetched_at if snap else None, token.synced_at if token else None) if t]
    return max(times) if times else None


def _sync_if_stale(s, profile_id: int) -> None:
    token = s.get(SpotifyToken, profile_id)
    if token is not None and (token.synced_at is None or token.synced_at < utcnow() - SYNC_ON_VISIT):
        s.rollback()  # end this read so the sync's own sessions see and write fresh rows
        sync_recent(profile_id)
        s.expire_all()


def parse_played_at(value: str) -> datetime | None:
    """Spotify's played_at ("2024-05-01T10:00:00.000Z") as naive UTC, like every DateTime column; None if it isn't
    a timestamp."""
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when.astimezone(UTC).replace(tzinfo=None) if when.tzinfo else when


# ---------- Guess your top artists ----------
GUESS_WINDOW_DAYS = 30
MAX_GUESSES = 5
ACTUAL_SHOWN = 10


def _name_key(name: str) -> str:
    """How a typed guess is matched to an artist: case, accents, punctuation, spacing and a leading "the" don't
    count, so "beyonce" finds "Beyoncé" and "weeknd" finds "The Weeknd"."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c)).casefold()
    key = "".join(c for c in plain if c.isalnum() or c.isspace()).split()
    if len(key) > 1 and key[0] == "the":
        key = key[1:]
    return "".join(key) or name.casefold().strip()  # a name of only symbols ("!!!") is matched as typed


def recent_ranking(s, profile_id: int) -> tuple[list[dict], int, datetime]:
    """Artists by plays over the last GUESS_WINDOW_DAYS, most first (ties: played most recently first). Each row
    has `rank`, shared by artists tied on plays (1, 2, 2, 4), and `last` (the last position of its tie)."""
    since = utcnow() - timedelta(days=GUESS_WINDOW_DAYS)
    rows = s.execute(select(RecentPlay.artist, func.count(), func.max(RecentPlay.played_at))
                     .where(RecentPlay.profile_id == profile_id, RecentPlay.played_at >= since)
                     .group_by(RecentPlay.artist)).all()
    rows.sort(key=lambda r: (-r[1], -r[2].timestamp(), r[0].casefold()))
    ranking = []
    for i, (artist, plays, _) in enumerate(rows, start=1):
        rank = ranking[-1]["rank"] if ranking and ranking[-1]["plays"] == plays else i
        ranking.append({"rank": rank, "artist": artist, "plays": plays})
    for row in ranking:  # the last position each tie covers: a guess anywhere inside a tie is in the right spot
        row["last"] = row["rank"] + sum(r["plays"] == row["plays"] for r in ranking) - 1
    return ranking, sum(r["plays"] for r in ranking), since


def _edit_distance(a: str, b: str, cap: int) -> int:
    """Levenshtein distance, giving up (returning cap + 1) once it must exceed cap."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        cur = [i]
        for j, cb in enumerate(b, start=1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > cap:
            return cap + 1
        prev = cur
    return prev[-1]


def _typos_allowed(key: str) -> int:
    """How many letters a guess may be off by: none for short names ("Muse" isn't "Mute"), one from 5 letters,
    two from 10."""
    return 0 if len(key) < 5 else 1 if len(key) < 10 else 2


def _match(by_key: dict, key: str) -> dict | None:
    """The artist a typed key means: an exact match, else the one closest within a typo or two. A guess that is
    equally close to two artists matches neither, rather than picking one at random."""
    if key in by_key:
        return by_key[key]
    cap = _typos_allowed(key)
    if not cap:
        return None
    scored = sorted((_edit_distance(key, k, cap), k) for k in by_key)
    close = [k for d, k in scored if d <= cap]
    if not close or (len(close) > 1 and scored[0][0] == scored[1][0]):
        return None
    return by_key[close[0]]


def score_guesses(ranking: list[dict], guesses: list[str]) -> list[dict]:
    """Each guess, in the order given, against the real ranking: its real rank (None if not played lately), whether
    it's in the real top N (N = how many were guessed), and whether it's in exactly the spot guessed. Small typos
    still count ("Piece the Veil" is Pierce The Veil)."""
    by_key = {}
    for row in ranking:
        by_key.setdefault(_name_key(row["artist"]), row)
    out = []
    for position, guess in enumerate(guesses, start=1):
        row = _match(by_key, _name_key(guess))
        out.append({"position": position, "guess": guess, "artist": row["artist"] if row else None,
                    "rank": row["rank"] if row else None, "plays": row["plays"] if row else 0,
                    "in_top": bool(row) and row["rank"] <= len(guesses),
                    "exact": bool(row) and row["rank"] <= position <= row["last"]})
    return out


# ---------- browser binding ----------
def _browser_cookie_name(request: Request) -> str:
    return SECURE_BROWSER_COOKIE if sessions.is_https(request) else BROWSER_COOKIE


def _read_browser_nonce(request: Request) -> str | None:
    value = request.cookies.get(_browser_cookie_name(request))
    return value if value and len(value) <= MAX_STATE_LENGTH else None


def _clear_browser_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(_browser_cookie_name(request), path="/", secure=sessions.is_https(request),
                           httponly=True, samesite="lax")


def _claim_state(s, state: str) -> OAuthState | None:
    """Look up a pending login by its state and consume it. Only one request can ever claim a state."""
    if not state or len(state) > MAX_STATE_LENGTH:
        return None
    state_hash = security.digest(state)
    pending = s.get(OAuthState, state_hash)
    if pending is None:
        return None
    claimed = s.execute(delete(OAuthState).where(OAuthState.state_hash == state_hash)).rowcount
    s.commit()
    return pending if claimed == 1 else None


def _login_profile(s, spotify_id: str, display_name: str) -> Profile:
    """The profile linked to this Spotify user, created (with the link) on their first login."""
    linked = s.get(SpotifyLogin, spotify_id)
    if linked is not None:
        return s.get(Profile, linked.profile_id)
    profile = Profile(name=display_name or "Listener", share_code=auth.new_share_code())
    s.add(profile)
    s.flush()
    s.add(SpotifyLogin(spotify_id=spotify_id, profile_id=profile.id))
    try:
        s.commit()
    except IntegrityError:  # the same Spotify user finished logging in a moment ago, in another tab
        s.rollback()
        linked = s.get(SpotifyLogin, spotify_id)
        return s.get(Profile, linked.profile_id)
    return profile


# ---------- Routes ----------
@router.get("/status")
def status():
    return {"configured": settings.spotify_configured, "fake": settings.spotify_fake}


@router.post("/start", dependencies=[Depends(ratelimit.by_ip("spotify"))])
def start(request: Request, response: Response, current: Auth | None = Depends(optional_auth), s=Depends(get_db)):
    """Logged in: connect Spotify to this profile. Logged out (or in the shared demo): sign up or log in with
    Spotify."""
    redirect_uri = _redirect_uri(request)
    if not settings.spotify_configured or redirect_uri is None:
        log.warning("Spotify Connect unavailable: check SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET, "
                    "and set PUBLIC_URL to the site's HTTPS origin in production.")
        raise HTTPException(503, "Spotify connection isn't available right now.")
    if not settings.spotify_fake and (problem := _redirect_problem(redirect_uri)):
        # _redirect_problem returns only fixed guidance, never the configured URL.
        log.warning("Spotify Connect unavailable: %s", problem)
        raise HTTPException(503, "Spotify connection isn't available right now.")
    profile_id = current.profile.id if current is not None and not current.profile.is_demo else None
    state, nonce = security.new_token(), security.new_token()
    verifier, challenge = security.pkce_pair()
    s.add(OAuthState(state_hash=security.digest(state), browser_hash=security.digest(nonce), profile_id=profile_id,
                     redirect_uri=redirect_uri, code_verifier=verifier,
                     expires_at=utcnow() + STATE_TTL))
    s.commit()
    secure = sessions.is_https(request)
    response.set_cookie(_browser_cookie_name(request), nonce, max_age=int(STATE_TTL.total_seconds()), path="/",
                        secure=secure, httponly=True, samesite="lax")
    if settings.spotify_fake:  # skip Spotify's login page and come straight back, as if the user had approved
        return {"url": f"{CALLBACK_PATH}?" + urlencode({"state": state, "code": "fake"})}
    return {"url": f"{AUTH_URL}?" + urlencode({
        "client_id": settings.spotify_client_id, "response_type": "code", "scope": SCOPES,
        "redirect_uri": redirect_uri, "state": state, "code_challenge_method": "S256", "code_challenge": challenge})}


def _limit_callback(request: Request) -> None:
    # This is a top-level browser navigation, not a fetch. Preserve the same limit
    # but return to the app rather than stranding the listener on a raw API error.
    try:
        ratelimit.check("spotify", ratelimit.client_key(request))
    except HTTPException as exc:
        if exc.status_code != 429:
            raise
        headers = {**(exc.headers or {}), "Location": "/?spotify_error=rate_limited"}
        raise HTTPException(303, headers=headers) from None


@router.get("/callback", dependencies=[Depends(_limit_callback)])
def callback(request: Request, state: str = "", code: str = "", error: str = "",
             current: Auth | None = Depends(optional_auth), s=Depends(get_db)):
    def back(path: str, **query) -> RedirectResponse:
        resp = RedirectResponse(path + ("?" + urlencode(query) if query else ""), status_code=303)
        _clear_browser_cookie(resp, request)
        return resp

    pending = _claim_state(s, state)
    if pending is None or pending.expires_at <= utcnow():
        return back("/", spotify_error="expired")
    nonce = _read_browser_nonce(request)
    if nonce is None or not security.constant_time_equals(security.digest(nonce), pending.browser_hash):
        log.warning("Spotify callback arrived in a browser that didn't start the login; refused")
        return back("/", spotify_error="browser")
    if error:
        return back("/", spotify_error="cancelled" if error == "access_denied" else "denied")
    if not code or len(code) > 2048:
        return back("/", spotify_error="failed")
    if pending.profile_id is not None and (current is None or current.profile.id != pending.profile_id):
        return back("/", spotify_error="session")  # logged out, or into another profile, since starting

    try:
        tokens = exchange_code(code, pending.redirect_uri, pending.code_verifier)
        snapshot, playlist_tracks = fetch_snapshot(tokens.access)
    except SpotifyError as e:
        return back("/", spotify_error=e.code)
    except (httpx.HTTPError, ValueError):
        return back("/", spotify_error="unreachable")

    sid = snapshot["spotify_id"]
    done = back("/home", spotify="connected")
    if pending.profile_id is None:  # signing up or logging in with Spotify
        if not sid:
            return back("/", spotify_error="identity")
        profile = _login_profile(s, sid, snapshot["name"])
        _save_snapshot(s, profile.id, snapshot, playlist_tracks, tokens.refresh)
        sessions.replace_session(s, request, done, profile, sessions.KIND_ACCOUNT)  # commits
        return done

    pid = current.profile.id  # read once: a rollback below expires the profile object
    newly_linked = False
    if sid and s.get(SpotifyLogin, sid) is None and \
            s.scalar(select(SpotifyLogin.spotify_id).where(SpotifyLogin.profile_id == pid)) is None:
        s.add(SpotifyLogin(spotify_id=sid, profile_id=pid))  # lets them log in with Spotify next time
        newly_linked = True
    if not _save_snapshot(s, pid, snapshot, playlist_tracks, tokens.refresh):
        s.rollback()  # erased while Spotify answered: link nothing to it
        return back("/", spotify_error="session")
    try:
        s.commit()
    except IntegrityError:  # linked elsewhere a moment ago: keep the snapshot, skip the link
        s.rollback()
        newly_linked = False
        if not _save_snapshot(s, pid, snapshot, playlist_tracks, tokens.refresh):
            s.rollback()
            return back("/", spotify_error="session")
        s.commit()
    if newly_linked and current.session.kind == sessions.KIND_GUEST:
        # A guest who links Spotify can now log back in, so the session becomes an account session (rotated).
        sessions.replace_session(s, request, done, current.profile, sessions.KIND_ACCOUNT)
    return done


@router.get("/artist-images")
def images(names: list[str] = Query(default=[]), profile: Profile = Depends(current_profile), s=Depends(get_db)):
    ratelimit.check("lookup", f"profile:{profile.id}")
    return artist_images(s, [clean_text(n, 300) for n in names[:MAX_IMAGE_NAMES]])


@router.get("/quick")
def quick(profile: Profile = Depends(current_profile), s=Depends(get_db)):
    snap = s.get(SpotifySnapshot, profile.id)
    if not snap:
        raise HTTPException(404, "Spotify isn't connected for this profile.")
    return {**quick_view(json.loads(snap.data)), "fetched_at": snap.fetched_at.isoformat() if snap.fetched_at else None}


class GuessIn(BaseModel):
    artists: Annotated[list[Annotated[str, Field(max_length=1000)]], Field(min_length=1, max_length=MAX_GUESSES)]


def _recent_plays_since(s, profile_id: int) -> datetime | None:
    return s.scalar(select(func.min(RecentPlay.played_at)).where(RecentPlay.profile_id == profile_id))


def _connected_snapshot(s, profile: Profile) -> SpotifySnapshot:
    snap = s.get(SpotifySnapshot, profile.id)
    if not snap:
        raise HTTPException(404, "Spotify isn't connected for this profile.")
    return snap


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


@router.get("/guess")
def guess_status(profile: Profile = Depends(current_profile), s=Depends(get_db)):
    """What the guessing page knows before you guess: how many plays it has to go on, never who they're by."""
    _connected_snapshot(s, profile)
    pid = profile.id
    _sync_if_stale(s, pid)
    _, plays, since = recent_ranking(s, pid)
    return {"window_days": GUESS_WINDOW_DAYS, "since": _iso(since), "plays": plays, "max_guesses": MAX_GUESSES,
            "tracked_since": _iso(_recent_plays_since(s, pid)), "fetched_at": _iso(last_synced(s, pid)),
            "auto_sync": s.get(SpotifyToken, pid) is not None}


@router.post("/guess")
def guess(body: GuessIn, profile: Profile = Depends(current_profile), s=Depends(get_db)):
    """Your guess at who you've played most lately (in order), against who it really was. Nothing is stored."""
    _connected_snapshot(s, profile)
    guesses = [g for g in (clean_text(a, 300) for a in body.artists) if g]
    if not guesses:
        raise HTTPException(422, "Type at least one artist.")
    keys = [_name_key(g) for g in guesses]
    if len(set(keys)) != len(keys):
        raise HTTPException(422, "You guessed the same artist twice.")
    ranking, plays, since = recent_ranking(s, profile.id)
    scored = score_guesses(ranking, guesses)
    return {"window_days": GUESS_WINDOW_DAYS, "since": _iso(since), "plays": plays, "artists": len(ranking),
            "tracked_since": _iso(_recent_plays_since(s, profile.id)),
            "fetched_at": _iso(last_synced(s, profile.id)), "auto_sync": s.get(SpotifyToken, profile.id) is not None,
            "actual": [{k: r[k] for k in ("rank", "artist", "plays")} for r in ranking[:ACTUAL_SHOWN]],
            "guesses": scored, "in_top": sum(g["in_top"] for g in scored), "exact": sum(g["exact"] for g in scored)}
