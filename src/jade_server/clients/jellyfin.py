"""The few Jellyfin endpoints Jade-Server needs."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from jade_server import __version__


class JellyfinError(Exception):
    pass


class InvalidCredentials(JellyfinError):
    pass


class JellyfinUnreachable(JellyfinError):
    pass


@dataclass(frozen=True)
class JellyfinUser:
    id: str
    name: str
    is_admin: bool


@dataclass(frozen=True)
class LibraryAlbum:
    name: str
    artist: str
    release_group_id: str | None
    release_id: str | None


def _loose(text: str) -> str:
    return "".join(c for c in (text or "").casefold() if c.isalnum())


AUTH = f'MediaBrowser Client="Jade-Server", Device="Jade-Server", DeviceId="jade-server", Version="{__version__}"'


class JellyfinClient:
    def __init__(self, base_url: str, api_key: str = "", http: httpx.AsyncClient | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.http = http or httpx.AsyncClient(timeout=15)

    def _headers(self, token: str | None = None) -> dict[str, str]:
        value = AUTH + (f', Token="{token}"' if token else "")
        return {"Authorization": value}

    async def _request(self, method: str, path: str, *, token: str | None = None, **kwargs) -> httpx.Response:
        try:
            return await self.http.request(method, self.base_url + path, headers=self._headers(token), **kwargs)
        except httpx.TransportError as error:
            raise JellyfinUnreachable(str(error)) from error

    async def ping(self) -> bool:
        try:
            response = await self._request("GET", "/System/Info/Public", timeout=3)
        except JellyfinUnreachable:
            return False
        return response.status_code == 200

    async def authenticate(self, username: str, password: str) -> JellyfinUser:
        response = await self._request("POST", "/Users/AuthenticateByName", json={"Username": username, "Pw": password})
        if response.status_code in (400, 401, 403):
            raise InvalidCredentials()
        if response.status_code >= 500:
            raise JellyfinUnreachable(f"HTTP {response.status_code}")
        response.raise_for_status()
        user = response.json()["User"]
        return JellyfinUser(
            id=user["Id"], name=user["Name"], is_admin=bool(user.get("Policy", {}).get("IsAdministrator", False))
        )

    async def user_from_token(self, token: str) -> JellyfinUser:
        """The user behind a Jellyfin access token (the app's own session), checked on Jellyfin itself."""
        response = await self._request("GET", "/Users/Me", token=token)
        if response.status_code in (400, 401, 403):
            raise InvalidCredentials()
        if response.status_code >= 500:
            raise JellyfinUnreachable(f"HTTP {response.status_code}")
        response.raise_for_status()
        user = response.json()
        return JellyfinUser(
            id=user["Id"], name=user["Name"], is_admin=bool(user.get("Policy", {}).get("IsAdministrator", False))
        )

    async def refresh_library(self) -> None:
        """Scans only the music libraries (a full scan also walks films and series and can take an hour)."""
        music_ids: list[str] = []
        folders = await self._request("GET", "/Library/VirtualFolders", token=self.api_key)
        if folders.status_code == 200:
            music_ids = [f["ItemId"] for f in folders.json() if f.get("CollectionType") == "music" and f.get("ItemId")]
        if not music_ids:
            response = await self._request("POST", "/Library/Refresh", token=self.api_key)
            if response.status_code >= 400:
                raise JellyfinError(f"Library refresh failed: HTTP {response.status_code}")
            return
        for item_id in music_ids:
            response = await self._request(
                "POST",
                f"/Items/{item_id}/Refresh",
                token=self.api_key,
                params={"Recursive": "true", "MetadataRefreshMode": "Default", "ImageRefreshMode": "Default"},
            )
            if response.status_code >= 400:
                raise JellyfinError(f"Library refresh failed: HTTP {response.status_code}")

    async def albums_by_artist(self, name: str) -> list[LibraryAlbum]:
        """Albums in the library by an artist (matched by name), with their MusicBrainz ids when tagged."""
        if not self.api_key:
            return []
        response = await self._request(
            "GET", "/Artists/AlbumArtists", token=self.api_key, params={"SearchTerm": name, "Limit": "10"}
        )
        if response.status_code >= 400:
            return []
        wanted = _loose(name)
        ids = [a["Id"] for a in response.json().get("Items", []) if _loose(a.get("Name", "")) == wanted]
        if not ids:
            return []
        return await self._albums({"AlbumArtistIds": ",".join(ids), "Limit": "500"})

    async def search_albums(self, term: str, limit: int = 50) -> list[LibraryAlbum]:
        """Albums in the library matching a search term, with their MusicBrainz ids when tagged."""
        if not self.api_key:
            return []
        return await self._albums({"SearchTerm": term, "Limit": str(limit)})

    async def _albums(self, params: dict[str, str]) -> list[LibraryAlbum]:
        response = await self._request(
            "GET",
            "/Items",
            token=self.api_key,
            params={"IncludeItemTypes": "MusicAlbum", "Recursive": "true", "Fields": "ProviderIds", **params},
        )
        if response.status_code >= 400:
            return []
        albums = []
        for item in response.json().get("Items", []):
            ids = item.get("ProviderIds") or {}
            albums.append(
                LibraryAlbum(
                    name=item.get("Name", ""),
                    artist=item.get("AlbumArtist") or ", ".join(item.get("Artists") or []),
                    release_group_id=ids.get("MusicBrainzReleaseGroup"),
                    release_id=ids.get("MusicBrainzAlbum"),
                )
            )
        return albums
