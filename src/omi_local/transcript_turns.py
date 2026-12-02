"""Project existing speaker and timing evidence without changing transcript text."""

import hashlib
import json
import math
import re
from datetime import datetime

EXPORTED_SPEAKER = re.compile(r"^(Speaker (?:\d{1,4}|[A-Z])):\s+(.+)$", re.DOTALL)
PLACEHOLDER_LABELS = {"unassigned speaker", "unknown speaker", "unassigned speech"}


def continues_sentence(previous: dict, following: dict, gap: str = "") -> bool:
    # A pause can mark a reply on another track even when ASR omitted punctuation.
    before = previous["text"] + gap
    prior = before.rstrip()
    if (len(prior) >= 240 or "\n" in before[len(prior):]
            or prior.rstrip("\"'”’)]»").endswith((".", "!", "?", "。", "！", "？"))):
        return False
    end, start = previous.get("end"), following.get("start")
    return end is None or start is None or 0 <= start - end < 1.5


def _valid_seconds(value, duration):
    return type(value) in (int, float) and 0 <= value <= duration and math.isfinite(value)


def transcript_turns(row: dict, attributed: list[dict] | None = None) -> list[dict]:
    text = row.get("text") or ""
    if not text or row["state"] != "done":
        return []
    if attributed and any(turn["attribution"] != "unknown" for turn in attributed):
        if "".join(turn["text"] for turn in attributed) == text:
            turns = [{key: turn[key] for key in (
                "text", "start_offset", "end_offset", "start", "end", "speaker_id",
                "speaker_name", "speaker_label", "attribution", "speaker_edit",
            ) if turn.get(key) is not None} for turn in attributed]
            return editable_transcript_turns(row, turns)
    turns = _segment_turns(row, text)
    return editable_transcript_turns(row, turns or [
        {"text": text, "start_offset": 0, "end_offset": len(text)},
    ])


def _segment_turns(row: dict, text: str) -> list[dict]:
    segments = json.loads(row.get("segments") or "[]")
    if not isinstance(segments, list):
        return []
    duration = (datetime.fromisoformat(row["ended_at"])
                - datetime.fromisoformat(row["started_at"])).total_seconds()
    start_limit = duration + 1 if row.get("source_kind") == "parrot_export" else duration
    turns, offset, previous = [], 0, 0
    anchored = False
    speakers = {}
    speaker_fields = ("speaker_name", "speaker_label", "speaker_number")
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            return []
        body = segment["text"].strip()
        if not body:
            continue
        left, right = segment.get("start_offset"), segment.get("end_offset")
        # A partial alignment still locates the words on either side of a gap.
        # Only explicit, exact character anchors may skip unmatched source text.
        exact = (type(left) is int and type(right) is int and offset <= left < right <= len(text)
                 and text[left:right] == segment["text"])
        if exact:
            anchored = True
            if text[offset:left].strip():
                turns.append({"text": text[offset:left], "start_offset": offset,
                              "end_offset": left})
            offset = left
        start = offset
        while start < len(text) and text[start].isspace():
            start += 1
        name = segment.get("speaker_name")
        label = segment.get("speaker_label")
        identity = segment.get("speaker_id")
        has_identity = type(identity) in (int, str) and identity != ""
        prefix_label = name or label or (f"Speaker {identity}" if has_identity else None)
        prefix = f"{prefix_label}: " if prefix_label else ""
        prefixed = bool(prefix and text.startswith(prefix + segment["text"].rstrip(), start))
        evidence = prefix + segment["text"].rstrip() if prefixed else body
        if not text.startswith(evidence, start):
            return []
        offset = start + len(evidence)
        if not (name or label) and (export := EXPORTED_SPEAKER.fullmatch(body)):
            label, body = export.groups()
        turn = {"text": body, "start_offset": start, "end_offset": offset}
        if name:
            turn["speaker_name"] = name
        if label:
            turn["speaker_label"] = label
        if has_identity:
            turn["speaker_number"] = speakers.setdefault(identity, len(speakers) + 1)
        timestamp, end = segment.get("start"), segment.get("end")
        # Speaker-grouped exports may jump backwards in time. Keep real turn
        # times so clients can interleave them without reordering stored text.
        if (_valid_seconds(timestamp, start_limit)
                and (previous <= timestamp or name or label or has_identity
                     or row.get("source_kind") == "parrot_export")):
            turn["start"] = timestamp
            previous = max(previous, timestamp)
            if _valid_seconds(end, duration) and timestamp < end:
                turn["end"] = end
        # Unattributed word alignment is not a sequence of speaker changes.
        if (turns and segment.get("kind") == "word" and "start" in turn and "end" in turns[-1]
                and not (name or label) and identity is None
                and not any(key in turns[-1] for key in speaker_fields)
                and continues_sentence(turns[-1], turn, text[turns[-1]["end_offset"]:start])):
            turns[-1]["text"] = text[turns[-1]["start_offset"]:offset]
            turns[-1]["end_offset"] = offset
            if "start" in turns[-1] and "end" in turns[-1] and "end" in turn:
                turns[-1]["end"] = max(turns[-1]["end"], turn["end"])
            else:
                turns[-1].pop("end", None)
            continue
        turns.append(turn)
    if text[offset:].strip():
        if not anchored:
            return []
        turns.append({"text": text[offset:], "start_offset": offset, "end_offset": len(text)})
    return turns


def editable_transcript_turns(row: dict, turns: list[dict]) -> list[dict]:
    if row.get("id") and row.get("source_version"):
        apply_transcript_speaker_names(row, turns)
    return turns


def transcript_speaker_names(row: dict) -> dict:
    saved = json.loads(row.get("transcript_speaker_names") or "{}")
    return saved if saved.get("source_version") == row["source_version"] else {}


def apply_transcript_speaker_names(row: dict, turns: list[dict]) -> None:
    saved = transcript_speaker_names(row)
    for turn in turns:
        if (turn.get("speaker_edit") or turn.get("speaker_id")
                or turn.get("attribution") == "overlap"):
            continue
        for field in ("speaker_label", "speaker_name"):
            if (turn.get(field) or "").strip().lower() in PLACEHOLDER_LABELS:
                turn.pop(field)
        if "speaker_number" in turn:
            identity = ["number", turn["speaker_number"]]
        elif label := turn.get("speaker_label") or turn.get("speaker_name"):
            identity = ["label", label]
        else:
            if not turn["text"].strip():
                continue
            # This is an editable bucket for unclassified speech, not a diarization result.
            identity = ["unclassified"]
            turn["attribution"] = "unknown"
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        turn["speaker_edit"] = {
            "kind": "transcript", "scope_id": row["id"], "id": key,
            "version": saved.get("version", row["source_version"]),
        }
        if key in saved.get("names", {}):
            turn["speaker_name"] = saved["names"][key]
            turn["speaker_name_is_custom"] = True


def saved_speaker_edit(projection: dict, speaker_id: str) -> dict:
    scope = projection["scope"]
    return {"kind": scope["kind"], "scope_id": scope["id"], "id": speaker_id,
            "version": projection["version"]}


def saved_speaker_turns(memory, rows: list[dict], db=None) -> dict[str, list[dict]]:
    """Reuse ready speaker detection only; reading never runs a model."""
    from .conversation_state import Conversation

    if db is None:
        with memory.store.connect() as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM speaker_scopes LIMIT 1").fetchone():
                return {}
            current = [stored for row in rows
                       if (stored := memory.store.get_audio(row["id"], db))
                       and stored["source_version"] == row["source_version"]]
            return saved_speaker_turns(memory, current, db)
    if not rows or not db.execute("SELECT 1 FROM speaker_scopes LIMIT 1").fetchone():
        return {}
    active = [row for row in rows if row["state"] == "done" and row.get("text")]
    if not active:
        return {}
    projections = memory.recaps.speaker_projection(Conversation(active), db, for_reading=True)
    result = {source_id: [] for source_id, projection in projections.items()
              if projection["state"] == "ready"}
    seen = set()
    for source_id, projection in projections.items():
        if source_id not in result or id(projection) in seen:
            continue
        seen.add(id(projection))
        for turn in projection["utterances"]:
            if projections.get(turn["source_id"]) is projection:
                if turn.get("speaker_id"):
                    turn = turn | {
                        "speaker_edit": saved_speaker_edit(projection, turn["speaker_id"]),
                    }
                result[turn["source_id"]].append(turn)
    return result
