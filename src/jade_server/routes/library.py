from __future__ import annotations

import asyncio
from collections import Counter

from fastapi import APIRouter, Request
from sqlalchemy import func, select

from jade_server.deps import SessionDep, UserDep, api_error
from jade_server.library import LibraryIndexer, last_indexed
from jade_server.models import ArtistProfile, LibraryTrackRow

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
