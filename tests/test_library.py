from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select

from jade_server.clients.jellyfin import JellyfinError, LibraryTrack, UserTrackData
from jade_server.models import ArtistProfile, LibraryTrackRow, UserTrackStat

A1 = "11111111-1111-1111-1111-111111111111"
A2 = "22222222-2222-2222-2222-222222222222"
A3 = "33333333-3333-3333-3333-333333333333"


def track(i: int, artist: str | None = A1, **kwargs) -> LibraryTrack:
    return LibraryTrack(
        id=f"t{i}",
        name=f"Song {i}",
        album_id="al1",
        album="Album",
        album_artist="Artist",
        artists=["Artist"],
        duration_seconds=200,
        artist_mbids=[artist] if artist else [],
        recording_mbid=f"rec-{i}" if artist else None,
        **kwargs,
    )


async def rows(ctx, model):
    async with ctx.app.state.services.sessions() as session:
        return list(await session.scalars(select(model)))


async def test_index_copies_library_and_drops_removed_songs(ctx):
    ctx.jellyfin.tracks = [track(1), track(2), track(3)]
    indexer = ctx.app.state.indexer
    assert (await indexer.run_once())["tracks"] == 3

    ctx.clock.advance(hours=6)
    ctx.jellyfin.tracks = [track(1), track(3, genres=["Rock"])]
    await indexer.run_once()
    saved = {r.id: r for r in await rows(ctx, LibraryTrackRow)}
    assert set(saved) == {"t1", "t3"}
    assert saved["t3"].genres == ["Rock"]
    assert saved["t1"].artist_mbids == [A1]


async def test_failed_listing_keeps_the_old_index(ctx):
    ctx.jellyfin.tracks = [track(1), track(2), track(3)]
    indexer = ctx.app.state.indexer
    await indexer.run_once()
    ctx.clock.advance(hours=6)
    ctx.jellyfin.listing_fails_after = 2
    with pytest.raises(JellyfinError):
        await indexer.run_once()
    assert {r.id for r in await rows(ctx, LibraryTrackRow)} == {"t1", "t2", "t3"}


async def test_play_data_only_for_people_signed_in(ctx):
    await ctx.login()
    played = datetime(2026, 11, 20, 10, 0)
    ctx.jellyfin.user_data = {
        "u-mattia": [UserTrackData("t1", 5, played, True)],
        "u-anna": [UserTrackData("t2", 1, None, False)],
    }
    await ctx.app.state.indexer.run_once()
    stats = await rows(ctx, UserTrackStat)
    assert [(s.user_id, s.track_id, s.play_count, s.last_played_at, s.is_favorite) for s in stats] == [
        ("u-mattia", "t1", 5, played, True)
    ]


async def test_artist_profiles_fetched_once_then_after_30_days(ctx):
    ctx.jellyfin.tracks = [track(1, A1), track(2, A2), track(3, None)]
    ctx.musicbrainz.profiles = {A1: {"name": "Battiato", "tags": [{"name": "italian", "count": 3}]}}
    indexer = ctx.app.state.indexer
    await indexer.run_once()
    profiles = {p.mbid: p for p in await rows(ctx, ArtistProfile)}
    assert profiles[A1].name == "Battiato" and not profiles[A1].missing
    assert profiles[A1].tags == [{"name": "italian", "count": 3}]
    assert profiles[A2].missing, "an id MusicBrainz doesn't know is remembered, not asked every time"

    ctx.musicbrainz.profile_calls.clear()
    ctx.clock.advance(days=10)
    await indexer.run_once()
    assert ctx.musicbrainz.profile_calls == []
    ctx.clock.advance(days=25)
    await indexer.run_once()
    assert sorted(ctx.musicbrainz.profile_calls) == [A1, A2]


async def test_musicbrainz_down_stops_profiles_without_failing(ctx):
    ctx.jellyfin.tracks = [track(1, A1), track(2, A2)]
    ctx.musicbrainz.catalog_down = True
    result = await ctx.app.state.indexer.run_once()
    assert result == {"tracks": 2, "profiles": 0}
    assert len(ctx.musicbrainz.profile_calls) == 1


async def test_health_says_how_much_is_linked(ctx):
    headers = await ctx.login()
    ctx.jellyfin.tracks = [
        track(1, A1),
        track(2, A3),
        LibraryTrack(id="t3", name="X", album="Vecchio", album_artist="Ignoto"),
        LibraryTrack(id="t4", name="Y", album="Vecchio", album_artist="Ignoto"),
    ]
    ctx.musicbrainz.profiles = {A1: {"name": "Battiato"}}
    ctx.listenbrainz.popularity = {"rec-1": (5, 2), "rec-2": (5, 2)}
    empty = (await ctx.client.get("/api/v1/library/health", headers=headers)).json()
    assert empty["tracks"] == 0 and empty["indexedAt"] is None

    await ctx.app.state.indexer.run_once()
    health = (await ctx.client.get("/api/v1/library/health", headers=headers)).json()
    assert health["tracks"] == 4
    assert health["linked"] == {"recording": 2, "artist": 2, "releaseGroup": 0}
    assert health["artists"] == {"total": 2, "profiled": 1}
    assert health["unlinkedAlbums"] == [{"album": "Vecchio", "albumArtist": "Ignoto", "tracks": 2}]
    assert health["indexedAt"].endswith("Z")
    assert health["indexing"] is False


async def test_only_admins_start_an_index(ctx):
    anna = await ctx.login("anna", "pw")
    assert (await ctx.client.post("/api/v1/library/index", headers=anna)).status_code == 403
    mattia = await ctx.login()
    response = await ctx.client.post("/api/v1/library/index", headers=mattia)
    assert response.status_code == 202
    await ctx.app.state.index_task
