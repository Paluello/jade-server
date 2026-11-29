from __future__ import annotations

import random
from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from jade_server.deps import ServicesDep, SessionDep, UserDep, api_error
from jade_server.models import HiddenItem
from jade_server.recommend import for_you, load_snapshot, loose, radio, rediscover, top_artists, track_json

router = APIRouter()


def _answer(snap, picks, now, learning: bool) -> dict:
    if picks:
        status = "ok"
    elif learning:
        status = "learning"
    else:
        status = "empty"
    return {
        "status": status,
        "generatedAt": now.isoformat() + "Z",
        "tracks": [track_json(snap, track_id, because) for track_id, because in picks],
    }


@router.get("/suggestions/for-you")
async def suggestions_for_you(
    session: SessionDep, user: UserDep, services: ServicesDep, limit: int = Query(default=50, ge=1, le=100)
) -> dict:
    """ "Per te": the same mix all day, a new one each day. "learning" means there aren't enough plays yet."""
    now = services.clock()
    snap = await load_snapshot(session, user.id, now)
    rng = random.Random(f"{user.id}:{now.date().isoformat()}")
    picks = for_you(snap, now, limit, rng)
    return _answer(snap, picks, now, learning=not top_artists(snap))


@router.get("/suggestions/rediscover")
async def suggestions_rediscover(
    session: SessionDep, user: UserDep, services: ServicesDep, limit: int = Query(default=30, ge=1, le=100)
) -> dict:
    """ "Riscopri": songs you loved and haven't played for at least three months."""
    now = services.clock()
    snap = await load_snapshot(session, user.id, now)
    return _answer(snap, rediscover(snap, now, limit), now, learning=not top_artists(snap))


@router.get("/suggestions/radio")
async def suggestions_radio(
    session: SessionDep,
    user: UserDep,
    services: ServicesDep,
    track_id: str | None = Query(default=None, alias="trackId"),
    album_id: str | None = Query(default=None, alias="albumId"),
    artist: str | None = Query(default=None, max_length=300),
    limit: int = Query(default=50, ge=1, le=100),
) -> dict:
    """A radio from a song, an album or an artist (by name). Different each time."""
    if not (track_id or album_id or artist):
        raise api_error(400, "no_seed", "Give a song, an album or an artist")
    now = services.clock()
    snap = await load_snapshot(session, user.id, now)
    seed_tracks: list[str] = []
    seed_artists: list[str] = []
    if track_id:
        if track_id not in snap.tracks:
            raise api_error(404, "not_found", "This song is not in the library index yet")
        seed_tracks.append(track_id)
    if album_id:
        album_tracks = [t for t in snap.tracks.values() if t.album_id == album_id]
        if not album_tracks:
            raise api_error(404, "not_found", "This album is not in the library index yet")
        seed_artists.extend({t.artist_key for t in album_tracks})
    if artist:
        wanted = loose(artist)
        keys = {k for k, name in snap.artist_names.items() if loose(name) == wanted}
        if not keys:
            raise api_error(404, "not_found", "This artist is not in the library index yet")
        seed_artists.extend(keys)
    picks = radio(snap, seed_tracks, seed_artists, limit, random.Random())
    return _answer(snap, picks, now, learning=False)


class HideIn(BaseModel):
    kind: Literal["track", "album", "artist"]
    key: str = Field(min_length=1, max_length=300, description="Song or album id; for an artist, its name")
    label: str = Field(default="", max_length=300)


def _key(kind: str, key: str) -> str:
    return loose(key) if kind == "artist" else key


@router.get("/suggestions/hidden")
async def hidden_list(session: SessionDep, user: UserDep) -> dict:
    items = await session.scalars(
        select(HiddenItem).where(HiddenItem.user_id == user.id).order_by(HiddenItem.created_at.desc())
    )
    return {"items": [{"kind": i.kind, "key": i.key, "label": i.label} for i in items]}


@router.post("/suggestions/hidden")
async def hide(body: HideIn, session: SessionDep, user: UserDep) -> dict:
    """ "Non mi interessa": never suggest this song, album or artist again (until it is shown again)."""
    await session.merge(HiddenItem(user_id=user.id, kind=body.kind, key=_key(body.kind, body.key), label=body.label))
    await session.commit()
    return {"hidden": True}


@router.delete("/suggestions/hidden")
async def unhide(
    session: SessionDep,
    user: UserDep,
    kind: Literal["track", "album", "artist"],
    key: str = Query(min_length=1, max_length=300),
) -> dict:
    await session.execute(
        delete(HiddenItem).where(
            HiddenItem.user_id == user.id, HiddenItem.kind == kind, HiddenItem.key == _key(kind, key)
        )
    )
    await session.commit()
    return {"hidden": False}
