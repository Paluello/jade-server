from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import func, select, true
from sse_starlette.sse import EventSourceResponse

from jade_server.clients.musicbrainz import CatalogUnavailable, NotFound, pick_default_edition
from jade_server.deps import ServicesDep, SessionDep, UserDep, WorkerDep, api_error
from jade_server.matching import find_owned
from jade_server.models import Request, RequestState, User
from jade_server.serialize import request_json
from jade_server.worker import ActionError

router = APIRouter()


class NewRequest(BaseModel):
    release_group_id: str = Field(alias="releaseGroupId")
    release_id: str | None = Field(default=None, alias="releaseId")
    # The person saw "already in your library" and wants this album anyway (another edition, say).
    force: bool = False


class PickBody(BaseModel):
    candidate_id: int = Field(alias="candidateId")


class RejectBody(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    try_another: bool = Field(default=False, alias="tryAnother")


def _visible(user: User):
    return true() if user.is_admin else Request.user_id == user.id


async def _load(session: SessionDep, user: User, request_id: int) -> Request:
    request = await session.get(Request, request_id)
    if request is None or (request.user_id != user.id and not user.is_admin):
        raise api_error(404, "not_found", "Request not found")
    return request


@router.post("/requests")
async def create_request(
    body: NewRequest, services: ServicesDep, session: SessionDep, user: UserDep, worker: WorkerDep
) -> dict:
    existing = await session.scalar(
        select(Request)
        .where(Request.release_group_id == body.release_group_id, Request.state.in_(RequestState.ALIVE))
        .order_by(Request.id)
        .limit(1)
    )
    if existing:
        return {"created": False, "request": request_json(existing, services.settings.coverart_url)}
    try:
        release_id = body.release_id
        if release_id is None:
            album = await services.musicbrainz.album(body.release_group_id)
            release_id = pick_default_edition(album["editions"])
            if release_id is None:
                raise api_error(422, "no_edition", "This album has no edition to download")
        release = await services.musicbrainz.release(release_id)
    except NotFound as error:
        raise api_error(404, "not_found", "Album not found on MusicBrainz") from error
    except CatalogUnavailable as error:
        raise api_error(502, "catalog_unavailable", "MusicBrainz is not answering, try again later") from error
    if not body.force:
        owned = await find_owned(session, services, body.release_group_id, release["artist"], release["title"])
        if owned:
            raise api_error(
                409,
                "already_in_library",
                f"{owned.artist} – {owned.name} is already in the library",
                album=owned.json(),
            )
    if release["releaseGroupId"] and release["releaseGroupId"] != body.release_group_id:
        raise api_error(422, "edition_mismatch", "This edition belongs to another album")
    if not release["tracks"]:
        raise api_error(422, "no_tracks", "This edition has no track list on MusicBrainz")
    request = Request(
        user_id=user.id,
        release_group_id=body.release_group_id,
        release_id=release["id"],
        artist=release["artist"],
        artist_id=release["artistId"],
        album_artist=release.get("mainArtist") or release["artist"],
        title=release["title"],
        year=release["year"],
        track_count=len(release["tracks"]),
        tracks=release["tracks"],
        state=RequestState.QUEUED,
        allow_duplicate=body.force,
    )
    session.add(request)
    await session.commit()
    await session.refresh(request)
    worker.publish(request)
    worker.wake()
    return {"created": True, "request": request_json(request, services.settings.coverart_url)}


@router.get("/requests")
async def list_requests(services: ServicesDep, session: SessionDep, user: UserDep) -> dict:
    rows = await session.scalars(select(Request).where(_visible(user)).order_by(Request.updated_at.desc()).limit(500))
    return {"requests": [request_json(r, services.settings.coverart_url) for r in rows.unique()]}


@router.get("/requests/summary")
async def summary(session: SessionDep, user: UserDep) -> dict:
    rows = await session.execute(
        select(Request.state, func.count()).where(Request.user_id == user.id).group_by(Request.state)
    )
    counts = dict(rows.all())
    return {
        "awaitingApproval": counts.get(RequestState.AWAITING_APPROVAL, 0),
        "needsPick": counts.get(RequestState.NEEDS_PICK, 0),
        "active": sum(counts.get(s, 0) for s in RequestState.WORKING),
        "failed": counts.get(RequestState.FAILED, 0),
    }


@router.get("/requests/{request_id}")
async def get_request(request_id: int, services: ServicesDep, session: SessionDep, user: UserDep) -> dict:
    request = await _load(session, user, request_id)
    return request_json(request, services.settings.coverart_url, include_candidates=True)


async def _act(request_id: int, services, session, user, worker, action, *args) -> dict:
    request = await _load(session, user, request_id)
    try:
        await action(session, request, *args)
    except ActionError as error:
        raise api_error(error.status, error.code, error.message) from error
    await session.commit()
    await session.refresh(request)
    worker.publish(request)
    return request_json(request, services.settings.coverart_url, include_candidates=True)


@router.post("/requests/{request_id}/approve")
async def approve(request_id: int, services: ServicesDep, session: SessionDep, user: UserDep, worker: WorkerDep):
    return await _act(request_id, services, session, user, worker, worker.approve)


@router.post("/requests/{request_id}/reject")
async def reject(
    request_id: int, body: RejectBody, services: ServicesDep, session: SessionDep, user: UserDep, worker: WorkerDep
):
    return await _act(request_id, services, session, user, worker, worker.reject, body.reason, body.try_another)


@router.post("/requests/{request_id}/pick")
async def pick(
    request_id: int, body: PickBody, services: ServicesDep, session: SessionDep, user: UserDep, worker: WorkerDep
):
    return await _act(request_id, services, session, user, worker, worker.pick, body.candidate_id)


@router.post("/requests/{request_id}/retry")
async def retry(request_id: int, services: ServicesDep, session: SessionDep, user: UserDep, worker: WorkerDep):
    return await _act(request_id, services, session, user, worker, worker.retry)


@router.delete("/requests/{request_id}")
async def cancel(request_id: int, services: ServicesDep, session: SessionDep, user: UserDep, worker: WorkerDep):
    return await _act(request_id, services, session, user, worker, worker.cancel)


@router.get("/events")
async def events(services: ServicesDep, user: UserDep) -> EventSourceResponse:
    subscriber = services.events.subscribe(user.id, user.is_admin)

    async def stream():
        try:
            yield {"event": "ready", "data": "{}"}
            while True:
                event, data = await subscriber.queue.get()
                yield {"event": event, "data": json.dumps(data)}
        except asyncio.CancelledError:
            raise
        finally:
            services.events.unsubscribe(subscriber)

    return EventSourceResponse(stream(), ping=20)
