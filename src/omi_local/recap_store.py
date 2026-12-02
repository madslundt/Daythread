"""Persistent conversation preparation with source-aware invalidation."""

import json
import sqlite3
from collections.abc import Callable

from .day_overview import SCHEMA as DAY_OVERVIEW_SCHEMA
from .scoped_recap_cache import SCHEMA as SCOPED_RECAP_SCHEMA
from .source_matching import MANUAL_UPLOAD_SQL
from .vendor_imports import TRANSCRIPT_IMPORT_SQL
from .voice_activity import VERSION as ACTIVITY_VERSION
from .weekly_overview import SCHEMA as WEEK_OVERVIEW_SCHEMA

SCHEMA = """
CREATE TABLE IF NOT EXISTS recap_activity (
 source_id TEXT PRIMARY KEY, digest TEXT NOT NULL, activity TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recap_summaries (
 fingerprint TEXT PRIMARY KEY, content TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS recap_source_delete AFTER DELETE ON audio BEGIN
 DELETE FROM recap_activity WHERE source_id=OLD.id;
 DELETE FROM recap_summaries;
END;
CREATE TRIGGER IF NOT EXISTS recap_source_correct AFTER UPDATE OF text ON audio
WHEN OLD.text IS NOT NULL AND OLD.text IS NOT NEW.text BEGIN
 DELETE FROM recap_summaries;
END;
"""
SCHEMA += SCOPED_RECAP_SCHEMA
SCHEMA += DAY_OVERVIEW_SCHEMA
SCHEMA += WEEK_OVERVIEW_SCHEMA


class RecapStore:
    def recap_snapshot(self, db: sqlite3.Connection | None = None) -> dict:
        if db is None:
            with self.connect() as db:
                db.execute("BEGIN")
                return self.recap_snapshot(db)
        return self._timeline_metadata(db) | {
            "rows": self._recap_rows(db),
            "capture_states": [dict(row) for row in db.execute(
                "SELECT * FROM capture_states ORDER BY occurred_at,event_id"
            )],
            "phones": [dict(row) for row in db.execute("SELECT * FROM phone_observations")],
            "source_matches": [dict(row) for row in db.execute("SELECT * FROM source_matches")],
            "upload_parts": [dict(row) for row in db.execute("SELECT * FROM upload_parts")],
        }

    @staticmethod
    def _timeline_metadata(db):
        return {
            "events": [dict(row) for row in db.execute("SELECT * FROM events")],
            "gaps": [dict(row) for row in db.execute("SELECT * FROM capture_gaps")],
            "meeting_uploads": [json.loads(row["plan"]) for row in db.execute(
                "SELECT plan FROM recording_uploads "
                "WHERE json_extract(plan,'$.treat_as_meeting')=1"
            )],
        }

    @staticmethod
    def _recap_rows(db, where="", parameters=()):
        return [dict(row) for row in db.execute(
            "SELECT a.id,a.device_id,a.started_at,a.ended_at,a.state,a.source_kind,"
            "a.source_id,a.source_version,a.transcript_version,a.digest,a.path,a.audio_available,"
            "a.source_metadata,"
            "length(trim(coalesce(a.text,'')))>0 AS text,"
            "json_object('voice_activity',json_extract(a.transcription_details,"
            "'$.voice_activity')) AS transcription_details,v.activity AS recap_activity "
            "FROM audio a "
            "LEFT JOIN recap_activity v ON v.source_id=a.id AND v.digest=a.digest "
            + where + " ORDER BY a.started_at,a.id", parameters
        )]

    def timeline_snapshot(self) -> dict:
        from .conversation_state import meeting_devices

        with self.connect() as db:
            db.execute("BEGIN")
            snapshot = self._timeline_metadata(db)
            devices = sorted(device for device in meeting_devices(snapshot["events"]) if device)
            parts = [part["id"] for plan in snapshot["meeting_uploads"] for part in plan["parts"]]
            clauses, parameters = [], []
            for column, values in (("a.device_id", devices), ("a.id", parts)):
                if values:
                    clauses.append(f"{column} IN (SELECT value FROM json_each(?))")
                    parameters.append(json.dumps(values))
            snapshot["rows"] = self._recap_rows(
                db, "WHERE " + " OR ".join(clauses), parameters,
            ) if clauses else []
            return snapshot

    def pending_recap_activity(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT a.id,a.digest FROM audio a LEFT JOIN recap_activity v "
                "ON v.source_id=a.id AND v.digest=a.digest "
                "WHERE a.state='done' AND a.audio_available=1 "
                f"AND NOT {MANUAL_UPLOAD_SQL} AND NOT {TRANSCRIPT_IMPORT_SQL} "
                "AND coalesce(CASE WHEN nullif(v.activity,'') IS NOT NULL "
                "THEN json_extract(v.activity,'$.version') "
                "ELSE json_extract(a.transcription_details,'$.voice_activity.version') "
                "END,'')<>? ORDER BY a.started_at,a.id", (ACTIVITY_VERSION,),
            )]

    def save_recap_activity(self, source_id: str, digest: str, activity: dict) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO recap_activity SELECT id,digest,? FROM audio "
                "WHERE id=? AND digest=?",
                (json.dumps(activity), source_id, digest),
            )

    def recap_summary(self, fingerprint: str) -> str | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT content FROM recap_summaries WHERE fingerprint=?", (fingerprint,)
            ).fetchone()
        return row["content"] if row else None

    def save_recap_summary(
        self, fingerprint: str, content: str, sources: list[dict],
        guard: Callable[[sqlite3.Connection], None],
    ) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            guard(db)
            self.verify_sources(db, sources)
            db.execute("INSERT OR REPLACE INTO recap_summaries VALUES (?,?)",
                       (fingerprint, content))
