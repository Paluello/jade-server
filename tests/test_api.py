from __future__ import annotations

from datetime import timedelta

from jade_server.clients.jellyfin import LibraryAlbum
from jade_server.security import issue_token
from tests.conftest import RG_ID


async def test_health_needs_no_login(ctx):
    response = await ctx.client.get("/api/v1/health")
    assert response.status_code == 200
    body = response.json()
    assert body["version"] == "1.3.0"
    assert body["jellyfin"] == "ok"


async def test_login_with_jellyfin_account(ctx):
    response = await ctx.client.post("/api/v1/auth/login", json={"username": "anna", "password": "pw"})
    assert response.status_code == 200
    assert response.json()["user"] == {"id": "u-anna", "name": "Anna", "isAdmin": False}
    me = await ctx.client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {response.json()['token']}"})
    assert me.json()["name"] == "Anna"


async def test_wrong_password(ctx):
    response = await ctx.client.post("/api/v1/auth/login", json={"username": "anna", "password": "no"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_credentials"


async def test_tampered_and_expired_tokens_are_refused(ctx, settings):
    await ctx.login("anna", "pw")
    bad = await ctx.client.get("/api/v1/auth/me", headers={"Authorization": "Bearer abc.def.ghi"})
    assert bad.status_code == 401
    expired = issue_token("u-anna", settings.signing_key, days=-1)
    response = await ctx.client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {expired}"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_token"
    none = await ctx.client.get("/api/v1/requests")
    assert none.status_code == 401


async def test_catalog_search_marks_library_and_requests(ctx):
    headers = await ctx.login()
    ctx.jellyfin.library = [LibraryAlbum(name="Takk...", artist="Sigur Rós", release_group_id=None, release_id=None)]
    await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    response = await ctx.client.get("/api/v1/catalog/search", params={"q": "sigur ros"}, headers=headers)
    albums = {a["id"]: a for a in response.json()["albums"]}
    assert albums[RG_ID]["requestId"] is not None and albums[RG_ID]["inLibrary"] is False
    assert albums["rg-2"]["inLibrary"] is True and albums["rg-2"]["requestId"] is None


async def test_catalog_album_not_found(ctx):
    headers = await ctx.login()
    response = await ctx.client.get("/api/v1/catalog/albums/nope", headers=headers)
    assert response.status_code == 404


async def test_requesting_the_same_album_twice_returns_the_first(ctx):
    headers = await ctx.login()
    first = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    second = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    assert first.json()["created"] is True
    assert second.json()["created"] is False
    assert second.json()["request"]["id"] == first.json()["request"]["id"]


async def test_people_only_see_their_own_requests(ctx):
    anna = await ctx.login("anna", "pw")
    luca = await ctx.login("luca", "pw")
    mattia = await ctx.login()  # admin
    created = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=anna)
    request_id = created.json()["request"]["id"]

    assert (await ctx.client.get("/api/v1/requests", headers=luca)).json()["requests"] == []
    assert (await ctx.client.get(f"/api/v1/requests/{request_id}", headers=luca)).status_code == 404
    assert (await ctx.client.delete(f"/api/v1/requests/{request_id}", headers=luca)).status_code == 404
    assert len((await ctx.client.get("/api/v1/requests", headers=mattia)).json()["requests"]) == 1
    assert (await ctx.client.get(f"/api/v1/requests/{request_id}", headers=anna)).status_code == 200


async def test_summary_counts(ctx):
    headers = await ctx.login()
    await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    summary = (await ctx.client.get("/api/v1/requests/summary", headers=headers)).json()
    assert summary == {"awaitingApproval": 0, "needsPick": 0, "active": 1, "failed": 0}


async def test_approve_only_when_waiting(ctx):
    headers = await ctx.login()
    created = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    response = await ctx.client.post(f"/api/v1/requests/{created.json()['request']['id']}/approve", headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_state"


async def test_plays_are_saved_once(ctx):
    headers = await ctx.login()
    plays = [
        {"trackId": "t1", "startedAt": "2026-11-28T20:00:00Z", "secondsPlayed": 180, "skipped": False},
        {
            "trackId": "t2",
            "startedAt": "2026-11-28T20:03:00+01:00",
            "secondsPlayed": 12,
            "skipped": True,
            "source": "album:abc",
        },
    ]
    first = await ctx.client.post("/api/v1/plays", json=plays, headers=headers)
    again = await ctx.client.post("/api/v1/plays", json=plays, headers=headers)
    assert first.json()["accepted"] == 2
    assert again.json()["accepted"] == 0


async def test_plays_summary_counts_like_the_app(ctx):
    headers = await ctx.login()
    now = ctx.clock()
    recent = now.isoformat() + "Z"
    old = (now - timedelta(days=3)).isoformat() + "Z"
    plays = [
        # Half of a 3-minute song: counts.
        {"trackId": "t1", "startedAt": recent, "secondsPlayed": 95, "durationSeconds": 180},
        # 4 minutes of a 20-minute song: counts.
        {"trackId": "t2", "startedAt": old, "secondsPlayed": 240, "durationSeconds": 1200},
        # A skip.
        {"trackId": "t3", "startedAt": recent, "secondsPlayed": 5, "durationSeconds": 200, "skipped": True},
        # No duration from older apps: needs 4 minutes.
        {"trackId": "t4", "startedAt": recent, "secondsPlayed": 100},
    ]
    assert (await ctx.client.post("/api/v1/plays", json=plays, headers=headers)).json()["accepted"] == 4
    other = await ctx.login("anna", "pw")
    await ctx.client.post("/api/v1/plays", json=plays[:1], headers=other)

    summary = (await ctx.client.get("/api/v1/plays/summary", headers=headers)).json()
    assert summary == {
        "total": 4,
        "counted": 2,
        "skipped": 1,
        "countedLast24h": 1,
        "lastPlayedAt": now.isoformat() + "Z",
    }


async def test_plays_limit(ctx):
    headers = await ctx.login()
    plays = [{"trackId": f"t{i}", "startedAt": "2026-11-28T20:00:00Z", "secondsPlayed": 1} for i in range(1001)]
    response = await ctx.client.post("/api/v1/plays", json=plays, headers=headers)
    assert response.status_code == 413


async def test_events_stream_delivers_updates_to_owner(ctx):
    headers = await ctx.login("anna", "pw")
    services = ctx.app.state.services
    anna = services.events.subscribe("u-anna", False)
    luca = services.events.subscribe("u-luca", False)
    created = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    event, data = anna.queue.get_nowait()
    assert event == "request.updated" and data["id"] == created.json()["request"]["id"]
    assert luca.queue.empty()


async def test_login_with_the_apps_jellyfin_session(ctx):
    response = await ctx.client.post("/api/v1/auth/jellyfin", json={"token": "jf-token-mattia"})
    assert response.status_code == 200
    assert response.json()["user"]["name"] == "Mattia"
    bad = await ctx.client.post("/api/v1/auth/jellyfin", json={"token": "not-a-real-token"})
    assert bad.status_code == 401


async def test_health_lists_sources(ctx, tmp_path):
    body = (await ctx.client.get("/api/v1/health")).json()
    assert body["slskd"] == "ok"
    assert body["sources"] == [{"id": "soulseek", "name": "Soulseek", "ok": True}]

    settings = ctx.app.state.services.settings
    settings.import_dir = tmp_path
    settings.slskd_enabled = False
    body = (await ctx.client.get("/api/v1/health")).json()
    assert body["slskd"] == "disabled"
    assert body["sources"] == [{"id": "import", "name": "Cartella di importazione", "ok": True}]


async def test_status_says_what_is_down(ctx):
    headers = await ctx.login()
    response = await ctx.client.get("/api/v1/status", headers=headers)
    data = response.json()
    assert data["soulseek"] == {"enabled": True, "reachable": True, "loggedIn": True}
    assert data["jellyfin"]["reachable"] is True
    assert data["disk"]["freeBytes"] > 0

    ctx.slskd.logged_in = False
    data = (await ctx.client.get("/api/v1/status", headers=headers)).json()
    assert data["soulseek"]["loggedIn"] is False
    ctx.slskd.down = True
    data = (await ctx.client.get("/api/v1/status", headers=headers)).json()
    assert data["soulseek"]["reachable"] is False

    assert (await ctx.client.get("/api/v1/status")).status_code == 401
