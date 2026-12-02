"""Translate the saved prose from a specific recording summary or chapter passage."""

import hashlib
import json
import unicodedata
from collections.abc import Callable
from datetime import date
from typing import TYPE_CHECKING, Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool

from .summary_translation import (
    SummarySource,
    generate_summary_translation,
    read_summary_translation,
)

if TYPE_CHECKING:
    from .service import Memory


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def recording_summary_revision(snapshot: dict) -> str | None:
    summary, sections = snapshot.get("recording_summary"), snapshot.get("sections", [])
    if not summary and not any(section.get("summary") for section in sections):
        return None
    return _digest([snapshot.get("transcript_version"), summary, [
        [section.get(key) for key in ("start_offset", "end_offset", "title", "summary")]
        for section in sections
    ]])


class SummarySelection:
    def __init__(
        self, summary_revision: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
        start_offset: Annotated[int | None, Query(ge=0)] = None,
        end_offset: Annotated[int | None, Query(gt=0)] = None,
    ):
        self.revision = summary_revision
        if start_offset is None and end_offset is None:
            self.span = None
        elif start_offset is None or end_offset is None or start_offset >= end_offset:
            raise HTTPException(422, "A valid passage and transcript version are required")
        else:
            self.span = (start_offset, end_offset)

    def text(self, snapshot: dict) -> str | None:
        if self.span is None:
            return snapshot.get("recording_summary")
        start, end = self.span
        sections = [section for section in snapshot["sections"]
                    if start <= section["start_offset"] < end]
        if not sections or (
            sections[0]["start_offset"], sections[-1]["end_offset"]
        ) != (start, end):
            return None
        if len(sections) > 1:
            titles = {" ".join(unicodedata.normalize("NFKC", section["title"]).lower().split())
                      for section in sections}
            if len(titles) != 1 or "" in titles or any(
                left["end_offset"] != right["start_offset"]
                for left, right in zip(sections, sections[1:])
            ):
                return None
        return "\n\n".join(dict.fromkeys(section["summary"].strip() for section in sections
                                        if (section.get("summary") or "").strip()))

    def lookup(self, load: Callable) -> SummarySource:
        def resolve(db):
            snapshot, source_ids = load(db)
            if self.revision != snapshot.get("summary_revision"):
                raise HTTPException(409, "Summary changed; try again")
            text = self.text(snapshot)
            if not text or not text.strip():
                raise HTTPException(404, "Summary not found")
            version = hashlib.sha256(text.encode()).hexdigest()
            return {
                "id": "recording-summary:" + _digest([source_ids, self.span, version]),
                "text": text, "summary_version": version,
                "sources": [{"id": source_id} for source_id in source_ids],
            }
        return resolve


def recording_summary_translation_routes(get_memory: Callable[[], Memory]) -> APIRouter:
    router = APIRouter()

    async def translate(app, method, selection, load, language):
        lookup = selection.lookup(load)
        if method == "POST":
            return await generate_summary_translation(app, lookup, language)
        result, _ = await run_in_threadpool(read_summary_translation, app, lookup, language)
        return result

    @router.get("/v1/transcripts/{source_id}/summary-translation")
    @router.post("/v1/transcripts/{source_id}/summary-translation")
    async def source(
        source_id: UUID, request: Request, selection: Annotated[SummarySelection, Depends()],
        language: str | None = None,
    ):
        from .service import public_source

        app = get_memory()

        def load(db):
            row = app.store.get_audio(str(source_id), db)
            if not row or row["state"] != "done":
                raise HTTPException(404, "Source unavailable")
            return public_source(row), [str(source_id)]

        return await translate(app, request.method, selection, load, language)

    @router.get("/v1/recordings/{recording_id}/summary-translation")
    @router.post("/v1/recordings/{recording_id}/summary-translation")
    async def recording(
        recording_id: UUID, request: Request, selection: Annotated[SummarySelection, Depends()],
        language: str | None = None, archive: bool = False,
    ):
        from .merged_recordings import load_recording

        app = get_memory()

        def load(db):
            current = load_recording(app.store, str(recording_id), db)
            return current.snapshot(partial=archive), [row["id"] for row in current.rows]

        return await translate(app, request.method, selection, load, language)

    @router.get("/v1/recording-groups/{group_id}/summary-translation")
    @router.post("/v1/recording-groups/{group_id}/summary-translation")
    async def group(
        group_id: UUID, day: date, request: Request,
        selection: Annotated[SummarySelection, Depends()],
        language: str | None = None, q: Annotated[str, Query(max_length=200)] = "",
        zone_id: UUID | None = None, tag_id: UUID | None = None, archive: bool = False,
    ):
        from .recording_groups import recording_groups

        app = get_memory()
        start, end = app.day_window(day)

        def load(db):
            try:
                current = recording_groups(
                    app.store, start, end, q, 1, 0, group_id=str(group_id),
                    zone_id=str(zone_id) if zone_id else None,
                    tag_id=str(tag_id) if tag_id else None,
                    archive=archive, playback=True, db=db,
                )
            except KeyError as exc:
                raise HTTPException(404, "Recording group unavailable") from exc
            return current.snapshot(), [row["id"] for row in current.rows]

        return await translate(app, request.method, selection, load, language)

    return router
