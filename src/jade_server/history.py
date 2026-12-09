"""A request's story, and what the server remembers about Soulseek users."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jade_server.models import Peer, Request, RequestEvent
from jade_server.scoring import PEER_BLOCK

PENALTY_PER_UNRESPONSIVE = 10
# A request keeps its last lines only: the story is for people, not an audit log.
MAX_EVENTS = 100
MAX_UNRESPONSIVE_PENALTY = 30


def log(r: Request, kind: str, now: datetime, **data: Any) -> None:
    """Adds one line to the request's story. The app turns `kind` and `data` into a sentence."""
    r.events.append(RequestEvent(kind=kind, at=now, data={k: v for k, v in data.items() if v is not None}))
    while len(r.events) > MAX_EVENTS:
        r.events.pop(0)


async def peer_problem(session: AsyncSession, username: str, kind: str, reason: str | None, now: datetime) -> None:
    """kind: "rejected" (refused the files) or "unresponsive" (offline, or never sent them)."""
    if not username:
        return
    peer = await session.get(Peer, username)
    if peer is None:
        peer = Peer(username=username, rejected=0, unresponsive=0)
        session.add(peer)
    if kind == "rejected":
        peer.rejected += 1
    else:
        peer.unresponsive += 1
    peer.last_problem_at = now
    peer.last_reason = reason


async def peer_success(session: AsyncSession, username: str, now: datetime) -> None:
    """A user who sent a whole album is forgiven: their old problems no longer count."""
    peer = await session.get(Peer, username)
    if peer is not None:
        peer.rejected = 0
        peer.unresponsive = 0
        peer.last_success_at = now


async def peer_penalties(session: AsyncSession, now: datetime, days: int) -> dict[str, float]:
    """Score penalty per username, for problems in the last `days` days."""
    since = now - timedelta(days=days)
    rows = await session.scalars(select(Peer).where(Peer.last_problem_at >= since))
    penalties: dict[str, float] = {}
    for peer in rows:
        penalty = min(MAX_UNRESPONSIVE_PENALTY, PENALTY_PER_UNRESPONSIVE * peer.unresponsive)
        if peer.rejected:
            penalty = max(penalty, PEER_BLOCK)
        if penalty:
            penalties[peer.username] = penalty
    return penalties
