from __future__ import annotations

import asyncio
from collections import Counter

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from jade_server import checkup
from jade_server.clients.jellyfin import JellyfinError
from jade_server.deps import SessionDep, UserDep, api_error
from jade_server.library import LibraryIndexer, last_indexed
from jade_server.models import ArtistProfile, LibraryTrackRow
from jade_server.models import Request as JadeRequest

router = APIRouter()


def _indexer(request: Request) -> LibraryIndexer:
    return request.app.state.indexer


@router.get("/library/health")
async def library_health(request: Request, session: SessionDep, user: UserDep) -> dict:
    """How much of the library is linked to MusicBrainz: suggestions only know songs with ids in their tags."""
    rows = (
        await session.execute(
            select(
                LibraryTrackRow.album,
                LibraryTrackRow.album_artist,
                LibraryTrackRow.recording_mbid,
                LibraryTrackRow.artist_mbids,
                LibraryTrackRow.release_group_mbid,
            )
        )
    ).all()
    artists: set[str] = set()
    unlinked: Counter[tuple[str, str]] = Counter()
    for row in rows:
        artists.update(row.artist_mbids or [])
        if not row.artist_mbids and not row.recording_mbid:
            unlinked[(row.album or "", row.album_artist or "")] += 1
    profiled = await session.scalar(
        select(func.count()).select_from(ArtistProfile).where(ArtistProfile.mbid.in_(artists), ~ArtistProfile.missing)
    )
    indexed = await last_indexed(session)
    return {
        "tracks": len(rows),
        "linked": {
            "recording": sum(1 for r in rows if r.recording_mbid),
            "artist": sum(1 for r in rows if r.artist_mbids),
            "releaseGroup": sum(1 for r in rows if r.release_group_mbid),
        },
        "artists": {"total": len(artists), "profiled": profiled or 0},
        "unlinkedAlbums": [
            {"album": album, "albumArtist": artist, "tracks": count}
            for (album, artist), count in unlinked.most_common(20)
        ],
        "indexedAt": indexed.isoformat() + "Z" if indexed else None,
        "indexing": _indexer(request).running,
    }


@router.post("/library/index", status_code=202)
async def index_now(request: Request, user: UserDep) -> dict:
    """Starts the library index now instead of waiting for the next round (administrators only)."""
    if not user.is_admin:
        raise api_error(403, "admin_only", "Only a Jellyfin administrator can do this")
    indexer = _indexer(request)
    if indexer.running:
        raise api_error(409, "busy", "The library is already being indexed")
    request.app.state.index_task = asyncio.create_task(indexer.run_once())
    return {"started": True}


# ----- checkup -----


AFTER_CHANGE_SECONDS = 120


class MoveBody(BaseModel):
    folders: list[str] = Field(min_length=1, max_length=200)
    # The app shows what will move and asks first; this says it did.
    confirm: bool = False


class RestoreBody(BaseModel):
    batch: str
    folder: str


def _admin(user) -> None:
    if not user.is_admin:
        raise api_error(403, "admin_only", "Only a Jellyfin administrator can do this")


async def _after_change(request: Request) -> None:
    """Jellyfin rescans, then the index is rebuilt, so the checkup shows the library as it is now."""
    services = request.app.state.services
    try:
        await services.jellyfin.refresh_library()
    except JellyfinError:
        pass
    indexer = _indexer(request)

    async def later() -> None:
        # Jellyfin needs a moment to rescan before the index can see the change.
        await indexer.sleep(AFTER_CHANGE_SECONDS)
        if not indexer.running:
            await indexer.run_once()

    request.app.state.index_task = asyncio.create_task(later())


@router.get("/library/checkup")
async def library_checkup(request: Request, session: SessionDep, user: UserDep) -> dict:
    """Albums that are in the library more than once, Jade imports that lost songs, requests stuck for a day."""
    _admin(user)
    services = request.app.state.services
    report = await checkup.build(session, services.settings, services.clock())
    indexed = await last_indexed(session)
    report["indexedAt"] = indexed.isoformat() + "Z" if indexed else None
    report["indexing"] = _indexer(request).running
    report["trashDays"] = services.settings.trash_days
    return report


@router.post("/library/checkup/move-to-trash")
async def move_to_trash(body: MoveBody, request: Request, session: SessionDep, user: UserDep) -> dict:
    """Moves the copies the person chose into Jade-Server's trash (kept for `trash_days`, then deleted)."""
    _admin(user)
    if not body.confirm:
        raise api_error(400, "confirm_required", "Moving files needs an explicit confirmation")
    services = request.app.state.services
    now = services.clock()
    report = await checkup.build(session, services.settings, now)
    try:
        moved = await asyncio.to_thread(checkup.move_copies, services.settings, report, body.folders, now)
    except checkup.CheckupError as error:
        raise api_error(error.status, error.code, error.message) from error
    music_dir = services.settings.music_dir
    paths = {str(music_dir / m["folder"]): m for m in moved}
    for r in await session.scalars(select(JadeRequest).where(JadeRequest.library_path.in_(list(paths)))):
        m = paths[r.library_path]
        r.trash_path = str(services.settings.trash_dir / m["batch"] / m["folder"])
        r.library_path = None
    await session.commit()
    await _after_change(request)
    return {"moved": moved}


@router.get("/library/trash")
async def library_trash(request: Request, user: UserDep) -> dict:
    _admin(user)
    services = request.app.state.services
    return {"items": checkup.list_trash(services.settings, services.clock())}


@router.post("/library/trash/restore")
async def restore_from_trash(body: RestoreBody, request: Request, user: UserDep) -> dict:
    _admin(user)
    services = request.app.state.services
    try:
        folder = await asyncio.to_thread(checkup.restore, services.settings, body.batch, body.folder)
    except checkup.CheckupError as error:
        raise api_error(error.status, error.code, error.message) from error
    await _after_change(request)
    return {"restored": folder}


@router.get("/library/sound")
async def library_sound(request: Request, session: SessionDep, user: UserDep) -> dict:
    """How far the analysis of the audio files has got: mixes use what a song sounds like once it is analysed."""
    from jade_server.sound import summary

    keeper = getattr(request.app.state, "sound", None)
    return {**await summary(session), "enabled": keeper is not None, "running": bool(keeper and keeper.running)}
