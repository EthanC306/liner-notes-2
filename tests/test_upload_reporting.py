"""The upload response names malformed JSON while preserving valid files."""
import json

import pytest

from helpers import BASIC_NAME, basic_rows, zip_bytes

GOOD = json.dumps(basic_rows(3)).encode()
BAD = b'[{"synthetic":'


@pytest.mark.parametrize("zipped", [False, True])
def test_upload_reports_broken_json_without_losing_good_plays(client, zipped):
    if zipped:
        files = [("files", ("export.zip", zip_bytes({
            BASIC_NAME: GOOD, "folder/StreamingHistory_music_1.json": BAD,
        }), "application/zip"))]
    else:
        files = [("files", (BASIC_NAME, GOOD, "application/json")),
                 ("files", ("StreamingHistory_music_1.json", BAD, "application/json"))]
    r = client.post("/api/upload", files=files)
    assert r.status_code == 200, r.text
    assert r.json()["plays_added"] == r.json()["plays_parsed"] == 3
    assert r.json()["skipped_files"] == ["StreamingHistory_music_1.json"]


def test_upload_rejects_when_all_json_is_broken(client):
    files = [("files", (BASIC_NAME, BAD, "application/json")),
             ("files", ("StreamingHistory_music_1.json", BAD, "application/json"))]
    r = client.post("/api/upload", files=files)
    assert r.status_code == 400
    assert "No Spotify streaming history" in r.json()["detail"]


def test_upload_reports_only_a_bounded_sample_of_broken_files(client):
    damaged = {f"nested/broken_{i}.json": BAD for i in range(30)}
    archive = zip_bytes({BASIC_NAME: GOOD, **damaged})
    r = client.post("/api/upload", files=[("files", ("export.zip", archive, "application/zip"))])
    assert r.status_code == 200, r.text
    assert r.json()["plays_added"] == 3
    assert r.json()["skipped_files"] == [f"broken_{i}.json" for i in range(20)]
