"""Liner Notes API.

Run from backend/:  uvicorn main:app --reload        (development; see the README for production)

How a request flows, outermost first (see middleware.py):
  RequestContext   request ID, security headers on every response, a generic 500 that leaks no internals
  TrustedHost      answers only to the configured host names (Host-header attacks)
  CanonicalHost    development only: keeps the browser on the Spotify redirect URI's host
  CSRF             state-changing requests must come from this app's own pages
  ApiRateLimit     a per-IP ceiling for every /api request
  body limit       1 MiB for every request body (FastAPI); only the upload route allows more
then the route, whose dependencies decide who may call it:
  current_profile    any logged-in session, including the shared read-only demo
  writable_profile   a session whose data may change (never the demo)
A profile id always comes from the session, never from the request, so no listener can reach another's data.
"""
from __future__ import annotations

import json
import logging
import mimetypes
import os
import threading
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from time import perf_counter
from typing import Annotated, Literal

import starlette.formparsers
from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import case, delete, func, insert, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

import auth
import chat
import enrich
import maintenance
import middleware
import ratelimit
import recommend
import security
import sessions
import song_of_the_day
import spotify
import stats
import swipe
from config import DEMO_FRIEND, DEMO_LISTENER, FRONTEND, ROOT, settings
from db import (Account, AuthSession, LocalTag, Mixtape, Play, PlaylistTrack, Profile, RecentPlay, SessionLocal,
                SongOfTheDay, SpotifyLogin, SpotifySnapshot, Swipe, delete_profile, dialect_insert, engine, init_db,
                lock_profile, utcnow)
from parser import ExportError, parse_export
from sessions import Auth, current_profile, get_db, optional_auth, writable_profile
from validation import clean_text, track_uri

middleware.install_logging()
log = logging.getLogger("linernotes.api")

MIB = 1024 * 1024
JSON_BODY_LIMIT = MIB  # every request body, unless a route says otherwise
EXPORT_BODY_LIMIT = 4 * MIB  # POST /api/actions/export: a long dead-weight list
UPLOAD_FIELD_LIMIT = 64 * 1024  # the upload form's text fields (only the name)
INSERT_BATCH = 5000  # rows per executemany when storing an upload

# Uploads are parsed in memory and never written to disk. Starlette spools any multipart file bigger than this to a
# temporary file, so raise it to the upload limit; the body limit is what bounds the memory. And only a few uploads
# are read at once per process (MAX_CONCURRENT_UPLOADS), so a burst can't hold many hundred-MB bodies together.
starlette.formparsers.MultiPartParser.spool_max_size = settings.max_upload_bytes
_upload_slots = threading.BoundedSemaphore(settings.max_concurrent_uploads)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if settings.database_warning:
        log.error(settings.database_warning)
    init_db()  # apply pending migrations: nothing is served until the schema is current
    maintenance.start()
    try:
        yield
    finally:
        maintenance.stop()


app = FastAPI(
    title="Liner Notes", lifespan=lifespan, max_body_size=JSON_BODY_LIMIT,
    # No interactive docs: their page loads scripts from a CDN, which the Content-Security-Policy forbids.
    docs_url=None, redoc_url=None, openapi_url=None if settings.is_production else "/api/openapi.json",
)
# add_middleware puts each new layer outside the previous one, so this list reads innermost first.
app.add_middleware(middleware.ApiRateLimitMiddleware)
app.add_middleware(middleware.CSRFMiddleware)
app.add_middleware(middleware.CanonicalHostMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
app.add_middleware(middleware.RequestContextMiddleware)
app.include_router(auth.router)
app.include_router(spotify.router)
app.include_router(swipe.router)


@app.exception_handler(security.HashingBusy)
async def hashing_busy(_request: Request, _exc: security.HashingBusy) -> JSONResponse:
    """Too many password checks queued (a login flood, most likely): shed this one rather than tie up a thread."""
    return JSONResponse({"detail": "Lots of people are logging in right now. Try again in a moment."},
                        status_code=503, headers={"Retry-After": "2"})


@app.exception_handler(RequestValidationError)
async def validation_failed(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """A 422 whose `detail` is one readable sentence. The rejected input is never echoed back: it can be large,
    or a password."""
    errors = []
    for e in exc.errors()[:10]:
        field = ".".join(str(p) for p in e.get("loc", ()) if p not in ("body", "query", "path", "header"))
        errors.append({"field": field or "request", "message": str(e.get("msg", "is invalid"))})
    first = errors[0] if errors else {"field": "request", "message": "is invalid"}
    return JSONResponse({"detail": f"{first['field']}: {first['message']}", "errors": errors}, status_code=422)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _chunks(rows: Sequence, size: int) -> Iterator[Sequence]:
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


# ---------- health ----------
@app.get("/healthz", include_in_schema=False)
def healthz():
    """Liveness: the process is up and answering. On Render it also names the commit it runs (RENDER_GIT_COMMIT),
    so the deploy job in CI can wait until the commit it deployed is the one answering. The repo is public, so the
    commit gives nothing away."""
    version = os.environ.get("RENDER_GIT_COMMIT")
    return {"status": "ok", "version": version} if version else {"status": "ok"}


@app.get("/readyz", include_in_schema=False)
def readyz():
    """Readiness: the database answers. A database that will be wiped on the next deploy (settings.database_warning)
    still answers, so the site stays up, but the response says so, and the post-deploy smoke test then fails."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError:
        log.exception("Readiness check failed: the database didn't answer")
        return JSONResponse({"status": "unavailable"}, status_code=503)
    if settings.database_warning:
        return {"status": "ready", "warning": settings.database_warning}
    return {"status": "ready"}


def _write_lock(s, profile: Profile) -> None:
    """lock_profile() for a request that writes to its own profile, then a fresh read of the profile: the copy
    loaded when the request started may be out of date by the time the lock is ours. (A reset that set
    has_extended=False on a stale copy that already said False wrote nothing, so an upload that had just set it
    to True kept it True with no plays left.) The profile can only be missing if it was erased while this
    request ran, from another tab, say."""
    if not lock_profile(s, profile.id):
        raise HTTPException(409, "This profile was deleted while your request was running.")
    s.refresh(profile)


# ---------- uploads ----------
def store_history(s, profile: Profile, plays: list[dict], playlist_tracks: list[dict], extended: bool) -> int:
    """Merge parsed history into a profile; the caller commits. Plays are deduplicated on (time, track, artist),
    so uploading an export twice, or adding extended history later, merges cleanly. Playlists are a snapshot of
    the latest export, so they replace the old ones. Returns how many plays were new.

    Uploads to one profile are stored one at a time (lock_profile): the same export sent from two tabs, or two
    parts of one export sent at once, would otherwise deadlock on Postgres or double the playlists."""
    _write_lock(s, profile)
    profile.has_extended = bool(profile.has_extended or extended)
    count = select(func.count()).select_from(Play).where(Play.profile_id == profile.id)
    before = s.scalar(count)  # counted under the write lock, so no other upload can change it in between
    add_plays = dialect_insert(s, Play).on_conflict_do_nothing(
        index_elements=["profile_id", "played_at", "track", "artist"])
    for chunk in _chunks(plays, INSERT_BATCH):
        s.execute(add_plays, [{**p, "profile_id": profile.id} for p in chunk])
    if playlist_tracks:
        s.execute(delete(PlaylistTrack).where(PlaylistTrack.profile_id == profile.id))
        for chunk in _chunks(playlist_tracks, INSERT_BATCH):
            s.execute(insert(PlaylistTrack), [{**t, "profile_id": profile.id} for t in chunk])
    return s.scalar(count) - before


async def _read_upload(request: Request) -> tuple[list[tuple[str, bytes]], str]:
    """The uploaded files (name, bytes) and the optional profile name, read from the multipart body."""
    limit_mb = settings.max_upload_bytes // MIB
    try:
        async with request.form(max_files=settings.max_upload_files, max_fields=8,
                                max_part_size=UPLOAD_FIELD_LIMIT) as form:
            files = [f for f in form.getlist("files") if isinstance(f, UploadFile)]
            if not files:
                raise HTTPException(400, "Choose your Spotify export (the .zip, or the JSON files in it) to upload.")
            blobs = []
            for f in files:  # close each part once read, so its spooled copy is freed before the next is read
                blobs.append((clean_text(f.filename, 255), await f.read()))
                await f.close()
            name = form.get("name")
    except StarletteHTTPException as e:  # the body limit (413) and malformed or oversized forms (400)
        if e.status_code == 413:
            raise HTTPException(413, f"That upload is bigger than {limit_mb} MB. Upload the JSON files from your "
                                     "export in smaller batches.") from None
        raise
    return blobs, clean_text(name if isinstance(name, str) else "", 80)


def _ingest(request: Request, response: Response, s, current: Auth | None, blobs: list, name: str,
            read_seconds: float) -> dict:
    s.commit()  # end the read transaction from the session lookup: parsing can take a while
    files, byte_count = len(blobs), sum(len(raw) for _, raw in blobs)
    skipped: list[str] = []
    parse_started = perf_counter()
    try:
        plays, playlist_tracks, extended = parse_export(blobs, skipped)
    except ExportError as e:
        # ExportError messages can contain filenames; only log a fixed category.
        log.info("upload outcome=rejected reason=export_error")
        raise HTTPException(400, str(e)) from None
    parse_seconds = perf_counter() - parse_started
    blobs.clear()  # parse_export already let each raw file go as it was read; make sure none are left
    if not plays and not playlist_tracks:
        log.info("upload outcome=rejected reason=empty_export")
        raise HTTPException(400, "No Spotify streaming history or playlists found in those files.")

    store_started = perf_counter()
    # Uploads merge into the logged-in profile. Without one, or in the shared demo, they start a guest profile.
    profile = current.profile if current is not None and not current.profile.is_demo else None
    created = profile is None
    if created:
        profile = Profile(name=name or "Listener", share_code=auth.new_share_code())
        s.add(profile)
        s.flush()
    added = store_history(s, profile, plays, playlist_tracks, extended)
    if created:
        sessions.replace_session(s, request, response, profile, sessions.KIND_GUEST)  # commits with the data
    else:
        s.commit()
    store_seconds = perf_counter() - store_started
    if not created:
        recommend.answers.forget(profile.id)
    enrich.schedule(profile.id)
    log.info("upload outcome=success files=%d bytes=%d plays_parsed=%d read_s=%.3f parse_s=%.3f store_s=%.3f",
             files, byte_count, len(plays), read_seconds, parse_seconds, store_seconds)
    return {"name": profile.name, "plays_parsed": len(plays), "plays_added": added,
            "playlist_tracks": len(playlist_tracks), "extended": bool(profile.has_extended), "new_profile": created,
            "skipped_files": skipped}


@app.post("/api/upload", max_body_size=settings.max_upload_bytes,
          dependencies=[Depends(ratelimit.by_ip("upload"))])
async def upload(request: Request, response: Response, current: Auth | None = Depends(optional_auth),
                 s=Depends(get_db)):
    """Add a Spotify export to the logged-in profile, or start a guest profile with it.

    The body is read here rather than by FastAPI, so it's only read after the rate limit has passed and an
    upload slot is free. Raw files are parsed in memory and never stored."""
    if not _upload_slots.acquire(blocking=False):
        raise HTTPException(503, "Lots of uploads are being read right now. Try again in a minute.",
                            headers={"Retry-After": "30"})
    try:
        read_started = perf_counter()
        blobs, name = await _read_upload(request)
        read_seconds = perf_counter() - read_started
        return await run_in_threadpool(_ingest, request, response, s, current, blobs, name, read_seconds)
    finally:
        _upload_slots.release()


# ---------- the shared demo ----------
# Every visitor shares one demo listener and one demo friend, loaded once from the sample exports and read-only.
DEMO_EXPORTS = {DEMO_LISTENER: ("sample_export.zip", "Demo Listener"), DEMO_FRIEND: ("friend_export.zip", "Demo Friend")}
_demo_lock = threading.Lock()


def _demo_profile(s, role: str) -> Profile | None:
    """The demo profile for `role`, loaded from its sample export the first time anyone asks."""
    profile = s.scalar(select(Profile).where(Profile.demo_role == role))
    if profile is not None:
        return profile
    filename, name = DEMO_EXPORTS[role]
    path = ROOT / filename
    if not path.is_file():
        return None
    with _demo_lock:  # one load per process; the unique index on demo_role settles races between processes
        profile = s.scalar(select(Profile).where(Profile.demo_role == role))
        if profile is not None:
            return profile
        plays, playlist_tracks, extended = parse_export([(path.name, path.read_bytes())])
        profile = Profile(name=name, share_code=auth.new_share_code(), demo_role=role)
        s.add(profile)
        s.flush()
        store_history(s, profile, plays, playlist_tracks, extended)
        try:
            s.commit()
        except IntegrityError:
            s.rollback()
            return s.scalar(select(Profile).where(Profile.demo_role == role))
    enrich.schedule(profile.id)
    return profile


@app.post("/api/demo", dependencies=[Depends(ratelimit.by_ip("demo"))])
def demo(request: Request, response: Response, current: Auth | None = Depends(optional_auth), s=Depends(get_db)):
    """Open the shared sample listener, with a friend's share code to try Compare with."""
    if current is not None and not current.profile.is_demo:
        # Switching would end this session, and a guest has no way back to their upload.
        raise HTTPException(409, "You're logged in. Log out first to look around the demo.")
    listener = _demo_profile(s, DEMO_LISTENER)
    if listener is None:
        raise HTTPException(404, "No demo data. Run: python scripts/make_sample_export.py --seed-db")
    friend = _demo_profile(s, DEMO_FRIEND)
    sessions.replace_session(s, request, response, listener, sessions.KIND_DEMO)
    return {**auth.profile_summary(s, listener), "friend_code": friend.share_code if friend else None}


# ---------- you ----------
@app.get("/api/me")
def me(profile: Profile = Depends(current_profile), s=Depends(get_db)):
    return auth.profile_summary(s, profile)


@app.delete("/api/me")
def delete_me(request: Request, response: Response, profile: Profile = Depends(writable_profile),
              s=Depends(get_db)):
    """Erase this profile and everything tied to it, then log out (GDPR Art. 17)."""
    delete_profile(s, profile.id)
    s.commit()
    recommend.answers.forget(profile.id)
    sessions.clear_cookie(response, request)
    return {"deleted": True}


@app.post("/api/me/reset")
def reset_history(profile: Profile = Depends(writable_profile), s=Depends(get_db)):
    """Clear uploaded history (plays and playlists) so the export can be uploaded fresh. Keeps the account."""
    _write_lock(s, profile)  # an upload still being stored finishes first, then is cleared too
    for model in (Play, PlaylistTrack):
        s.execute(delete(model).where(model.profile_id == profile.id))
    profile.has_extended = False
    s.commit()
    recommend.answers.forget(profile.id)
    return {"reset": True}


@app.post("/api/me/share-code")
def rotate_share_code(profile: Profile = Depends(writable_profile), s=Depends(get_db)):
    """Replace the share code; the old one stops working (say, after it was posted somewhere public)."""
    profile.share_code = auth.new_share_code()
    s.commit()
    return {"share_code": profile.share_code}


EXPORT_FLUSH_BYTES = 256 * 1024


def _export_json(profile_id: int) -> Iterator[bytes]:
    """Everything stored about one profile, as one JSON document, streamed in ~256 KB pieces so a long history
    never sits in memory whole. Credentials (password hash, session and reset token digests) are left out."""
    with SessionLocal() as s:
        profile = s.get(Profile, profile_id)
        if profile is None:
            yield b"{}"
            return
        account = s.scalar(select(Account).where(Account.profile_id == profile_id))
        snapshot = s.get(SpotifySnapshot, profile_id)
        head = {
            "format": "liner-notes-export/1",
            "exported_at": utcnow().isoformat() + "Z",
            "profile": {"name": profile.name, "created_at": _iso(profile.created_at),
                        "share_code": profile.share_code, "extended_history": bool(profile.has_extended)},
            "account": {"email": account.email, "created_at": _iso(account.created_at)} if account else None,
            "spotify_linked": s.scalar(select(SpotifyLogin.spotify_id)
                                       .where(SpotifyLogin.profile_id == profile_id)) is not None,
            "spotify_snapshot": json.loads(snapshot.data) if snapshot else None,
            "sessions": [{"kind": a.kind, "created_at": _iso(a.created_at), "last_seen_at": _iso(a.last_seen_at),
                          "expires_at": _iso(a.expires_at)}
                         for a in s.scalars(select(AuthSession).where(AuthSession.profile_id == profile_id))],
            "local_tags": [{"artist": t.artist, "city": t.city}
                           for t in s.scalars(select(LocalTag).where(LocalTag.profile_id == profile_id))],
            "mixtapes": [{"title": m.title, "slug": m.slug, "created_at": _iso(m.created_at),
                          "tracks": json.loads(m.tracks)}
                         for m in s.scalars(select(Mixtape).where(Mixtape.profile_id == profile_id))],
            "songs_of_the_day": [{"day": d.day.isoformat(), "track": d.track, "artist": d.artist, "album": d.album,
                                  "track_id": d.track_id, "artist_id": d.artist_id, "album_id": d.album_id,
                                  "image": d.image, "created_at": _iso(d.created_at)}
                                 for d in s.scalars(select(SongOfTheDay).where(SongOfTheDay.profile_id == profile_id)
                                                    .order_by(SongOfTheDay.day))],
        }
        buffer: list[str] = [json.dumps(head)[:-1]]  # the opening part, minus its closing brace
        size = len(buffer[0])
        tables = (
            ("playlist_tracks", ("playlist", "track", "artist", "album", "uri"),
             select(PlaylistTrack.playlist, PlaylistTrack.track, PlaylistTrack.artist, PlaylistTrack.album,
                    PlaylistTrack.uri).where(PlaylistTrack.profile_id == profile_id).order_by(PlaylistTrack.id)),
            ("plays", ("played_at", "track", "artist", "album", "uri", "ms_played", "skipped"),
             select(Play.played_at, Play.track, Play.artist, Play.album, Play.uri, Play.ms_played, Play.skipped)
             .where(Play.profile_id == profile_id).order_by(Play.played_at, Play.id)),
            ("spotify_recent_plays", ("played_at", "track", "artist", "album", "uri"),
             select(RecentPlay.played_at, RecentPlay.track, RecentPlay.artist, RecentPlay.album, RecentPlay.uri)
             .where(RecentPlay.profile_id == profile_id).order_by(RecentPlay.played_at)),
            ("swipes", ("swiped_at", "track", "artist", "album", "genre", "direction", "spotify_track_id"),
             select(Swipe.swiped_at, Swipe.track, Swipe.artist, Swipe.album, Swipe.genre, Swipe.direction,
                    Swipe.spotify_track_id).where(Swipe.profile_id == profile_id).order_by(Swipe.swiped_at, Swipe.id)),
        )
        for key, fields, query in tables:
            buffer.append(f',"{key}":[')
            first = True
            for row in s.execute(query.execution_options(yield_per=2000)):
                item = json.dumps(dict(zip(fields, row, strict=True)), default=_iso)
                buffer.append(item if first else "," + item)
                first = False
                size += len(item) + 1
                if size >= EXPORT_FLUSH_BYTES:
                    yield "".join(buffer).encode()
                    buffer, size = [], 0
            buffer.append("]")
        buffer.append("}")
        yield "".join(buffer).encode()


@app.get("/api/me/export")
def export_my_data(profile: Profile = Depends(current_profile)):
    """Download everything stored about you, as JSON (GDPR Art. 15 access and Art. 20 portability)."""
    ratelimit.check("export", f"profile:{profile.id}")
    return StreamingResponse(_export_json(profile.id), media_type="application/json",
                             headers={"Content-Disposition": 'attachment; filename="liner-notes-export.json"'})


# ---------- stats ----------
Year = Annotated[int | None, Query(ge=1900, le=2200)]
Genre = Annotated[str | None, Query(max_length=100)]


def filters(start: Year = None, end: Year = None, genre: Genre = None) -> stats.Filters:
    return stats.Filters(start, end, genre)


def stat_route(path: str, fn) -> None:
    @app.get(f"/api/stats/{path}", name=f"stats_{path}")
    def route(profile: Profile = Depends(current_profile), f: stats.Filters = Depends(filters), s=Depends(get_db)):
        return fn(s, profile.id, f)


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
def top(by: Literal["plays", "minutes"] = "plays", profile: Profile = Depends(current_profile),
        f: stats.Filters = Depends(filters), s=Depends(get_db)):
    return {"tracks": stats.top_tracks(s, profile.id, f, by), "artists": stats.top_artists(s, profile.id, f, by)}


@app.get("/api/actions/dead-weight")
def dead_weight(days: Annotated[int, Query(ge=1, le=3650)] = 365, profile: Profile = Depends(current_profile),
                s=Depends(get_db)):
    return stats.dead_weight(s, profile.id, days)


@app.get("/api/actions/ghost-playlist")
def ghost_playlist(profile: Profile = Depends(current_profile), s=Depends(get_db)):
    return stats.ghost_playlist(s, profile.id)


class ExportTrack(BaseModel):
    model_config = ConfigDict(extra="ignore")  # pages send whole track objects; only these fields matter
    track: Annotated[str | None, Field(max_length=1000)] = ""
    artist: Annotated[str | None, Field(max_length=1000)] = ""
    uri: Annotated[str | None, Field(max_length=200)] = None


class TrackList(BaseModel):
    tracks: Annotated[list[ExportTrack], Field(max_length=10_000)]


@app.post("/api/actions/export", response_class=PlainTextResponse, max_body_size=EXPORT_BODY_LIMIT,
          dependencies=[Depends(ratelimit.by_ip("public"))])
def export_tracks(body: TrackList) -> str:
    """Spotify track URIs paste straight into a Spotify desktop playlist; "artist - track" lines for the rest.
    Public (the shared-mixtape page uses it) and stateless. Only well-formed URIs pass through, and every line is
    cleaned, so nothing extra can be smuggled into the pasted list."""
    uris, rest = [], []
    for t in body.tracks:
        if uri := track_uri(t.uri):
            uris.append(uri)
        else:
            rest.append(f"{clean_text(t.artist, 300)} - {clean_text(t.track, 300)}")
    return "\n".join(uris + (["", "# No URI in your export for these (search manually):", *rest] if rest else []))


@app.get("/api/artists")
def artist_search(q: Annotated[str, Query(max_length=100)] = "", genre: Genre = None,
                  limit: Annotated[int, Query(ge=1, le=20)] = 8, profile: Profile = Depends(current_profile),
                  s=Depends(get_db)):
    """Your artists matching `q`: names starting with it first, then names containing it, most played first."""
    q = q.strip().lower()
    if not q:
        return []
    like = stats.like_escape(q)
    starts = case((func.lower(Play.artist).like(f"{like}%", escape="\\"), 0), else_=1)
    stmt = (select(Play.artist, func.count())
            .where(Play.profile_id == profile.id, func.lower(Play.artist).like(f"%{like}%", escape="\\"))
            .group_by(Play.artist).order_by(starts, func.count().desc()).limit(limit))
    if genre and genre.strip():
        stmt = stmt.where(Play.artist.in_(stats.genre_artists(genre)))
    return [{"artist": a, "plays": n} for a, n in s.execute(stmt)]


# ---------- AI ----------
class ChatMsg(BaseModel):
    role: Literal["user", "assistant"]
    content: Annotated[str, Field(min_length=1, max_length=16_000)]  # earlier answers come back as history

    @model_validator(mode="after")
    def _question_length(self):
        if self.role == "user" and len(self.content) > 4000:
            raise ValueError("a question can be at most 4,000 characters")
        return self


class ChatIn(BaseModel):
    messages: Annotated[list[ChatMsg], Field(min_length=1, max_length=40)]


@app.post("/api/chat")
def chat_route(body: ChatIn, request: Request, profile: Profile = Depends(current_profile), s=Depends(get_db)):
    """Ask Claude about your listening; it answers from your plays and may open a page."""
    if body.messages[-1].role != "user":
        raise HTTPException(422, "The last message must be a question.")
    ratelimit.check("chat", f"profile:{profile.id}")
    ratelimit.check("chat", f"ip:{ratelimit.client_key(request)}")
    return chat.run(s, profile.id, [m.model_dump() for m in body.messages])


@app.get("/api/recommendations")
def recommendations(ai: bool = True, seed: list[str] = Query(default=[]), genre: Genre = None,
                    profile: Profile = Depends(current_profile), s=Depends(get_db)):
    """`seed`: artists to find more like (repeatable, up to 12). `genre`: base picks on your artists in it."""
    if ai:
        ratelimit.check("ai", f"profile:{profile.id}")
    seeds = [x for x in (clean_text(v, 300) for v in seed[:12]) if x]
    return recommend.recommend(s, profile.id, ai, seeds=seeds, genre=clean_text(genre, 100) or None)


@app.get("/api/song-of-the-day")
def song_of_the_day_route(day: Annotated[date | None, Query(alias="date")] = None,
                          profile: Profile = Depends(current_profile), s=Depends(get_db)):
    """Today's song of the day. `date`: the browser's local date (YYYY-MM-DD), which is never more than a day from
    the server's UTC date in any time zone; without it, the UTC date."""
    today = utcnow().date()
    day = day or today
    if abs(day - today) > timedelta(days=1):
        raise HTTPException(422, "The date must be today's date where you are.")
    ratelimit.check("lookup", f"profile:{profile.id}")  # the first visit of a day may ask Spotify
    return song_of_the_day.for_day(s, profile.id, day)


@app.get("/api/summary")
def summary(profile: Profile = Depends(current_profile), s=Depends(get_db)):
    ratelimit.check("ai", f"profile:{profile.id}")
    return recommend.summary(s, profile.id)


# ---------- social ----------
SHARE_CODE_PATTERN = r"^[A-Za-z0-9_-]{16,64}$"


@app.get("/api/compare")
def compare(code: Annotated[str, Query(pattern=SHARE_CODE_PATTERN)], profile: Profile = Depends(current_profile),
            s=Depends(get_db)):
    """Taste compatibility with the listener whose share code this is."""
    ratelimit.check("compare", f"profile:{profile.id}")
    friend = s.scalar(select(Profile).where(Profile.share_code == code))
    if friend is None:
        raise HTTPException(404, "No listener has that share code. Check it, or ask your friend for their current one.")
    return {"a": profile.name, "b": friend.name, **stats.compare(s, profile.id, friend.id)}


@app.get("/api/mixtape")
def mixtape(length: Annotated[int, Query(ge=5, le=40)] = 15, months_gone: Annotated[int, Query(ge=1, le=36)] = 6,
            ai: bool = True, profile: Profile = Depends(current_profile), s=Depends(get_db)):
    if ai:
        ratelimit.check("ai", f"profile:{profile.id}")
    return recommend.mixtape(s, profile.id, length, months_gone, ai)


MIXTAPE_FIELDS = ("track", "artist", "uri", "era", "note")
MAX_MIXTAPES = 200  # saved per profile
SLUG_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"


class MixtapeTrackIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    track: Annotated[str | None, Field(max_length=1000)] = ""
    artist: Annotated[str | None, Field(max_length=1000)] = ""
    uri: Annotated[str | None, Field(max_length=200)] = None
    era: Annotated[str | None, Field(max_length=200)] = None
    note: Annotated[str | None, Field(max_length=2000)] = None


class MixtapeIn(BaseModel):
    title: Annotated[str, Field(max_length=500)] = ""
    tracks: Annotated[list[MixtapeTrackIn], Field(max_length=40)]


@app.post("/api/mixtape")
def mixtape_save(body: MixtapeIn, profile: Profile = Depends(writable_profile), s=Depends(get_db)):
    ratelimit.check("write", f"profile:{profile.id}")
    tracks = [{"track": clean_text(t.track, 300), "artist": clean_text(t.artist, 300), "uri": track_uri(t.uri) or "",
               "era": clean_text(t.era, 60), "note": clean_text(t.note, 300)} for t in body.tracks]
    tracks = [t for t in tracks if t["track"]]
    if not tracks:
        raise HTTPException(400, "Empty mixtape")
    _write_lock(s, profile)  # so the count below can't be overtaken by a save in another tab
    saved = s.scalar(select(func.count()).select_from(Mixtape).where(Mixtape.profile_id == profile.id))
    if saved >= MAX_MIXTAPES:
        raise HTTPException(409, f"You've saved {MAX_MIXTAPES} mixtapes, the most there can be. Delete one first.")
    m = Mixtape(profile_id=profile.id, slug=security.new_token(16), title=clean_text(body.title, 120) or "Rediscovery",
                tracks=json.dumps(tracks))
    s.add(m)
    s.commit()
    return {"slug": m.slug}


@app.get("/api/mixtapes")
def mixtape_list(profile: Profile = Depends(current_profile), s=Depends(get_db)):
    rows = s.scalars(select(Mixtape).where(Mixtape.profile_id == profile.id)
                     .order_by(Mixtape.created_at.desc(), Mixtape.id.desc()))
    return [{"slug": m.slug, "title": m.title, "count": len(json.loads(m.tracks)),
             "created": m.created_at.date().isoformat() if m.created_at else None} for m in rows]


@app.get("/api/mixtape/{slug}", dependencies=[Depends(ratelimit.by_ip("public"))])
def mixtape_shared(slug: Annotated[str, Path(pattern=SLUG_PATTERN)], s=Depends(get_db)):
    """Public: anyone with the link sees the tracklist and the owner's display name, nothing else."""
    m = s.scalar(select(Mixtape).where(Mixtape.slug == slug))
    if not m:
        raise HTTPException(404, "No mixtape at that link")
    owner = s.get(Profile, m.profile_id)
    tracks = [{k: str(t.get(k) or "") for k in MIXTAPE_FIELDS} for t in json.loads(m.tracks) if isinstance(t, dict)]
    return {"title": m.title, "by": owner.name if owner else "", "tracks": tracks,
            "created": m.created_at.date().isoformat() if m.created_at else None}


@app.delete("/api/mixtape/{slug}")
def mixtape_delete(slug: Annotated[str, Path(pattern=SLUG_PATTERN)], profile: Profile = Depends(writable_profile),
                   s=Depends(get_db)):
    ratelimit.check("write", f"profile:{profile.id}")
    gone = s.execute(delete(Mixtape).where(Mixtape.slug == slug, Mixtape.profile_id == profile.id)).rowcount
    s.commit()
    return {"deleted": bool(gone)}


class LocalIn(BaseModel):
    artist: Annotated[str, Field(min_length=1, max_length=1000)]
    city: Annotated[str, Field(min_length=1, max_length=500)]


MAX_LOCAL_TAGS = 500  # per profile


@app.get("/api/local")
def local_list(profile: Profile = Depends(current_profile), s=Depends(get_db)):
    return stats.local_scene(s, profile.id)


@app.post("/api/local")
def local_add(body: LocalIn, profile: Profile = Depends(writable_profile), s=Depends(get_db)):
    ratelimit.check("write", f"profile:{profile.id}")
    artist, city = clean_text(body.artist, 300), clean_text(body.city, 120)
    if not artist or not city:
        raise HTTPException(400, "Enter an artist and a city.")
    _write_lock(s, profile)  # so the count below can't be overtaken by another tag being added
    if s.scalar(select(func.count()).select_from(LocalTag).where(LocalTag.profile_id == profile.id)) >= MAX_LOCAL_TAGS:
        raise HTTPException(409, f"You've tagged {MAX_LOCAL_TAGS} local artists, the most there can be.")
    s.add(LocalTag(profile_id=profile.id, artist=artist, city=city))
    s.commit()
    return stats.local_scene(s, profile.id)


@app.delete("/api/local/{tag_id}")
def local_delete(tag_id: Annotated[int, Path(ge=1, le=2**31 - 1)], profile: Profile = Depends(writable_profile),
                 s=Depends(get_db)):
    ratelimit.check("write", f"profile:{profile.id}")
    s.execute(delete(LocalTag).where(LocalTag.id == tag_id, LocalTag.profile_id == profile.id))
    s.commit()
    return stats.local_scene(s, profile.id)


# ---------- pages ----------
# Python's own MIME table has no web-font types, and slim containers have no /etc/mime.types to add them, so
# without this the vendored fonts would be served as text/plain.
mimetypes.add_type("font/woff2", ".woff2")
app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(FRONTEND / "index.html")


@app.get("/{section}", include_in_schema=False)
@app.get("/{section}/{page}", include_in_schema=False)
def app_page(section: str, page: str = ""):
    """The app's pages (/home, /stats/top, ...) are drawn by app.js, so each of those URLs gets index.html."""
    if section not in middleware.APP_SECTIONS:
        raise HTTPException(404, "Not found")
    return FileResponse(FRONTEND / "index.html")
