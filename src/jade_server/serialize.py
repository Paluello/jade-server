"""JSON shapes the app receives."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from jade_server.models import Candidate, CandidateStatus, Request, RequestState, Source


def iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") + "Z" if value else None


def candidate_json(c: Candidate) -> dict[str, Any]:
    return {
        "id": c.id,
        "source": c.source,
        "sourceName": Source.NAMES.get(c.source, c.source),
        "username": c.username,
        "folder": c.folder.replace("\\", "/").rsplit("/", 1)[-1],
        "path": c.folder,
        "format": c.format,
        "trackCount": len(c.files),
        "sizeBytes": sum(f.get("size") or 0 for f in c.files),
        "score": c.score,
        "autoOk": c.auto_ok,
        "status": c.status,
        "detail": c.score_detail,
    }


def request_json(r: Request, coverart_url: str, include_candidates: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": r.id,
        "user": {"id": r.user_id, "name": r.user.name if r.user else None},
        "state": r.state,
        "releaseGroupId": r.release_group_id,
        "releaseId": r.release_id,
        "artist": r.artist,
        "title": r.title,
        "year": r.year,
        "trackCount": r.track_count,
        "coverUrl": f"{coverart_url.rstrip('/')}/release-group/{r.release_group_id}/front-250",
        "stepDetail": r.step_detail,
        "progress": r.progress,
        "errorCode": r.error_code,
        "errorMessage": r.error_message,
        "checks": r.checks,
        "rejectReason": r.reject_reason,
        "createdAt": iso(r.created_at),
        "updatedAt": iso(r.updated_at),
        "finishedAt": iso(r.finished_at),
    }
    chosen = next((c for c in r.candidates if c.id == r.chosen_candidate_id), None)
    data["source"] = candidate_json(chosen) if chosen else None
    if include_candidates or r.state == RequestState.NEEDS_PICK:
        data["candidates"] = [candidate_json(c) for c in r.candidates if c.status == CandidateStatus.NEW]
    if include_candidates:
        data["tracks"] = r.tracks
    return data
