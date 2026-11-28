from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy.dialects.sqlite import insert

from jade_server.deps import SessionDep, UserDep, api_error
from jade_server.models import Play

router = APIRouter()

MAX_PLAYS = 1000


class PlayIn(BaseModel):
    track_id: str = Field(alias="trackId", min_length=1, max_length=100)
    started_at: datetime = Field(alias="startedAt")
    seconds_played: float = Field(alias="secondsPlayed", ge=0)
    skipped: bool = False
    source: str | None = Field(default=None, max_length=200)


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
                "skipped": p.skipped,
                "source": p.source,
            }
        )
    result = await session.execute(insert(Play).values(rows).on_conflict_do_nothing())
    await session.commit()
    return {"accepted": result.rowcount if result.rowcount is not None and result.rowcount >= 0 else len(rows)}
