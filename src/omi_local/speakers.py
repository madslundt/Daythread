"""Local diarization over complete conversations, with user-reviewed speaker names."""

import asyncio
import hashlib
import io
import json
import wave
from bisect import bisect_right
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .conversation_state import conversations, meeting_timeline
from .domain import stamp, utc_now
from .imported_meetings import contains_source
from .speaker_projection import (
    add_conversation_audio_times,
    attach_text,
    conversation_audio_parts,
    project_utterances,
)

if TYPE_CHECKING:
    from .service import Memory

Kind = Literal["source", "meeting"]
MAX_SECONDS = 8 * 3600


class DetectedTurn(BaseModel):
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)
    speaker: str = Field(min_length=1, max_length=200)


class Detection(BaseModel):
    model_config = ConfigDict(extra="ignore")
    model: str = Field(default="local", max_length=200)
    model_revision: str | None = Field(default=None, max_length=200)
    runtime: str | None = Field(default=None, max_length=200)
    runtime_version: str | None = Field(default=None, max_length=100)
    turns: list[DetectedTurn] = Field(max_length=100000)


def alphabet(index: int) -> str:
    result = ""
    while index >= 0:
        result = chr(65 + index % 26) + result
        index = index // 26 - 1
    return result


def fingerprint(scope: dict) -> str:
    return hashlib.sha256(json.dumps({
        "scope": scope["scope"], "bounds": scope["bounds"],
        "sources": [(r["id"], r["digest"], r["source_version"], r["transcript_version"],
                     r["state"]) for r in scope["rows"]],
    }, sort_keys=True).encode()).hexdigest()


def pcm_wav(pcm: bytes) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "PCM"))
        stream.writeframes(pcm)
    return output.getvalue()


def slice_pcm(row: dict, start: float, end: float, read_audio=None) -> bytes:
    if not row["audio_available"] or (not read_audio and not Path(row["path"]).is_file()):
        raise HTTPException(409, "Original audio is unavailable for this conversation")
    try:
        source = io.BytesIO(read_audio(row["id"])) if read_audio else row["path"]
        with wave.open(source, "rb") as stream:
            if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate()) != (
                1, 2, 16000,
            ):
                raise ValueError("Invalid audio format")
            first, last = round(start * 16000), round(end * 16000)
            stream.setpos(first)
            pcm = stream.readframes(last - first)
            if len(pcm) != (last - first) * 2:
                raise ValueError("Incomplete audio")
            return pcm
    except (OSError, ValueError, wave.Error, EOFError) as exc:
        raise HTTPException(409, "Original audio is missing or incomplete") from exc


class SpeakerSources:
    """Index source membership for scope lookups within one archive snapshot."""

    def __init__(self, snapshot, timeline, now, groups=None):
        self.snapshot = snapshot
        self.timeline = timeline
        self.now = now
        self.groups = groups

    @cached_property
    def by_id(self):
        return {row["id"]: row for row in self.snapshot["rows"]}

    @cached_property
    def file_by_source(self):
        # A filename can be reused. Only contiguous chunks belong to the same upload.
        last_file, by_source = {}, {}
        for row in self.snapshot["rows"]:
            if row["source_kind"] != "manual_upload":
                continue
            key = row["device_id"], row["source_id"]
            parts = last_file.get(key)
            if not parts or parts[-1]["ended_at"] != row["started_at"]:
                parts = last_file[key] = []
            parts.append(row)
            by_source[row["id"]] = parts
        return by_source

    @cached_property
    def group_by_source(self):
        groups = self.groups
        if groups is None:
            groups = conversations(self.snapshot, self.now, 5 * 60, timeline=self.timeline)
        by_source = {}
        for group in groups:
            for row in group.sources:
                by_source.setdefault(row["id"], group)
        return by_source


class Speakers:
    def __init__(self, memory: Memory):
        self.memory = memory
        self.lock = asyncio.Lock()

    def resolve(
        self, kind: Kind, key: str, db, snapshot: dict | None = None,
        groups=None, timeline: dict | None = None, index: SpeakerSources | None = None,
    ) -> dict:
        snapshot = snapshot or self.memory.store.recap_snapshot(db)
        rows = snapshot["rows"]
        timeline = timeline if timeline is not None else meeting_timeline(snapshot, utc_now())
        index = index or SpeakerSources(snapshot, timeline, utc_now(), groups)
        source = index.by_id.get(key) if kind == "source" else None
        if kind == "source" and source is None:
            raise HTTPException(404, "Recording not found")
        meetings = timeline["meetings"]
        if kind == "source":
            # Explicit file membership takes precedence over a simultaneous live hint.
            meetings = sorted(meetings, key=lambda meeting: "source_ids" not in meeting)
        meeting = next((m for m in meetings if (
            m["id"] == key if kind == "meeting" else
            contains_source(m, source) if "source_ids" in m else
            m["started_at"] < source["ended_at"]
            and source["started_at"] < (m["ended_at"] or stamp(utc_now()))
        )), None)
        if kind == "meeting" and meeting is None:
            raise HTTPException(404, "Meeting not found")
        if meeting:
            kind, key = "meeting", meeting["id"]
            left = meeting["started_at"]
            right = meeting["ended_at"] or max(
                (r["ended_at"] for r in rows if r["started_at"] >= left), default=left,
            )
            rows = [r for r in rows if r["started_at"] < right and r["ended_at"] > left
                    and ("source_ids" not in meeting or contains_source(meeting, r))]
        elif source["source_kind"] == "manual_upload":
            rows = index.file_by_source[key]
            key = rows[0]["id"]
            left, right = rows[0]["started_at"], rows[-1]["ended_at"]
        else:
            group = index.group_by_source.get(key)
            rows = group.sources if group else [source]
            key = rows[0]["id"]
            left, right = rows[0]["started_at"], rows[-1]["ended_at"]
        if rows:
            source_data = {}
            source_ids = [row["id"] for row in rows]
            for offset in range(0, len(source_ids), 500):
                batch = source_ids[offset : offset + 500]
                marks = ",".join("?" for _ in batch)
                source_data.update(
                    (r["id"], dict(r))
                    for r in db.execute(
                        f"SELECT id,text,segments FROM audio WHERE id IN ({marks})", batch
                    )
                )
            rows = [row | source_data.get(row["id"], {}) for row in rows]
        return {"scope": {"kind": kind, "id": key}, "key": f"{kind}:{key}",
                "rows": rows, "bounds": [left, right]}

    @staticmethod
    def load(db, scope: dict) -> dict | None:
        row = db.execute("SELECT * FROM speaker_scopes WHERE scope_key=?",
                         (scope["key"],)).fetchone()
        return dict(row) if row else None

    def view(self, scope: dict, saved: dict | None, db=None) -> dict:
        if db is None:
            with self.memory.store.connect() as db:
                db.execute("BEGIN")
                return self.view(scope, saved, db)
        ready = saved is not None and saved["fingerprint"] == fingerprint(scope)
        payload = json.loads(saved["payload"]) if saved else {"speakers": [], "turns": []}
        turns = payload["turns"]
        if ready:
            attach_text(turns, scope["rows"])
        speakers = payload["speakers"]
        utterances = project_utterances(turns, scope["rows"], ready, speakers)
        audio_available = bool(scope["rows"]) and all(
            r["audio_available"] and self.memory.store.has_audio(r["id"]) for r in scope["rows"]
        )
        parts = conversation_audio_parts(scope)
        add_conversation_audio_times(turns, parts, audio_available)
        add_conversation_audio_times(utterances, parts, audio_available)
        recognition = self.memory.voices.annotate(db, scope, payload, ready and audio_available)
        job = db.execute("SELECT state,error,retry_at FROM speaker_jobs WHERE scope_key=?",
                         (scope["key"],)).fetchone()
        for speaker in speakers:
            # Union same-speaker overlap so totals agree with playback.
            speaker["seconds"] = round(sum(b - a for _, a, b in
                self.intervals(turns, speaker["id"])), 3)
        return {"state": "ready" if ready else "stale" if saved else "idle",
                "processing": ({"state": job["state"], "error": job["error"],
                                "retry_at": job["retry_at"]}
                               if job and job["state"] in {"queued", "processing", "error"}
                               and self.memory.settings.diarization_enabled else None),
                "configured": self.memory.settings.diarization_enabled,
                "version": saved["version"] if saved else None,
                "scope": scope["scope"], "source_count": len(scope["rows"]),
                "speakers": speakers, "turns": turns,
                "utterances": utterances,
                "model_provenance": ({key: payload.get(key) for key in (
                    "model", "model_revision", "runtime", "runtime_version",
                )} if saved else None),
                "evidence_version": saved["version"] if ready else None,
                "recognition": recognition,
                "audio_available": audio_available}

    def read(self, kind: Kind, key: str) -> dict:
        with self.memory.store.connect() as db:
            db.execute("BEGIN")
            scope = self.resolve(kind, key, db)
            return self.view(scope, self.load(db, scope), db)

    @staticmethod
    def intervals(turns: list[dict], speaker: str) -> list[tuple[str, float, float]]:
        intervals = []
        # Source order is already chronological; merge only within the same recording.
        sources = {}
        for turn in turns:
            if turn["speaker_id"] == speaker:
                sources.setdefault(turn["source_id"], []).append((turn["start"], turn["end"]))
        for source, times in sources.items():
            for a, b in sorted(times):
                if intervals and intervals[-1][0] == source and a <= intervals[-1][2]:
                    intervals[-1] = (source, intervals[-1][1], max(b, intervals[-1][2]))
                else:
                    intervals.append((source, a, b))
        return intervals

    def assemble(self, scope: dict) -> tuple[bytes, list[dict]]:
        pcm, mappings = bytearray(), []
        left, right = map(datetime.fromisoformat, scope["bounds"])
        for row in scope["rows"]:
            at = datetime.fromisoformat(row["started_at"])
            start = max(0, (left - at).total_seconds())
            end = (min(right, datetime.fromisoformat(row["ended_at"])) - at).total_seconds()
            if end <= start:
                continue
            if len(pcm) / 32000 + end - start > MAX_SECONDS:
                raise HTTPException(422, "Choose a conversation with at most eight hours of audio")
            offset = len(pcm) / 32000
            piece = slice_pcm(row, start, end, self.memory.store.read_audio)
            mappings.append({"source_id": row["id"], "offset": offset,
                             "start": start, "end": start + len(piece) / 32000})
            pcm.extend(piece)
        if not mappings:
            raise HTTPException(409, "No recorded audio is available")
        return pcm_wav(pcm), mappings

    async def detect_turns(self, data: bytes, num_speakers: int | None = None) -> dict:
        settings = self.memory.settings
        try:
            response = await self.memory.inference.client.post(
                settings.diarization_base_url + "/diarize",
                files={"file": ("conversation.wav", data, "audio/wav")},
                data={"num_speakers": str(num_speakers)} if num_speakers else {},
                timeout=settings.diarization_timeout_seconds,
            )
            response.raise_for_status()
            if len(response.content) > 16_000_000:
                raise ValueError("Oversized diarization result")
            return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(
                502, "Local speaker detection is unavailable; check its service",
            ) from exc

    @staticmethod
    def map_turns(result: dict, mappings: list[dict]) -> dict:
        try:
            detected = Detection.model_validate(result)
        except ValidationError as exc:
            raise HTTPException(502, "Speaker service returned invalid turns") from exc
        duration = mappings[-1]["offset"] + mappings[-1]["end"] - mappings[-1]["start"]
        ends = [m["offset"] + m["end"] - m["start"] for m in mappings]
        speakers, turns = {}, []
        for turn in sorted(detected.turns, key=lambda t: (t.start, t.end, t.speaker)):
            if (turn.end <= turn.start or turn.start >= duration
                    or turn.end > duration + 0.05):
                raise HTTPException(502, "Speaker service returned invalid timing")
            if turn.speaker not in speakers:
                if len(speakers) >= 64:
                    raise HTTPException(502, "Speaker service returned too many speakers")
                speakers[turn.speaker] = {
                    "id": str(uuid4()), "label": alphabet(len(speakers)), "name": None,
                    "voice_key": turn.speaker,
                }
            for index in range(bisect_right(ends, turn.start), len(mappings)):
                mapping = mappings[index]
                if mapping["offset"] >= turn.end:
                    break
                left = max(turn.start, mapping["offset"])
                right = min(turn.end, mapping["offset"] + mapping["end"] - mapping["start"])
                if right > left:
                    turns.append({"id": str(uuid4()), "source_id": mapping["source_id"],
                                  "start": round(left - mapping["offset"] + mapping["start"], 6),
                                  "end": round(right - mapping["offset"] + mapping["start"], 6),
                                  "speaker_id": speakers[turn.speaker]["id"]})
        order = {m["source_id"]: i for i, m in enumerate(mappings)}
        turns.sort(key=lambda t: (order[t["source_id"]], t["start"], t["end"]))
        return {
            "speakers": list(speakers.values()), "turns": turns, "model": detected.model,
            "model_revision": detected.model_revision, "runtime": detected.runtime,
            "runtime_version": detected.runtime_version,
        }

    @staticmethod
    def event(db, scope: dict, action: str, payload: dict) -> None:
        db.execute("INSERT INTO speaker_events VALUES(?,?,?,?,?)",
                   (str(uuid4()), scope["key"], action, json.dumps(payload), stamp(utc_now())))

    async def detect(self, kind: Kind, key: str, num_speakers=None, reset=False) -> dict:
        if not self.memory.settings.diarization_enabled:
            raise HTTPException(
                409, "Enable speaker detection in Settings and start its local service",
            )
        # Coalesce clicks and keep expensive requests serialized within each archive.
        async with self.lock:
            with self.memory.store.connect() as db:
                db.execute("BEGIN")
                scope = self.resolve(kind, key, db)
                saved = self.load(db, scope)
                before = saved["version"] if saved else None
                if saved and not reset:
                    if saved["fingerprint"] == fingerprint(scope):
                        return self.view(scope, saved, db)
                    raise HTTPException(
                        409, "Evidence changed; detect again to replace labels and names",
                    )
                if any(row["state"] != "done" for row in scope["rows"]):
                    raise HTTPException(409, "Wait for this conversation's transcription to finish")
            data, mappings = await asyncio.to_thread(self.assemble, scope)
            async with asyncio.timeout(self.memory.settings.diarization_timeout_seconds):
                result = await self.detect_turns(data, num_speakers)
            payload = self.map_turns(result, mappings)
            with self.memory.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    current = self.resolve(kind, key, db)
                except HTTPException as exc:
                    raise HTTPException(
                        409, "Conversation changed during detection; try again",
                    ) from exc
                latest = self.load(db, current)
                if fingerprint(current) != fingerprint(scope) or (
                    (latest["version"] if latest else None) != before
                ):
                    raise HTTPException(409, "Conversation changed during detection; try again")
                version = str(uuid4())
                db.execute("INSERT OR REPLACE INTO speaker_scopes VALUES(?,?,?,?)",
                           (scope["key"], version, fingerprint(scope), json.dumps(payload)))
                db.execute("DELETE FROM speaker_dependencies WHERE scope_key=?", (scope["key"],))
                db.executemany("INSERT INTO speaker_dependencies VALUES(?,?)",
                               [(scope["key"], row["id"]) for row in scope["rows"]])
                db.execute(
                    "UPDATE speaker_jobs SET state='done',retry_at=NULL,error=NULL,updated_at=? "
                    "WHERE scope_key=?", (stamp(utc_now()), scope["key"]),
                )
                self.memory.voices.invalidate_scope(db, scope["key"])
                self.memory.voices.save_vectors(db, scope, payload, result)
                self.memory.voices.auto_assign(db, scope, payload)
                db.execute("UPDATE speaker_scopes SET payload=? WHERE scope_key=?",
                           (json.dumps(payload), scope["key"]))
                # Detection snapshots plus later edit events can replay this projection.
                self.event(db, scope, "detected", payload | {
                    "version": version, "fingerprint": fingerprint(scope),
                })
                return self.view(current, self.load(db, current), db)

    def mutate(self, kind: Kind, key: str, version: str, action: str, values: dict) -> dict:
        with self.memory.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            scope = self.resolve(kind, key, db)
            saved = self.load(db, scope)
            if (not saved or saved["version"] != version
                    or saved["fingerprint"] != fingerprint(scope)):
                raise HTTPException(
                    409, "Speaker assignments or evidence changed; reload and retry",
                )
            payload = json.loads(saved["payload"])
            speakers = {s["id"]: s for s in payload["speakers"]}
            if action == "rename":
                if values["speaker_id"] not in speakers:
                    raise HTTPException(404, "Speaker not found")
                speakers[values["speaker_id"]]["name"] = values["name"]
                speakers[values["speaker_id"]].pop("automatic_match", None)
            elif action == "reassign":
                turn = next((t for t in payload["turns"] if t["id"] == values["turn_id"]), None)
                if turn is None or values["speaker_id"] not in speakers:
                    raise HTTPException(404, "Turn or speaker not found")
                for speaker_id in (turn["speaker_id"], values["speaker_id"]):
                    changed = speakers[speaker_id]
                    if changed.pop("automatic_match", None):
                        changed["name"] = None
                turn["speaker_id"] = values["speaker_id"]
            else:
                source, target = values["source_id"], values["target_id"]
                if source == target or source not in speakers or target not in speakers:
                    raise HTTPException(422, "Choose two different speakers in this conversation")
                if speakers[target].pop("automatic_match", None):
                    speakers[target]["name"] = None
                for turn in payload["turns"]:
                    if turn["speaker_id"] == source:
                        turn["speaker_id"] = target
                payload["speakers"] = [s for s in payload["speakers"] if s["id"] != source]
            new_version = str(uuid4())
            self.memory.voices.invalidate_scope(db, scope["key"])
            db.execute("UPDATE speaker_scopes SET version=?,payload=? WHERE scope_key=?",
                       (new_version, json.dumps(payload), scope["key"]))
            self.event(db, scope, action, values | {"version": new_version})
            return self.view(scope, self.load(db, scope), db)

    def audio(self, kind: Kind, key: str, speaker: str, version: str | None = None,
              *, sample: bool = False) -> bytes:
        with self.memory.store.connect() as db:
            # Prevent retention/deletion between the availability check and reading audio.
            db.execute("BEGIN IMMEDIATE")
            scope = self.resolve(kind, key, db)
            saved = self.load(db, scope)
            if (not saved or saved["fingerprint"] != fingerprint(scope)
                    or (version is not None and saved["version"] != version)):
                raise HTTPException(409, "Speaker assignments need detection before playback")
            payload = json.loads(saved["payload"])
            if not any(s["id"] == speaker for s in payload["speakers"]):
                raise HTTPException(404, "Speaker not found")
            rows = {r["id"]: r for r in scope["rows"]}
            intervals = self.intervals(payload["turns"], speaker)
            if not intervals:
                raise HTTPException(409, "This speaker has no assigned speaking turns")
            if sample:
                from .voices import subtract_intervals

                clean = [(source, left, right) for source, start, end in intervals
                         for left, right in subtract_intervals(start, end, [
                             (turn["start"], turn["end"]) for turn in payload["turns"]
                             if turn["source_id"] == source and turn["speaker_id"] != speaker
                         ])]
                source, start, end = max(clean or intervals, key=lambda turn: turn[2] - turn[1])
                intervals = [(source, start, min(end, start + 12))]
            return pcm_wav(b"".join(
                slice_pcm(rows[source], a, b, self.memory.store.read_audio)
                for source, a, b in intervals
            ))
