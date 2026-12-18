"""Uploads are the biggest attack surface: untrusted archives and JSON, parsed in memory. These tests try zip
bombs, lying archive headers, hostile JSON, wrong types and random garbage, and check that every failure is a
clean 400 with a useful message, never a crash, a hang or unbounded memory."""
import json
import logging
import os
import re
import struct
import threading
import zipfile
from datetime import datetime

import pytest
from hypothesis import HealthCheck, given, settings as hsettings, strategies as st

import main
import parser as export_parser
from config import settings
from helpers import BASIC_NAME, basic_rows, extended_rows, upload_files, zip_bytes

GOOD = json.dumps(basic_rows(3)).encode()


def upload(client, data: bytes, name: str = "my_spotify_data.zip"):
    return client.post("/api/upload", files=[("files", (name, data, "application/octet-stream"))])


def assert_rejected(r, *words):
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    for w in words:
        assert w in detail, detail


def test_upload_logs_timings_without_export_details(client, caplog):
    rows = basic_rows(3)
    for row in rows:
        row["trackName"] = "Private track"
        row["artistName"] = "Private artist"
    data = json.dumps(rows).encode()

    with caplog.at_level(logging.INFO, logger="linernotes.api"):
        assert upload(client, data, "private-history.json").status_code == 200
        assert_rejected(upload(client, b"not a zip", "private-broken.zip"), "private-broken.zip")
        assert_rejected(upload(client, b"[]", "private-empty.json"), "No Spotify streaming history")

    messages = [r.getMessage() for r in caplog.records
                if r.name == "linernotes.api" and r.getMessage().startswith("upload outcome=")]
    assert len(messages) == 3
    assert re.fullmatch(
        rf"upload outcome=success files=1 bytes={len(data)} plays_parsed=3 "
        r"read_s=\d+\.\d{3} parse_s=\d+\.\d{3} store_s=\d+\.\d{3}", messages[0],
    )
    assert messages[1:] == ["upload outcome=rejected reason=export_error",
                            "upload outcome=rejected reason=empty_export"]


# ---------- zip bombs ----------
def test_declared_size_bomb_is_refused_before_decompressing(client, monkeypatch):
    monkeypatch.setattr(settings, "max_json_bytes", 1024 * 1024)
    bomb = zip_bytes({"Streaming_History_Audio_0.json": b"\x00" * (8 * 1024 * 1024)})
    assert len(bomb) < 64 * 1024  # 8 MB of zeros squeezes into a few KB
    assert_rejected(upload(client, bomb), "too big")


def patch_sizes(data: bytes, new_size: int) -> bytes:
    """Rewrite the uncompressed size in every local and central header: an archive that lies about its size."""
    buf = bytearray(data)
    at = 0
    while (at := buf.find(b"PK\x03\x04", at)) >= 0:
        struct.pack_into("<I", buf, at + 22, new_size)
        at += 4
    at = 0
    while (at := buf.find(b"PK\x01\x02", at)) >= 0:
        struct.pack_into("<I", buf, at + 24, new_size)
        at += 4
    return bytes(buf)


def test_archive_that_lies_about_sizes_is_refused(client):
    """The headers claim 100 bytes; the data inflates to 20 MB. Reading stops at the claimed size and the CRC
    check fails, so the lie costs nothing."""
    liar = patch_sizes(zip_bytes({BASIC_NAME: b" " * (20 * 1024 * 1024)}), 100)
    assert_rejected(upload(client, liar), "isn't a valid zip")


def test_too_many_entries(client, monkeypatch):
    monkeypatch.setattr(settings, "max_zip_entries", 5)
    many = zip_bytes({f"f{i}.json": GOOD for i in range(6)})
    assert_rejected(upload(client, many), "more files")


def test_lying_end_of_central_directory_is_bounded():
    """The entry count and directory size are read from the end record before zipfile parses anything."""
    data = zip_bytes({BASIC_NAME: GOOD})
    assert export_parser.zip_directory(data)[0] == 1
    buf = bytearray(data)
    eocd = buf.rfind(b"PK\x05\x06")
    struct.pack_into("<H", buf, eocd + 10, 0xFFFE)  # claims 65534 entries
    entries, _ = export_parser.zip_directory(bytes(buf))
    assert entries == 0xFFFE


def test_total_unzipped_json_is_capped(client, monkeypatch):
    monkeypatch.setattr(settings, "max_total_json_bytes", 3 * 1024 * 1024)
    two_files = zip_bytes({"a.json": b" " * (2 * 1024 * 1024), "b.json": b" " * (2 * 1024 * 1024)})
    assert_rejected(upload(client, two_files), "more data than we can read")


def test_play_and_playlist_caps(client, monkeypatch):
    monkeypatch.setattr(settings, "max_plays_per_upload", 10)
    assert_rejected(client.post("/api/upload", files=upload_files(basic_rows(11))), "more than 10 plays")
    monkeypatch.setattr(settings, "max_playlist_tracks", 3)
    playlists = {"playlists": [{"name": "P", "items": [{"track": {"trackName": f"T{i}", "artistName": "A"}}
                                                      for i in range(4)]}]}
    assert_rejected(client.post("/api/upload", files=upload_files(playlists, "Playlist1.json")), "more than 3 songs")


def test_too_many_files_in_one_upload(client, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_files", 2)
    files = [("files", (f"f{i}.json", GOOD, "application/json")) for i in range(3)]
    assert client.post("/api/upload", files=files).status_code == 400


def test_oversized_text_field(client):
    r = client.post("/api/upload", files=upload_files(basic_rows(2)), data={"name": "x" * (65 * 1024)})
    assert r.status_code == 400


def test_upload_needs_files(client):
    assert_rejected(client.post("/api/upload", data={"name": "just text"}), "Choose your Spotify export")
    r = client.post("/api/upload", data={"files": "not a file"})
    assert r.status_code == 400


def test_busy_server_says_retry_later(client, monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(main, "_upload_slots", slots)
    slots.acquire()
    try:
        r = client.post("/api/upload", files=upload_files(basic_rows(2)))
        assert r.status_code == 503 and r.headers["retry-after"] == "30"
    finally:
        slots.release()
    assert client.post("/api/upload", files=upload_files(basic_rows(2))).status_code == 200


# ---------- hostile archives ----------
def test_entry_names_are_never_used_as_paths(client, tmp_path):
    """Names like ../../x.json are just labels: nothing from an upload is ever written to disk."""
    before = set(os.listdir(tmp_path.parent))
    archive = zip_bytes({"../../../../tmp/StreamingHistory_music_0.json": GOOD,
                         "/etc/StreamingHistory_music_1.json": GOOD, "..\\..\\evil.json": GOOD})
    r = upload(client, archive)
    assert r.status_code == 200 and r.json()["plays_parsed"] == 9  # three copies of the same three plays...
    assert client.get("/api/stats/overview").json()["plays"] == 3  # ...stored once
    assert set(os.listdir(tmp_path.parent)) == before
    assert not os.path.exists("/tmp/StreamingHistory_music_0.json")


def test_encrypted_entries_are_refused(client):
    data = bytearray(zip_bytes({BASIC_NAME: GOOD}))
    for sig, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):  # general purpose flags: bit 0 = encrypted
        at = data.find(sig)
        flags = struct.unpack_from("<H", data, at + offset)[0]
        struct.pack_into("<H", data, at + offset, flags | 0x1)
    assert_rejected(upload(client, bytes(data)), "isn't a valid zip")


def test_unknown_compression_is_refused(client):
    data = bytearray(zip_bytes({BASIC_NAME: GOOD}, compression=zipfile.ZIP_STORED))
    for sig, offset in ((b"PK\x03\x04", 8), (b"PK\x01\x02", 10)):
        at = data.find(sig)
        struct.pack_into("<H", data, at + offset, 99)  # AES / unknown method
    assert_rejected(upload(client, bytes(data)), "isn't a valid zip")


def test_nested_zips_and_other_files_are_ignored(client):
    inner = zip_bytes({BASIC_NAME: GOOD})
    outer = zip_bytes({"inner.zip": inner, "readme.txt": "hi", "folder/": b"", "image.png": b"\x89PNG"})
    assert_rejected(upload(client, outer), "No Spotify streaming history")


def test_multi_file_upload_skips_pdf_and_empty_files(client):
    files = [("files", (BASIC_NAME, GOOD, "application/octet-stream")),
             ("files", ("ReadMeFirst_ExtendedStreamingHistory.pdf", b"%PDF-1.4 hi", "application/pdf")),
             ("files", ("empty.json", b"", "application/json"))]
    r = client.post("/api/upload", files=files)
    assert r.status_code == 200, r.text
    assert r.json()["plays_parsed"] == 3
    assert sorted(r.json()["skipped_files"]) == ["ReadMeFirst_ExtendedStreamingHistory.pdf", "empty.json"]


def test_multi_file_upload_with_nothing_usable_is_rejected(client):
    files = [("files", ("a.pdf", b"%PDF", "application/pdf")), ("files", ("b.txt", b"hi", "text/plain"))]
    assert_rejected(client.post("/api/upload", files=files), "No Spotify streaming history")


def test_single_pdf_upload_still_gets_the_clear_error(client):
    assert_rejected(upload(client, b"%PDF-1.4", "ReadMe.pdf"), ".zip or .json")


@pytest.mark.parametrize("blob", [b"", b"PK", b"PK\x05\x06" + b"\x00" * 18, os.urandom(4096), b"\x00" * 1000])
def test_garbage_zips(client, blob):
    r = upload(client, blob)
    assert r.status_code == 400 and "Spotify" in r.json()["detail"]


# ---------- hostile JSON ----------
@pytest.mark.parametrize("body", [
    b"[" * 200_000 + b"]" * 200_000,  # nesting deep enough to blow the recursion limit
    b'[{"endTime": "2024-01-01 10:00", "artistName": "A", "trackName": "S", "msPlayed": NaN}]',
    b'[{"endTime": "2024-01-01 10:00", "artistName": "A", "trackName": "S", "msPlayed": Infinity}]',
    b'{"x": ' + b"1" * 5000 + b"}",  # an integer too long to convert
    b"\xff\xfe\x00\x00 not utf-8 at all \x80\x81",
    b'"just a string"', b"null", b"[]", b"[1, 2, 3]", b'{"playlists": "nope"}',
])
def test_hostile_json_is_skipped_cleanly(client, body):
    r = client.post("/api/upload", files=upload_files(body, BASIC_NAME))
    assert r.status_code == 400, r.text


@pytest.mark.parametrize("row,expect", [
    ({"msPlayed": "200000"}, "doesn't look like"),  # wrong type
    ({"msPlayed": True}, "doesn't look like"),
    ({"endTime": "2024-13-45 10:00"}, "doesn't look like"),
    ({"endTime": 1700000000}, "doesn't look like"),
    ({"endTime": "2024-01-01 10:00" + "x" * 100}, "doesn't look like"),
])
def test_wrong_field_types_are_a_clear_error(client, row, expect):
    base = {"endTime": "2024-01-01 10:00", "artistName": "A", "trackName": "S", "msPlayed": 200000}
    assert_rejected(client.post("/api/upload", files=upload_files([{**base, **row}])), expect)


def test_values_are_clamped_cleaned_and_filtered(client):
    rows = [
        {"endTime": "2024-01-01 10:00", "artistName": "A\x00\u202eB", "trackName": "T" * 5000, "msPlayed": 10**12},
        {"endTime": "2024-01-01 11:00", "artistName": "A", "trackName": "short play", "msPlayed": 4999},  # < 5 s
        {"endTime": "1999-12-31 23:59", "artistName": "A", "trackName": "too old", "msPlayed": 200000},
        {"endTime": "2099-01-01 00:00", "artistName": "A", "trackName": "the future", "msPlayed": 200000},
        {"endTime": "2024-01-02 10:00", "artistName": "", "trackName": "no artist", "msPlayed": 200000},
        {"endTime": "2024-01-03 10:00", "artistName": "A", "trackName": "", "msPlayed": 200000},  # a podcast
        {"endTime": "2024-01-04 10:00", "artistName": "A", "trackName": "negative", "msPlayed": -5},
    ]
    r = client.post("/api/upload", files=upload_files(rows))
    assert r.status_code == 200 and r.json()["plays_parsed"] == 2
    top = client.get("/api/stats/top").json()
    artists = {a["artist"] for a in top["artists"]}
    assert artists == {"AB", "Unknown"}
    assert max(len(t["track"]) for t in top["tracks"]) == 300
    minutes = client.get("/api/stats/overview").json()["minutes"]
    assert minutes <= 24 * 60 + 5  # one play is clamped to a day


def test_extended_history_sets_exact_skips(client):
    r = client.post("/api/upload", files=upload_files(extended_rows(30, skip_every=3), "Streaming_History_Audio_0.json"))
    assert r.status_code == 200 and r.json()["extended"]
    assert client.get("/api/me").json()["extended"]


# ---------- property-based fuzzing ----------
JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers(min_value=-10**20, max_value=10**20) | st.floats(allow_nan=False)
    | st.text(max_size=40),
    lambda inner: st.lists(inner, max_size=6) | st.dictionaries(st.text(max_size=12), inner, max_size=6),
    max_leaves=40)
ROW_KEYS = ["endTime", "artistName", "trackName", "msPlayed", "ts", "master_metadata_track_name",
            "master_metadata_album_artist_name", "ms_played", "skipped", "reason_end", "spotify_track_uri"]
ROWS = st.lists(st.dictionaries(st.sampled_from(ROW_KEYS), JSON_VALUES, max_size=8), min_size=1, max_size=20)


def check_parsed(plays, playlist_tracks):
    for p in plays:
        assert isinstance(p["played_at"], datetime) and datetime(2000, 1, 1) <= p["played_at"]
        assert 0 < len(p["track"]) <= 300 and 0 < len(p["artist"]) <= 300 and len(p["album"]) <= 300
        assert export_parser.MIN_MS <= p["ms_played"] <= export_parser.MAX_MS
        assert p["uri"] is None or len(p["uri"]) == 36
    for t in playlist_tracks:
        assert 0 < len(t["track"]) <= 300 and 0 < len(t["playlist"]) <= 300


@given(ROWS, st.sampled_from([BASIC_NAME, "Streaming_History_Audio_0.json", "Playlist1.json", "other.json"]))
@hsettings(max_examples=600, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def test_parser_fuzz_structured(rows, name):
    try:
        plays, playlist_tracks, _ = export_parser.parse_export([(name, json.dumps(rows).encode())])
    except export_parser.ExportError:
        return
    check_parsed(plays, playlist_tracks)


@given(JSON_VALUES)
@hsettings(max_examples=400, deadline=None)
def test_parser_fuzz_playlists(value):
    try:
        _, playlist_tracks, _ = export_parser.parse_export([("Playlist1.json", json.dumps({"playlists": value}).encode())])
    except export_parser.ExportError:
        return
    check_parsed([], playlist_tracks)


@given(st.binary(max_size=4096), st.sampled_from(["x.json", "x.zip", "x.txt", ""]))
@hsettings(max_examples=600, deadline=None)
def test_parser_fuzz_bytes(blob, name):
    try:
        export_parser.parse_export([(name, blob)])
    except export_parser.ExportError:
        pass


@given(st.binary(min_size=30, max_size=2048), st.integers(min_value=0, max_value=2047), st.integers(0, 255))
@hsettings(max_examples=400, deadline=None)
def test_parser_fuzz_corrupted_zips(_noise, position, byte):
    """Flip one byte anywhere in a valid archive: the parser must fail cleanly or parse plausible data."""
    data = bytearray(zip_bytes({BASIC_NAME: GOOD, "Playlist1.json": json.dumps({"playlists": []})}))
    data[position % len(data)] = byte
    try:
        plays, playlist_tracks, _ = export_parser.parse_export([("x.zip", bytes(data))])
    except export_parser.ExportError:
        return
    check_parsed(plays, playlist_tracks)


@given(st.binary(max_size=2048), st.text(max_size=60))
@hsettings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_upload_endpoint_fuzz(client, blob, filename):
    """Random files with random names over HTTP: always a clean 200 or 400, never a 500."""
    import ratelimit
    ratelimit.limiter.reset()
    r = client.post("/api/upload", files=[("files", (filename or "f", blob, "application/octet-stream"))])
    assert r.status_code in (200, 400), (r.status_code, r.text[:200])


def test_reuploading_reports_zero_new_plays(client):
    rows = basic_rows(5)
    first = client.post("/api/upload", files=upload_files(rows))
    assert first.status_code == 200 and first.json()["plays_added"] == 5
    second = client.post("/api/upload", files=upload_files(rows))
    assert second.json()["plays_parsed"] == 5 and second.json()["plays_added"] == 0
    more = client.post("/api/upload", files=upload_files(basic_rows(8)))
    assert more.json()["plays_parsed"] == 8 and more.json()["plays_added"] == 3
