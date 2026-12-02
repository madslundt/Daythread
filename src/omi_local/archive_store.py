"""Archive projections, revisions and persistent application state."""

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .chat_context_store import context_metadata
from .chat_jobs import ensure_chat_available
from .completeness import audio_availability
from .conversation_tags import decorate_tags, tag_filter
from .decision_export import diary_markdown, export_days
from .domain import ChatScopeConflict, EvidenceChanged, stamp, utc_now
from .location_zones import zone_filter
from .recording_locations import decorate_locations
from .source_matching import MANUAL_UPLOAD_SQL
from .weekly_models import markdown as weekly_markdown

logger = logging.getLogger(__name__)

EXTENDED_SCHEMA = """
CREATE TABLE IF NOT EXISTS audio_deletions (
 audio_id TEXT PRIMARY KEY, attempted_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS runtime_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transcript_revisions (
 id TEXT PRIMARY KEY, audio_id TEXT NOT NULL, previous_text TEXT, text TEXT NOT NULL,
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS diary_versions (
 id TEXT PRIMARY KEY, day TEXT NOT NULL, fingerprint TEXT NOT NULL,
 content TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_sessions (
 id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 day TEXT, meeting_id TEXT, start_day TEXT, end_day TEXT, recording_id TEXT
);
CREATE TABLE IF NOT EXISTS chat_messages (
 id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
 content TEXT NOT NULL, sources TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_session_messages ON chat_messages(session_id, created_at);
CREATE TABLE IF NOT EXISTS capture_gaps (
 gap_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, started_at TEXT NOT NULL,
 ended_at TEXT NOT NULL, reason TEXT NOT NULL
);
"""


class ArchiveStore:
    """SQLite helpers mixed into Store; paths remain controlled by the archive."""

    def verify_sources(
        self, db: sqlite3.Connection, sources: list[dict], *, references_only: bool = False,
    ) -> None:
        for source in sources:
            if source.get("reference_type") == "recording_transcription":
                text = self.recording_reference_text(db, source)
                if not references_only and source.get("text") != text:
                    raise EvidenceChanged(
                        "Selected recording transcript changed; retry the request"
                    )
                continue
            current = db.execute(
                "SELECT text,transcript_version,source_version FROM audio WHERE id=?",
                (source["id"],),
            ).fetchone()
            if (
                not current
                or (source.get("text") is not None and current["text"] != source["text"])
                or (
                    source.get("source_version") is not None
                    and current["source_version"] != source["source_version"]
                )
                or (
                    source.get("transcript_version") is not None
                    and (
                        not current or current["transcript_version"] != source["transcript_version"]
                    )
                )
            ):
                raise EvidenceChanged("Recorded evidence changed; retry the request")

    def recording_reference_text(
        self, db: sqlite3.Connection, source: dict,
    ) -> str:
        """Resolve the exact selected result and its original member revisions."""
        from fastapi import HTTPException

        from .merged_recordings import load_recording
        from .recording_transcription_store import source_fingerprint

        recording_id = source.get("recording_id")
        try:
            recording = load_recording(self, recording_id, db)
        except HTTPException as exc:
            raise EvidenceChanged(
                "Recording transcript evidence expired; retry the request"
            ) from exc
        member_ids = [row["id"] for row in recording.rows]
        if (
            source.get("id") != recording_id
            or source.get("source_ids") != member_ids
        ):
            raise EvidenceChanged("Recording transcript membership changed; retry the request")
        fingerprint = source_fingerprint(recording)
        selection = db.execute(
            "SELECT * FROM recording_transcription_selections WHERE recording_id=?",
            (recording_id,),
        ).fetchone()
        variant = db.execute(
            "SELECT transcript FROM recording_transcription_jobs WHERE recording_id=? "
            "AND result_version=? AND input_fingerprint=? AND pipeline_fingerprint=? "
            "AND state='ready'",
            (recording_id, source.get("result_version"), source.get("input_fingerprint"),
             source.get("pipeline_fingerprint")),
        ).fetchone()
        if (
            not recording.complete
            or not selection
            or selection["selection_version"] != source.get("selection_version")
            or selection["result_version"] != source.get("result_version")
            or selection["input_fingerprint"] != fingerprint
            or source.get("input_fingerprint") != fingerprint
            or selection["pipeline_fingerprint"] != source.get("pipeline_fingerprint")
            or not variant
            or variant["transcript"] is None
        ):
            raise EvidenceChanged("Selected recording transcript changed; retry the request")
        return variant["transcript"]

    def runtime_settings(self) -> dict:
        with self.connect() as db:
            return {
                row["key"]: json.loads(row["value"])
                for row in db.execute("SELECT * FROM runtime_settings")
            }

    def append_gap(self, gap: dict) -> dict:
        gap = {"cause": "unknown", **gap}
        values = tuple(
            gap[key] for key in ("gap_id", "device_id", "started_at", "ended_at", "reason", "cause")
        )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM capture_gaps WHERE gap_id=?", (values[0],)).fetchone()
            if old and tuple(old) != values:
                raise ValueError("Gap ID already exists with different metadata")
            db.execute("INSERT OR IGNORE INTO capture_gaps VALUES(?,?,?,?,?,?)", values)
        return gap

    def capture_gaps(
        self, start: datetime | None = None, end: datetime | None = None
    ) -> list[dict]:
        scope = " WHERE started_at<? AND ended_at>?" if start and end else ""
        args = (stamp(end), stamp(start)) if start and end else ()
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM capture_gaps" + scope + " ORDER BY started_at DESC LIMIT 1000",
                    args,
                )
            ]

    def save_settings(self, changes: dict) -> None:
        with self.connect() as db:
            db.executemany(
                "INSERT OR REPLACE INTO runtime_settings VALUES(?,?)",
                [(key, json.dumps(value)) for key, value in changes.items()],
            )

    def transcripts(
        self, start: datetime | None, end: datetime | None, query: str, limit: int, offset: int,
        *, deduplicate: bool = False, zone_id: str | None = None, tag_id: str | None = None,
    ) -> tuple[list[dict], int]:
        filters, args = ["1=1"], []
        if start and end:
            filters.extend(["started_at<?", "ended_at>?"])
            args.extend([stamp(end), stamp(start)])
        if query:
            # Parameters and LIKE escaping make quotes/wildcards ordinary user text.
            filters.append("text LIKE ? ESCAPE '\\'")
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args.append(f"%{escaped}%")
        with self.connect() as db:
            db.execute("BEGIN")
            zone_sql, zone_args = zone_filter(db, zone_id)
            filters.append(zone_sql)
            args.extend(zone_args)
            tag_sql, tag_args = tag_filter(db, tag_id)
            filters.append(tag_sql)
            args.extend(tag_args)
            where = " AND ".join(filters)
            if deduplicate:
                # Group before counting/paging so duplicates cannot leak onto later pages.
                # Keep the earliest supplied capture time as the stable display row.
                projection = (
                    "WITH scoped AS (SELECT *,CASE WHEN " + MANUAL_UPLOAD_SQL +
                    " THEN 'audio:' || digest || ':' || "
                    "coalesce(json_extract(source_metadata,'$.part_index'),0) "
                    "ELSE 'source:' || id END AS upload_key "
                    f"FROM audio WHERE {where}), ranked AS (SELECT *,"
                    "row_number() OVER (PARTITION BY upload_key ORDER BY started_at,id) "
                    "AS upload_rank FROM scoped) "
                )
                total = db.execute(
                    projection + "SELECT count(*) FROM ranked WHERE upload_rank=1", args,
                ).fetchone()[0]
                rows = [dict(row) for row in db.execute(
                    projection + "SELECT * FROM ranked WHERE upload_rank=1 "
                    "ORDER BY started_at DESC,id LIMIT ? OFFSET ?", (*args, limit, offset),
                )]
                if rows:
                    placeholders = ",".join("?" for _ in rows)
                    alternatives = {}
                    for row in db.execute(
                        projection + "SELECT * FROM ranked WHERE upload_rank>1 "
                        f"AND upload_key IN ({placeholders}) ORDER BY started_at,id",
                        (*args, *(row["upload_key"] for row in rows)),
                    ):
                        alternatives.setdefault(row["upload_key"], []).append(dict(row))
                    for row in rows:
                        row["alternate_sources"] = alternatives.get(row["upload_key"], [])
                return decorate_locations(db, decorate_tags(db, rows)), total
            total = db.execute(f"SELECT count(*) FROM audio WHERE {where}", args).fetchone()[0]
            rows = db.execute(
                f"SELECT * FROM audio WHERE {where} ORDER BY started_at DESC,id LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
            return decorate_locations(db, decorate_tags(db, [dict(row) for row in rows])), total

    def correct_transcript(self, audio_id: str, text: str) -> dict | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM audio WHERE id=?", (audio_id,)).fetchone()
            if not old:
                return None
            db.execute(
                "INSERT INTO transcript_revisions VALUES(?,?,?,?,?)",
                (str(uuid4()), audio_id, old["text"], text, stamp(utc_now())),
            )
            db.execute(
                "UPDATE audio SET text=?,state='done',segments='[]',transcription_details='{}',"
                "error=NULL,error_code=NULL,"
                "transcription_outcome='corrected',source_version=lower(hex(randomblob(16))) "
                "WHERE id=?",
                (text, audio_id),
            )
            db.execute("DELETE FROM transcript_search WHERE id=?", (audio_id,))
            db.execute("INSERT INTO transcript_search VALUES(?,?)", (audio_id, text))
            self.refresh_source_matches(db, audio_id)
            row = dict(db.execute("SELECT * FROM audio WHERE id=?", (audio_id,)).fetchone())
            self.invalidate_decision_sources(db, [audio_id], purge=False)
            self._invalidate_diaries_for_sources(db, [audio_id])
        self._prune_files()
        return row

    def transcript_revisions(self, audio_id: str) -> list[dict]:
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM transcript_revisions WHERE audio_id=? ORDER BY created_at",
                    (audio_id,),
                )
            ]

    def _invalidate_diaries(self, db: sqlite3.Connection, purge_history: bool = False) -> None:
        db.execute("DELETE FROM diary")
        if purge_history:
            db.execute("DELETE FROM diary_versions")

    def _invalidate_diaries_for_sources(
        self, db: sqlite3.Connection, source_ids: Sequence[str], *, purge_history: bool = False,
    ) -> None:
        """Invalidate only daily recaps that depended on changed transcript sources."""
        if not source_ids:
            return
        changed = json.dumps(list(dict.fromkeys(source_ids)))
        for table in ("diary", "diary_versions"):
            if table == "diary_versions" and not purge_history:
                continue
            db.execute(
                "WITH changed AS (SELECT value FROM json_each(?)) "
                f"DELETE FROM {table} WHERE (json_extract(content,'$.summary') IS NOT NULL AND "
                "NOT EXISTS (SELECT 1 FROM json_each(json_extract(content,'$.sources')))) "
                "OR EXISTS ("
                "SELECT 1 FROM json_each(json_extract(content,'$.sources')) AS source "
                "WHERE json_extract(source.value,'$.id') IN (SELECT value FROM changed) "
                "OR EXISTS (SELECT 1 FROM json_each(json_extract(source.value,'$.source_ids')) "
                "AS member WHERE member.value IN (SELECT value FROM changed)))",
                (changed,),
            )

    def _prune_files(self, audio_paths: Sequence[str] = ()) -> None:
        # Commit logical removal first. A separate writer transaction excludes backup
        # pinning and ingestion while rechecking references before physical cleanup.
        # Rollbacks preserve files; a retry that recreated an ID preserves its new file.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for path in audio_paths:
                db.execute("INSERT OR IGNORE INTO audio_deletions(audio_id) VALUES(?)",
                           (Path(path).stem,))
            for row in db.execute(
                "SELECT audio_id FROM audio_deletions ORDER BY attempted_at,audio_id LIMIT 64"
            ).fetchall():
                audio_id = row["audio_id"]
                # Keep this check and object deletion under the same archive write lock
                # as ingestion. A replay may have recreated this ID since logical removal.
                if not db.execute(
                    "SELECT 1 FROM audio WHERE id=? AND audio_available=1", (audio_id,)
                ).fetchone():
                    try:
                        self.audio_storage.delete(audio_id)
                    except Exception as exc:
                        logger.warning("Recording deletion will retry (%s)", type(exc).__name__)
                        db.execute("UPDATE audio_deletions SET attempted_at=? WHERE audio_id=?",
                                   (stamp(utc_now()), audio_id))
                        # A shared storage outage must not incur a timeout for
                        # every queued recording. Rotate failures behind untried
                        # objects so one denied object cannot starve other deletes.
                        break
                db.execute("DELETE FROM audio_deletions WHERE audio_id=?", (audio_id,))
            # Restored backup projections must obey the same purge as the SQLite records.
            for path in (self.root / "weekly").glob("*.md"):
                if not db.execute(
                    "SELECT 1 FROM weekly_versions WHERE id=?", (path.stem,)
                ).fetchone():
                    path.unlink(missing_ok=True)
            for path in self.diary_dir.glob("*.md"):
                if not db.execute("SELECT 1 FROM diary WHERE day=?", (path.stem,)).fetchone():
                    path.unlink(missing_ok=True)

    def invalidate_diaries(self, purge_history: bool = False) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._invalidate_diaries(db, purge_history)
        self._prune_files()

    def diaries(self) -> list[dict]:
        with self.connect() as db:
            return [
                json.loads(row["content"])
                for row in db.execute("SELECT content FROM diary ORDER BY day DESC")
            ]

    def diary_versions(self, day: str) -> list[dict]:
        with self.connect() as db:
            return [
                dict(row) | {"content": json.loads(row["content"])}
                for row in db.execute(
                    "SELECT * FROM diary_versions WHERE day=? ORDER BY created_at DESC", (day,)
                )
            ]

    def ensure_session(
        self,
        session_id: str | None,
        title: str,
        day: str | None = None,
        meeting_id: str | None = None,
        scope_supplied: bool = False,
        start_day: str | None = None,
        end_day: str | None = None,
        recording_id: str | None = None,
    ) -> dict:
        key, now = session_id or str(uuid4()), stamp(utc_now())
        with self.connect() as db:
            old = db.execute("SELECT * FROM chat_sessions WHERE id=?", (key,)).fetchone()
            if old:
                fields = ("day", "meeting_id", "start_day", "end_day", "recording_id")
                saved_scope = tuple(old[field] for field in fields)
                requested_scope = (day, meeting_id, start_day, end_day, recording_id)
                if scope_supplied and saved_scope != requested_scope:
                    raise ChatScopeConflict("Start a new chat to choose a different scope")
                return dict(old)
            if session_id:
                raise KeyError("Chat session not found")
            db.execute(
                "INSERT INTO chat_sessions "
                "(id,title,created_at,updated_at,day,meeting_id,start_day,end_day,recording_id) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (key, title[:120], now, now, day, meeting_id, start_day, end_day, recording_id),
            )
        return {
            "id": key,
            "title": title[:120],
            "created_at": now,
            "updated_at": now,
            "day": day,
            "meeting_id": meeting_id,
            "start_day": start_day,
            "end_day": end_day,
            "recording_id": recording_id,
        }

    def chat_sessions(self) -> list[dict]:
        with self.connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM chat_sessions ORDER BY updated_at DESC LIMIT 100"
                )
            ]

    def chat_session(self, key: str, message_limit: int | None = None) -> dict | None:
        if message_limit is not None and message_limit < 1:
            raise ValueError("Message limit must be positive")
        with self.connect() as db:
            row = db.execute("SELECT * FROM chat_sessions WHERE id=?", (key,)).fetchone()
            if not row:
                return None
            query = "SELECT * FROM chat_messages WHERE session_id=? ORDER BY created_at,id"
            args = (key,)
            if message_limit is not None:
                query = (
                    "SELECT * FROM (SELECT * FROM chat_messages WHERE session_id=? "
                    "ORDER BY created_at DESC,id DESC LIMIT ?) ORDER BY created_at,id"
                )
                args = (key, message_limit)
            messages = [dict(message) for message in db.execute(query, args)]
            # Preserve historical text, while playback reflects the current archive.
            current_sources = {}
            for message in messages:
                projected = []
                for source in json.loads(message["sources"]):
                    source_id = source["id"]
                    if source_id not in current_sources:
                        current = db.execute(
                            "SELECT * FROM audio WHERE id=?", (source_id,)
                        ).fetchone()
                        current_sources[source_id] = dict(current) if current else None
                    current = current_sources[source_id]
                    projected.append(
                        source
                        | {
                            "audio_available": bool(current and current["audio_available"]),
                            "audio_availability": audio_availability(current)
                            if current
                            else "missing",
                        }
                    )
                message["sources"] = projected
        return dict(row) | {
            "context": context_metadata(self, key),
            "messages": [
                message
                | {
                    "sources": message["sources"],
                    "evidence": self.evidence(message["id"]),
                    "retrieval_details": json.loads(message["retrieval_details"] or "null"),
                    "stale": self.sources_stale(message["sources"]),
                }
                for message in messages
            ]
        }

    def sources_stale(self, sources: list[dict]) -> bool:
        try:
            with self.connect() as db:
                self.verify_sources(db, sources)
        except EvidenceChanged:
            return True
        return False

    def save_exchange(
        self,
        session_id: str,
        question: str,
        answer: str,
        sources: list[dict],
        retrieval_details: dict | None = None,
        evidence: dict | None = None,
        output_id: str | None = None,
    ) -> dict:
        now = stamp(utc_now())
        ids = {"user": str(uuid4()), "assistant": output_id or str(uuid4())}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT id FROM chat_sessions WHERE id=?", (session_id,)).fetchone():
                raise EvidenceChanged("Chat was removed while the answer was generated")
            ensure_chat_available(db, session_id)
            self.verify_sources(db, sources)
            for role, content, message_sources in (
                ("user", question, []),
                ("assistant", answer, sources),
            ):
                db.execute(
                    "INSERT INTO chat_messages "
                    "(id,session_id,role,content,sources,created_at,retrieval_details) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        ids[role],
                        session_id,
                        role,
                        content,
                        json.dumps(message_sources),
                        stamp(utc_now()),
                        json.dumps(retrieval_details) if role == "assistant" else None,
                    ),
                )
            db.execute("UPDATE chat_sessions SET updated_at=? WHERE id=?", (now, session_id))
            if evidence:
                self._save_evidence(db, ids["assistant"], evidence, sources)
        return {"user_message_id": ids["user"], "message_id": ids["assistant"]}

    def delete_audio(self, key: str) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM audio WHERE id=?", (key,)).fetchone()
            if not row:
                return False
            self.invalidate_decision_sources(db, [key], purge=True)
            recording_id = json.loads(row["source_metadata"] or "{}").get("recording_id")
            self.delete_recording_transcriptions(db, recording_id)
            db.execute("INSERT OR IGNORE INTO audio_deletions(audio_id) VALUES(?)", (key,))
            db.execute("DELETE FROM audio WHERE id=?", (key,))
            db.execute("DELETE FROM transcript_search WHERE id=?", (key,))
            db.execute("DELETE FROM transcript_revisions WHERE audio_id=?", (key,))
            # Answers may repeat this recording's content; derived conversation is removed too.
            db.execute("DELETE FROM chat_messages")
            db.execute("DELETE FROM chat_sessions")
            self._invalidate_diaries_for_sources(db, [key], purge_history=True)
            self.purge_diagnostics(db)
        self._prune_files([row["path"]])
        return True

    def apply_retention(
        self, audio_days: int, transcript_days: int, now: datetime | None = None
    ) -> dict:
        now = now or utc_now()
        removed_audio, removed_transcripts = [], []
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if audio_days:
                rows = db.execute(
                    "SELECT * FROM audio WHERE ended_at<? AND audio_available=1",
                    (stamp(now - timedelta(days=audio_days)),),
                ).fetchall()
                for row in rows:
                    db.execute("INSERT OR IGNORE INTO audio_deletions(audio_id) VALUES(?)",
                               (row["id"],))
                    db.execute(
                        "UPDATE audio SET audio_available=0, "
                        "state=CASE WHEN state IN ('queued','transcribing','blocked') "
                        "THEN 'expired' ELSE state END WHERE id=?",
                        (row["id"],),
                    )
                    removed_audio.append(row["path"])
            if transcript_days:
                cutoff = stamp(now - timedelta(days=transcript_days))
                rows = db.execute(
                    "SELECT id,source_metadata FROM audio WHERE ended_at<? "
                    "AND (text IS NOT NULL OR state!='expired' "
                    "OR json_type(source_metadata,'$.location') IS NOT NULL)",
                    (cutoff,),
                ).fetchall()
                db.execute(
                    "UPDATE audio SET source_metadata=json_remove(source_metadata,'$.location') "
                    "WHERE ended_at<? AND json_type(source_metadata,'$.location') IS NOT NULL",
                    (cutoff,),
                )
                removed_transcripts = [row["id"] for row in rows]
                self.invalidate_decision_sources(db, removed_transcripts, purge=True)
                for row in rows:
                    recording_id = json.loads(row["source_metadata"] or "{}").get("recording_id")
                    self.delete_recording_transcriptions(db, recording_id)
                for key in removed_transcripts:
                    db.execute(
                        "UPDATE audio SET text=NULL,segments='[]',transcription_details='{}',"
                        "state='expired',"
                        "source_version=lower(hex(randomblob(16))) WHERE id=?",
                        (key,),
                    )
                    db.execute("DELETE FROM transcript_search WHERE id=?", (key,))
                    db.execute("DELETE FROM transcript_revisions WHERE audio_id=?", (key,))
                if removed_transcripts:
                    db.execute("DELETE FROM chat_messages")
                    db.execute("DELETE FROM chat_sessions")
            if removed_transcripts:
                self.purge_diagnostics(db)
                self._invalidate_diaries_for_sources(
                    db, removed_transcripts, purge_history=True,
                )
        # Also retry removals whose object store was unavailable on an earlier pass.
        self._prune_files(removed_audio)
        return {
            "audio_files_removed": len(removed_audio),
            "transcripts_removed": len(removed_transcripts),
        }

    def export_archive(self) -> Path:
        """Create a recoverable SQLite snapshot plus audio and Markdown in a local ZIP."""
        # Docker's system /tmp is a small tmpfs. Keep exports on the configured
        # archive volume, allowing local audio to be pinned with hard links.
        exports = self.root / ".exports"
        exports.mkdir(mode=0o700, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="omi-export-", dir=exports))
        try:
            snapshot = work / "omi.sqlite3"
            # Pin immutable recordings while writers are excluded. Compression can then run
            # without blocking new phone uploads, retention, or explicit deletion.
            with self.connect() as guard:
                guard.execute("BEGIN IMMEDIATE")
                with self.connect() as source, closing(sqlite3.connect(snapshot)) as target:
                    source.backup(target)
                    target.execute("PRAGMA journal_mode=DELETE")
                    # Device bindings belong to this running archive. A restored copy
                    # must not send old or future completions to its original phones.
                    target.execute("DELETE FROM notification_deliveries")
                    target.execute("DELETE FROM notification_devices")
                    # Pending deletes refer to objects in this deployment, none of
                    # which are included in the portable archive.
                    target.execute("DELETE FROM audio_deletions")
                    target.commit()
                    # Remove token bytes from freed SQLite pages as well as live rows.
                    target.execute("VACUUM")
                    for row in target.execute("SELECT id FROM audio WHERE audio_available=1"):
                        filename = f"{row[0]}.wav"
                        pinned = work / filename
                        if self.audio_storage.is_remote:
                            pinned.write_bytes(self.read_audio(row[0]))
                            continue
                        original = self.audio_dir / filename
                        try:
                            os.link(original, pinned)
                        except OSError:
                            # A configured archive may live on another filesystem from temp.
                            shutil.copyfile(original, pinned)
            output = work / "omi-backup.zip"
            with (
                closing(sqlite3.connect(snapshot)) as db,
                zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive,
            ):
                db.row_factory = sqlite3.Row
                archive.write(snapshot, "omi.sqlite3")
                for row in db.execute("SELECT id,digest,audio_available FROM audio"):
                    if not row["audio_available"]:
                        continue
                    data = (work / f"{row['id']}.wav").read_bytes()
                    if hashlib.sha256(data).hexdigest() != row["digest"]:
                        raise ValueError("Stored audio checksum mismatch; backup was not created")
                    archive.writestr(f"audio/{row['id']}.wav", data)
                    (work / f"{row['id']}.wav").unlink()
                # Render the snapshot's diary projection; live files may already be newer.
                for day, content in export_days(db):
                    archive.writestr(f"diary/{day}.md", diary_markdown(db, day, content))
                for row in db.execute("SELECT id,content FROM weekly_versions"):
                    archive.writestr(
                        f"weekly/{row['id']}.md",
                        weekly_markdown(json.loads(row["content"]), stale=True),
                    )
            snapshot.unlink()
            return output
        except BaseException:
            shutil.rmtree(work)
            raise
