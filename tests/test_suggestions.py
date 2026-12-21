from __future__ import annotations

from collections import Counter
from datetime import timedelta

import pytest

from jade_server.clients.jellyfin import LibraryTrack, UserTrackData
from jade_server.clients.listenbrainz import similar_from_radio

BATTIATO = "11111111-1111-1111-1111-111111111111"
ALICE = "22222222-2222-2222-2222-222222222222"
BAND = "33333333-3333-3333-3333-333333333333"
OTHER = "55555555-5555-5555-5555-555555555555"


def songs(prefix: str, artist: str, mbid: str | None, count: int = 4, genres: tuple[str, ...] = ()):
    return [
        LibraryTrack(
            id=f"{prefix}{i}",
            name=f"{artist} {i}",
            album_id=f"al-{prefix}",
            album=f"Album {artist}",
            album_artist=artist,
            artists=[artist],
            duration_seconds=200,
            artist_mbids=[mbid] if mbid else [],
            album_artist_mbids=[mbid] if mbid else [],
            genres=list(genres),
        )
        for i in range(1, count + 1)
    ]


@pytest.fixture
async def library(ctx):
    ctx.jellyfin.tracks = (
        songs("a", "Franco Battiato", BATTIATO, 6, ("Pop",))
        + songs("b", "Alice", ALICE)
        + songs("c", "La Band", BAND)
        + songs("d", "Ignoto", None, genres=("Pop",))
        + songs("e", "Altro", OTHER, genres=("Metal",))
    )
    ctx.musicbrainz.profiles = {
        BATTIATO: {
            "name": "Franco Battiato",
            "tags": [{"name": "italian", "count": 5}, {"name": "art pop", "count": 2}],
            "relations": [{"type": "collaboration", "direction": "forward", "id": ALICE, "name": "Alice"}],
        },
        ALICE: {"name": "Alice", "tags": [{"name": "italian", "count": 3}]},
        BAND: {"name": "La Band", "tags": [{"name": "rock", "count": 1}]},
        OTHER: {"name": "Altro", "tags": [{"name": "metal", "count": 4}]},
    }
    ctx.listenbrainz.similar = {BATTIATO: [{"id": BAND, "name": "La Band", "score": 0.9}]}
    headers = await ctx.login()
    now = ctx.clock()
    ctx.jellyfin.user_data = {
        "u-mattia": [
            UserTrackData("a1", 12, now - timedelta(days=30), True),
            UserTrackData("a2", 9, now - timedelta(days=200), False),
            UserTrackData("a3", 4, now - timedelta(days=2), False),
        ]
    }
    plays = [
        # Two quick skips of a song of La Band: it should not come back.
        {
            "trackId": "c1",
            "startedAt": (now - timedelta(days=1)).isoformat() + "Z",
            "secondsPlayed": 15,
            "skipped": True,
        },
        {
            "trackId": "c1",
            "startedAt": (now - timedelta(days=2)).isoformat() + "Z",
            "secondsPlayed": 20,
            "skipped": True,
        },
        {
            "trackId": "a4",
            "startedAt": (now - timedelta(days=3)).isoformat() + "Z",
            "secondsPlayed": 190,
            "durationSeconds": 200,
        },
    ]
    await ctx.client.post("/api/v1/plays", json=plays, headers=headers)
    await ctx.app.state.indexer.run_once()
    return headers


def artists_of(body):
    return [t["artist"] for t in body["tracks"]]


async def test_for_you_mixes_loved_songs_and_nearby_artists(ctx, library):
    body = (await ctx.client.get("/api/v1/suggestions/for-you?limit=12", headers=library)).json()
    assert body["status"] == "ok"
    ids = [t["trackId"] for t in body["tracks"]]
    assert len(ids) == len(set(ids))
    assert "c1" not in ids, "a song skipped twice is left out"
    assert "a3" not in ids and "a4" not in ids, "songs played in the last two weeks rest"
    kinds = {t["because"]["kind"] for t in body["tracks"]}
    assert kinds & {"top", "favorite"} and kinds & {"similar", "related", "tags"}
    counts = Counter(artists_of(body))
    assert max(counts.values()) <= 3
    names = artists_of(body)
    assert all(a != b for a, b in zip(names, names[1:], strict=False)), "never the same artist twice in a row"
    near = {t["artist"]: t["because"] for t in body["tracks"] if t["because"]["kind"] in ("similar", "related")}
    assert near.get("La Band", {}).get("kind") in (None, "similar")
    if "Alice" in near:
        assert near["Alice"] == {"kind": "related", "artist": "Franco Battiato", "relation": "collaboration"}


async def test_for_you_is_the_same_all_day(ctx, library):
    first = (await ctx.client.get("/api/v1/suggestions/for-you", headers=library)).json()["tracks"]
    again = (await ctx.client.get("/api/v1/suggestions/for-you", headers=library)).json()["tracks"]
    assert first == again


async def test_rediscover_finds_loved_songs_left_aside(ctx, library):
    body = (await ctx.client.get("/api/v1/suggestions/rediscover", headers=library)).json()
    assert [t["trackId"] for t in body["tracks"]] == ["a2"]
    assert body["tracks"][0]["because"] == {"kind": "rediscover", "artist": "Franco Battiato", "months": 6}


async def test_radio_from_an_artist_reaches_its_neighbours(ctx, library):
    body = (await ctx.client.get("/api/v1/suggestions/radio?artist=franco battiato&limit=20", headers=library)).json()
    names = set(artists_of(body))
    assert "Franco Battiato" in names
    assert names & {"Alice", "La Band"}
    assert "c1" not in [t["trackId"] for t in body["tracks"]]


async def test_radio_from_a_song_starts_with_it(ctx, library):
    body = (await ctx.client.get("/api/v1/suggestions/radio?trackId=b2", headers=library)).json()
    assert body["tracks"][0] == {
        "trackId": "b2",
        "name": "Alice 2",
        "artist": "Alice",
        "albumId": "al-b",
        "because": {"kind": "seed"},
    }
    assert (await ctx.client.get("/api/v1/suggestions/radio?trackId=nope", headers=library)).status_code == 404
    assert (await ctx.client.get("/api/v1/suggestions/radio", headers=library)).status_code == 400


async def test_hidden_artist_is_never_suggested(ctx, library):
    hide = {"kind": "artist", "key": "La Band", "label": "La Band"}
    assert (await ctx.client.post("/api/v1/suggestions/hidden", json=hide, headers=library)).status_code == 200
    for _ in range(3):
        body = (await ctx.client.get("/api/v1/suggestions/radio?artist=Franco Battiato", headers=library)).json()
        assert "La Band" not in artists_of(body)
    listed = (await ctx.client.get("/api/v1/suggestions/hidden", headers=library)).json()
    assert listed == {"items": [{"kind": "artist", "key": "laband", "label": "La Band"}]}
    await ctx.client.delete("/api/v1/suggestions/hidden?kind=artist&key=LA BAND", headers=library)
    assert (await ctx.client.get("/api/v1/suggestions/hidden", headers=library)).json() == {"items": []}


async def test_someone_without_plays_is_still_learning(ctx, library):
    anna = await ctx.login("anna", "pw")
    body = (await ctx.client.get("/api/v1/suggestions/for-you", headers=anna)).json()
    assert body["status"] == "learning" and body["tracks"] == []


async def test_similar_artists_fetched_for_top_artists_only(ctx, library):
    assert [c for c in ctx.listenbrainz.calls if ":" not in c] == [BATTIATO]


def test_similar_from_radio_reads_nested_answers():
    data = {
        "seed": [{"similar_artist_mbid": "SEED", "similar_artist_name": "Seed"}],
        "x": [
            {"similar_artist_mbid": "a", "similar_artist_name": "A", "recording_mbid": "r1"},
            {"similar_artist_mbid": "a", "similar_artist_name": "A", "recording_mbid": "r2"},
        ],
        "y": [{"similar_artist_mbid": "b", "similar_artist_name": "B"}],
    }
    assert similar_from_radio("seed", data) == [
        {"id": "a", "name": "A", "score": 1.0},
        {"id": "b", "name": "B", "score": 0.5},
    ]
    assert similar_from_radio("seed", [{"similar_artist_mbid": "c"}]) == [{"id": "c", "name": "", "score": 1.0}]
