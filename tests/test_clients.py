from __future__ import annotations

from datetime import datetime

import httpx
import pytest
import respx

from jade_server.clients.jellyfin import InvalidCredentials, JellyfinClient, JellyfinUnreachable
from jade_server.clients.listenbrainz import SimilarUnavailable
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


@respx.mock
async def test_library_tracks_read_musicbrainz_ids_in_pages():
    client = JellyfinClient("http://jf", "key")
    client.LIBRARY_PAGE = 2
    a1 = "11111111-1111-1111-1111-111111111111"
    a2 = "22222222-2222-2222-2222-222222222222"
    pages = [
        {
            "Items": [
                {
                    "Id": "t1",
                    "Name": "Song",
                    "AlbumId": "al1",
                    "Album": "Album",
                    "AlbumArtist": "Artist",
                    "Artists": ["Artist", "Guest"],
                    "RunTimeTicks": 2_000_000_000,
                    "Genres": ["Rock"],
                    "ProviderIds": {
                        "MusicBrainzTrack": "AAAAAAAA-0000-0000-0000-000000000001",
                        "MusicBrainzArtist": f"{a1}/{a2}",
                        "MusicBrainzAlbumArtist": a1,
                        "MusicBrainzReleaseGroup": "not-an-id",
                    },
                },
                {"Id": "t2", "Name": "Plain"},
            ]
        },
        {"Items": [{"Id": "t3", "Name": "Last"}]},
    ]
    route = respx.get("http://jf/Items").mock(side_effect=[httpx.Response(200, json=p) for p in pages])
    got = [t async for page in client.library_tracks() for t in page]
    assert [t.id for t in got] == ["t1", "t2", "t3"]
    first = got[0]
    assert first.duration_seconds == 200
    assert first.recording_mbid == "aaaaaaaa-0000-0000-0000-000000000001"
    assert first.artist_mbids == [a1, a2]
    assert first.album_artist_mbids == [a1]
    assert first.release_group_mbid is None
    assert got[1].artist_mbids == [] and got[1].duration_seconds is None
    assert route.calls[1].request.url.params["StartIndex"] == "2"


@respx.mock
async def test_user_track_data_merges_played_and_liked():
    client = JellyfinClient("http://jf", "key")

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["Filters"] == "IsPlayed":
            items = [
                {"Id": "t1", "UserData": {"PlayCount": 4, "LastPlayedDate": "2026-11-20T10:00:00.1234567Z"}},
                {"Id": "t2", "UserData": {"PlayCount": 1, "IsFavorite": True, "LastPlayedDate": "0001-01-01T00:00:00"}},
            ]
        else:
            items = [{"Id": "t2", "UserData": {"PlayCount": 1, "IsFavorite": True}}, {"Id": "t3", "UserData": {}}]
        return httpx.Response(200, json={"Items": items})

    respx.get("http://jf/Items").mock(side_effect=answer)
    data = {d.track_id: d for d in await client.user_track_data("u1")}
    assert set(data) == {"t1", "t2", "t3"}
    assert data["t1"].play_count == 4
    assert data["t1"].last_played_at == datetime(2026, 11, 20, 10, 0, 0, 123456)
    assert data["t2"].is_favorite and data["t2"].last_played_at is None
    assert data["t3"].play_count == 0


@respx.mock
async def test_artist_profile_keeps_tags_and_artist_links():
    client = mb_client()
    respx.get(f"{MB}/artist/a1").respond(
        json={
            "id": "a1",
            "name": "Franco Battiato",
            "tags": [{"name": "italian", "count": 5}, {"count": 1}],
            "genres": [{"name": "art pop", "count": 3}],
            "relations": [
                {
                    "type": "collaboration",
                    "target-type": "artist",
                    "direction": "forward",
                    "artist": {"id": "a2", "name": "Alice"},
                },
                {"type": "wikidata", "target-type": "url", "url": {"resource": "x"}},
            ],
        }
    )
    profile = await client.artist_profile("a1")
    assert profile["tags"] == [{"name": "italian", "count": 5}]
    assert profile["genres"] == [{"name": "art pop", "count": 3}]
    assert profile["relations"] == [{"type": "collaboration", "direction": "forward", "id": "a2", "name": "Alice"}]
    assert respx.calls.last.request.url.params["inc"] == "tags+genres+artist-rels"


RADIOHEAD = "a74b1b7f-71a5-4011-9441-d0b5e4122711"


def lb_client():
    from jade_server.clients.listenbrainz import ListenBrainzClient

    fake = FakeTime()
    return ListenBrainzClient(limiter=RateLimiter(1.0, clock=fake.clock, sleep=fake.sleep))


@respx.mock
async def test_listenbrainz_prefers_the_ranked_labs_list():
    # Shape seen from the NAS on 29 Nov 2026.
    respx.get("https://labs.api.listenbrainz.org/similar-artists/json").respond(
        json=[
            {"artist_mbid": "5b11f4ce-a62d-471e-81fc-a69a8278c7da", "name": "Nirvana", "score": 11156},
            {"artist_mbid": "9c9f1380-2516-4fc9-a3e6-f9f61941d090", "name": "Muse", "score": 5578},
            {"artist_mbid": RADIOHEAD, "name": "Radiohead", "score": 1},
        ]
    )
    radio = respx.get(f"https://api.listenbrainz.org/1/lb-radio/artist/{RADIOHEAD}")
    similar = await lb_client().similar_artists(RADIOHEAD)
    assert similar == [
        {"id": "5b11f4ce-a62d-471e-81fc-a69a8278c7da", "name": "Nirvana", "score": 1.0},
        {"id": "9c9f1380-2516-4fc9-a3e6-f9f61941d090", "name": "Muse", "score": 0.5},
    ]
    assert not radio.called


@respx.mock
async def test_listenbrainz_falls_back_to_the_artist_radio():
    respx.get("https://labs.api.listenbrainz.org/similar-artists/json").respond(500)
    respx.get(f"https://api.listenbrainz.org/1/lb-radio/artist/{RADIOHEAD}").respond(
        json={
            RADIOHEAD: [{"similar_artist_mbid": RADIOHEAD, "similar_artist_name": "Radiohead"}],
            "ba853904-ae25-4ebb-89d6-c44cfbd71bd2": [
                {"similar_artist_mbid": "ba853904-ae25-4ebb-89d6-c44cfbd71bd2", "similar_artist_name": "Blur"}
            ],
        }
    )
    similar = await lb_client().similar_artists(RADIOHEAD)
    assert similar == [{"id": "ba853904-ae25-4ebb-89d6-c44cfbd71bd2", "name": "Blur", "score": 1.0}]


@respx.mock
async def test_library_listing_waits_and_tries_a_slow_page_again():
    client = JellyfinClient("http://jf", "key")
    route = respx.get("http://jf/Items").mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, json={"Items": [{"Id": "t1", "Name": "A"}]})]
    )
    got = [t async for page in client.library_tracks() for t in page]
    assert [t.id for t in got] == ["t1"]
    assert route.call_count == 2
    assert route.calls[0].request.url.params["EnableTotalRecordCount"] == "false"


@respx.mock
async def test_library_listing_gives_up_after_three_tries():
    client = JellyfinClient("http://jf", "key")
    respx.get("http://jf/Items").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(JellyfinUnreachable):
        [t async for page in client.library_tracks() for t in page]


@respx.mock
async def test_slskd_enqueue_offline_peer_is_not_a_service_error():
    from jade_server.clients.slskd import PeerUnavailable, SlskdError

    client = SlskdClient("http://slskd:5030")
    respx.post("http://slskd:5030/api/v0/transfers/downloads/bob").respond(500, text="User bob appears to be offline")
    with pytest.raises(PeerUnavailable) as error:
        await client.enqueue("bob", [{"filename": "a.flac", "size": 1}])
    assert "offline" in str(error.value)
    assert not isinstance(error.value, SlskdError)

    respx.post("http://slskd:5030/api/v0/transfers/downloads/carla").respond(429, text="busy")
    with pytest.raises(SlskdError):
        await client.enqueue("carla", [{"filename": "a.flac", "size": 1}])


@respx.mock
async def test_slskd_enqueue_returns_failed_files_and_server_state():
    client = SlskdClient("http://slskd:5030")
    respx.post("http://slskd:5030/api/v0/transfers/downloads/bob").respond(
        201, json={"enqueued": [{"filename": "a.flac"}], "failed": [{"filename": "b.flac"}]}
    )
    failed = await client.enqueue("bob", [{"filename": "a.flac", "size": 1}, {"filename": "b.flac", "size": 1}])
    assert failed == ["b.flac"]

    respx.get("http://slskd:5030/api/v0/server").respond(json={"isConnected": True, "isLoggedIn": False})
    assert (await client.server_state())["isLoggedIn"] is False

    respx.get("http://slskd:5030/api/v0/transfers/downloads/bob/t1/position").respond(json={"placeInQueue": 12})
    assert await client.place_in_queue("bob", "t1") == 12
    respx.get("http://slskd:5030/api/v0/transfers/downloads/bob/t2/position").respond(404)
    assert await client.place_in_queue("bob", "t2") is None


@respx.mock
async def test_listenbrainz_tries_again_when_the_connection_drops():
    route = respx.get("https://labs.api.listenbrainz.org/recording-search/json")
    route.side_effect = [
        httpx.RemoteProtocolError("Server disconnected"),
        httpx.Response(503),
        httpx.Response(200, json=[{"recording_mbid": "R", "recording_name": "Song", "artist_credit_name": "A"}]),
    ]
    found = await lb_client().search_recordings("Song", "A")
    assert found == [{"id": "r", "title": "Song", "artist": "A", "album": ""}]
    assert route.call_count == 3

    gone = respx.get("https://labs.api.listenbrainz.org/similar-recordings/json").respond(400)
    with pytest.raises(SimilarUnavailable):
        await lb_client().similar_recordings("x", "algo")
    assert gone.call_count == 1, "a refused question is not asked again"
