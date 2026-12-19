"""Parse a Spotify data export (zip or loose JSON files) entirely in memory.

Handles both formats Spotify ships:
  * Account data:  StreamingHistory_music_N.json  {endTime, artistName, trackName, msPlayed}
  * Extended:      Streaming_History_Audio_*.json {ts, master_metadata_*, ms_played, skipped, ...}
  * Playlists:     Playlist1.json {playlists: [{name, items: [{track: {...}}]}]}

Uploads are untrusted, so every resource is bounded before it's spent (limits come from config.py):
* Zip bombs: a zip's central directory is checked (entry count and size) before ZipFile builds an object per
  entry; each JSON file's declared size is checked before it's decompressed, and it's read in chunks with a hard
  cap anyway; the total decompressed JSON per upload is capped.
* JSON: NaN/Infinity literals are refused, and a parse that fails for any reason (bad encoding, nesting deep
  enough to exhaust the recursion limit, a number too long to convert) skips the file instead of erroring.
* Fields: every value is type-checked, text is cleaned (validation.clean_text: no NUL, control or bidi
  characters) and trimmed to its column, play lengths are clamped to a day, dates outside 2000..tomorrow are
  dropped, and Spotify URIs that don't match the real format are discarded.
* Volume: plays and playlist songs per upload are capped.
"""
from __future__ import annotations

import io
import json
import lzma
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from config import settings
from db import utcnow
from validation import clean_text, track_uri

MIN_MS = 5_000  # ignore accidental sub-5s plays
MAX_MS = 24 * 3600 * 1000  # a single play can't be longer than a day
EARLIEST = datetime(2000, 1, 1)
_CHUNK = 1024 * 1024
# Each central directory entry is at least 46 bytes; allow ~1 KiB on average (names, extra fields, comments).
_DIR_BYTES_PER_ENTRY = 1024

HOW_TO = "Upload the .zip from Spotify (Account > Privacy > Download your data), or the JSON files inside it."


class ExportError(ValueError):
    """The upload isn't a readable Spotify export; the message is safe to show the user."""


@dataclass
class _Budget:
    """What one upload may still spend."""
    json_bytes: int
    plays: int
    playlist_tracks: int


@dataclass
class _Parsed:
    plays: list[dict] = field(default_factory=list)
    playlist_tracks: list[dict] = field(default_factory=list)
    extended: bool = False
    # A history repeats the same few thousand names (and months) across hundreds of thousands of plays. Keeping
    # one copy of each, for this upload only, cuts the parsed upload's memory by roughly a third.
    # (Not sys.intern: interned strings are never freed, so uploads could grow the process forever.)
    strings: dict[str, str] = field(default_factory=dict)

    def share(self, text: str) -> str:
        return self.strings.setdefault(text, text)


def _parse_dt(value: object) -> datetime:
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("bad date")
    text = value.replace("Z", "")
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            pass
    raise ValueError(f"bad date {value[:40]!r}")


def _ms(value: object) -> int:
    """Milliseconds played. Missing counts as 0 (the row is then skipped); a non-number means a bad file."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("bad msPlayed")
    return int(min(max(value, 0), MAX_MS))


def _plausible(dt: datetime) -> bool:
    return EARLIEST <= dt <= utcnow() + timedelta(days=1)


def _reject_constant(name: str):
    raise ValueError(f"{name} is not valid JSON")


def zip_directory(data: bytes) -> tuple[int, int] | None:
    """(entries, central directory size in bytes) as the end-of-central-directory record declares them, read
    without parsing the directory itself. None if there's no such record (not a zip)."""
    tail = data[-(0xFFFF + 22):]
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < 22:
        return None
    entries = int.from_bytes(tail[at + 10:at + 12], "little")
    size = int.from_bytes(tail[at + 12:at + 16], "little")
    if entries == 0xFFFF or size == 0xFFFFFFFF:  # ZIP64: the real values are in the ZIP64 record
        loc = tail.rfind(b"PK\x06\x07", 0, at)
        if loc >= 0 and len(tail) - loc >= 20:
            offset = int.from_bytes(tail[loc + 8:loc + 16], "little")
            record = data[offset:offset + 56]
            if len(record) == 56 and record[:4] == b"PK\x06\x06":
                entries = int.from_bytes(record[32:40], "little")
                size = int.from_bytes(record[40:48], "little")
    return entries, size


def _read_capped(stream, cap: int, label: str) -> bytes:
    buf = bytearray()
    while chunk := stream.read(_CHUNK):
        buf += chunk
        if len(buf) > cap:
            raise ExportError(f"{label} is bigger than {cap // (1024 * 1024)} MB unzipped, which is more than a "
                              f"Spotify export file. {HOW_TO}")
    return bytes(buf)


def _iter_json_files(filename: str, data: bytes, budget: _Budget):
    label = filename or "That file"
    lower = filename.lower()
    if not data:
        raise ExportError(f"{label} is empty. {HOW_TO}")
    if lower.endswith(".json"):
        if len(data) > settings.max_json_bytes:
            raise ExportError(f"{label} is too big to be a Spotify export file. {HOW_TO}")
        budget.json_bytes -= len(data)
        if budget.json_bytes < 0:
            raise ExportError("That's more data than we can read in one upload. Upload the files in smaller batches.")
        yield filename, data
        return
    if not lower.endswith(".zip"):
        raise ExportError(f"{label} isn't a .zip or .json file. {HOW_TO}")

    damaged = ExportError(f"{label} isn't a valid zip file (it may be damaged or incomplete). {HOW_TO}")
    directory = zip_directory(data)
    if directory is None:
        raise damaged
    entries, dir_size = directory
    if entries > settings.max_zip_entries or dir_size > settings.max_zip_entries * _DIR_BYTES_PER_ENTRY:
        raise ExportError(f"{label} has far more files in it than a Spotify export. {HOW_TO}")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            members = [i for i in zf.infolist() if not i.is_dir() and i.filename.lower().endswith(".json")]
            for info in members:
                if info.file_size > settings.max_json_bytes:
                    raise ExportError(f"{label} contains a file too big to be part of a Spotify export. {HOW_TO}")
                budget.json_bytes -= info.file_size
                if budget.json_bytes < 0:
                    raise ExportError("That's more data than we can read in one upload. "
                                      "Upload the files in smaller batches.")
                with zf.open(info) as member:
                    content = _read_capped(member, settings.max_json_bytes, label)
                yield info.filename.replace("\\", "/").rsplit("/", 1)[-1], content
    except ExportError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError, NotImplementedError, RuntimeError,
            ValueError, OverflowError, zlib.error, lzma.LZMAError, struct.error):
        # RuntimeError: encrypted entries; NotImplementedError: unsupported compression; zlib/lzma errors: a
        # corrupted compressed stream (zipfile lets those through unwrapped); struct.error: truncated headers.
        raise damaged from None


_SKIPPED_NAME_LIMIT = 20


def _report_skipped(skipped: list[str] | None, name: str) -> None:
    if skipped is not None and len(skipped) < _SKIPPED_NAME_LIMIT:
        basename = name.replace("\\", "/").rsplit("/", 1)[-1]
        skipped.append(clean_text(basename, 120) or "(unnamed file)")


def parse_export(files: list[tuple[str, bytes]], skipped: list[str] | None = None):
    """Returns (plays, playlist_tracks, has_extended). Raises ExportError with a message for the user.

    In a multi-file upload, files that aren't .json or .zip (like Spotify's ReadMe PDF) and empty ones are left
    out. Unreadable JSON is also left out, including inside a zip. A bounded list of omitted file names is appended
    to `skipped` if given. An upload with no usable history or playlists still gets an error.

    Takes the files out of `files` as it reads them, so each raw file can be freed as soon as it's parsed instead
    of all of them staying in memory until the end. A full export is ~100 MB of JSON, and the small hosts this runs
    on have 512 MB in all."""
    budget = _Budget(settings.max_total_json_bytes, settings.max_plays_per_upload, settings.max_playlist_tracks)
    out = _Parsed()
    several = len(files) > 1
    files.reverse()  # pop() from the end, in the order given
    while files:
        fname, raw = files.pop()
        if several and (not raw or not fname.lower().endswith((".json", ".zip"))):
            _report_skipped(skipped, fname)
            continue
        for name, content in _iter_json_files(fname, raw, budget):
            try:
                obj = json.loads(content, parse_constant=_reject_constant)
            except (ValueError, RecursionError):  # includes JSONDecodeError and UnicodeDecodeError
                _report_skipped(skipped, name)
                continue
            try:
                _parse_one(name, obj, out, budget)
            except ExportError:
                raise
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                raise ExportError(f"{clean_text(name, 120)} doesn't look like Spotify listening history in a "
                                  f"format we can read. {HOW_TO}") from None
    return out.plays, out.playlist_tracks, out.extended


def _parse_one(name: str, obj: object, out: _Parsed, budget: _Budget) -> None:
    if name.lower().startswith("playlist") and isinstance(obj, dict):
        _parse_playlists(obj, out, budget)
    elif isinstance(obj, list) and obj and isinstance(obj[0], dict):
        if "ts" in obj[0]:
            out.extended = True
            _parse_rows(obj, out, budget, extended=True)
        elif "endTime" in obj[0]:
            _parse_rows(obj, out, budget, extended=False)


def _play(out: _Parsed, dt: datetime, track: str, artist: str, album: str, uri: str | None, ms: int,
          skipped: bool | None) -> dict:
    share = out.share
    return {
        "played_at": dt, "track": share(track), "artist": share(artist), "album": share(album),
        "uri": share(uri) if uri else None, "ms_played": ms, "skipped": skipped, "year": dt.year,
        "month": share(f"{dt.year:04d}-{dt.month:02d}"), "hour": dt.hour, "weekday": dt.weekday(),
    }


def _parse_rows(rows: list, out: _Parsed, budget: _Budget, *, extended: bool) -> None:
    for r in rows:
        if not isinstance(r, dict):
            raise TypeError("row is not an object")
        if extended:
            track, ms = clean_text(r.get("master_metadata_track_name"), 300), _ms(r.get("ms_played"))
        else:
            track, ms = clean_text(r.get("trackName"), 300), _ms(r.get("msPlayed"))
        if not track or ms < MIN_MS:
            continue  # podcasts / audiobooks have no track name; very short plays are accidents
        dt = _parse_dt(r.get("ts") if extended else r.get("endTime"))
        if not _plausible(dt):
            continue
        if extended:
            skipped = r.get("skipped") is True or r.get("reason_end") == "fwdbtn"
            play = _play(out, dt, track, clean_text(r.get("master_metadata_album_artist_name"), 300) or "Unknown",
                         clean_text(r.get("master_metadata_album_album_name"), 300),
                         track_uri(r.get("spotify_track_uri")), ms, skipped)
        else:
            play = _play(out, dt, track, clean_text(r.get("artistName"), 300) or "Unknown", "", None, ms, None)
        budget.plays -= 1
        if budget.plays < 0:
            raise ExportError(f"That export has more than {settings.max_plays_per_upload:,} plays, more than we "
                              "can read at once. Upload its files in smaller batches.")
        out.plays.append(play)


def _parse_playlists(obj: dict, out: _Parsed, budget: _Budget) -> None:
    playlists = obj.get("playlists", [])
    if not isinstance(playlists, list):
        raise TypeError("playlists is not a list")
    for pl in playlists:
        if not isinstance(pl, dict) or not isinstance(pl.get("items", []), list):
            continue
        name = out.share(clean_text(pl.get("name"), 300) or "Untitled")
        for item in pl.get("items", []):
            t = item.get("track") if isinstance(item, dict) else None
            track = clean_text(t.get("trackName"), 300) if isinstance(t, dict) else ""
            if not track:
                continue
            budget.playlist_tracks -= 1
            if budget.playlist_tracks < 0:
                raise ExportError(f"Those playlists have more than {settings.max_playlist_tracks:,} songs, more "
                                  "than we can read at once.")
            out.playlist_tracks.append({
                "playlist": name, "track": out.share(track),
                "artist": out.share(clean_text(t.get("artistName"), 300) or "Unknown"),
                "album": out.share(clean_text(t.get("albumName"), 300)), "uri": track_uri(t.get("trackUri"))})
