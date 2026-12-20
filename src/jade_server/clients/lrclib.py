"""LRCLIB (https://lrclib.net): a free, open archive of song lyrics, synced and plain.

Only the song's title, artist, album and length are sent. Calls are spaced out (one a second by
default), because the archive is run by volunteers.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from jade_server.clients.musicbrainz import USER_AGENT, RateLimiter


class LyricsUnavailable(Exception):
    """LRCLIB can't be reached or is overloaded: try again later."""


@dataclass(frozen=True)
class LrclibLyrics:
    id: int
    track_name: str
    artist_name: str
    album_name: str
    duration_seconds: float | None
    instrumental: bool
    plain: str | None
    synced: str | None

    @property
    def has_text(self) -> bool:
        return bool((self.synced or "").strip() or (self.plain or "").strip())


def _parse(item: dict) -> LrclibLyrics:
    return LrclibLyrics(
        id=int(item.get("id") or 0),
        track_name=item.get("trackName") or item.get("name") or "",
        artist_name=item.get("artistName") or "",
        album_name=item.get("albumName") or "",
        duration_seconds=float(item["duration"]) if item.get("duration") else None,
        instrumental=bool(item.get("instrumental")),
        plain=item.get("plainLyrics"),
        synced=item.get("syncedLyrics"),
    )


class LrclibClient:
    ATTEMPTS = 3

    def __init__(
        self, base_url: str = "https://lrclib.net", http: httpx.AsyncClient | None = None, interval: float = 1.0
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = http or httpx.AsyncClient(timeout=20)
        self.limiter = RateLimiter(interval)

    async def _get(self, path: str, params: dict[str, str]) -> httpx.Response | None:
        last_error = ""
        for _ in range(self.ATTEMPTS):
            await self.limiter.wait()
            try:
                response = await self.http.get(self.base_url + path, params=params, headers={"User-Agent": USER_AGENT})
            except httpx.TransportError as error:
                last_error = str(error) or type(error).__name__
                continue
            if response.status_code == 404:
                return None
            if response.status_code in (429, 500, 502, 503, 504):
                last_error = f"HTTP {response.status_code}"
                continue
            if response.status_code >= 400:
                # A song LRCLIB refuses (odd characters, a length out of range): treat it as not found.
                return None
            return response
        raise LyricsUnavailable(last_error)

    async def get(
        self, *, title: str, artist: str, album: str | None, duration_seconds: float | None
    ) -> LrclibLyrics | None:
        """The lyrics of exactly this song: LRCLIB matches title, artist, album and a length within 2 seconds."""
        if not title.strip() or not artist.strip():
            return None
        params = {"track_name": title, "artist_name": artist}
        if album:
            params["album_name"] = album
        if duration_seconds and 1 <= duration_seconds <= 3600:
            params["duration"] = str(round(duration_seconds))
        response = await self._get("/api/get", params)
        if response is None:
            return None
        return _parse(response.json())

    async def search(self, *, title: str, artist: str) -> list[LrclibLyrics]:
        """Every version LRCLIB has for a title and artist (other albums, other lengths)."""
        if not title.strip() or not artist.strip():
            return []
        response = await self._get("/api/search", {"track_name": title, "artist_name": artist})
        if response is None:
            return []
        data = response.json()
        return [_parse(item) for item in data if isinstance(item, dict)] if isinstance(data, list) else []
