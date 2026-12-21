from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from jade_server.deps import ServicesDep, SessionDep, UserDep, api_error
from jade_server.models import Play

router = APIRouter()

MAX_PLAYS = 1000

# A play "counts" with the same rule as the app (and ListenBrainz): at least 30 seconds,
# and half the song or 4 minutes, whichever comes first.
MIN_SECONDS = 30.0
ENOUGH_SECONDS = 240.0


def is_counted(seconds_played: float, duration_seconds: float | None) -> bool:
    if seconds_played < MIN_SECONDS:
        return False
    if not duration_seconds or duration_seconds <= 0:
        return seconds_played >= ENOUGH_SECONDS
    return seconds_played >= min(ENOUGH_SECONDS, duration_seconds / 2)


# A song left in its first seconds was hardly heard: on its own it says little about the song.
BOUNCE_SECONDS = 10.0


def grade(seconds_played: float, duration_seconds: float | None, skipped: bool) -> str:
    """How a play went: "bounce" (left at once), "skip", "partial" (stopped without skipping), "full"."""
    if is_counted(seconds_played, duration_seconds):
        return "full"
    if seconds_played < BOUNCE_SECONDS:
        return "bounce"
    return "skip" if skipped else "partial"


class PlayIn(BaseModel):
    track_id: str = Field(alias="trackId", min_length=1, max_length=100)
    started_at: datetime = Field(alias="startedAt")
    seconds_played: float = Field(alias="secondsPlayed", ge=0)
    duration_seconds: float | None = Field(default=None, alias="durationSeconds", ge=0)
    skipped: bool = False
    source: str | None = Field(default=None, max_length=200)
    context: str | None = Field(default=None, max_length=200)


@router.post("/plays")
async def add_plays(plays: list[PlayIn], session: SessionDep, user: UserDep) -> dict:
    """Listening history sent by the app, also in batches after a period offline. Duplicates are ignored."""
    if len(plays) > MAX_PLAYS:
        raise api_error(413, "too_many", f"At most {MAX_PLAYS} plays per call")
    if not plays:
        return {"accepted": 0}
    rows = []
    for p in plays:
        started = p.started_at.astimezone(UTC).replace(tzinfo=None) if p.started_at.tzinfo else p.started_at
        rows.append(
            {
                "user_id": user.id,
                "track_id": p.track_id,
                "started_at": started,
                "seconds_played": p.seconds_played,
                "duration_seconds": p.duration_seconds,
                "skipped": p.skipped,
                "source": p.source,
                "context": p.context,
            }
        )
    result = await session.execute(insert(Play).values(rows).on_conflict_do_nothing())
    await session.commit()
    return {"accepted": result.rowcount if result.rowcount is not None and result.rowcount >= 0 else len(rows)}


@router.get("/plays/summary")
async def plays_summary(session: SessionDep, user: UserDep, services: ServicesDep) -> dict:
    """What the server knows about your listening: to check that plays arrive from the app."""
    rows = (
        await session.execute(
            select(Play.started_at, Play.seconds_played, Play.duration_seconds, Play.skipped).where(
                Play.user_id == user.id
            )
        )
    ).all()
    since = services.clock() - timedelta(hours=24)
    counted = [r for r in rows if is_counted(r.seconds_played, r.duration_seconds)]
    last = max((r.started_at for r in rows), default=None)
    return {
        "total": len(rows),
        "counted": len(counted),
        "skipped": sum(1 for r in rows if r.skipped),
        "countedLast24h": sum(1 for r in counted if r.started_at >= since),
        "lastPlayedAt": last.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z") if last else None,
    }
