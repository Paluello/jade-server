from __future__ import annotations

import httpx
import pytest
import respx

from jade_server.clients.jellyfin import InvalidCredentials, JellyfinClient, JellyfinUnreachable
from jade_server.clients.musicbrainz import CatalogUnavailable, MusicBrainzClient, RateLimiter, pick_default_edition
from jade_server.clients.slskd import SlskdClient

MB = "https://musicbrainz.org/ws/2"


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def mb_client(fake: FakeTime | None = None) -> MusicBrainzClient:
    fake = fake or FakeTime()
    return MusicBrainzClient(limiter=RateLimiter(1.0, clock=fake.clock, sleep=fake.sleep))


@respx.mock
async def test_musicbrainz_calls_are_one_second_apart():
    fake = FakeTime()
    client = mb_client(fake)
    respx.get(f"{MB}/release-group").respond(json={"release-groups": []})
    respx.get(f"{MB}/artist").respond(json={"artists": []})
    respx.get("https://api.deezer.com/search/artist").respond(json={"data": []})
    await client.search_albums("a")
    await client.search_artists("b")
    fake.now += 0.3
    await client.search_albums("c")
    assert fake.slept == [pytest.approx(1.0), pytest.approx(0.7)]


@respx.mock
async def test_artist_search_adds_photos_by_name():
    client = mb_client()
    respx.get(f"{MB}/artist").respond(
        json={"artists": [{"id": "a1", "name": "Riccardo Cocciante"}, {"id": "a2", "name": "Altro"}]}
    )
    respx.get("https://api.deezer.com/search/artist").respond(
        json={"data": [{"name": "Riccardo Cocciante", "picture_medium": "https://img/rc.jpg"}]}
    )
    artists = await client.search_artists("cocciante")
    assert artists[0]["imageUrl"] == "https://img/rc.jpg"
    assert artists[1]["imageUrl"] is None


@respx.mock
async def test_track_search_picks_the_studio_album():
    client = mb_client()
    respx.get(f"{MB}/recording").respond(
        json={
            "recordings": [
                {
                    "id": "r1",
                    "title": "Margherita",
                    "length": 260000,
                    "artist-credit": [{"name": "Riccardo Cocciante", "artist": {"id": "a1"}}],
                    "releases": [
                        {
                            "date": "1990",
                            "release-group": {
                                "id": "live",
                                "title": "Live",
                                "primary-type": "Album",
                                "secondary-types": ["Live"],
                            },
                        },
                        {
                            "date": "1976",
                            "release-group": {"id": "rg", "title": "Concerto per Margherita", "primary-type": "Album"},
                        },
                    ],
                }
            ]
        }
    )
    [song] = await client.search_tracks("margherita")
    assert song["title"] == "Margherita" and song["lengthMs"] == 260000
    assert song["album"]["id"] == "rg" and song["album"]["year"] == 1976
    assert song["album"]["artist"] == "Riccardo Cocciante"


@respx.mock
async def test_musicbrainz_sends_user_agent_and_maps_albums():
    client = mb_client()
    route = respx.get(f"{MB}/release-group").respond(
        json={
            "release-groups": [
                {
                    "id": "rg1",
                    "title": "Romance",
                    "primary-type": "Album",
                    "first-release-date": "2024-08-23",
                    "artist-credit": [{"name": "Fontaines D.C.", "artist": {"id": "a1"}}],
                }
            ]
        }
    )
    [album] = await client.search_albums("romance")
    assert route.calls[0].request.headers["User-Agent"].startswith("JadeServer/")
    assert album == {
        "id": "rg1",
        "title": "Romance",
        "artist": "Fontaines D.C.",
        "artistId": "a1",
        "year": 2024,
        "type": "Album",
        "secondaryTypes": [],
        "coverUrl": "https://coverartarchive.org/release-group/rg1/front-250",
    }


@respx.mock
async def test_musicbrainz_retries_then_gives_up():
    client = mb_client()
    route = respx.get(f"{MB}/release-group").respond(503)
    with pytest.raises(CatalogUnavailable):
        await client.search_albums("x")
    assert route.call_count == MusicBrainzClient.ATTEMPTS


@respx.mock
async def test_musicbrainz_busy_then_ok_and_cached():
    client = mb_client()
    route = respx.get(f"{MB}/release-group").mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json={"release-groups": []})]
    )
    assert await client.search_albums("x") == []
    assert await client.search_albums("x") == []
    assert route.call_count == 2


@respx.mock
async def test_musicbrainz_release_tracks_in_disc_order():
    client = mb_client()
    respx.get(f"{MB}/release/r1").respond(
        json={
            "id": "r1",
            "title": "Double",
            "date": "2001",
            "artist-credit": [{"name": "A", "artist": {"id": "a"}}],
            "release-group": {"id": "rg", "first-release-date": "2000-01-01"},
            "media": [
                {"position": 2, "tracks": [{"position": 1, "title": "B1", "length": 1000, "recording": {"id": "x"}}]},
                {"position": 1, "tracks": [{"position": 1, "title": "A1", "length": 1000, "recording": {"id": "y"}}]},
            ],
        }
    )
    release = await client.release("r1")
    assert [t["title"] for t in release["tracks"]] == ["A1", "B1"]
    assert release["year"] == 2000 and release["releaseGroupId"] == "rg"


def test_default_edition_is_official_common_and_earliest():
    editions = [
        {"id": "deluxe", "status": "Official", "trackCount": 15, "date": "2025-01-01"},
        {"id": "bootleg", "status": "Bootleg", "trackCount": 11, "date": "2023-01-01"},
        {"id": "uk", "status": "Official", "trackCount": 11, "date": "2024-08-23"},
        {"id": "us", "status": "Official", "trackCount": 11, "date": "2024-08-30"},
    ]
    assert pick_default_edition(editions) == "uk"


@respx.mock
async def test_jellyfin_login_and_errors():
    client = JellyfinClient("http://jf:8096/", api_key="k")
    route = respx.post("http://jf:8096/Users/AuthenticateByName")
    route.respond(json={"User": {"Id": "u1", "Name": "Mattia", "Policy": {"IsAdministrator": True}}})
    user = await client.authenticate("mattia", "pw")
    assert (user.id, user.is_admin) == ("u1", True)
    assert route.calls[0].request.headers["Authorization"].startswith('MediaBrowser Client="Jade-Server"')

    route.respond(401)
    with pytest.raises(InvalidCredentials):
        await client.authenticate("mattia", "bad")
    route.side_effect = httpx.ConnectError("down")
    with pytest.raises(JellyfinUnreachable):
        await client.authenticate("mattia", "pw")


@respx.mock
async def test_jellyfin_refresh_uses_api_key():
    client = JellyfinClient("http://jf:8096", api_key="secret")
    respx.get("http://jf:8096/Library/VirtualFolders").respond(json=[])
    route = respx.post("http://jf:8096/Library/Refresh").respond(204)
    await client.refresh_library()
    assert 'Token="secret"' in route.calls[0].request.headers["Authorization"]


@respx.mock
async def test_jellyfin_refresh_scans_only_music_libraries():
    client = JellyfinClient("http://jf:8096", api_key="secret")
    respx.get("http://jf:8096/Library/VirtualFolders").respond(
        json=[
            {"Name": "Film", "CollectionType": "movies", "ItemId": "f1"},
            {"Name": "Musica", "CollectionType": "music", "ItemId": "m1"},
        ]
    )
    music = respx.post("http://jf:8096/Items/m1/Refresh").respond(204)
    full = respx.post("http://jf:8096/Library/Refresh").respond(204)
    await client.refresh_library()
    assert music.call_count == 1 and music.calls[0].request.url.params["Recursive"] == "true"
    assert full.call_count == 0


@respx.mock
async def test_slskd_search_and_downloads():
    client = SlskdClient("http://slskd:5030", api_key="k")
    post = respx.post("http://slskd:5030/api/v0/searches").respond(json={"id": "abc"})
    assert await client.start_search("a b") == "abc"
    assert post.calls[0].request.headers["X-API-Key"] == "k"
    respx.get("http://slskd:5030/api/v0/transfers/downloads/bob").respond(
        json={"username": "bob", "directories": [{"directory": "x", "files": [{"id": "1", "filename": "f"}]}]}
    )
    assert await client.downloads("bob") == [{"id": "1", "filename": "f"}]
    respx.get("http://slskd:5030/api/v0/transfers/downloads/nobody").respond(404)
    assert await client.downloads("nobody") == []


@respx.mock
async def test_jellyfin_user_from_token():
    client = JellyfinClient("http://jf:8096")
    route = respx.get("http://jf:8096/Users/Me").respond(json={"Id": "u1", "Name": "Anna", "Policy": {}})
    user = await client.user_from_token("tok123456")
    assert (user.id, user.name, user.is_admin) == ("u1", "Anna", False)
    assert 'Token="tok123456"' in route.calls[0].request.headers["Authorization"]
    route.respond(401)
    with pytest.raises(InvalidCredentials):
        await client.user_from_token("tok123456")
