from __future__ import annotations

import shutil

import mutagen
import pytest

from tests.conftest import FIXTURES, RG_ID, folder_response, place_download

FOLDER = "@@bob\\Music\\Sigur Ros\\Agaetis byrjun"


async def new_request(ctx, headers, force: bool = False) -> int:
    body = {"releaseGroupId": RG_ID, "force": force}
    response = await ctx.client.post("/api/v1/requests", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["request"]["id"]


async def run_until(ctx, request_id, headers, state, max_ticks=10) -> dict:
    for _ in range(max_ticks):
        data = await ctx.get(request_id, headers)
        if data["state"] == state:
            return data
        await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["state"] == state, data
    return data


async def test_happy_path_ends_waiting_for_approval_with_tagged_files(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)

    data = await run_until(ctx, request_id, headers, "downloading")
    assert data["source"]["username"] == "bob"
    await ctx.tick()  # enqueue
    assert ctx.slskd.enqueued[0][0] == "bob"

    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    data = await run_until(ctx, request_id, headers, "awaiting_approval")
    assert data["checks"]["tracksMatch"] and data["checks"]["durationsOk"] and data["checks"]["tagged"]
    assert ctx.jellyfin.refresh_calls == 1

    album = ctx.dirs["music"] / "Sigur Rós" / "Ágætis byrjun_ Test (1999)"
    assert sorted(p.name for p in album.iterdir()) == ["01 - Svefn-g-englar.flac", "02 - Starálfur_.flac", "cover.jpg"]
    tags = mutagen.File(album / "02 - Starálfur_.flac")
    assert tags["TITLE"] == ["Starálfur?"]
    assert tags["ALBUMARTIST"] == ["Sigur Rós"]
    assert tags["MUSICBRAINZ_RELEASEGROUPID"] == [RG_ID]
    assert tags.pictures and tags.pictures[0].type == 3
    # downloaded copies are cleaned up, staging folder is gone
    assert not any(ctx.dirs["downloads"].rglob("*.flac"))
    assert not any((ctx.dirs["music"] / ".jade-tmp").iterdir())

    response = await ctx.client.post(f"/api/v1/requests/{request_id}/approve", headers=headers)
    assert response.json()["state"] == "approved"
    assert album.exists()


async def test_incomplete_folder_never_starts_alone(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER, count=1)]
    request_id = await new_request(ctx, headers)
    data = await run_until(ctx, request_id, headers, "needs_pick")
    assert len(data["candidates"]) == 1
    assert ctx.slskd.enqueued == []

    picked = await ctx.client.post(
        f"/api/v1/requests/{request_id}/pick", json={"candidateId": data["candidates"][0]["id"]}, headers=headers
    )
    assert picked.json()["state"] == "downloading"


async def test_no_results_fails_and_retry_searches_again(ctx):
    headers = await ctx.login()
    request_id = await new_request(ctx, headers)
    data = await run_until(ctx, request_id, headers, "failed")
    assert data["errorCode"] == "no_results"

    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    retried = await ctx.client.post(f"/api/v1/requests/{request_id}/retry", headers=headers)
    assert retried.json()["state"] == "searching"
    await run_until(ctx, request_id, headers, "downloading")


async def test_failed_download_moves_to_next_copy(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = [
        folder_response("bob", FOLDER),
        folder_response("carla", "@@carla\\flac\\Agaetis byrjun", free=False),
    ]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    ctx.slskd.finish("bob", "Completed, Errored")
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["state"] == "downloading"
    assert data["source"]["username"] == "carla"
    statuses = {c["username"]: c["status"] for c in data["candidates"]}
    assert "bob" not in statuses  # failed copies are no longer offered


async def test_wrong_durations_fail_verification(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    # files on disk are 2 s long, but this edition says 3 minutes per track
    for t in ctx.musicbrainz.release_data["tracks"]:
        t["lengthMs"] = 180_000
    from jade_server.models import Request

    async with ctx.app.state.services.sessions() as session:
        request = await session.get(Request, request_id)
        request.tracks = [{**t, "lengthMs": 180_000} for t in request.tracks]
        await session.commit()
    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    data = await run_until(ctx, request_id, headers, "failed")
    assert data["errorCode"] == "verification_failed"
    assert not (ctx.dirs["music"] / "Sigur Rós").exists()


async def test_reject_moves_album_to_trash_and_tries_another_copy(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    await run_until(ctx, request_id, headers, "awaiting_approval")
    album = ctx.dirs["music"] / "Sigur Rós" / "Ágætis byrjun_ Test (1999)"
    assert album.exists()

    ctx.slskd.next_responses = [folder_response("bob", FOLDER), folder_response("dora", "@@dora\\a\\Agaetis")]
    response = await ctx.client.post(
        f"/api/v1/requests/{request_id}/reject", json={"reason": "wrong edition", "tryAnother": True}, headers=headers
    )
    assert response.json()["state"] == "searching"
    assert not album.exists()
    assert not (ctx.dirs["music"] / "Sigur Rós").exists()
    trashed = ctx.dirs["data"] / "trash" / str(request_id) / album.name
    assert (trashed / "01 - Svefn-g-englar.flac").exists()

    data = await run_until(ctx, request_id, headers, "downloading")
    assert data["source"]["username"] == "dora"  # the rejected copy is not tried again


async def test_reject_without_retry_keeps_record(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    await run_until(ctx, request_id, headers, "awaiting_approval")
    response = await ctx.client.post(f"/api/v1/requests/{request_id}/reject", json={}, headers=headers)
    assert response.json()["state"] == "rejected"
    listed = (await ctx.client.get("/api/v1/requests", headers=headers)).json()["requests"]
    assert [r["state"] for r in listed] == ["rejected"]


async def test_existing_folder_in_library_is_never_overwritten(ctx):
    headers = await ctx.login()
    existing = ctx.dirs["music"] / "Sigur Rós" / "Ágætis byrjun_ Test (1999)"
    existing.mkdir(parents=True)
    (existing / "mine.flac").write_bytes(b"x")
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    # Even when the person insists on a second copy, the folder that is there is never touched.
    request_id = await new_request(ctx, headers, force=True)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    data = await run_until(ctx, request_id, headers, "failed")
    assert data["errorCode"] == "already_exists"
    assert sorted(p.name for p in existing.iterdir()) == ["mine.flac"]


async def test_crash_after_move_resumes_without_duplicates(ctx):
    """The album was moved into the library but the server died before saving the new state."""
    from jade_server.models import Request, RequestState

    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    await run_until(ctx, request_id, headers, "refreshing")

    async with ctx.app.state.services.sessions() as session:
        request = await session.get(Request, request_id)
        request.state = RequestState.IMPORTING  # as if the commit after the move never happened
        await session.commit()
    data = await run_until(ctx, request_id, headers, "awaiting_approval")
    assert data["errorCode"] is None
    album = ctx.dirs["music"] / "Sigur Rós" / "Ágætis byrjun_ Test (1999)"
    assert len(list(album.glob("*.flac"))) == 2
    assert not (ctx.dirs["music"] / "Sigur Rós" / "Ágætis byrjun_ Test (1999) (2)").exists()


async def test_jellyfin_refresh_retries_then_still_finishes(ctx):
    headers = await ctx.login()
    ctx.jellyfin.refresh_failures = 5
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    await run_until(ctx, request_id, headers, "refreshing")
    for _ in range(4):
        ctx.clock.advance(minutes=5)
        await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["state"] == "awaiting_approval"
    assert data["checks"]["jellyfinRefreshed"] is False
    assert ctx.jellyfin.refresh_calls == 3


async def test_stalled_download_gives_up_after_timeout(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    ctx.clock.advance(hours=7)
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["state"] == "failed"
    assert data["errorCode"] == "download_failed"
    assert ctx.slskd.cancelled  # the transfers on slskd were stopped


async def test_cancel_stops_download(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    response = await ctx.client.delete(f"/api/v1/requests/{request_id}", headers=headers)
    assert response.json()["state"] == "cancelled"
    assert len(ctx.slskd.cancelled) == 2


async def test_only_two_requests_active_at_once(ctx):
    headers = await ctx.login()
    ctx.slskd.next_responses = []
    from jade_server.models import Request

    ids = []
    for _ in range(3):
        async with ctx.app.state.services.sessions() as session:
            r = Request(
                user_id="u-mattia",
                release_group_id=f"rg-x{len(ids)}",
                release_id="r",
                artist="A",
                title=f"T{len(ids)}",
                track_count=1,
                tracks=[],
                state="queued",
            )
            session.add(r)
            await session.commit()
            ids.append(r.id)
    for s in ctx.slskd.searches.values():
        s["complete"] = False
    await ctx.tick()
    states = [(await ctx.get(i, headers))["state"] for i in ids]
    assert states == ["searching", "searching", "queued"]


@pytest.mark.parametrize("ext", ["mp3"])
async def test_mp3_album_is_tagged(ctx, ext):
    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER, ext=ext, bitrate=320)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    place_download(ctx.dirs["downloads"], FOLDER, ext=ext)
    ctx.slskd.finish("bob")
    await run_until(ctx, request_id, headers, "awaiting_approval")
    song = ctx.dirs["music"] / "Sigur Rós" / "Ágætis byrjun_ Test (1999)" / "01 - Svefn-g-englar.mp3"
    tags = mutagen.File(song)
    assert str(tags["TIT2"]) == "Svefn-g-englar"
    assert str(tags["TXXX:MusicBrainz Release Group Id"]) == RG_ID
    assert "APIC:Cover" in tags


def place_import(import_dir, folder: str = "Sigur Ros - Agaetis byrjun", count: int = 2) -> None:
    target = import_dir / folder
    target.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        shutil.copyfile(FIXTURES / "track.flac", target / f"0{i + 1} - Song {i + 1}.flac")


async def test_import_folder_is_used_first_and_emptied(ctx, tmp_path):
    import_dir = tmp_path / "import"
    place_import(import_dir)
    ctx.app.state.services.settings.import_dir = import_dir
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    headers = await ctx.login()
    request_id = await new_request(ctx, headers)

    data = await run_until(ctx, request_id, headers, "awaiting_approval")
    assert data["source"]["source"] == "import"
    assert data["source"]["sourceName"] == "Cartella di importazione"
    assert ctx.slskd.searches == {}  # Soulseek was never asked
    assert ctx.slskd.enqueued == []
    assert not any(import_dir.rglob("*.flac"))
    assert (ctx.dirs["music"] / "Sigur Rós" / "Ágætis byrjun_ Test (1999)").exists()


async def test_soulseek_turned_off_never_searches(ctx):
    ctx.app.state.services.settings.slskd_enabled = False
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    headers = await ctx.login()
    request_id = await new_request(ctx, headers)
    data = await run_until(ctx, request_id, headers, "failed")
    assert data["errorCode"] == "no_results"
    assert ctx.slskd.searches == {}


async def import_with_credit(ctx, credit: str, main: str) -> tuple[int, dict]:
    headers = await ctx.login()
    ctx.musicbrainz.release_data["artist"] = credit
    ctx.musicbrainz.release_data["mainArtist"] = main
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    return request_id, await run_until(ctx, request_id, headers, "awaiting_approval")


async def test_album_artist_is_the_main_artist_and_songs_keep_the_credit(ctx):
    await import_with_credit(ctx, "Sigur Rós & Amiina", "Sigur Rós")
    album = ctx.dirs["music"] / "Sigur Rós" / "Ágætis byrjun_ Test (1999)"
    tags = mutagen.File(album / "01 - Svefn-g-englar.flac")
    assert tags["ALBUMARTIST"] == ["Sigur Rós"]
    assert tags["ARTIST"] == ["Sigur Rós & Amiina"]


async def test_album_artist_follows_the_library_spelling(ctx):
    """A band credited as one artist ("Giorgio Canali & Rossofuoco") goes with the artist already there."""
    (ctx.dirs["music"] / "Sigur Ros").mkdir()
    await import_with_credit(ctx, "Sigur Rós & Amiina", "Sigur Rós & Amiina")
    assert (ctx.dirs["music"] / "Sigur Ros" / "Ágætis byrjun_ Test (1999)").is_dir()


async def test_credit_mode_keeps_the_full_credit(ctx):
    ctx.app.state.services.settings.album_artist = "credit"
    await import_with_credit(ctx, "Sigur Rós & Amiina", "Sigur Rós")
    assert (ctx.dirs["music"] / "Sigur Rós & Amiina" / "Ágætis byrjun_ Test (1999)").is_dir()
