"""Versioned evidence references shared by daily and weekly overviews."""

import json

from .domain import EvidenceChanged


def overview_dependencies(sources: list[dict]) -> list[dict]:
    dependencies = []
    for source in sources:
        fields = (
            ("id", "reference_type", "recording_id", "result_version", "input_fingerprint",
             "pipeline_fingerprint", "selection_version", "source_ids")
            if source.get("reference_type") == "recording_transcription"
            else ("id", "source_version", "transcript_version")
        )
        dependencies.append({key: source[key] for key in fields})
    return dependencies


def overview_source_triggers(table: str, prefix: str) -> str:
    purge = f"""
        DELETE FROM {table} WHERE EXISTS (
          SELECT 1 FROM json_each({table}.sources) AS source
          WHERE json_extract(source.value,'$.id')=OLD.id OR OLD.id IN (
            SELECT value FROM json_each(json_extract(source.value,'$.source_ids'))
          )
        );
    """
    return f"""
        DROP TRIGGER IF EXISTS {prefix}_source_delete;
        DROP TRIGGER IF EXISTS {prefix}_source_change;
        CREATE TRIGGER IF NOT EXISTS {prefix}_member_delete AFTER DELETE ON audio
        BEGIN {purge} END;
        CREATE TRIGGER IF NOT EXISTS {prefix}_member_change
        AFTER UPDATE OF text,state,source_version,transcript_version ON audio
        WHEN OLD.text IS NOT NEW.text OR OLD.state IS NOT NEW.state
          OR OLD.source_version IS NOT NEW.source_version
          OR OLD.transcript_version IS NOT NEW.transcript_version
        BEGIN {purge} END;
    """


def migrate_overview_dependencies(store, db) -> None:
    # Older daily overviews saved only the logical recording ID. Recover the exact
    # selected version from that output's provenance, never from a later selection.
    rows = db.execute(
        "SELECT d.day,d.sources,e.payload FROM day_overviews d LEFT JOIN output_evidence e "
        "ON e.id=json_extract(d.content,'$.output_id') WHERE EXISTS ("
        "SELECT 1 FROM json_each(d.sources) WHERE json_extract(value,'$.source_version') IS NULL "
        "AND json_extract(value,'$.reference_type') IS NULL)"
    ).fetchall()
    for row in rows:
        saved = json.loads(row["sources"])
        evidence = json.loads(row["payload"])["selected"] if row["payload"] else []
        if [item["id"] for item in saved] == [item["id"] for item in evidence]:
            try:
                deps = overview_dependencies(evidence)
                store.verify_sources(db, deps, references_only=True)
            except (KeyError, EvidenceChanged):
                pass
            else:
                db.execute("UPDATE day_overviews SET sources=? WHERE day=?",
                           (json.dumps(deps), row["day"]))
                continue
        db.execute("DELETE FROM day_overviews WHERE day=?", (row["day"],))
