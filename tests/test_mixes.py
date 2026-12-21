from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from jade_server.clients.jellyfin import LibraryTrack, UserTrackData
from jade_server.clients.listenbrainz import popularity_from, similar_recordings_from, tags_from
from jade_server.mixes import Feels, daypart_end, daypart_of, family_of_tag
from jade_server.recommend import Snapshot, Track
from jade_server.routes.plays import grade

A, B, C, D = (f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-1111-1111-111111111111" for n in "abcd")


def rec(prefix: str, i: int) -> str:
    return f"{prefix}{i:07d}-2222-2222-2222-222222222222"


def songs(prefix: str, artist: str, mbid: str, count: int, genres: tuple[str, ...]):
    return [
        LibraryTrack(
            id=f"{prefix}{i}",
            name=f"{artist} {i}",
            album_id=f"al-{prefix}{(i - 1) // 5}",
            album=f"Album {artist}",
            album_artist=artist,
            artists=[artist],
            duration_seconds=200,
            artist_mbids=[mbid],
            album_artist_mbids=[mbid],
            genres=list(genres),
            recording_mbid=rec(prefix, i),
        )
        for i in range(1, count + 1)
    ]


@pytest.fixture
async def home(ctx):
    """A library with two sides (songwriters and metal), and a person who plays both."""
    ctx.jellyfin.tracks = (
        songs("a", "Franco Battiato", A, 20, ("Cantautorato",))
        + songs("b", "Lucio Dalla", B, 20, ("Cantautori",))
        + songs("c", "Metallica", C, 20, ("Thrash Metal",))
        + songs("d", "Brian Eno", D, 20, ("Ambient",))
    )
    ctx.musicbrainz.profiles = {
        A: {"name": "Franco Battiato", "tags": [{"name": "cantautore", "count": 5}]},
        B: {"name": "Lucio Dalla", "tags": [{"name": "cantautore", "count": 5}]},
        C: {"name": "Metallica", "tags": [{"name": "thrash metal", "count": 9}]},
        D: {"name": "Brian Eno", "tags": [{"name": "ambient", "count": 9}]},
    }
    ctx.listenbrainz.popularity = {rec("b", i): (1000 * i, 100 * i) for i in range(1, 21)}
    ctx.listenbrainz.tags = {rec("a", 1): [{"name": "melancholic", "count": 10}]}
    ctx.listenbrainz.similar_songs = {
        rec("a", 1): [{"id": rec("b", 20), "score": 1.0}, {"id": "not-owned", "score": 0.9}]
    }
    headers = await ctx.login()
    now = ctx.clock()
    ctx.jellyfin.user_data = {
        "u-mattia": [UserTrackData(f"a{i}", 30 - i, now - timedelta(days=20 + i), i == 1) for i in range(1, 11)]
        + [UserTrackData(f"c{i}", 12 - i, now - timedelta(days=10 + i), False) for i in range(1, 9)]
        + [UserTrackData("b1", 6, now - timedelta(days=200), True)]
    }
    await ctx.app.state.indexer.run_once()
    return headers


async def mixes(ctx, headers, **params):
    response = await ctx.client.get("/api/v1/mixes", headers=headers, params={"tzOffset": 60, **params})
    assert response.status_code == 200, response.text
    return response.json()["mixes"]


def test_a_play_is_graded_by_how_far_it_went():
    assert grade(200, 200, False) == "full"
    assert grade(3, 200, True) == "bounce"
    assert grade(40, 200, True) == "skip"
    assert grade(40, 200, False) == "partial"


def test_tags_become_families_and_moods():
    assert family_of_tag("cantautorato") == "songwriter"
    assert family_of_tag("thrash metal") == "metal"
    assert family_of_tag("indie rock") == "indie"
    snap = Snapshot()
    snap.tracks["x"] = Track("x", "X", None, None, "name:x", "X", ["Death Metal"])
    snap.tracks["y"] = Track("y", "Y", None, None, "name:y", "Y", ["Ambient", "Chillout"])
    snap.tracks["z"] = Track("z", "Z", None, None, "name:z", "Z", [])
    feels = Feels(snap)
    assert feels.of("x").family == "metal" and feels.of("x").fit("energy") > feels.of("x").fit("chill")
    assert feels.of("y").fit("chill") > 0.7 and feels.of("y").intensity < feels.of("x").intensity
    assert not feels.of("z").known and feels.of("z").fit("party") == 0.3


def test_dayparts():
    assert [daypart_of(datetime(2026, 12, 21, h)) for h in (4, 5, 11, 18, 23)] == [
        "night",
        "morning",
        "afternoon",
        "evening",
        "night",
    ]
    assert daypart_end(datetime(2026, 12, 21, 23, 30)) == datetime(2026, 12, 22, 5)
    assert daypart_end(datetime(2026, 12, 21, 9, 30)) == datetime(2026, 12, 21, 11)


def test_listenbrainz_answers_are_read_defensively():
    assert popularity_from([{"recording_mbid": "X", "total_listen_count": 5, "total_user_count": 2}, "junk"]) == {
        "x": (5, 2)
    }
    assert popularity_from({"error": "no"}) == {}
    tags = tags_from(
        {"X": {"tag": {"recording": [{"tag": "Sad", "count": 3}], "artist": [{"tag": "pop", "count": 9}]}}}
    )
    assert [t["name"] for t in tags["x"]] == ["pop", "sad"]
    nested = [
        {"type": "dataset", "data": [{"recording_mbid": "b", "score": 50}, {"recording_mbid": "seed", "score": 99}]}
    ]
    assert similar_recordings_from("seed", nested) == [{"id": "b", "score": 1.0}]
    assert similar_recordings_from("seed", "nonsense") == []


async def test_the_index_learns_about_songs(ctx, home):
    assert "popularity:80" in ctx.listenbrainz.calls
    asked = [c for c in ctx.listenbrainz.calls if c.startswith("similar-recordings:")]
    assert f"similar-recordings:{rec('a', 1)}" in asked
    assert f"similar-recordings:{rec('d', 1)}" not in asked, "only songs the person likes are asked about"
    calls = len(ctx.listenbrainz.calls)
    await ctx.app.state.indexer.run_once()
    assert len(ctx.listenbrainz.calls) == calls, "nothing is asked twice within two months"


async def test_mixes_have_an_order_a_name_and_stay_the_same(ctx, home):
    found = await mixes(ctx, home)
    kinds = [m["kind"] for m in found]
    assert kinds[0] == "today" and found[0]["featured"] is True
    assert "weekly" in kinds and "genre-top" in kinds
    tastes = {m["title"]: m for m in found if m["kind"] == "taste"}
    assert set(tastes) == {"Mix Cantautori", "Mix Metal"}
    assert tastes["Mix Metal"]["mood"] == "energy"
    assert "Franco Battiato" in tastes["Mix Cantautori"]["subtitle"]
    for mix in found:
        assert mix["status"] == "ok" and mix["trackCount"] > 0 and mix["description"]
        assert 1 <= len(mix["coverTrackIds"]) <= 4
    again = await mixes(ctx, home)
    assert [(m["id"], m["coverTrackIds"]) for m in again] == [(m["id"], m["coverTrackIds"]) for m in found]
    english = await mixes(ctx, home, lang="en")
    assert english[0]["title"] in ("Morning mix", "Afternoon mix", "Evening mix", "Night mix")

    detail = (await ctx.client.get(f"/api/v1/mixes/{found[0]['id']}", headers=home)).json()
    assert len(detail["tracks"]) == found[0]["trackCount"]
    assert all(t["because"]["kind"] for t in detail["tracks"])
    artists = [t["artist"] for t in detail["tracks"]]
    assert all(a != b for a, b in zip(artists, artists[1:], strict=False)), "the same artist never twice in a row"
    same = (await ctx.client.get(f"/api/v1/mixes/{found[0]['id']}", headers=home)).json()
    assert [t["trackId"] for t in same["tracks"]] == [t["trackId"] for t in detail["tracks"]]


async def test_weekly_mix_is_mostly_new_and_knows_why(ctx, home):
    weekly = next(m for m in await mixes(ctx, home) if m["kind"] == "weekly")
    detail = (await ctx.client.get(f"/api/v1/mixes/{weekly['id']}", headers=home)).json()
    ids = [t["trackId"] for t in detail["tracks"]]
    played = {f"a{i}" for i in range(1, 11)} | {f"c{i}" for i in range(1, 9)} | {"b1"}
    assert sum(1 for t in ids if t not in played) >= len(ids) * 0.7
    by_id = {t["trackId"]: t for t in detail["tracks"]}
    assert by_id["b20"]["because"] == {
        "kind": "similar_track",
        "artist": "Franco Battiato",
        "track": "Franco Battiato 1",
    }
    dalla = [int(t[1:]) for t in ids if t.startswith("b")]
    assert dalla and max(dalla) >= 15, "among an artist's unknown songs, the better known are preferred"


async def test_today_changes_with_the_part_of_the_day_and_learns_from_it(ctx, home):
    first = (await mixes(ctx, home))[0]
    ctx.clock.advance(hours=7)
    later = (await mixes(ctx, home))[0]
    assert later["id"] != first["id"]
    # Fifteen evenings of metal: the evening mix leans there and says so.
    plays = []
    start = ctx.clock().replace(hour=18, minute=0, second=0, microsecond=0) - timedelta(days=20)
    for day in range(16):
        plays.append(
            {
                "trackId": f"c{day % 8 + 1}",
                "startedAt": (start + timedelta(days=day)).isoformat() + "Z",
                "secondsPlayed": 200,
                "durationSeconds": 200,
                "context": "album:al-c0",
            }
        )
    assert (await ctx.client.post("/api/v1/plays", json=plays, headers=home)).json() == {"accepted": 16}
    ctx.clock.now = ctx.clock().replace(hour=18, minute=30) + timedelta(days=1)
    evening = (await mixes(ctx, home))[0]
    assert evening["title"] == "Mix della sera" and evening["mood"] == "energy"
    assert "la sera" in evening["description"]
    detail = (await ctx.client.get(f"/api/v1/mixes/{evening['id']}", headers=home)).json()
    reasons = {t["because"]["kind"] for t in detail["tracks"]}
    assert "time_of_day" in reasons
    kinds = [m["kind"] for m in await mixes(ctx, home)]
    assert "on-repeat" in kinds


async def test_other_songs_and_made_on_request(ctx, home):
    found = await mixes(ctx, home)
    taste = next(m for m in found if m["title"] == "Mix Cantautori")
    before = (await ctx.client.get(f"/api/v1/mixes/{taste['id']}", headers=home)).json()
    after = (await ctx.client.post(f"/api/v1/mixes/{taste['id']}/refresh", headers=home)).json()
    assert after["id"] == before["id"]
    assert [t["trackId"] for t in after["tracks"]] != [t["trackId"] for t in before["tracks"]]

    options = (await ctx.client.get("/api/v1/mixes/options", headers=home)).json()
    assert [m["key"] for m in options["moods"]] == ["chill", "energy", "focus", "melancholy", "party"]
    assert {g["key"] for g in options["genres"]} == {"songwriter", "metal", "ambient"}

    body = {"mood": "focus", "seed": {"kind": "genre", "value": "ambient"}, "minutes": 30}
    made = (await ctx.client.post("/api/v1/mixes", json=body, headers=home)).json()
    assert made["kind"] == "custom" and made["title"] == "Concentrazione · Ambient"
    assert all(t["artist"] == "Brian Eno" for t in made["tracks"])
    assert 1500 <= 200 * len(made["tracks"]) <= 2200
    listed = await mixes(ctx, home)
    assert listed[-1]["id"] == made["id"] and listed[0]["kind"] == "today"

    calm = (await ctx.client.post("/api/v1/mixes", json={"mood": "energy", "minutes": 30}, headers=home)).json()
    energetic = sum(1 for t in calm["tracks"] if t["artist"] == "Metallica")
    assert energetic > len(calm["tracks"]) / 2, "from your most played, the mood decides"

    none = await ctx.client.post(
        "/api/v1/mixes", json={"seed": {"kind": "artist", "value": "Nessuno"}, "minutes": 30}, headers=home
    )
    assert none.status_code == 404 and none.json()["error"]["code"] == "nothing_found"
    assert (await ctx.client.delete(f"/api/v1/mixes/{made['id']}", headers=home)).json() == {"deleted": True}
    assert made["id"] not in [m["id"] for m in await mixes(ctx, home)]
    assert (await ctx.client.delete(f"/api/v1/mixes/{found[0]['id']}", headers=home)).status_code == 404


async def test_with_no_plays_the_mix_of_the_day_says_it_is_learning(ctx):
    ctx.jellyfin.tracks = songs("a", "Franco Battiato", A, 6, ("Pop",))
    headers = await ctx.login()
    await ctx.app.state.indexer.run_once()
    found = await mixes(ctx, headers)
    assert [(m["kind"], m["status"], m["trackCount"]) for m in found] == [("today", "learning", 0)]
    answer = await ctx.client.post("/api/v1/mixes", json={"mood": "chill"}, headers=headers)
    assert answer.status_code == 409
