"""The few Jellyfin endpoints Jade-Server needs."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from jade_server import __version__


class JellyfinError(Exception):
    pass


class InvalidCredentials(JellyfinError):
    pass


class JellyfinUnreachable(JellyfinError):
    pass


class NotAdministrator(JellyfinError):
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


@dataclass(frozen=True)
class LibraryTrack:
    """A song in Jellyfin, with the MusicBrainz ids read from its tags (when it has them)."""

    id: str
    name: str
    album_id: str | None = None
    album: str | None = None
    album_artist: str | None = None
    artists: list[str] = field(default_factory=list)
    duration_seconds: float | None = None
    genres: list[str] = field(default_factory=list)
    recording_mbid: str | None = None
    artist_mbids: list[str] = field(default_factory=list)
    album_artist_mbids: list[str] = field(default_factory=list)
    release_group_mbid: str | None = None
    path: str | None = None
    # What Jellyfin says: True, False, or None for servers older than 10.9.
    has_lyrics: bool | None = None


@dataclass(frozen=True)
class SongLyrics:
    """A song's lyrics as Jellyfin serves them, with what the lyrics file says about itself."""

    lines: list[tuple[str, float | None]]
    is_synced: bool
    title: str | None = None
    artist: str | None = None
    length_seconds: float | None = None

    @property
    def text(self) -> str:
        return "\n".join(text for text, _ in self.lines)


@dataclass(frozen=True)
class UserTrackData:
    """What Jellyfin knows about one person and one song: plays from every app, and the heart."""

    track_id: str
    play_count: int
    last_played_at: datetime | None
    is_favorite: bool


_MBID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _mbids(value: str | None) -> list[str]:
    """Tags can hold several ids separated by "/" or ";": keep only well-formed ones, in order, once."""
    found = _MBID.findall((value or "").lower())
    return list(dict.fromkeys(found))


def _mbid(value: str | None) -> str | None:
    ids = _mbids(value)
    return ids[0] if ids else None


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    # Jellyfin sends 7 fractional digits; Python reads at most 6.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return None if parsed.year < 1900 else parsed


def track_from_item(item: dict) -> LibraryTrack:
    ids = item.get("ProviderIds") or {}
    ticks = item.get("RunTimeTicks")
    return LibraryTrack(
        id=item["Id"],
        name=item.get("Name", ""),
        album_id=item.get("AlbumId"),
        album=item.get("Album"),
        album_artist=item.get("AlbumArtist"),
        artists=list(item.get("Artists") or []),
        duration_seconds=ticks / 10_000_000 if ticks else None,
        genres=list(item.get("Genres") or []),
        # "MusicBrainzTrack" is often the id of the track on one release, not of the recording: the
        # library index checks it before using it.
        recording_mbid=_mbid(ids.get("MusicBrainzRecording")) or _mbid(ids.get("MusicBrainzTrack")),
        artist_mbids=_mbids(ids.get("MusicBrainzArtist")),
        album_artist_mbids=_mbids(ids.get("MusicBrainzAlbumArtist")),
        release_group_mbid=_mbid(ids.get("MusicBrainzReleaseGroup")),
        path=item.get("Path"),
        has_lyrics=item.get("HasLyrics") if isinstance(item.get("HasLyrics"), bool) else None,
    )


def lyrics_from_dto(data: dict) -> SongLyrics | None:
    meta = data.get("Metadata") or {}
    lines = []
    for line in data.get("Lyrics") or []:
        start = line.get("Start")
        lines.append((line.get("Text") or "", start / 10_000_000 if isinstance(start, int | float) else None))
    if not any(text.strip() for text, _ in lines):
        return None
    length = meta.get("Length")
    synced = bool(meta.get("IsSynced")) or any(start for _, start in lines)
    return SongLyrics(
        lines=lines,
        is_synced=synced,
        title=meta.get("Title") or None,
        artist=meta.get("Artist") or None,
        length_seconds=length / 10_000_000 if isinstance(length, int | float) and length > 0 else None,
    )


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

    async def _request(
        self, method: str, path: str, *, token: str | None = None, headers: dict[str, str] | None = None, **kwargs
    ) -> httpx.Response:
        try:
            return await self.http.request(
                method, self.base_url + path, headers={**self._headers(token), **(headers or {})}, **kwargs
            )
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

    async def public_info(self) -> dict:
        """{"ServerName", "Version", "Id", ...}: raises JellyfinUnreachable when this is not a Jellyfin."""
        response = await self._request("GET", "/System/Info/Public", timeout=3)
        try:
            data = response.json() if response.status_code == 200 else None
        except ValueError:
            data = None
        if not isinstance(data, dict) or not data.get("Id") or not data.get("Version"):
            raise JellyfinUnreachable("not a Jellyfin server")
        return data

    async def create_api_key(self, username: str, password: str, app: str = "Jade-Server") -> tuple[str, str]:
        """Signs in as an administrator, makes an API key (or finds the one made before) and signs out.

        Returns (the name of the account, the key). Raises InvalidCredentials, or NotAdministrator."""
        response = await self._request("POST", "/Users/AuthenticateByName", json={"Username": username, "Pw": password})
        if response.status_code in (400, 401, 403):
            raise InvalidCredentials()
        if response.status_code >= 400:
            raise JellyfinUnreachable(f"HTTP {response.status_code}")
        data = response.json()
        token, user = data["AccessToken"], data["User"]
        try:
            if not user.get("Policy", {}).get("IsAdministrator", False):
                raise NotAdministrator()
            key = await self._find_api_key(token, app)
            if key is None:
                created = await self._request("POST", "/Auth/Keys", token=token, params={"app": app})
                if created.status_code >= 400:
                    raise JellyfinError(f"API key: HTTP {created.status_code}")
                key = await self._find_api_key(token, app)
            if key is None:
                raise JellyfinError("Jellyfin made no API key")
            return user["Name"], key
        finally:
            try:
                await self._request("POST", "/Sessions/Logout", token=token)
            except JellyfinUnreachable:
                pass

    async def _find_api_key(self, token: str, app: str) -> str | None:
        response = await self._request("GET", "/Auth/Keys", token=token)
        if response.status_code >= 400:
            raise JellyfinError(f"API keys: HTTP {response.status_code}")
        keys = [k["AccessToken"] for k in response.json().get("Items", []) if k.get("AppName") == app]
        return keys[0] if keys else None

    async def music_folders(self) -> list[str]:
        """Where the music libraries are, as Jellyfin sees them. Needs an API key: raises InvalidCredentials."""
        response = await self._request("GET", "/Library/VirtualFolders", token=self.api_key)
        if response.status_code in (401, 403):
            raise InvalidCredentials()
        if response.status_code >= 400:
            raise JellyfinError(f"Libraries: HTTP {response.status_code}")
        return [p for f in response.json() if f.get("CollectionType") == "music" for p in f.get("Locations") or []]

    async def sample_songs(self, limit: int = 40) -> tuple[int, list[str]]:
        """How many songs there are, and the paths of a few taken at random."""
        params = {
            "IncludeItemTypes": "Audio",
            "Recursive": "true",
            "Fields": "Path",
            "SortBy": "Random",
            "Limit": str(limit),
        }
        response = await self._request("GET", "/Items", token=self.api_key, params=params)
        if response.status_code >= 400:
            raise JellyfinError(f"Songs: HTTP {response.status_code}")
        data = response.json()
        return data.get("TotalRecordCount", 0), [i["Path"] for i in data.get("Items", []) if i.get("Path")]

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

    # ----- library index (suggestions) -----

    # Small pages and a long wait: on a NAS, Jellyfin can take more than a minute for 500 songs.
    LIBRARY_PAGE = 200
    LIBRARY_TIMEOUT = 180
    LIBRARY_ATTEMPTS = 3

    async def _library_page(self, params: dict[str, str]) -> httpx.Response:
        """One page of a long listing; a timeout or dropped connection is tried again twice."""
        params = {**params, "EnableTotalRecordCount": "false"}
        for attempt in range(self.LIBRARY_ATTEMPTS):
            try:
                return await self._request(
                    "GET", "/Items", token=self.api_key, timeout=self.LIBRARY_TIMEOUT, params=params
                )
            except JellyfinUnreachable:
                if attempt == self.LIBRARY_ATTEMPTS - 1:
                    raise
        raise AssertionError("unreachable")

    async def library_tracks(self) -> AsyncIterator[list[LibraryTrack]]:
        """Every song in the library, a page at a time, with MusicBrainz ids and genres."""
        start = 0
        while True:
            response = await self._library_page(
                {
                    "IncludeItemTypes": "Audio",
                    "Recursive": "true",
                    "Fields": "ProviderIds,Genres,Path",
                    "EnableImages": "false",
                    "EnableUserData": "false",
                    "SortBy": "SortName",
                    "StartIndex": str(start),
                    "Limit": str(self.LIBRARY_PAGE),
                }
            )
            if response.status_code >= 400:
                raise JellyfinError(f"Library listing failed: HTTP {response.status_code}")
            items = response.json().get("Items", [])
            if items:
                yield [track_from_item(i) for i in items if i.get("Id")]
            if len(items) < self.LIBRARY_PAGE:
                return
            start += len(items)

    # ----- lyrics -----

    async def lyrics(self, item_id: str) -> SongLyrics | None:
        """The lyrics Jellyfin has for a song (10.9 and later), or None when it has none."""
        response = await self._request("GET", f"/Audio/{item_id}/Lyrics", token=self.api_key)
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise JellyfinError(f"Lyrics failed: HTTP {response.status_code}")
        return lyrics_from_dto(response.json())

    async def save_lyrics(self, item_id: str, text: str, extension: str) -> None:
        """Gives Jellyfin a lyrics file for a song (`lrc` for synced lyrics, `txt` for plain ones).
        Jellyfin keeps it next to the song or in its own metadata folder, as the library is set up."""
        response = await self._request(
            "POST",
            f"/Audio/{item_id}/Lyrics",
            token=self.api_key,
            params={"fileName": f"lyrics.{extension}"},
            content=text.encode("utf-8"),
            headers={"Content-Type": "text/plain"},
        )
        if response.status_code >= 400:
            raise JellyfinError(f"Saving lyrics failed: HTTP {response.status_code}")

    async def delete_lyrics(self, item_id: str) -> None:
        """Removes the song's lyrics file. Lyrics written inside the song's own tags can't be removed."""
        response = await self._request("DELETE", f"/Audio/{item_id}/Lyrics", token=self.api_key)
        if response.status_code >= 400 and response.status_code != 404:
            raise JellyfinError(f"Deleting lyrics failed: HTTP {response.status_code}")

    async def user_track_data(self, user_id: str) -> list[UserTrackData]:
        """Songs one person played or liked, as Jellyfin counts them (plays from every app)."""
        found: dict[str, UserTrackData] = {}
        for filter_name in ("IsPlayed", "IsFavorite"):
            start = 0
            while True:
                response = await self._library_page(
                    {
                        "userId": user_id,
                        "IncludeItemTypes": "Audio",
                        "Recursive": "true",
                        "Filters": filter_name,
                        "EnableImages": "false",
                        "EnableUserData": "true",
                        "StartIndex": str(start),
                        "Limit": str(self.LIBRARY_PAGE),
                    }
                )
                if response.status_code >= 400:
                    raise JellyfinError(f"Play data failed: HTTP {response.status_code}")
                items = response.json().get("Items", [])
                for item in items:
                    data = item.get("UserData") or {}
                    if item.get("Id"):
                        found[item["Id"]] = UserTrackData(
                            track_id=item["Id"],
                            play_count=int(data.get("PlayCount") or 0),
                            last_played_at=_date(data.get("LastPlayedDate")),
                            is_favorite=bool(data.get("IsFavorite")),
                        )
                if len(items) < self.LIBRARY_PAGE:
                    break
                start += len(items)
        return list(found.values())
