from __future__ import annotations

import httpx
from sqlalchemy import select

from jade_server.clients.jellyfin import LibraryTrack, SongLyrics, lyrics_from_dto
from jade_server.clients.lrclib import LrclibClient, LrclibLyrics
from jade_server.lyrics import core_title, parse_lrc, same_artist, same_title, similarity
from jade_server.models import LyricsCheck

WORDS_A = "Il treno parte alle sette e io non ci sono\nTi aspetto ancora sul binario vuoto\nPioggia sulle mani"
WORDS_B = "Dancing in the kitchen with the lights down low\nNobody else has to know\nMove your feet"


def song(i: int, *, name: str | None = None, duration: float = 200, has_lyrics: bool | None = False) -> LibraryTrack:
    return LibraryTrack(
        id=f"t{i}",
        name=name or f"Song {i}",
        album="Album",
        album_artist="Artist",
        artists=["Artist"],
        duration_seconds=duration,
        has_lyrics=has_lyrics,
    )


def synced(text: str, step: float = 10.0, start: float = 5.0) -> str:
    return "\n".join(
        f"[{int((start + i * step) // 60):02d}:{(start + i * step) % 60:05.2f}]{line}"
        for i, line in enumerate(text.splitlines())
    )


def found(
    title: str = "Song 1",
    *,
    text: str = WORDS_A,
    duration: float = 200,
    sync: bool = True,
    instrumental: bool = False,
    id: int = 1,
) -> LrclibLyrics:
    return LrclibLyrics(
        id=id,
        track_name=title,
        artist_name="Artist",
        album_name="Album",
        duration_seconds=duration,
        instrumental=instrumental,
        plain=None if instrumental else text,
        synced=synced(text) if sync and not instrumental else None,
    )


def current(text: str, *, synced_from: float | None = 5.0, step: float = 10.0, **meta) -> SongLyrics:
    lines = [
        (line, None if synced_from is None else synced_from + i * step) for i, line in enumerate(text.splitlines())
    ]
    return SongLyrics(lines=lines, is_synced=synced_from is not None, **meta)


async def index_and_check(ctx) -> dict[str, int]:
    await ctx.app.state.indexer.sync_library()
    return await ctx.app.state.lyrics.run_once()


async def checks(ctx) -> dict[str, LyricsCheck]:
    async with ctx.app.state.services.sessions() as session:
        return {c.track_id: c for c in await session.scalars(select(LyricsCheck))}


# ----- comparing -----


def test_titles_and_artists_compare_loosely():
    assert core_title("Yesterday (Remastered 2009)") == "yesterday"
    assert same_title("Yesterday - Remastered 2009", "Yesterday")
    assert not same_title("Let It Be", "Yesterday")
    assert same_artist("Mina feat. Celentano", ["Adriano Celentano"])
    assert same_artist("The Beatles", ["Beatles"])
    assert not same_artist("Vasco Rossi", ["Lucio Dalla"])


def test_similarity_tells_songs_apart():
    assert similarity(WORDS_A, WORDS_A.upper()) == 1.0
    assert similarity(WORDS_A, WORDS_B) < 0.2
    assert similarity(WORDS_A, "") == 0.0


def test_lrc_lines_get_their_seconds():
    lines = parse_lrc("[ar:Artist]\n[00:12.50]Uno\n[01:02.00][02:00.00]Due\n")
    assert lines == [("Uno", 12.5), ("Due", 62.0), ("Due", 120.0)]


def test_jellyfin_lyrics_read_metadata():
    lyrics = lyrics_from_dto(
        {
            "Metadata": {"Title": "Song", "Artist": "Artist", "Length": 2_000_000_000, "IsSynced": True},
            "Lyrics": [{"Text": "Uno", "Start": 50_000_000}, {"Text": "Due", "Start": 100_000_000}],
        }
    )
    assert lyrics is not None and lyrics.is_synced
    assert lyrics.length_seconds == 200
    assert lyrics.lines[1] == ("Due", 10.0)
    assert lyrics_from_dto({"Lyrics": [{"Text": " "}]}) is None


async def test_lrclib_client_asks_for_this_exact_song():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/get":
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "trackName": "Song",
                    "artistName": "Artist",
                    "albumName": "Album",
                    "duration": 200,
                    "instrumental": False,
                    "plainLyrics": "Uno",
                    "syncedLyrics": "[00:01.00]Uno",
                },
            )
        return httpx.Response(404, json={"message": "not found"})

    client = LrclibClient(
        "https://lrclib.test", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), interval=0
    )
    result = await client.get(title="Song", artist="Artist", album="Album", duration_seconds=199.6)
    assert result is not None and result.id == 7 and result.has_text
    assert seen[0].url.params["duration"] == "200"
    assert "JadeServer" in seen[0].headers["User-Agent"]
    assert await client.search(title="Other", artist="Artist") == []


# ----- the background job -----


async def test_missing_lyrics_are_added_most_played_first(ctx):
    ctx.jellyfin.tracks = [song(1), song(2), song(3)]
    ctx.lrclib.exact[("Song 1", "Artist")] = found()
    ctx.lrclib.exact[("Song 3", "Artist")] = found("Song 3", instrumental=True)
    counts = await index_and_check(ctx)
    assert counts == {"added": 1, "missing": 1, "instrumental": 1}
    assert ctx.jellyfin.saved_lyrics[0][0] == "t1" and ctx.jellyfin.saved_lyrics[0][2] == "lrc"
    assert ctx.jellyfin.deleted_lyrics == []

    # Nothing is asked again until something changes.
    ctx.lrclib.calls.clear()
    assert await ctx.app.state.lyrics.run_once() == {}
    assert ctx.lrclib.calls == []


async def test_plain_lyrics_are_saved_as_text(ctx):
    ctx.jellyfin.tracks = [song(1)]
    ctx.lrclib.exact[("Song 1", "Artist")] = found(sync=False)
    await index_and_check(ctx)
    assert ctx.jellyfin.saved_lyrics[0][2] == "txt"


async def test_added_lyrics_are_checked_again_once_jellyfin_has_them(ctx):
    ctx.jellyfin.tracks = [song(1)]
    ctx.lrclib.exact[("Song 1", "Artist")] = found()
    await index_and_check(ctx)
    ctx.jellyfin.tracks = [song(1, has_lyrics=True)]
    assert await index_and_check(ctx) == {"added": 1}
    assert (await checks(ctx))["t1"].status == "added"
    assert len(ctx.jellyfin.saved_lyrics) == 1


async def test_lyrics_of_another_song_are_replaced(ctx):
    ctx.jellyfin.tracks = [song(1, has_lyrics=True)]
    # Lines up to 5 minutes in a 200-second song, and the file says it is another title.
    ctx.jellyfin.song_lyrics["t1"] = current(WORDS_B, step=150, title="Other Song")
    ctx.lrclib.exact[("Song 1", "Artist")] = found()
    assert await index_and_check(ctx) == {"replaced": 1}
    check = (await checks(ctx))["t1"]
    assert set(check.reasons) >= {"too_long", "other_title", "differs"}
    assert check.changed_at is not None
    assert ctx.jellyfin.deleted_lyrics == ["t1"]
    assert similarity(ctx.jellyfin.song_lyrics["t1"].text, WORDS_A) == 1.0


async def test_doubtful_lyrics_without_a_better_version_are_kept_and_marked(ctx):
    ctx.jellyfin.tracks = [song(1, has_lyrics=True)]
    ctx.jellyfin.song_lyrics["t1"] = current(WORDS_B, artist="Someone Else", length_seconds=320)
    assert await index_and_check(ctx) == {"doubtful": 1}
    check = (await checks(ctx))["t1"]
    assert set(check.reasons) == {"other_artist", "other_length"}
    assert ctx.jellyfin.deleted_lyrics == [] and ctx.jellyfin.saved_lyrics == []

    headers = await ctx.login()
    response = await ctx.client.get("/api/v1/lyrics/tracks/t1", headers=headers)
    assert response.json()["status"] == "doubtful"
    summary = (await ctx.client.get("/api/v1/lyrics/summary", headers=headers)).json()
    assert summary["counts"]["doubtful"] == 1
    assert summary["doubtful"][0]["name"] == "Song 1"


async def test_right_lyrics_stay_as_they_are(ctx):
    ctx.jellyfin.tracks = [song(1, has_lyrics=True)]
    ctx.jellyfin.song_lyrics["t1"] = current(WORDS_A, title="Song 1 (Remastered)", artist="Artist")
    ctx.lrclib.exact[("Song 1", "Artist")] = found()
    assert await index_and_check(ctx) == {"ok": 1}
    assert ctx.jellyfin.saved_lyrics == []


async def test_plain_lyrics_become_synced_when_the_words_match(ctx):
    ctx.jellyfin.tracks = [song(1, has_lyrics=True)]
    ctx.jellyfin.song_lyrics["t1"] = current(WORDS_A, synced_from=None)
    ctx.lrclib.exact[("Song 1", "Artist")] = found()
    assert await index_and_check(ctx) == {"improved": 1}
    assert ctx.jellyfin.song_lyrics["t1"].is_synced


async def test_a_version_of_another_length_is_not_used(ctx):
    ctx.jellyfin.tracks = [song(1)]
    # Only a live version, 40 seconds longer: it doesn't fit the song.
    ctx.lrclib.versions[("Song 1", "Artist")] = [found(duration=240, id=2)]
    assert await index_and_check(ctx) == {"missing": 1}
    ctx.lrclib.versions[("Song 1", "Artist")].append(found(duration=201, sync=False, id=3))
    ctx.clock.advance(days=31)
    assert await index_and_check(ctx) == {"added": 1}
    assert (await checks(ctx))["t1"].lrclib_id == 3


async def test_hints_from_the_app_make_the_server_look_again(ctx):
    ctx.jellyfin.tracks = [song(1, has_lyrics=True)]
    ctx.jellyfin.song_lyrics["t1"] = current(WORDS_B)
    assert await index_and_check(ctx) == {"ok": 1}

    mattia = await ctx.login()
    anna = await ctx.login("anna", "pw")
    body = {"trackId": "t1", "kind": "closed_quickly"}
    ctx.clock.advance(minutes=1)
    assert (await ctx.client.post("/api/v1/lyrics/signals", json=body, headers=mattia)).json() == {"recorded": True}
    # One a day per person.
    assert (await ctx.client.post("/api/v1/lyrics/signals", json=body, headers=mattia)).json() == {"recorded": False}
    assert await ctx.app.state.lyrics.run_once() == {}

    # A second person: the server looks again and finds the right version.
    await ctx.client.post("/api/v1/lyrics/signals", json=body, headers=anna)
    ctx.lrclib.exact[("Song 1", "Artist")] = found()
    assert await ctx.app.state.lyrics.run_once() == {"replaced": 1}
    assert "listeners" in (await checks(ctx))["t1"].reasons

    # Old hints don't count again.
    assert await ctx.app.state.lyrics.run_once() == {}


async def test_hints_alone_without_a_better_version_mark_the_lyrics_doubtful(ctx):
    ctx.jellyfin.tracks = [song(1, has_lyrics=True)]
    ctx.jellyfin.song_lyrics["t1"] = current(WORDS_A)
    ctx.lrclib.exact[("Song 1", "Artist")] = found()
    await index_and_check(ctx)
    for name, password in (("mattia", "segreto"), ("anna", "pw")):
        headers = await ctx.login(name, password)
        ctx.clock.advance(minutes=1)
        await ctx.client.post(
            "/api/v1/lyrics/signals", json={"trackId": "t1", "kind": "closed_quickly"}, headers=headers
        )
    # LRCLIB has the same words: nothing better to put there, so they stay with a warning.
    assert await ctx.app.state.lyrics.run_once() == {"doubtful": 1}
    assert (await checks(ctx))["t1"].reasons == ["listeners"]


async def test_lrclib_down_stops_the_round_and_resumes_later(ctx):
    ctx.jellyfin.tracks = [song(1), song(2)]
    ctx.lrclib.down = True
    assert await index_and_check(ctx) == {}
    ctx.lrclib.down = False
    assert await ctx.app.state.lyrics.run_once() == {"missing": 2}


async def test_apps_learn_which_lyrics_changed(ctx):
    ctx.jellyfin.tracks = [song(1), song(2)]
    ctx.lrclib.exact[("Song 1", "Artist")] = found()
    headers = await ctx.login()
    first = (await ctx.client.get("/api/v1/lyrics/changes", headers=headers)).json()
    assert first["trackIds"] == []
    ctx.clock.advance(seconds=1)
    await index_and_check(ctx)
    changes = (await ctx.client.get("/api/v1/lyrics/changes", params={"since": first["until"]}, headers=headers)).json()
    assert changes["trackIds"] == ["t1"]
    later = (await ctx.client.get("/api/v1/lyrics/changes", params={"since": changes["until"]}, headers=headers)).json()
    assert later["trackIds"] == []


async def test_summary_and_manual_round_are_for_administrators(ctx):
    anna = await ctx.login("anna", "pw")
    assert (await ctx.client.get("/api/v1/lyrics/summary", headers=anna)).status_code == 403
    assert (await ctx.client.post("/api/v1/lyrics/check", headers=anna)).status_code == 403
    assert (
        await ctx.client.post("/api/v1/lyrics/signals", json={"trackId": "t1", "kind": "x"}, headers=anna)
    ).status_code == 400
    mattia = await ctx.login()
    assert (await ctx.client.post("/api/v1/lyrics/check", headers=mattia)).status_code == 202
