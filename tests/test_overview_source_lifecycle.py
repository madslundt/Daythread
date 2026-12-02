import json
from datetime import timedelta
from uuid import uuid4

import pytest
from recording_transcription_helpers import make_ready_variant, pinned_settings
from test_day_overview import URL, OverviewInference
from test_recaps import AT, insert
from test_recaps import client as client

from omi_local.store import Store


@pytest.mark.parametrize("remove", ["delete", "expire", "correct"])
@pytest.mark.parametrize("app_recording", ["sqlite", "postgres"], indirect=True)
def test_selected_transcript_overviews_follow_member_lifecycle(app_recording, remove):
    client, store, rid, ids, _, _ = app_recording
    memory = client.app.state.memory
    memory.inference = OverviewInference()
    pinned_settings(memory)
    _, version = make_ready_variant(store, memory, rid, ids, "Review the launch plan on Tuesday.")
    client.put(f"/v1/recordings/{rid}/transcript-selection",
               json={"expected_version": 0, "result_version": version}).raise_for_status()
    day, week = "/v1/recaps/2026-10-20/overview", "/v1/weekly-reviews/2026-10-19/overview"
    outputs = []
    for path in (day, week):
        response = client.post(path)
        response.raise_for_status()
        saved = response.json()
        assert saved["summary"] and not saved["can_generate"]
        calls = len(memory.inference.calls)
        assert client.get(path).json() == client.post(path).json() == saved
        assert len(memory.inference.calls) == calls
        output = saved["output_id"]
        assert store.evidence(output)["changed_source_ids"] == []
        assert store.summary_translation_source(output)["id"] == output
        outputs.append(output)

    # The previous day-overview format retained only the synthetic recording ID.
    with store.connect() as db:
        db.execute("UPDATE day_overviews SET sources=?", (json.dumps([{"id": rid}]),))
    if memory.settings.database_url:
        Store(store.root, database_url=memory.settings.database_url.get_secret_value(),
              database_schema=memory.settings.database_schema)
    else:
        Store(store.root)
    assert client.get(day).json()["output_id"] == outputs[0]
    with store.connect() as db:
        assert json.loads(db.execute("SELECT sources FROM day_overviews").fetchone()[0])[0][
            "source_ids"
        ] == ids

    if remove == "delete":
        assert store.delete_audio(ids[0])
    elif remove == "correct":
        assert store.correct_transcript(ids[0], "Corrected launch plan")
    else:
        store.apply_retention(0, 1, now=AT + timedelta(days=9))
    with store.connect() as db:
        for table in ("day_overviews", "week_overviews", "diary"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert not db.execute("SELECT 1 FROM summary_outputs WHERE id IN (?,?)", outputs).fetchone()
        if remove != "correct":
            assert not db.execute("SELECT 1 FROM diary_versions").fetchone()


def test_empty_day_after_timezone_change_and_audio_expiry(client):
    memory = client.app.state.memory
    memory.inference = OverviewInference()
    key = insert(client, AT.replace(hour=0, minute=15), kind="manual_upload")
    saved = client.post(URL).json()
    assert saved["summary"]
    memory.store.apply_retention(1, 0, AT + timedelta(days=3))
    current = client.get(URL.removesuffix("/overview")).json()
    source, = current["sources"]
    assert current["summary"] and not current["stale"]
    assert source["audio_available"] is False and source["audio_availability"] == "expired"
    assert client.get(f"/v1/audio/{key}").status_code == 404
    client.patch("/v1/settings", json={"timezone": "America/New_York"}).raise_for_status()
    for request in (client.get, client.post):
        current = request(URL).json()
        assert current["summary"] is None and not current["can_generate"]
    assert not client.get(URL.removesuffix("/overview")).json()["sources"]


def test_large_invalidation_preserves_unrelated_diaries(tmp_path):
    store = Store(tmp_path)
    affected = [str(uuid4()) for _ in range(16_384)]
    with store.connect() as db:
        for day, key in (("2026-10-20", affected[-1]), ("2026-10-21", "unrelated")):
            data = json.dumps({"sources": [{"id": "recording", "source_ids": [key]}]})
            db.execute("INSERT INTO diary VALUES(?,?,?,?)", (day, "", data, ""))
            db.execute("INSERT INTO diary_versions VALUES(?,?,?,?,?)", (day, day, "", data, ""))
        store._invalidate_diaries_for_sources(db, affected, purge_history=True)
        for table in ("diary", "diary_versions"):
            assert [r["day"] for r in db.execute(f"SELECT day FROM {table}")] == ["2026-10-21"]
