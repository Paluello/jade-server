from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager

from jade_server.app import create_app
from jade_server.clients.jellyfin import (
    InvalidCredentials,
    JellyfinError,
    JellyfinUser,
    LibraryAlbum,
    LibraryTrack,
    UserTrackData,
)
from jade_server.clients.musicbrainz import NotFound
from jade_server.config import Settings
from jade_server.models import utcnow

FIXTURES = Path(__file__).parent / "fixtures"

RG_ID = "rg-1"
RELEASE_ID = "rel-1"
TRACKS = [
    {"disc": 1, "position": 1, "title": "Svefn-g-englar", "lengthMs": 2000, "recordingId": "rec-1", "artist": ""},
    {"disc": 1, "position": 2, "title": "Starálfur?", "lengthMs": 2000, "recordingId": "rec-2", "artist": ""},
]


class FakeJellyfin:
    def __init__(self) -> None:
        self.accounts = {
            ("mattia", "segreto"): JellyfinUser("u-mattia", "Mattia", True),
            ("anna", "pw"): JellyfinUser("u-anna", "Anna", False),
            ("luca", "pw"): JellyfinUser("u-luca", "Luca", False),
        }
        self.refresh_calls = 0
        self.refresh_failures = 0
        self.library: list[LibraryAlbum] = []
        self.tracks: list[LibraryTrack] = []
        self.user_data: dict[str, list[UserTrackData]] = {}
        self.listing_fails_after: int | None = None
        self.up = True
        self.song_lyrics: dict[str, Any] = {}
        self.saved_lyrics: list[tuple[str, str, str]] = []
        self.deleted_lyrics: list[str] = []

    async def ping(self) -> bool:
        return self.up

    async def authenticate(self, username: str, password: str) -> JellyfinUser:
        try:
            return self.accounts[(username, password)]
        except KeyError:
            raise InvalidCredentials() from None

    async def user_from_token(self, token: str) -> JellyfinUser:
        tokens = {"jf-token-mattia": self.accounts[("mattia", "segreto")]}
        try:
            return tokens[token]
        except KeyError:
            raise InvalidCredentials() from None

    async def refresh_library(self) -> None:
        self.refresh_calls += 1
        if self.refresh_failures:
            self.refresh_failures -= 1
            raise JellyfinError("down")

    async def search_albums(self, term: str, limit: int = 50) -> list[LibraryAlbum]:
        return self.library

    async def albums_by_artist(self, name: str) -> list[LibraryAlbum]:
        return self.library

    async def library_tracks(self):
        for start in range(0, len(self.tracks), 2):
            if self.listing_fails_after is not None and start >= self.listing_fails_after:
                raise JellyfinError("down")
            yield self.tracks[start : start + 2]

    async def user_track_data(self, user_id: str) -> list[UserTrackData]:
        return self.user_data.get(user_id, [])

    async def lyrics(self, item_id: str):
        return self.song_lyrics.get(item_id)

    async def save_lyrics(self, item_id: str, text: str, extension: str) -> None:
        from jade_server.clients.jellyfin import SongLyrics
        from jade_server.lyrics import parse_lrc

        self.saved_lyrics.append((item_id, text, extension))
        lines = parse_lrc(text) if extension == "lrc" else [(line, None) for line in text.splitlines()]
        self.song_lyrics[item_id] = SongLyrics(lines=lines, is_synced=extension == "lrc")

    async def delete_lyrics(self, item_id: str) -> None:
        self.deleted_lyrics.append(item_id)
        self.song_lyrics.pop(item_id, None)


class FakeLrclib:
    def __init__(self) -> None:
        self.exact: dict[tuple[str, str], Any] = {}
        self.versions: dict[tuple[str, str], list[Any]] = {}
        self.calls: list[str] = []
        self.down = False

    async def get(self, *, title: str, artist: str, album: str | None, duration_seconds: float | None):
        from jade_server.clients.lrclib import LyricsUnavailable

        self.calls.append(f"get:{title}")
        if self.down:
            raise LyricsUnavailable("down")
        found = self.exact.get((title, artist))
        if found is None or (
            duration_seconds and found.duration_seconds and abs(found.duration_seconds - duration_seconds) > 2
        ):
            return None
        return found

    async def search(self, *, title: str, artist: str):
        self.calls.append(f"search:{title}")
        return self.versions.get((title, artist), [])


class FakeListenBrainz:
    def __init__(self) -> None:
        self.similar: dict[str, list[dict[str, Any]]] = {}
        self.popularity: dict[str, tuple[int, int]] = {}
        self.tags: dict[str, list[dict[str, Any]]] = {}
        self.similar_songs: dict[str, list[dict[str, Any]]] = {}
        self.found: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.calls: list[str] = []

    async def search_recordings(self, title: str, artist: str) -> list[dict[str, Any]]:
        self.calls.append(f"search:{title}|{artist}")
        return self.found.get((title, artist), [])

    async def similar_artists(self, artist_mbid: str, limit: int = 25) -> list[dict[str, Any]]:
        self.calls.append(artist_mbid)
        return self.similar.get(artist_mbid, [])

    async def recording_popularity(self, mbids: list[str]) -> dict[str, tuple[int, int]]:
        self.calls.append(f"popularity:{len(mbids)}")
        return {m: self.popularity[m] for m in mbids if m in self.popularity}

    async def recording_tags(self, mbids: list[str]) -> dict[str, list[dict[str, Any]]]:
        return {m: self.tags[m] for m in mbids if m in self.tags}

    async def similar_recordings(self, mbid: str, algorithm: str) -> list[dict[str, Any]]:
        self.calls.append(f"similar-recordings:{mbid}")
        return self.similar_songs.get(mbid, [])


class FakeMusicBrainz:
    def __init__(self) -> None:
        self.release_data = {
            "id": RELEASE_ID,
            "title": "Ágætis byrjun: Test",
            "artist": "Sigur Rós",
            "artistId": "art-1",
            "year": 1999,
            "releaseGroupId": RG_ID,
            "tracks": [dict(t) for t in TRACKS],
        }
        self.cover_bytes: bytes | None = b"\xff\xd8\xff\xe0fakejpeg"
        self.profiles: dict[str, dict[str, Any]] = {}
        self.profile_calls: list[str] = []
        self.catalog_down = False

    async def artist_profile(self, artist_id: str) -> dict[str, Any]:
        from jade_server.clients.musicbrainz import CatalogUnavailable

        self.profile_calls.append(artist_id)
        if self.catalog_down:
            raise CatalogUnavailable("down")
        if artist_id not in self.profiles:
            raise NotFound(artist_id)
        return {"id": artist_id, "tags": [], "genres": [], "relations": [], **self.profiles[artist_id]}

    async def search_albums(self, query: str, limit: int = 25) -> list[dict[str, Any]]:
        return [
            {
                "id": RG_ID,
                "title": "Ágætis byrjun: Test",
                "artist": "Sigur Rós",
                "artistId": "art-1",
                "year": 1999,
                "type": "Album",
                "secondaryTypes": [],
                "coverUrl": "x",
            },
            {
                "id": "rg-2",
                "title": "Takk...",
                "artist": "Sigur Rós",
                "artistId": "art-1",
                "year": 2005,
                "type": "Album",
                "secondaryTypes": [],
                "coverUrl": "y",
            },
        ]

    async def search_artists(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        return [{"id": "art-1", "name": "Sigur Rós", "disambiguation": None, "country": "IS"}]

    async def artist(self, artist_id: str) -> dict[str, Any]:
        return {"id": artist_id, "name": "Sigur Rós", "albums": await self.search_albums("")}

    async def album(self, release_group_id: str) -> dict[str, Any]:
        if release_group_id not in (RG_ID, "rg-2"):
            raise NotFound(release_group_id)
        return {
            "id": release_group_id,
            "title": "Ágætis byrjun: Test",
            "artist": "Sigur Rós",
            "year": 1999,
            "editions": [
                {"id": RELEASE_ID, "status": "Official", "trackCount": 2, "date": "1999-06-12", "tracks": TRACKS}
            ],
            "defaultEditionId": RELEASE_ID,
        }

    async def release(self, release_id: str) -> dict[str, Any]:
        if release_id != RELEASE_ID:
            raise NotFound(release_id)
        return {**self.release_data, "tracks": [dict(t) for t in self.release_data["tracks"]]}

    async def cover(self, release_id: str, release_group_id: str | None = None) -> bytes | None:
        return self.cover_bytes


class FakeSlskd:
    def __init__(self) -> None:
        self.searches: dict[str, dict[str, Any]] = {}
        self.next_responses: list[dict[str, Any]] = []
        self.enqueued: list[tuple[str, list[str]]] = []
        self.transfers: dict[str, list[dict[str, Any]]] = {}
        self.cancelled: list[str] = []
        self.counter = 0
        self.offline: set[str] = set()
        self.refuse_files: set[str] = set()
        self.down = False
        self.logged_in = True
        self.places: dict[str, int] = {}

    async def ping(self) -> bool:
        return not self.down

    async def server_state(self) -> dict[str, Any]:
        from jade_server.clients.slskd import SlskdError

        if self.down:
            raise SlskdError("slskd unreachable")
        return {"isConnected": self.logged_in, "isLoggedIn": self.logged_in}

    async def place_in_queue(self, username: str, transfer_id: str) -> int | None:
        return self.places.get(username)

    async def start_search(self, text: str) -> str:
        from jade_server.clients.slskd import SlskdError

        if self.down:
            raise SlskdError("slskd unreachable")
        self.counter += 1
        search_id = f"s{self.counter}"
        self.searches[search_id] = {"text": text, "complete": True, "responses": self.next_responses}
        return search_id

    async def search_state(self, search_id: str) -> dict[str, Any]:
        return {"isComplete": self.searches[search_id]["complete"]}

    async def search_responses(self, search_id: str) -> list[dict[str, Any]]:
        return self.searches[search_id]["responses"]

    async def delete_search(self, search_id: str) -> None:
        pass

    async def enqueue(self, username: str, files: list[dict[str, Any]]) -> list[str]:
        from jade_server.clients.slskd import PeerUnavailable, SlskdError

        if self.down:
            raise SlskdError("slskd unreachable")
        if username in self.offline:
            raise PeerUnavailable(f"User {username} appears to be offline")
        self.enqueued.append((username, [f["filename"] for f in files]))
        existing = {t["filename"]: t for t in self.transfers.get(username, [])}
        for f in files:
            existing[f["filename"]] = {
                "id": f"t-{username}-{len(self.enqueued)}-{f['filename'][-8:]}",
                "filename": f["filename"],
                "state": "Queued, Remotely",
                "percentComplete": 0,
                "bytesTransferred": 0,
                "placeInQueue": self.places.get(username),
            }
        self.transfers[username] = list(existing.values())
        return [f["filename"] for f in files if f["filename"] in self.refuse_files]

    async def downloads(self, username: str) -> list[dict[str, Any]]:
        from jade_server.clients.slskd import SlskdError

        if self.down:
            raise SlskdError("slskd unreachable")
        return self.transfers.get(username, [])

    async def cancel(self, username: str, transfer_id: str) -> None:
        self.cancelled.append(transfer_id)

    # test helpers
    def finish(self, username: str, state: str = "Completed, Succeeded") -> None:
        for t in self.transfers[username]:
            t["state"] = state
            t["percentComplete"] = 100 if "Succeeded" in state else t["percentComplete"]
            if "Succeeded" in state:
                t["bytesTransferred"] = 1000

    def set_state(self, username: str, state: str, index: int | None = None, **fields: Any) -> None:
        for i, t in enumerate(self.transfers[username]):
            if index is None or i == index:
                t["state"] = state
                t.update(fields)


def folder_response(
    username: str,
    folder: str,
    ext: str = "flac",
    count: int = 2,
    length: int = 2,
    free: bool = True,
    bitrate: int | None = None,
) -> dict[str, Any]:
    return {
        "username": username,
        "hasFreeUploadSlot": free,
        "uploadSpeed": 2_000_000,
        "queueLength": 0,
        "files": [
            {"filename": f"{folder}\\0{i + 1} - Song {i + 1}.{ext}", "size": 1000, "length": length, "bitRate": bitrate}
            for i in range(count)
        ],
    }


def place_download(downloads: Path, folder: str, ext: str = "flac", count: int = 2) -> None:
    """Puts real audio files where slskd would have saved this folder's files."""
    target = downloads / folder.split("\\")[-1]
    target.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        shutil.copyfile(FIXTURES / f"track.{ext}", target / f"0{i + 1} - Song {i + 1}.{ext}")


class Clock:
    def __init__(self) -> None:
        self.now = utcnow()

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture
def dirs(tmp_path: Path) -> dict[str, Path]:
    d = {"music": tmp_path / "music", "data": tmp_path / "data", "downloads": tmp_path / "downloads"}
    for p in d.values():
        p.mkdir()
    return d


@pytest.fixture
def settings(dirs: dict[str, Path]) -> Settings:
    return Settings(
        music_dir=dirs["music"],
        data_dir=dirs["data"],
        slskd_downloads_dir=dirs["downloads"],
        secret_key="test-secret-that-is-long-enough-for-hs256",
        jellyfin_api_key="key",
        profile_pause_seconds=0,
        recording_search_pause_seconds=0,
        _env_file=None,
    )


class Ctx:
    def __init__(self, app, client, jellyfin, musicbrainz, slskd, clock, dirs) -> None:
        self.app, self.client = app, client
        self.jellyfin, self.musicbrainz, self.slskd = jellyfin, musicbrainz, slskd
        self.clock, self.dirs = clock, dirs

    @property
    def worker(self):
        return self.app.state.worker

    async def login(self, username: str = "mattia", password: str = "segreto") -> dict[str, str]:
        response = await self.client.post("/api/v1/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['token']}"}

    async def tick(self, times: int = 1) -> None:
        for _ in range(times):
            await self.worker.tick()

    async def get(self, request_id: int, headers: dict[str, str]) -> dict[str, Any]:
        response = await self.client.get(f"/api/v1/requests/{request_id}", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
async def ctx(settings: Settings, dirs: dict[str, Path]):
    jellyfin, musicbrainz, slskd, clock = FakeJellyfin(), FakeMusicBrainz(), FakeSlskd(), Clock()
    listenbrainz = FakeListenBrainz()
    lrclib = FakeLrclib()
    app = create_app(
        settings,
        jellyfin=jellyfin,
        musicbrainz=musicbrainz,
        slskd=slskd,
        listenbrainz=listenbrainz,
        lrclib=lrclib,
        start_worker=False,
    )
    async with LifespanManager(app):
        app.state.services.clock = clock
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            ctx = Ctx(app, client, jellyfin, musicbrainz, slskd, clock, dirs)
            ctx.listenbrainz = listenbrainz
            ctx.lrclib = lrclib
            yield ctx
