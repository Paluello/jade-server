"""MusicBrainz catalog, at most one request per second as MusicBrainz asks."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from jade_server import __version__

USER_AGENT = f"JadeServer/{__version__} ( https://github.com/Paluello/jade-server )"


class CatalogUnavailable(Exception):
    pass


class NotFound(Exception):
    pass


class RateLimiter:
    """Spaces calls at least `interval` seconds apart, across all concurrent callers."""

    def __init__(
        self,
        interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.interval = interval
        self.clock = clock
        self.sleep = sleep
        self._lock = asyncio.Lock()
        self._last: float | None = None

    async def wait(self) -> None:
        async with self._lock:
            if self._last is not None:
                delay = self._last + self.interval - self.clock()
                if delay > 0:
                    await self.sleep(delay)
            self._last = self.clock()


def _artist_credit(credits: list[dict[str, Any]] | None) -> str:
    if not credits:
        return ""
    return "".join(c.get("name", c.get("artist", {}).get("name", "")) + c.get("joinphrase", "") for c in credits)


def _loose(text: str) -> str:
    return "".join(c for c in (text or "").casefold() if c.isalnum())


def _year(date: str | None) -> int | None:
    if date and len(date) >= 4 and date[:4].isdigit():
        return int(date[:4])
    return None


class MusicBrainzClient:
    def __init__(
        self,
        base_url: str = "https://musicbrainz.org/ws/2",
        coverart_url: str = "https://coverartarchive.org",
        http: httpx.AsyncClient | None = None,
        limiter: RateLimiter | None = None,
        photos_url: str = "https://api.deezer.com",
    ) -> None:
        self.photos_url = photos_url.rstrip("/")
        self._photos: dict[str, str | None] = {}
        self.base_url = base_url.rstrip("/")
        self.coverart_url = coverart_url.rstrip("/")
        self.http = http or httpx.AsyncClient(timeout=8, follow_redirects=True)
        self.limiter = limiter or RateLimiter()
        self.retry_delay = 1.0
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    ATTEMPTS = 4
    CACHE_SECONDS = 600
    CACHE_SIZE = 300

    async def _get(self, path: str, params: dict[str, str], cache: bool = True) -> dict[str, Any]:
        """GET with the rate limit, a short cache, and retries: MusicBrainz often answers 503 when busy."""
        params = {**params, "fmt": "json"}
        key = path + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        cached = self._cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        last_error = "unreachable"
        for attempt in range(self.ATTEMPTS):
            if attempt:
                await self.limiter.sleep(self.retry_delay * attempt)
            await self.limiter.wait()
            try:
                response = await self.http.get(self.base_url + path, params=params, headers={"User-Agent": USER_AGENT})
            except httpx.TransportError as error:
                last_error = str(error) or type(error).__name__
                continue
            if response.status_code == 404:
                raise NotFound(path)
            if response.status_code in (429, 500, 502, 503, 504):
                last_error = f"HTTP {response.status_code}"
                continue
            response.raise_for_status()
            data = response.json()
            if not cache:
                return data
            if len(self._cache) >= self.CACHE_SIZE:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = (time.monotonic() + self.CACHE_SECONDS, data)
            return data
        raise CatalogUnavailable(last_error)

    def cover_url(self, release_group_id: str, size: int = 250) -> str:
        return f"{self.coverart_url}/release-group/{release_group_id}/front-{size}"

    def _album(self, rg: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": rg["id"],
            "title": rg.get("title", ""),
            "artist": _artist_credit(rg.get("artist-credit")),
            "artistId": (rg.get("artist-credit") or [{}])[0].get("artist", {}).get("id"),
            "year": _year(rg.get("first-release-date")),
            "type": rg.get("primary-type"),
            "secondaryTypes": rg.get("secondary-types", []),
            "coverUrl": self.cover_url(rg["id"]),
        }

    async def search_albums(self, query: str, limit: int = 25) -> list[dict[str, Any]]:
        data = await self._get("/release-group", {"query": query, "limit": str(limit)})
        return [self._album(rg) for rg in data.get("release-groups", [])]

    async def search_artists(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        data = await self._get("/artist", {"query": query, "limit": str(limit)})
        artists = [
            {
                "id": a["id"],
                "name": a.get("name", ""),
                "disambiguation": a.get("disambiguation") or None,
                "country": a.get("country"),
                "imageUrl": None,
            }
            for a in data.get("artists", [])
        ]
        photos = await self.artist_photos(query)
        for artist in artists[:5]:
            artist["imageUrl"] = photos.get(_loose(artist["name"])) or await self.artist_photo(artist["name"])
        return artists

    async def search_tracks(self, query: str, limit: int = 25) -> list[dict[str, Any]]:
        """Songs, each with the album it comes from (studio album first, then the oldest release)."""
        data = await self._get("/recording", {"query": query, "limit": str(limit)})
        songs: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for rec in data.get("recordings", []):
            groups = []
            for release in rec.get("releases") or []:
                rg = release.get("release-group") or {}
                if rg.get("id"):
                    groups.append((rg, release.get("date") or ""))
            if not groups:
                continue

            def rank(item: tuple[dict[str, Any], str]) -> tuple[bool, bool, str]:
                rg, date = item
                return (rg.get("primary-type") != "Album", bool(rg.get("secondary-types")), date or "9999")

            rg, date = min(groups, key=rank)
            artist = _artist_credit(rec.get("artist-credit"))
            key = (_loose(rec.get("title", "")), rg["id"])
            if key in seen:
                continue
            seen.add(key)
            album = self._album(
                {
                    **rg,
                    "artist-credit": rec.get("artist-credit"),
                    "first-release-date": rg.get("first-release-date") or date,
                }
            )
            songs.append(
                {
                    "id": rec["id"],
                    "title": rec.get("title", ""),
                    "artist": artist,
                    "lengthMs": rec.get("length"),
                    "album": album,
                }
            )
        return songs

    async def artist_photos(self, query: str) -> dict[str, str]:
        """Artist photos by name, from Deezer's public search (MusicBrainz has no images). Never fails."""
        if not self.photos_url:
            return {}
        try:
            response = await self.http.get(
                self.photos_url + "/search/artist", params={"q": query, "limit": "25"}, timeout=5
            )
            items = response.json().get("data", []) if response.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            return {}
        photos: dict[str, str] = {}
        for item in items:
            name, picture = _loose(item.get("name", "")), item.get("picture_medium") or item.get("picture")
            if name and picture and "/artist//" not in picture and name not in photos:
                photos[name] = picture
        return photos

    async def artist_photo(self, name: str) -> str | None:
        key = _loose(name)
        if key not in self._photos:
            self._photos[key] = (await self.artist_photos(name)).get(key)
        return self._photos[key]

    async def artist(self, artist_id: str) -> dict[str, Any]:
        info = await self._get(f"/artist/{artist_id}", {})
        groups = await self._get("/release-group", {"artist": artist_id, "type": "album|ep", "limit": "100"})
        albums = [self._album(rg) for rg in groups.get("release-groups", [])]
        # Studio albums first (no secondary type such as Live or Compilation), newest first.
        albums.sort(key=lambda a: (bool(a["secondaryTypes"]), -(a["year"] or 0)))
        name = info.get("name", "")
        return {"id": info["id"], "name": name, "imageUrl": await self.artist_photo(name), "albums": albums}

    async def artist_profile(self, artist_id: str) -> dict[str, Any]:
        """Tags, genres and links to other artists (band members, collaborations...), for suggestions.
        Not kept in the short cache: the library index stores it in the database."""
        data = await self._get(f"/artist/{artist_id}", {"inc": "tags+genres+artist-rels"}, cache=False)
        relations = []
        for rel in data.get("relations") or []:
            target = rel.get("artist") or {}
            if rel.get("target-type") == "artist" and target.get("id"):
                relations.append(
                    {
                        "type": rel.get("type", ""),
                        "direction": rel.get("direction", "forward"),
                        "id": target["id"],
                        "name": target.get("name", ""),
                    }
                )
        return {
            "id": data.get("id", artist_id),
            "name": data.get("name", ""),
            "tags": [{"name": t["name"], "count": t.get("count", 0)} for t in data.get("tags") or [] if t.get("name")],
            "genres": [
                {"name": g["name"], "count": g.get("count", 0)} for g in data.get("genres") or [] if g.get("name")
            ],
            "relations": relations,
        }

    async def album(self, release_group_id: str) -> dict[str, Any]:
        rg = await self._get(f"/release-group/{release_group_id}", {"inc": "artist-credits"})
        releases = await self._get(
            "/release", {"release-group": release_group_id, "inc": "media+recordings", "limit": "100"}
        )
        editions = [self._edition(r) for r in releases.get("releases", [])]
        album = self._album(rg)
        album["editions"] = editions
        album["defaultEditionId"] = pick_default_edition(editions)
        return album

    def _edition(self, release: dict[str, Any]) -> dict[str, Any]:
        tracks = _tracks(release)
        return {
            "id": release["id"],
            "title": release.get("title", ""),
            "date": release.get("date"),
            "country": release.get("country"),
            "status": release.get("status"),
            "disambiguation": release.get("disambiguation") or None,
            "formats": sorted({m.get("format") or "?" for m in release.get("media", [])}),
            "trackCount": len(tracks),
            "tracks": tracks,
        }

    async def release(self, release_id: str) -> dict[str, Any]:
        """One edition with everything needed to tag it."""
        data = await self._get(f"/release/{release_id}", {"inc": "recordings+artist-credits+release-groups+media"})
        rg = data.get("release-group", {})
        credits = data.get("artist-credit") or []
        return {
            "id": data["id"],
            "title": data.get("title", ""),
            "artist": _artist_credit(credits),
            "artistId": (credits or [{}])[0].get("artist", {}).get("id"),
            # The first credited artist, by their own name: "Giorgio Canali" in "Giorgio Canali & Rossofuoco".
            "mainArtist": (credits or [{}])[0].get("artist", {}).get("name") or _artist_credit(credits),
            "year": _year(rg.get("first-release-date")) or _year(data.get("date")),
            "releaseGroupId": rg.get("id"),
            "tracks": _tracks(data),
        }

    async def cover(self, release_id: str, release_group_id: str | None = None) -> bytes | None:
        """Front cover (500 px) from the Cover Art Archive, or None."""
        urls = [f"{self.coverart_url}/release/{release_id}/front-500"]
        if release_group_id:
            urls.append(self.cover_url(release_group_id, 500))
        for url in urls:
            try:
                response = await self.http.get(url, headers={"User-Agent": USER_AGENT})
            except httpx.TransportError:
                continue
            if response.status_code == 200 and response.content:
                return response.content
        return None


def _tracks(release: dict[str, Any]) -> list[dict[str, Any]]:
    tracks = []
    for medium in release.get("media", []):
        disc = medium.get("position", 1)
        for track in medium.get("tracks", []) or []:
            recording = track.get("recording") or {}
            tracks.append(
                {
                    "disc": disc,
                    "position": track.get("position") or len(tracks) + 1,
                    "title": track.get("title") or recording.get("title", ""),
                    "lengthMs": track.get("length") or recording.get("length"),
                    "recordingId": recording.get("id"),
                    "artist": _artist_credit(track.get("artist-credit") or recording.get("artist-credit")),
                }
            )
    tracks.sort(key=lambda t: (t["disc"], t["position"]))
    return tracks


def pick_default_edition(editions: list[dict[str, Any]]) -> str | None:
    """The edition most people have: official, with the most common track count, earliest date."""
    if not editions:
        return None
    official = [e for e in editions if e.get("status") == "Official" and e["trackCount"] > 0] or editions
    common = Counter(e["trackCount"] for e in official).most_common(1)[0][0]
    pool = [e for e in official if e["trackCount"] == common]
    pool.sort(key=lambda e: (e.get("date") is None, e.get("date") or ""))
    return pool[0]["id"]
