from __future__ import annotations

import re
import unicodedata
from typing import Literal

from fastapi import APIRouter, Query
from sqlalchemy import select

from jade_server.clients.musicbrainz import CatalogUnavailable, NotFound
from jade_server.deps import ServicesDep, SessionDep, UserDep, api_error
from jade_server.models import Request, RequestState

router = APIRouter(prefix="/catalog")


def _normal(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _title(text: str) -> str:
    """Album title without "(Remastered)", "[Deluxe]" and similar."""
    return _normal(re.sub(r"[(\[][^)\]]*[)\]]", " ", text or ""))


async def _mark(
    albums: list[dict], query: str, services: ServicesDep, session: SessionDep, *, by_artist: bool = False
) -> list[dict]:
    """Adds inLibrary (found in Jellyfin) and requestId (already asked for) to each album.

    With by_artist, `query` is the artist's name and the library is read by artist, so titles alone match."""
    ids = [a["id"] for a in albums]
    requested = {}
    if ids:
        rows = await session.execute(
            select(Request.release_group_id, Request.id, Request.state)
            .where(Request.release_group_id.in_(ids), Request.state.in_(RequestState.ALIVE))
            .order_by(Request.id)
        )
        requested = {rg: (rid, state) for rg, rid, state in rows}
    try:
        if by_artist:
            library = await services.jellyfin.albums_by_artist(query)
        else:
            library = await services.jellyfin.search_albums(query)
    except Exception:  # noqa: BLE001 - marking is a nicety, never a reason to fail the search
        library = []
    by_id = {a.release_group_id for a in library if a.release_group_id}
    by_name = {(_normal(a.artist), _title(a.name)) for a in library}
    titles = {_title(a.name) for a in library}
    for album in albums:
        same_title = _title(album["title"]) in titles if by_artist else False
        album["inLibrary"] = (
            album["id"] in by_id or same_title or (_normal(album["artist"]), _title(album["title"])) in by_name
        )
        found = requested.get(album["id"])
        album["requestId"] = found[0] if found else None
        album["requestState"] = found[1] if found else None
    return albums


@router.get("/search")
async def search(
    services: ServicesDep,
    session: SessionDep,
    _user: UserDep,
    q: str = Query(min_length=1, max_length=200),
    type: Literal["album", "artist", "track"] = "album",
) -> dict:
    try:
        if type == "artist":
            return {"artists": await services.musicbrainz.search_artists(q)}
        if type == "track":
            songs = await services.musicbrainz.search_tracks(q)
            await _mark([song["album"] for song in songs], q, services, session)
            return {"tracks": songs}
        albums = await services.musicbrainz.search_albums(q)
    except CatalogUnavailable as error:
        raise api_error(502, "catalog_unavailable", "MusicBrainz is not answering, try again later") from error
    return {"albums": await _mark(albums, q, services, session)}


@router.get("/artists/{artist_id}")
async def artist(artist_id: str, services: ServicesDep, session: SessionDep, _user: UserDep) -> dict:
    try:
        data = await services.musicbrainz.artist(artist_id)
    except NotFound as error:
        raise api_error(404, "not_found", "Artist not found") from error
    except CatalogUnavailable as error:
        raise api_error(502, "catalog_unavailable", "MusicBrainz is not answering, try again later") from error
    data["albums"] = await _mark(data["albums"], data["name"], services, session, by_artist=True)
    return data


@router.get("/albums/{release_group_id}")
async def album(release_group_id: str, services: ServicesDep, session: SessionDep, _user: UserDep) -> dict:
    try:
        data = await services.musicbrainz.album(release_group_id)
    except NotFound as error:
        raise api_error(404, "not_found", "Album not found") from error
    except CatalogUnavailable as error:
        raise api_error(502, "catalog_unavailable", "MusicBrainz is not answering, try again later") from error
    marked = await _mark([data], f"{data['title']}", services, session)
    return marked[0]
