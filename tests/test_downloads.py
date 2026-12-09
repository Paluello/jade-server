"""How a download from Soulseek reacts to what the other user does (or doesn't do)."""

from __future__ import annotations

from tests.conftest import folder_response, place_download
from tests.test_worker import FOLDER, new_request, run_until

CARLA = "@@carla\\flac\\Agaetis byrjun"


async def two_copies(ctx, headers, bob_free=True):
    ctx.slskd.next_responses = [
        folder_response("bob", FOLDER, free=bob_free),
        folder_response("carla", CARLA, free=False),
    ]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    return request_id


async def test_offline_peer_moves_to_next_copy_at_once(ctx):
    headers = await ctx.login()
    ctx.slskd.offline.add("bob")
    request_id = await two_copies(ctx, headers)
    await ctx.tick()  # bob is offline: carla is chosen
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "carla"
    bob = next(c for c in data["copies"] if c["username"] == "bob")
    assert bob["status"] == "failed" and bob["problem"] == "peer_offline"
    kinds = [e["kind"] for e in data["events"]]
    assert kinds[:4] == ["search_started", "search_done", "copy_chosen", "copy_failed"]


async def test_rejection_moves_on_and_bob_goes_last_next_time(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()  # enqueue at bob
    ctx.slskd.set_state("bob", "Completed, Rejected", exception="File not shared.")
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "carla"
    bob = next(c for c in data["copies"] if c["username"] == "bob")
    assert bob["problem"] == "peer_rejected" and bob["problemDetail"] == "File not shared."

    # Another album: bob has the better copy, but refused last time, so carla starts first.
    ctx.musicbrainz.release_data["releaseGroupId"] = "rg-2"
    ctx.slskd.next_responses = [folder_response("bob", FOLDER), folder_response("carla", CARLA, free=False)]
    response = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": "rg-2"}, headers=headers)
    other = response.json()["request"]["id"]
    data = await run_until(ctx, other, headers, "downloading")
    assert data["source"]["username"] == "carla"


async def test_queue_place_going_down_keeps_waiting(ctx):
    headers = await ctx.login()
    ctx.slskd.places["bob"] = 50
    request_id = await two_copies(ctx, headers)
    await ctx.tick()  # enqueue
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["wait"]["place"] == 50
    ctx.clock.advance(minutes=25)
    ctx.slskd.set_state("bob", "Queued, Remotely", placeInQueue=20)
    await ctx.tick()
    ctx.clock.advance(minutes=25)  # 50 minutes since asking, but only 25 since the place went down
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "bob" and data["wait"]["place"] == 20
    ctx.clock.advance(minutes=6)
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "carla"


async def test_lost_transfers_are_asked_again_once(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()
    ctx.slskd.transfers["bob"] = []  # slskd restarted and forgot
    await ctx.tick()  # notices
    await ctx.tick()  # asks again
    assert [u for u, _ in ctx.slskd.enqueued] == ["bob", "bob"]
    ctx.slskd.transfers["bob"] = []
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "carla"
    bob = next(c for c in data["copies"] if c["username"] == "bob")
    assert bob["problem"] == "download_lost"


async def test_stalled_transfer_is_retried_once_then_switched(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()
    ctx.slskd.set_state("bob", "InProgress", bytesTransferred=300)
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["wait"] is None and 0 < data["progress"] < 1
    ctx.clock.advance(minutes=11)
    await ctx.tick()  # stuck: asked again
    assert len(ctx.slskd.enqueued) == 2
    ctx.slskd.set_state("bob", "InProgress", bytesTransferred=300)
    await ctx.tick()  # moving again after the retry
    ctx.clock.advance(minutes=11)
    await ctx.tick()  # stuck a second time: next copy
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "carla"
    assert next(c for c in data["copies"] if c["username"] == "bob")["problem"] == "download_stalled"


async def test_refused_files_drop_the_copy(ctx):
    headers = await ctx.login()
    ctx.slskd.refuse_files.add(f"{FOLDER}\\01 - Song 1.flac")
    request_id = await two_copies(ctx, headers)
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "carla"


async def test_pick_while_downloading_switches_copy(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    carla = next(c for c in data["copies"] if c["username"] == "carla")
    response = await ctx.client.post(
        f"/api/v1/requests/{request_id}/pick", json={"candidateId": carla["id"]}, headers=headers
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["source"]["username"] == "carla"
    bob = next(c for c in data["copies"] if c["username"] == "bob")
    assert bob["problem"] == "changed_by_you"
    assert len(ctx.slskd.cancelled) == 2

    # bob's copy can be picked again later
    response = await ctx.client.post(
        f"/api/v1/requests/{request_id}/pick", json={"candidateId": bob["id"]}, headers=headers
    )
    assert response.json()["source"]["username"] == "bob"


async def test_retry_from_needs_you(ctx):
    headers = await ctx.login()
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "needs_pick")
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    response = await ctx.client.post(f"/api/v1/requests/{request_id}/retry", headers=headers)
    assert response.json()["state"] == "searching"
    await run_until(ctx, request_id, headers, "downloading")


async def test_slskd_down_freezes_the_timers(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()  # waiting in bob's queue, gives up in 30 minutes
    ctx.slskd.down = True
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["wait"]["kind"] == "service" and data["wait"]["service"] == "slskd"
    ctx.clock.advance(hours=3)
    await ctx.tick()
    ctx.slskd.down = False
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "bob"
    assert data["wait"]["kind"] == "remote_queue"
    kinds = [e["kind"] for e in data["events"]]
    assert "service_down" in kinds and "service_back" in kinds


async def test_soulseek_logged_out_holds_requests(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()
    ctx.slskd.logged_in = False
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["wait"]["service"] == "soulseek"


async def test_album_waiting_in_a_queue_frees_its_place(ctx):
    headers = await ctx.login()
    from jade_server.models import Request

    first = await two_copies(ctx, headers)
    await ctx.tick()  # first waits in bob's queue
    ids = []
    for n in range(2):
        async with ctx.app.state.services.sessions() as session:
            r = Request(
                user_id="u-mattia",
                release_group_id=f"rg-y{n}",
                release_id="r",
                artist="A",
                title=f"T{n}",
                track_count=1,
                tracks=[],
                state="queued",
            )
            session.add(r)
            await session.commit()
            ids.append(r.id)
    for s in ctx.slskd.searches.values():
        s["complete"] = False
    ctx.slskd.next_responses = []
    await ctx.tick()
    states = [(await ctx.get(i, headers))["state"] for i in ids]
    assert states == ["searching", "searching"]  # both started although `first` is still downloading
    assert (await ctx.get(first, headers))["wait"]["kind"] == "remote_queue"


async def test_whole_album_arrives_and_peer_is_forgiven(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()
    place_download(ctx.dirs["downloads"], FOLDER)
    ctx.slskd.finish("bob")
    data = await run_until(ctx, request_id, headers, "awaiting_approval")
    kinds = [e["kind"] for e in data["events"]]
    assert "downloaded" in kinds and data["wait"] is None


async def test_slskd_down_while_searching_waits_quietly(ctx):
    headers = await ctx.login()
    ctx.slskd.down = True
    request_id = await new_request(ctx, headers)
    await ctx.tick(20)
    data = await ctx.get(request_id, headers)
    assert data["state"] == "searching" and data["wait"]["kind"] == "service"
    assert len(data["events"]) <= 2
    ctx.slskd.down = False
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    await run_until(ctx, request_id, headers, "downloading")


async def test_lost_search_starts_again_instead_of_waiting_forever(ctx):
    from jade_server.clients.slskd import SlskdError

    headers = await ctx.login()
    ctx.slskd.next_responses = [folder_response("bob", FOLDER)]
    original = ctx.slskd.search_state
    lost = {"on": True}

    async def search_state(search_id):
        if lost["on"]:
            raise SlskdError("slskd GET /searches/x: HTTP 404")
        return await original(search_id)

    ctx.slskd.search_state = search_state
    request_id = await new_request(ctx, headers)
    await ctx.tick(15)
    assert len(ctx.slskd.searches) >= 2  # gave up on the lost search and started a new one
    lost["on"] = False
    await run_until(ctx, request_id, headers, "downloading")


async def test_retried_file_starting_from_zero_is_not_called_stalled(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()
    ctx.slskd.set_state("bob", "InProgress", bytesTransferred=400)
    await ctx.tick()
    ctx.slskd.set_state("bob", "Completed, Errored", index=0)
    await ctx.tick()  # file 1 asked again
    ctx.slskd.set_state("bob", "InProgress", index=0, bytesTransferred=50)
    for _ in range(3):
        ctx.clock.advance(minutes=6)
        t = ctx.slskd.transfers["bob"][0]
        t["bytesTransferred"] += 50
        await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "bob"


async def test_other_folders_of_an_offline_user_are_not_tried_alone(ctx):
    headers = await ctx.login()
    ctx.slskd.offline.add("bob")
    ctx.slskd.next_responses = [
        folder_response("bob", FOLDER),
        folder_response("bob", "@@bob\\Other\\Agaetis byrjun"),
        folder_response("carla", CARLA, free=False),
    ]
    request_id = await new_request(ctx, headers)
    await run_until(ctx, request_id, headers, "downloading")
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "carla"
    assert [u for u, _ in ctx.slskd.enqueued] == ["carla"] or ctx.slskd.enqueued == []


async def test_waiting_in_our_own_slskd_queue_does_not_blame_the_peer(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    await ctx.tick()
    ctx.slskd.set_state("bob", "Queued, Locally")
    for _ in range(4):
        ctx.clock.advance(minutes=20)
        await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["source"]["username"] == "bob"


async def test_one_broken_request_does_not_stop_the_others(ctx):
    headers = await ctx.login()
    request_id = await two_copies(ctx, headers)
    original = ctx.slskd.downloads

    async def downloads(username):
        if username == "bob":
            raise KeyError("boom")
        return await original(username)

    ctx.slskd.downloads = downloads
    await ctx.tick()  # enqueue (no downloads call)
    await ctx.tick()  # raises inside the step
    ctx.musicbrainz.release_data["releaseGroupId"] = "rg-2"
    ctx.slskd.next_responses = [folder_response("carla", CARLA)]
    response = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": "rg-2"}, headers=headers)
    assert response.status_code == 200, response.text
    other = response.json()["request"]["id"]
    await run_until(ctx, other, headers, "downloading")
    assert request_id != other
