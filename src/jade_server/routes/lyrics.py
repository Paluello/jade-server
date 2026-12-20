from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from jade_server.deps import ServicesDep, SessionDep, UserDep, api_error
from jade_server.lyrics import DOUBTFUL, SIGNAL_KINDS, LyricsKeeper, signal_day
from jade_server.models import LibraryTrackRow, LyricsCheck, LyricsSignal

router = APIRouter()

MAX_CHANGES = 5000


def _keeper(request: Request) -> LyricsKeeper | None:
    return getattr(request.app.state, "lyrics", None)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def _naive(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


@router.get("/lyrics/tracks/{track_id}")
async def track_lyrics(track_id: str, session: SessionDep, user: UserDep) -> dict:
    """What the server knows about a song's lyrics: the app shows a warning when they are doubtful."""
    check = await session.get(LyricsCheck, track_id)
    return {
        "trackId": track_id,
        "status": check.status if check else "unchecked",
        "reasons": list(check.reasons or []) if check else [],
        "checkedAt": _iso(check.checked_at) if check else None,
        "changedAt": _iso(check.changed_at) if check else None,
    }


@router.get("/lyrics/changes")
async def lyrics_changes(
    services: ServicesDep, session: SessionDep, user: UserDep, since: datetime | None = Query(default=None)
) -> dict:
    """Songs whose lyrics the server added or replaced after `since`: the apps forget the copy they keep
    and fetch them again. Pass the `until` of the previous answer as the next `since`."""
    until = services.clock()
    query = select(LyricsCheck.track_id).where(LyricsCheck.changed_at.is_not(None))
    if since is not None:
        query = query.where(LyricsCheck.changed_at > _naive(since))
    ids = list(await session.scalars(query.order_by(LyricsCheck.changed_at.desc()).limit(MAX_CHANGES)))
    return {"trackIds": ids, "until": _iso(until)}


class SignalIn(BaseModel):
    track_id: str = Field(alias="trackId", min_length=1, max_length=100)
    kind: str = Field(max_length=40)


@router.post("/lyrics/signals", status_code=202)
async def lyrics_signal(body: SignalIn, services: ServicesDep, session: SessionDep, user: UserDep) -> dict:
    """A hint from the app that a song's lyrics may be wrong. One a day per person and song counts; after
    enough of them the server looks at the song again on its own."""
    if body.kind not in SIGNAL_KINDS:
        raise api_error(400, "unknown_kind", f"Unknown signal: {body.kind}")
    now = services.clock()
    statement = insert(LyricsSignal).values(
        user_id=user.id, track_id=body.track_id, day=signal_day(now), kind=body.kind, at=now
    )
    result = await session.execute(statement.on_conflict_do_nothing())
    await session.commit()
    return {"recorded": bool(result.rowcount)}


def _admin(user) -> None:
    if not user.is_admin:
        raise api_error(403, "admin_only", "Only a Jellyfin administrator can do this")


@router.get("/lyrics/summary")
async def lyrics_summary(request: Request, services: ServicesDep, session: SessionDep, user: UserDep) -> dict:
    """How many songs got lyrics, had them fixed, or still have doubtful ones (with the list)."""
    _admin(user)
    checks = list(await session.scalars(select(LyricsCheck)))
    counts = Counter(c.status for c in checks)
    tracks = await session.scalar(select(LibraryTrackRow.id).limit(1))
    doubtful_ids = [c.track_id for c in checks if c.status == DOUBTFUL]
    info = {
        t.id: t
        for t in await session.scalars(select(LibraryTrackRow).where(LibraryTrackRow.id.in_(doubtful_ids[:500])))
    }
    doubtful = [
        {
            "trackId": c.track_id,
            "name": info[c.track_id].name,
            "artist": ", ".join(info[c.track_id].artists or []) or info[c.track_id].album_artist or "",
            "album": info[c.track_id].album or "",
            "reasons": list(c.reasons or []),
            "checkedAt": _iso(c.checked_at),
        }
        for c in sorted(checks, key=lambda c: c.checked_at, reverse=True)
        if c.status == DOUBTFUL and c.track_id in info
    ][:100]
    keeper = _keeper(request)
    return {
        "enabled": services.settings.lyrics_enabled,
        "running": bool(keeper and keeper.running),
        "checked": len(checks),
        "libraryIndexed": tracks is not None,
        "counts": {
            status: counts.get(status, 0)
            for status in ("ok", "added", "improved", "replaced", "doubtful", "missing", "instrumental")
        },
        "doubtful": doubtful,
    }


@router.post("/lyrics/check", status_code=202)
async def check_now(request: Request, user: UserDep) -> dict:
    """Starts a round now instead of waiting for the next one (administrators only)."""
    _admin(user)
    keeper = _keeper(request)
    if keeper is None:
        raise api_error(409, "disabled", "Lyrics are turned off on this server (JADE_LYRICS_ENABLED)")
    if keeper.running:
        raise api_error(409, "busy", "Lyrics are already being checked")
    request.app.state.lyrics_task = asyncio.create_task(keeper.run_once())
    return {"started": True}
