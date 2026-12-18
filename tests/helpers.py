"""Builders for Spotify export files and small helpers shared by the test modules."""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

BASIC_NAME = "StreamingHistory_music_0.json"
EXTENDED_NAME = "Streaming_History_Audio_2024_0.json"


def basic_rows(n: int, *, artist: str = "Artist", start: datetime = datetime(2024, 1, 1, 12), ms: int = 200_000,
               songs: int = 7) -> list[dict]:
    """`n` plays in the account-data format, five minutes apart."""
    return [{"endTime": (start + timedelta(minutes=5 * i)).strftime("%Y-%m-%d %H:%M"), "artistName": artist,
             "trackName": f"Song {i % songs}", "msPlayed": ms} for i in range(n)]


def extended_rows(n: int, *, artist: str = "Artist", start: datetime = datetime(2024, 1, 1, 12),
                  skip_every: int = 0) -> list[dict]:
    """`n` plays in the extended-history format (has skips and track URIs)."""
    rows = []
    for i in range(n):
        skipped = bool(skip_every) and i % skip_every == 0
        rows.append({
            "ts": (start + timedelta(minutes=5 * i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ms_played": 9_000 if skipped else 200_000,
            "master_metadata_track_name": f"Song {i % 7}", "master_metadata_album_artist_name": artist,
            "master_metadata_album_album_name": "Album", "spotify_track_uri": f"spotify:track:{'A' * 21}{i % 7}",
            "reason_end": "fwdbtn" if skipped else "trackdone", "skipped": skipped})
    return rows


def upload_files(rows_or_bytes, name: str = BASIC_NAME) -> list[tuple]:
    """The `files` argument for client.post("/api/upload", files=...)."""
    data = rows_or_bytes if isinstance(rows_or_bytes, bytes) else json.dumps(rows_or_bytes).encode()
    return [("files", (name, data, "application/octet-stream"))]


def zip_bytes(entries: dict[str, bytes | str], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def cookie_value(client, name: str) -> str | None:
    return client.cookies.get(name)


def api_operations() -> list[tuple[str, str]]:
    """(METHOD, path) for every API operation, from the app's OpenAPI schema. The schema lists routes from
    included routers too (FastAPI 0.165 keeps those out of app.routes), and test_api_routes_are_all_documented
    makes sure no /api route is left out of it."""
    import main
    paths = main.app.openapi()["paths"]
    return sorted((method.upper(), path) for path, ops in paths.items() if path.startswith("/api/")
                  for method in ops if method in ("get", "post", "put", "patch", "delete"))


# ---------- a real server ----------
ROOT = Path(__file__).resolve().parent.parent


class LiveServer:
    """A uvicorn server running a copy of the app. `host` is the name clients use for it (the Host header)."""

    def __init__(self, base: str, host: str, log: Path, root: Path):
        self.base, self.host, self.log, self.root = base, host, log, root

    def client(self, **headers):
        import httpx
        return httpx.Client(base_url=self.base, headers={"Host": self.host, **headers}, timeout=60)

    def logs(self) -> str:
        return self.log.read_text(errors="replace")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def live_server(tmp: Path, env: dict[str, str], *, host: str = "127.0.0.1", workers: int = 1, demo: bool = False):
    """Start uvicorn the way the container does, from a copy of backend/ and frontend/ in `tmp` (so the repo's .env
    and database are never touched), with only `env` set, and wait until /healthz answers."""
    for part in ("backend", "frontend"):
        shutil.copytree(ROOT / part, tmp / part,
                        ignore=shutil.ignore_patterns("*.db", "*.db-*", "*.bak", "__pycache__", ".env"))
    if demo:  # the demo endpoint reads the sample exports from the project folder
        for name in ("sample_export.zip", "friend_export.zip"):
            shutil.copy2(ROOT / name, tmp / name)
    port, log = free_port(), tmp / "server.log"
    full_env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp), "LANG": "C.UTF-8", "PYTHONUNBUFFERED": "1",
                "ENRICHMENT_ENABLED": "0", "MUSICBRAINZ_ENABLED": "0",  # never call out to other services
                "DATABASE_URL": f"sqlite:///{tmp / 'app.db'}", **env}
    cmd = [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port),
           "--no-server-header", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1", "--workers", str(workers)]
    with open(log, "wb") as out:
        proc = subprocess.Popen(cmd, cwd=tmp / "backend", env=full_env, stdout=out, stderr=subprocess.STDOUT)
    server = LiveServer(f"http://127.0.0.1:{port}", host, log, tmp)
    try:
        deadline = time.monotonic() + 90
        while True:
            try:
                with server.client() as c:
                    if c.get("/healthz").status_code == 200:
                        break
            except Exception:  # noqa: S110 - not listening yet; the checks below catch a server that died
                pass
            assert proc.poll() is None, "server exited:\n" + server.logs()[-3000:]
            assert time.monotonic() < deadline, "server didn't start:\n" + server.logs()[-3000:]
            time.sleep(0.2)
        yield server
    finally:
        proc.terminate()
        try:
            proc.wait(20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(10)


def skip_or_fail(reason: str) -> None:
    """A missing optional tool skips the test on a laptop, but fails it in CI (GitHub sets CI), where a skip would
    turn a broken install into a green job that ran nothing."""
    import os

    import pytest
    if os.environ.get("CI"):
        pytest.fail(f"{reason} (failing instead of skipping because CI is set)")
    pytest.skip(reason)
