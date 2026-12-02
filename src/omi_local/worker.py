import asyncio
import json
import logging
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from .audio import contains_speech_energy
from .conversation_state import finished_file
from .decision_service import extract
from .decisions import ExtractionRequest
from .domain import utc_now, wav_duration
from .inbox_jobs import InboxJobs
from .inference import Inference
from .inference_errors import InferenceDisabled, InferenceError
from .recaps import digest
from .recording_topics import run_topics
from .recording_transcription_worker import run_recording_transcription
from .service import Memory
from .source_matching import recognition_contract
from .speaker_worker import run_speakers
from .voice_activity import analyze_voice

logger = logging.getLogger(__name__)

RECAP_BATCH_IDLE_SECONDS = 15
RECAP_BATCH_MAX_SECONDS = 60


@dataclass
class RecapBatch:
    fingerprint: str
    first_seen: datetime
    last_changed: datetime


class RecapBatcher:
    """Coalesce eligible recordings without overriding live conversation boundaries."""

    def __init__(self):
        self.pending: dict[str, RecapBatch] = {}

    def ready(self, day: str, fingerprint: str, now: datetime, busy: bool) -> bool:
        now = now.astimezone(UTC)
        batch = self.pending.get(day)
        if batch is None:
            self.pending[day] = batch = RecapBatch(fingerprint, now, now)
        elif batch.fingerprint != fingerprint:
            batch.fingerprint, batch.last_changed = fingerprint, now
        return (
            (now - batch.first_seen).total_seconds() >= RECAP_BATCH_MAX_SECONDS
            or (not busy and
                (now - batch.last_changed).total_seconds() >= RECAP_BATCH_IDLE_SECONDS)
        )


async def process_one(memory: Memory) -> bool:
    if not memory.settings.stt_enabled:
        return False
    row = memory.store.claim()
    if row is None:
        return False
    try:
        memory.store.start_processing(row["id"])
        contract = recognition_contract(memory.settings)
        with memory.store.connect() as db:
            redo = db.execute(
                "SELECT 1 FROM reprocessing_sources s JOIN reprocessing_jobs j ON j.id=s.job_id "
                "WHERE s.source_id=? AND j.state IN ('queued','transcribing','summarizing')",
                (row["id"],),
            ).fetchone()
        duplicate = None if redo else memory.store.reusable_transcription(row, contract)
        if duplicate:
            memory.store.complete(
                row["id"], duplicate["text"], json.loads(duplicate["segments"]), claimed=True,
                outcome=duplicate["transcription_outcome"],
                details=json.loads(duplicate["transcription_details"]),
            )
            return True
        data = await asyncio.to_thread(memory.store.read_audio, row["id"])
        voice = await asyncio.to_thread(analyze_voice, data)
        memory.store.save_recap_activity(row["id"], row["digest"], voice)
        threshold = (
            None if memory.settings.stt_preserve_quiet else memory.settings.silence_threshold
        )
        if not contains_speech_energy(data, threshold):
            filtering = {
                "original_seconds": wav_duration(data), "retained_seconds": 0,
                "detected_speech_seconds": 0 if threshold is None else None,
                "status": "filtered" if threshold is None else "legacy_gate",
            }
            if isinstance(memory.inference, Inference):
                memory.inference.record_usage({
                    "kind": "filter", "recording_id": row["id"],
                    "filter_status": filtering["status"], **filtering,
                })
            memory.store.complete(
                row["id"], "", claimed=True, outcome="silence_gate",
                details={"recognition_contract": contract, "filtering": filtering},
            )
        elif hasattr(memory.inference, "transcribe_result"):
            if isinstance(memory.inference, Inference):
                result = await memory.inference.transcribe_result(
                    data, on_progress=lambda stage, completed, total:
                    memory.store.update_processing(row["id"], stage, completed, total),
                    recording_id=row["id"],
                    voice_activity=voice,
                )
            else:
                memory.store.update_processing(row["id"], "transcribing")
                result = await memory.inference.transcribe_result(data)
            memory.store.update_processing(row["id"], "saving")
            memory.store.complete(
                row["id"], result["text"], result["segments"], claimed=True,
                details={**(result.get("processing") or {}), "recognition_contract": contract},
                outcome="silence_gate" if not result.get("processing", {}).get("chunks", [True])
                else None,
            )
            memory.store.finish_processing(row["id"])
        else:
            memory.store.update_processing(row["id"], "transcribing")
            text = await memory.inference.transcribe(data)
            memory.store.update_processing(row["id"], "saving")
            memory.store.complete(row["id"], text, claimed=True,
                                  details={"recognition_contract": contract})
            memory.store.finish_processing(row["id"])
    except InferenceDisabled:
        with memory.store.connect() as db:
            db.execute(
                "UPDATE audio SET state='queued',attempts=?,retry_at=? "
                "WHERE id=? AND state='transcribing'",
                (row["attempts"], row["retry_at"], row["id"]),
            )
    except Exception as exc:
        # Avoid putting transcripts, credentials, URLs or provider bodies into logs.
        memory.store.retry(
            row,
            f"Transcription failed: {type(exc).__name__}",
            blocked=isinstance(exc, FileNotFoundError),
        )
        logger.warning("Audio transcription will retry (%s)", type(exc).__name__)
    return True


def interval_days(start: str, end: str, now: datetime):
    first = datetime.fromisoformat(start).astimezone(now.tzinfo).date()
    last = datetime.fromisoformat(end) - timedelta(microseconds=1)
    last = min(last.astimezone(now.tzinfo).date(), now.date())
    while first <= last:
        yield first
        first += timedelta(days=1)


def recorded_days(memory: Memory, now: datetime) -> list[date]:
    """Include historical and cross-midnight arrivals in the archive's timezone."""
    return sorted({day for row in memory.store.recorded_intervals()
                   for day in interval_days(row["started_at"], row["ended_at"], now)})


def pending_recap_days(memory: Memory, now: datetime, batcher: RecapBatcher | None) -> list[date]:
    due = []
    with memory.recaps.read_view(now) as view:
        saved = {row["day"]: row["fingerprint"] for row in view.db.execute(
            "SELECT day,fingerprint FROM diary"
        )}
        owned = {day for row in view.db.execute(
            "SELECT days FROM reprocessing_jobs "
            "WHERE state IN ('queued','transcribing','summarizing')"
        ) for day in json.loads(row["days"])}
        if batcher:
            for day in owned:
                batcher.pending.pop(day, None)
        groups_by_day = {}
        for group in view.groups:
            for day in interval_days(group.start, group.end, now):
                groups_by_day.setdefault(day, []).append(group)
        days = {day for row in view.snapshot["rows"]
                for day in interval_days(row["started_at"], row["ended_at"], now)}
        for day in sorted(days, key=lambda day: (day != now.date(), day)):
            key = day.isoformat()
            if key in owned:
                continue
            current = groups_by_day.get(day, [])
            try:
                if key in saved:
                    up_to_date = saved[key] == memory.recaps.day_key(current, day, view.db)
                else:
                    up_to_date = not any(g.ready for g in current)
                if up_to_date:
                    if batcher:
                        batcher.pending.pop(key, None)
                    continue
                if batcher:
                    candidates = [g for g in current if g.ready or all(
                        finished_file(row) for row in g.sources
                    )]
                    keys = [memory.recaps.group_key(g, view.db) for g in candidates]
                    capture_stop_due = any(
                        g.ready and g.basis == "capture_stopped" and not view.db.execute(
                            "SELECT 1 FROM recap_summaries WHERE fingerprint=?", (group_key,)
                        ).fetchone()
                        for g, group_key in zip(candidates, keys, strict=True)
                    )
                    if not capture_stop_due and not batcher.ready(
                        key, digest(keys), now, busy=any(not g.ready for g in candidates)
                    ):
                        continue
                due.append(day)
            except Exception as exc:
                logger.warning("Automatic recap will retry (%s)", type(exc).__name__)
    return due


async def scheduled_recaps(memory: Memory, batcher: RecapBatcher | None = None) -> None:
    if not memory.settings.llm_enabled:
        return
    now = utc_now().astimezone(ZoneInfo(memory.settings.timezone))
    days = await asyncio.to_thread(pending_recap_days, memory, now, batcher)
    for day in days:
        if not memory.settings.llm_enabled:
            return
        try:
            # A redo may have claimed this day while an earlier day was generating.
            with memory.store.connect() as db:
                owned = db.execute(
                    "SELECT 1 FROM reprocessing_jobs "
                    "WHERE state IN ('queued','transcribing','summarizing') "
                    "AND ? IN (SELECT value FROM json_each(days)) LIMIT 1", (day.isoformat(),)
                ).fetchone()
            if not owned:
                await memory.recap(day)
            if batcher:
                batcher.pending.pop(day.isoformat(), None)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, InferenceError) else type(exc).__name__
            logger.warning("Automatic recap will retry (%s: %s)", type(exc).__name__, reason)


async def scheduled_decisions(memory: Memory) -> None:
    if not memory.settings.llm_enabled:
        return
    now = utc_now().astimezone(ZoneInfo(memory.settings.timezone))
    for day in await asyncio.to_thread(recorded_days, memory, now):
        if not memory.settings.llm_enabled:
            return
        try:
            # Reuses the current snapshot and advances one bounded batch each pass.
            # Completed snapshots cost no inference; changed transcripts start a new one.
            await extract(memory, ExtractionRequest(request_id=uuid4(), day=day), automatic=True)
        except Exception as exc:
            logger.warning("Automatic decisions will retry (%s)", type(exc).__name__)


async def run_insights(memory: Memory) -> None:
    while True:
        try:
            if memory.settings.llm_enabled:
                await memory.recaps.observe()
                await scheduled_decisions(memory)
        except Exception as exc:
            logger.warning("Automatic insights will retry (%s)", type(exc).__name__)
        await asyncio.sleep(5)


async def run_recaps(memory: Memory) -> None:
    batcher = RecapBatcher()
    while True:
        try:
            await scheduled_recaps(memory, batcher)
        except Exception as exc:
            logger.warning("Automatic recap will retry (%s)", type(exc).__name__)
        await asyncio.sleep(5)


async def maintenance(memory: Memory) -> None:
    while True:
        try:
            cleanup = asyncio.create_task(asyncio.to_thread(
                memory.store.apply_retention,
                memory.settings.audio_retention_days, memory.settings.transcript_retention_days,
            ))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                # Join in-flight storage work before Profiles closes database pools.
                # Cancelling to_thread itself would leave its mutations running.
                with suppress(Exception):
                    await cleanup
                raise
        except Exception as exc:
            logger.warning("Diary maintenance will retry (%s)", type(exc).__name__)
        await asyncio.sleep(60)


async def run_worker(memory: Memory) -> None:
    tasks = [asyncio.create_task(maintenance(memory))]
    tasks.append(asyncio.create_task(run_speakers(memory)))
    if memory.settings.recording_transcription_enabled:
        tasks.append(asyncio.create_task(run_recording_transcription(memory)))
    if memory.settings.llm_enabled:
        tasks.extend(asyncio.create_task(work(memory)) for work in (
            run_inbox, run_topics, run_insights, run_recaps,
        ))
    try:
        while True:
            try:
                worked = await process_one(memory)
            except Exception as exc:
                logger.warning("Audio worker will retry (%s)", type(exc).__name__)
                worked = False
            await asyncio.sleep(0.1 if worked else 2)
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


async def run_inbox(memory: Memory) -> None:
    if not memory.settings.llm_enabled:
        return
    jobs = InboxJobs(memory.store)
    with memory.store.connect() as db:
        db.execute("UPDATE inbox_jobs SET state='queued',claim=NULL WHERE state='running'")
    while True:
        try:
            if not memory.settings.llm_enabled:
                await asyncio.sleep(3)
                continue
            jobs.discover(
                memory.settings.timezone,
                model=memory.settings.llm_route("extraction").cache_key,
                settled_before=utc_now() - timedelta(seconds=30),
            )
            worked = await jobs.process_one(memory.inference)
        except Exception as exc:
            logger.warning("Inbox worker will retry (%s)", type(exc).__name__)
            worked = False
        await asyncio.sleep(0.2 if worked else 3)
