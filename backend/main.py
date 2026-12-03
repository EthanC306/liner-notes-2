"""Liner Notes API. Run: uvicorn main:app --reload  (from backend/)."""
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

# Read the repo's .env when run directly with uvicorn. Must come before the imports below: db.py reads DATABASE_URL
# at import time. Real environment variables (e.g. from Docker Compose) win over the file.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

import json
import os
import secrets

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

import auth
import chat
import enrich
import recommend
import spotify
import stats
from config import DEMO_FRIEND, DEMO_KEYS, DEMO_LISTENER
from db import (Account, ArtistInfo, SpotifyLogin, LocalTag, Mixtape, Play, PlaylistTrack, Profile, SessionLocal, SpotifySnapshot, engine,
                init_db)
from parser import ExportError, parse_export

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
MAX_UPLOAD = 200 * 1024 * 1024
# The app's pages (/home, /stats/top, /explore/mixtape, ...) are drawn by app.js, so each of those URLs gets index.html.
APP_SECTIONS = {"home", "stats", "habits", "explore", "social"}

app = FastAPI(title="Liner Notes")
app.include_router(auth.router)
app.include_router(spotify.router)
init_db()


@app.middleware("http")
async def same_host_as_spotify(request, call_next):
    """Spotify only allows 127.0.0.1 redirect URIs, and the browser keeps localhost and 127.0.0.1 logins apart.
    So open pages on the redirect URI's host; otherwise you come back from Spotify looking logged out."""
    want = urlsplit(os.getenv("SPOTIFY_REDIRECT_URI", "")).netloc
    host = request.headers.get("host", "")
    if (want and host and host != want and request.method == "GET" and not request.url.path.startswith("/api/")
            and host.split(":")[0] == "localhost" and host.split(":")[1:] == want.split(":")[1:]):
        return RedirectResponse(str(request.url.replace(netloc=want)), status_code=307)
    return await call_next(request)


@app.middleware("http")
async def revalidate_frontend(request, call_next):
    """Make browsers re-check the HTML/CSS/JS each load (cheap 304 via ETag), so edits show up without a hard refresh."""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static/") or path.strip("/").split("/")[0] in APP_SECTIONS:
        response.headers["Cache-Control"] = "no-cache"
    return response


def db():
    with SessionLocal() as s:
        yield s


def profile(x_profile_key: str = Header(...), s=Depends(db)) -> Profile:
    p = s.scalar(select(Profile).where(Profile.secret == x_profile_key))
    if not p:
        raise HTTPException(401, "Unknown profile key")
    return p


def filters(start: int | None = None, end: int | None = None, genre: str | None = None):
    return stats.Filters(start, end, genre)


def _insert_plays(s, pid, plays):
    """Insert, skipping duplicates, so re-uploading (or adding extended history later) merges cleanly."""
    if not plays:
        return
    ins = pg_insert if engine.dialect.name == "postgresql" else sqlite_insert
    for i in range(0, len(plays), 2000):
        s.execute(ins(Play).values([{**p, "profile_id": pid} for p in plays[i:i + 2000]])
                  .on_conflict_do_nothing(index_elements=["profile_id", "played_at", "track", "artist"]))


@app.post("/api/upload")
async def upload(background: BackgroundTasks, files: list[UploadFile] = File(...), name: str = Form("Listener"),
                 x_profile_key: str | None = Header(None), s=Depends(db)):
    # Read into memory only; raw uploads are never written to disk.
    blobs = []
    for f in files:
        data = await f.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "File too large")
        blobs.append((f.filename or "", data))
    p = s.scalar(select(Profile).where(Profile.secret == x_profile_key)) if x_profile_key else None
    if p and p.secret in DEMO_KEYS:
        p = None  # never merge someone's history into the shared demo; give them their own profile
    return _ingest(s, background, blobs, name, p)


def _ingest(s, background, blobs, name, p=None, secret=None):
    try:
        plays, playlist_tracks, extended = parse_export(blobs)
    except ExportError as e:
        raise HTTPException(400, str(e))
    if not plays and not playlist_tracks:
        raise HTTPException(400, "No Spotify streaming history or playlists found in those files.")
    if not p:
        p = Profile(name=name.strip()[:80] or "Listener", secret=secret or secrets.token_urlsafe(24))
        s.add(p)
        s.flush()
    p.has_extended = p.has_extended or extended
    _insert_plays(s, p.id, plays)
    if playlist_tracks:  # playlists are a snapshot: replace
        s.execute(delete(PlaylistTrack).where(PlaylistTrack.profile_id == p.id))
        s.add_all(PlaylistTrack(profile_id=p.id, **t) for t in playlist_tracks)
    s.commit()
    background.add_task(enrich.enrich_profile, p.id)
    return {"key": p.secret, "name": p.name, "plays_parsed": len(plays),
            "playlist_tracks": len(playlist_tracks), "extended": p.has_extended}


# Every visitor shares one demo listener and one demo friend, loaded once, instead of a fresh copy per click.


def _demo_profile(s, background, path, name, secret):
    p = s.scalar(select(Profile).where(Profile.secret == secret))
    if p:
        return {"key": p.secret, "name": p.name, "extended": p.has_extended}
    return _ingest(s, background, [(path.name, path.read_bytes())], name, secret=secret)


def _drop_old_demo_copies(s):
    """Clean up the per-click demo copies older versions created (no account, demo name, random key)."""
    old = s.scalars(select(Profile.id).where(Profile.name.in_(["Demo Listener", "Demo Friend"]),
                                             Profile.secret.not_in(DEMO_KEYS),
                                             Profile.id.not_in(select(Account.profile_id)))).all()
    for pid in old:
        _delete_profile(s, pid)
    s.commit()


@app.post("/api/demo")
def demo(background: BackgroundTasks, s=Depends(db)):
    """Return the shared sample listener (and a friend to compare against), loading them the first time."""
    sample, friend = ROOT / "sample_export.zip", ROOT / "friend_export.zip"
    if not sample.exists():
        raise HTTPException(404, "No demo data. Run: python scripts/make_sample_export.py --seed-db")
    if not s.scalar(select(Profile.id).where(Profile.secret == DEMO_LISTENER)):
        _drop_old_demo_copies(s)
    out = _demo_profile(s, background, sample, "Demo Listener", DEMO_LISTENER)
    if friend.exists():
        out["friend_key"] = _demo_profile(s, background, friend, "Demo Friend", DEMO_FRIEND)["key"]
    return out


@app.get("/api/me")
def me(p=Depends(profile), s=Depends(db)):
    a = s.scalar(select(Account).where(Account.profile_id == p.id))
    has_plays = s.scalar(select(Play.id).where(Play.profile_id == p.id).limit(1)) is not None
    quick = s.get(SpotifySnapshot, p.id) is not None
    spotify_login = s.scalar(select(SpotifyLogin.spotify_id).where(SpotifyLogin.profile_id == p.id)) is not None
    return {"name": p.name, "extended": p.has_extended, "email": a.email if a else None, "spotify_login": spotify_login,
            "has_plays": has_plays, "spotify": quick}


@app.delete("/api/me")
def delete_me(p=Depends(profile), s=Depends(db)):
    if p.secret in DEMO_KEYS:
        raise HTTPException(403, "The demo listener is shared, so it can't be deleted.")
    _delete_profile(s, p.id)
    s.commit()
    return {"deleted": True}


@app.post("/api/me/reset")
def reset_history(p=Depends(profile), s=Depends(db)):
    """Clear uploaded history (plays and playlists) so the export can be uploaded fresh. Keeps the account."""
    if p.secret in DEMO_KEYS:
        raise HTTPException(403, "The demo listener is shared, so it can't be reset.")
    for model in (Play, PlaylistTrack):
        s.execute(delete(model).where(model.profile_id == p.id))
    p.has_extended = False
    s.commit()
    return {"reset": True}


def _delete_profile(s, pid):
    for model in (Account, SpotifyLogin, SpotifySnapshot, Play, PlaylistTrack, LocalTag, Mixtape):
        s.execute(delete(model).where(model.profile_id == pid))
    s.execute(delete(Profile).where(Profile.id == pid))


def stat_route(path, fn):
    @app.get(f"/api/stats/{path}", name=path)
    def route(p=Depends(profile), f=Depends(filters), s=Depends(db)):
        return fn(s, p.id, f)


stat_route("overview", stats.overview)
stat_route("timeline", stats.timeline)
stat_route("clock", stats.clock)
stat_route("eras", stats.eras)
stat_route("ghosts", stats.ghosts)
stat_route("decades", stats.decades)
stat_route("genres", stats.genres)
stat_route("love", stats.count_vs_love)
stat_route("skips", stats.skips)
stat_route("repeats", stats.repeats)


@app.get("/api/stats/top")
def top(by: str = "plays", p=Depends(profile), f=Depends(filters), s=Depends(db)):
    return {"tracks": stats.top_tracks(s, p.id, f, by), "artists": stats.top_artists(s, p.id, f, by)}


@app.get("/api/actions/dead-weight")
def dead_weight(days: int = 365, p=Depends(profile), s=Depends(db)):
    return stats.dead_weight(s, p.id, days)


@app.get("/api/actions/ghost-playlist")
def ghost_playlist(p=Depends(profile), s=Depends(db)):
    return stats.ghost_playlist(s, p.id)


class TrackList(BaseModel):
    tracks: list[dict]


@app.post("/api/actions/export", response_class=PlainTextResponse)
def export_tracks(body: TrackList):
    """spotify:track: URIs paste straight into a Spotify desktop playlist; text lines for the rest."""
    uris = [t["uri"] for t in body.tracks if t.get("uri")]
    rest = [f"{t.get('artist', '')} - {t.get('track', '')}" for t in body.tracks if not t.get("uri")]
    return "\n".join(uris + (["", "# No URI in your export for these (search manually):"] + rest if rest else []))


@app.get("/api/artists")
def artist_search(q: str = "", genre: str | None = None, limit: int = 8, p=Depends(profile), s=Depends(db)):
    """Your artists matching `q`: names starting with it first, then names containing it, most played first."""
    q = q.strip().lower()
    if not q:
        return []
    like = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    starts = case((func.lower(Play.artist).like(f"{like}%", escape="\\"), 0), else_=1)
    stmt = (select(Play.artist, func.count()).where(Play.profile_id == p.id,
                                                     func.lower(Play.artist).like(f"%{like}%", escape="\\"))
            .group_by(Play.artist).order_by(starts, func.count().desc()).limit(max(1, min(limit, 20))))
    if genre:
        stmt = stmt.where(Play.artist.in_(select(ArtistInfo.artist).where(ArtistInfo.genres.like(f"%{genre.lower().strip()}%"))))
    return [{"artist": a, "plays": n} for a, n in s.execute(stmt)]


class ChatMsg(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=8000)


class ChatIn(BaseModel):
    messages: list[ChatMsg] = Field(min_length=1, max_length=40)


@app.post("/api/chat")
def chat_route(body: ChatIn, p=Depends(profile), s=Depends(db)):
    """Ask Claude about your listening; it answers from your plays and may open a page."""
    msgs = [m.model_dump() for m in body.messages]
    if msgs[-1]["role"] != "user":
        raise HTTPException(422, "The last message must be a question.")
    return chat.run(s, p.id, msgs)


@app.get("/api/recommendations")
def recommendations(ai: bool = True, seed: list[str] = Query(default=[]), genre: str | None = None,
                    p=Depends(profile), s=Depends(db)):
    """`seed`: artists to find more like (repeatable). `genre`: base picks on your artists in that genre."""
    return recommend.recommend(s, p.id, ai, seeds=[x for x in seed if x.strip()][:12], genre=genre or None)


@app.get("/api/summary")
def summary(p=Depends(profile), s=Depends(db)):
    return recommend.summary(s, p.id)


@app.get("/api/compare")
def compare(friend_key: str, p=Depends(profile), s=Depends(db)):
    friend = s.scalar(select(Profile).where(Profile.secret == friend_key))
    if not friend:
        raise HTTPException(404, "No profile with that key")
    return {"a": p.name, "b": friend.name, **stats.compare(s, p.id, friend.id)}


@app.get("/api/mixtape")
def mixtape(length: int = 15, months_gone: int = 6, ai: bool = True, p=Depends(profile), s=Depends(db)):
    return recommend.mixtape(s, p.id, max(5, min(length, 40)), max(1, min(months_gone, 36)), ai)


class MixtapeIn(BaseModel):
    title: str
    tracks: list[dict]


MIXTAPE_FIELDS = ("track", "artist", "uri", "era", "note")


@app.post("/api/mixtape")
def mixtape_save(body: MixtapeIn, p=Depends(profile), s=Depends(db)):
    if not body.tracks:
        raise HTTPException(400, "Empty mixtape")
    tracks = [{k: str(t.get(k) or "")[:300] for k in MIXTAPE_FIELDS} for t in body.tracks[:40]]
    m = Mixtape(profile_id=p.id, slug=secrets.token_urlsafe(9), title=body.title.strip()[:120] or "Rediscovery",
                tracks=json.dumps(tracks))
    s.add(m)
    s.commit()
    return {"slug": m.slug}


@app.get("/api/mixtapes")
def mixtape_list(p=Depends(profile), s=Depends(db)):
    rows = s.scalars(select(Mixtape).where(Mixtape.profile_id == p.id).order_by(Mixtape.created_at.desc()))
    return [{"slug": m.slug, "title": m.title, "count": len(json.loads(m.tracks)),
             "created": m.created_at.date().isoformat()} for m in rows]


@app.get("/api/mixtape/{slug}")
def mixtape_shared(slug: str, s=Depends(db)):
    """Public: anyone with the link sees the tracklist, but nothing else about the owner's history."""
    m = s.scalar(select(Mixtape).where(Mixtape.slug == slug))
    if not m:
        raise HTTPException(404, "No mixtape at that link")
    owner = s.get(Profile, m.profile_id)
    return {"title": m.title, "by": owner.name if owner else "", "tracks": json.loads(m.tracks),
            "created": m.created_at.date().isoformat()}


@app.delete("/api/mixtape/{slug}")
def mixtape_delete(slug: str, p=Depends(profile), s=Depends(db)):
    s.execute(delete(Mixtape).where(Mixtape.slug == slug, Mixtape.profile_id == p.id))
    s.commit()
    return {"deleted": True}


class LocalIn(BaseModel):
    artist: str
    city: str


@app.get("/api/local")
def local_list(p=Depends(profile), s=Depends(db)):
    return stats.local_scene(s, p.id)


@app.post("/api/local")
def local_add(body: LocalIn, p=Depends(profile), s=Depends(db)):
    s.add(LocalTag(profile_id=p.id, artist=body.artist.strip()[:300], city=body.city.strip()[:120]))
    s.commit()
    return stats.local_scene(s, p.id)


@app.delete("/api/local/{tag_id}")
def local_delete(tag_id: int, p=Depends(profile), s=Depends(db)):
    s.execute(delete(LocalTag).where(LocalTag.id == tag_id, LocalTag.profile_id == p.id))
    s.commit()
    return stats.local_scene(s, p.id)


app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


@app.get("/{section}")
@app.get("/{section}/{page}")
def app_page(section: str, page: str = ""):
    if section not in APP_SECTIONS:
        raise HTTPException(404, "Not found")
    return FileResponse(FRONTEND / "index.html")
