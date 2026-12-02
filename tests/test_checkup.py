from __future__ import annotations

import pytest
from sqlalchemy import select

from jade_server.clients.jellyfin import LibraryTrack
from jade_server.matching import album_key, artist_key
from jade_server.models import Request, RequestState
from tests.conftest import RG_ID, folder_response

JF = "/media/musica"  # where Jellyfin sees the music folder; Jade-Server sees it at ctx.dirs["music"]


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Abbey Road", "Abbey Road (Remastered 2009)"),
        ("Abbey Road", "Abbey Road - 2019 Remaster"),
        ("Rumours", "Rumours: Super Deluxe"),
        ("Anime salve", "Anime Salve [Deluxe Edition]"),
        ("Ágætis byrjun", "Agaetis Byrjun"),
        ("L'alba", "L’alba (1999)"),
    ],
)
def test_album_titles_match_across_editions_and_spellings(a, b):
    assert album_key(a) == album_key(b)


def test_different_albums_stay_different():
    assert album_key("Live at Wembley") != album_key("Wembley")
    assert album_key("Abbey Road - Live") != album_key("Abbey Road")
    assert album_key("Signs of Life") != album_key("Signs")


def test_artist_names_match_loosely():
    assert artist_key("Fabrizio De André") == artist_key("Fabrizio De Andrè")
    assert artist_key("The Beatles") == artist_key("Beatles")
    assert artist_key("Simon & Garfunkel") == artist_key("Simon and Garfunkel")


def song(i: int, album: str, artist: str, folder: str | None, rg: str | None = None, album_id: str = "al1"):
    return LibraryTrack(
        id=f"t{album_id}-{i}",
        name=f"Song {i}",
        album_id=album_id,
        album=album,
        album_artist=artist,
        artists=[artist],
        release_group_mbid=rg,
        path=f"{folder}/{i:02d} - Song {i}.flac" if folder else None,
    )


async def index(ctx, tracks):
    ctx.jellyfin.tracks = tracks
    await ctx.app.state.indexer.sync_library()


# ----- not downloading what you have -----


async def test_request_refused_when_the_album_is_already_in_the_library(ctx):
    headers = await ctx.login()
    await index(ctx, [song(1, "Agaetis Byrjun: Test (Remastered)", "Sigur Ros", None)])
    response = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "already_in_library"
    assert error["album"]["how"] == "name"


async def test_request_refused_by_musicbrainz_id_even_with_another_title(ctx):
    headers = await ctx.login()
    await index(ctx, [song(1, "Something else entirely", "Someone", None, rg=RG_ID)])
    response = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["album"]["how"] == "musicbrainz"


async def test_force_asks_for_it_anyway(ctx):
    headers = await ctx.login()
    await index(ctx, [song(1, "Ágætis byrjun: Test", "Sigur Rós", None)])
    body = {"releaseGroupId": RG_ID, "force": True}
    response = await ctx.client.post("/api/v1/requests", json=body, headers=headers)
    assert response.status_code == 200, response.text
    request_id = response.json()["request"]["id"]
    ctx.slskd.next_responses = [folder_response("bob", "@@bob\\Music\\Sigur Ros\\Agaetis byrjun")]
    await ctx.tick()
    assert (await ctx.get(request_id, headers))["state"] != "failed"


async def test_queued_request_stops_if_the_album_arrived_meanwhile(ctx):
    """Also covers requests queued by older versions, which never checked the library."""
    headers = await ctx.login()
    response = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    request_id = response.json()["request"]["id"]
    await index(ctx, [song(1, "Ágætis byrjun: Test", "Sigur Rós", None)])
    await ctx.tick()
    data = await ctx.get(request_id, headers)
    assert data["state"] == "failed"
    assert data["errorCode"] == "already_in_library"
    assert ctx.slskd.searches == {}

    # "Try again" means "I want it anyway".
    response = await ctx.client.post(f"/api/v1/requests/{request_id}/retry", headers=headers)
    assert response.status_code == 200
    ctx.slskd.next_responses = []
    await ctx.tick()
    assert ctx.slskd.searches


async def test_album_folder_not_yet_seen_by_jellyfin_counts(ctx):
    headers = await ctx.login()
    (ctx.dirs["music"] / "Sigur Ros" / "Agaetis byrjun - Test (1999)").mkdir(parents=True)
    response = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["album"]["how"] == "folder"


async def test_search_marks_from_the_index_when_jellyfin_fails(ctx):
    headers = await ctx.login()
    await index(ctx, [song(1, "Takk... (Deluxe)", "Sigur Rós", None)])

    async def down(*_args, **_kwargs):
        raise RuntimeError("timeout")

    ctx.jellyfin.search_albums = down
    response = await ctx.client.get("/api/v1/catalog/search", params={"q": "sigur"}, headers=headers)
    marks = {a["id"]: a["inLibrary"] for a in response.json()["albums"]}
    assert marks == {RG_ID: False, "rg-2": True}


# ----- checkup -----


def make_album(ctx, relative: str, files: int, ext: str = "flac", size: int = 10) -> None:
    folder = ctx.dirs["music"] / relative
    folder.mkdir(parents=True)
    for i in range(files):
        (folder / f"{i + 1:02d} - Song {i + 1}.{ext}").write_bytes(b"x" * size)


async def two_copies(ctx):
    make_album(ctx, "Sigur Rós/Takk (2005)", 2, "flac", 100)
    make_album(ctx, "Sigur Ros/Takk... [Deluxe]", 2, "mp3", 10)
    await index(
        ctx,
        [
            song(1, "Takk", "Sigur Rós", f"{JF}/Sigur Rós/Takk (2005)", album_id="a1"),
            song(2, "Takk", "Sigur Rós", f"{JF}/Sigur Rós/Takk (2005)", album_id="a1"),
            song(1, "Takk... [Deluxe]", "Sigur Ros", f"{JF}/Sigur Ros/Takk... [Deluxe]", album_id="a2"),
            song(2, "Takk... [Deluxe]", "Sigur Ros", f"{JF}/Sigur Ros/Takk... [Deluxe]", album_id="a2"),
            song(1, "Other", "Sigur Rós", f"{JF}/Sigur Rós/Other", album_id="a3"),
        ],
    )


async def test_checkup_finds_the_same_album_twice_and_recommends_the_best(ctx):
    headers = await ctx.login()
    await two_copies(ctx)
    response = await ctx.client.get("/api/v1/library/checkup", headers=headers)
    assert response.status_code == 200, response.text
    report = response.json()
    assert len(report["duplicates"]) == 1
    copies = report["duplicates"][0]["copies"]
    assert [c["id"] for c in copies] == ["Sigur Rós/Takk (2005)", "Sigur Ros/Takk... [Deluxe]"]
    assert copies[0]["recommended"] and copies[0]["formats"] == ["flac"]
    assert all(c["canMove"] for c in copies)


async def test_disc_folders_are_one_album(ctx):
    headers = await ctx.login()
    make_album(ctx, "A/Big (2000)/CD 1", 1)
    make_album(ctx, "A/Big (2000)/CD 2", 1)
    await index(
        ctx,
        [
            song(1, "Big", "A", f"{JF}/A/Big (2000)/CD 1", album_id="b1"),
            song(2, "Big", "A", f"{JF}/A/Big (2000)/CD 2", album_id="b1"),
        ],
    )
    report = (await ctx.client.get("/api/v1/library/checkup", headers=headers)).json()
    assert report["duplicates"] == []


async def test_only_admins_see_the_checkup(ctx):
    headers = await ctx.login("anna", "pw")
    response = await ctx.client.get("/api/v1/library/checkup", headers=headers)
    assert response.status_code == 403


async def test_moving_needs_confirmation_and_keeps_one_copy(ctx):
    headers = await ctx.login()
    await two_copies(ctx)
    url = "/api/v1/library/checkup/move-to-trash"
    both = ["Sigur Rós/Takk (2005)", "Sigur Ros/Takk... [Deluxe]"]
    assert (await ctx.client.post(url, json={"folders": both[1:]}, headers=headers)).status_code == 400
    response = await ctx.client.post(url, json={"folders": both, "confirm": True}, headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "would_remove_all"
    response = await ctx.client.post(url, json={"folders": ["Sigur Rós/Other"], "confirm": True}, headers=headers)
    assert response.json()["error"]["code"] == "not_a_duplicate"
    response = await ctx.client.post(url, json={"folders": ["../data"], "confirm": True}, headers=headers)
    assert response.status_code == 409
    assert (ctx.dirs["music"] / both[0]).is_dir() and (ctx.dirs["music"] / both[1]).is_dir()


async def test_move_to_trash_and_restore(ctx):
    headers = await ctx.login()
    await two_copies(ctx)
    loser = "Sigur Ros/Takk... [Deluxe]"
    response = await ctx.client.post(
        "/api/v1/library/checkup/move-to-trash", json={"folders": [loser], "confirm": True}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert not (ctx.dirs["music"] / loser).exists()
    assert not (ctx.dirs["music"] / "Sigur Ros").exists()  # the empty artist folder goes too
    assert (ctx.dirs["music"] / "Sigur Rós/Takk (2005)").is_dir()
    assert ctx.jellyfin.refresh_calls == 1

    items = (await ctx.client.get("/api/v1/library/trash", headers=headers)).json()["items"]
    assert [i["folder"] for i in items] == [loser]
    assert items[0]["daysLeft"] == 30
    body = {"batch": items[0]["batch"], "folder": loser}
    response = await ctx.client.post("/api/v1/library/trash/restore", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert (ctx.dirs["music"] / loser / "01 - Song 1.mp3").is_file()
    assert (await ctx.client.get("/api/v1/library/trash", headers=headers)).json()["items"] == []


async def test_moving_a_jade_import_updates_its_request(ctx):
    headers = await ctx.login()
    await two_copies(ctx)
    loser = ctx.dirs["music"] / "Sigur Ros/Takk... [Deluxe]"
    async with ctx.app.state.services.sessions() as session:
        session.add(
            Request(
                user_id="u-mattia",
                release_group_id="rg-2",
                release_id="r",
                artist="Sigur Rós",
                title="Takk...",
                track_count=2,
                state=RequestState.APPROVED,
                library_path=str(loser),
            )
        )
        await session.commit()
    report = (await ctx.client.get("/api/v1/library/checkup", headers=headers)).json()
    copy = next(c for c in report["duplicates"][0]["copies"] if c["id"] == "Sigur Ros/Takk... [Deluxe]")
    assert copy["addedByJade"]["requestId"]
    await ctx.client.post(
        "/api/v1/library/checkup/move-to-trash",
        json={"folders": ["Sigur Ros/Takk... [Deluxe]"], "confirm": True},
        headers=headers,
    )
    async with ctx.app.state.services.sessions() as session:
        r = await session.scalar(select(Request))
        assert r.library_path is None and "checkup-" in r.trash_path


async def test_checkup_reports_damaged_and_stuck_requests(ctx):
    headers = await ctx.login()
    make_album(ctx, "X/Half (2001)", 3)
    async with ctx.app.state.services.sessions() as session:
        common = {"user_id": "u-mattia", "release_id": "r", "artist": "X", "track_count": 10}
        session.add(
            Request(
                release_group_id="g1",
                title="Half",
                state=RequestState.APPROVED,
                library_path=str(ctx.dirs["music"] / "X/Half (2001)"),
                **common,
            )
        )
        session.add(
            Request(
                release_group_id="g2",
                title="Gone",
                state=RequestState.APPROVED,
                library_path=str(ctx.dirs["music"] / "X/Gone (2002)"),
                **common,
            )
        )
        session.add(
            Request(
                release_group_id="g3",
                title="Slow",
                state=RequestState.DOWNLOADING,
                updated_at=ctx.clock.now.replace(year=2020),
                **common,
            )
        )
        await session.commit()
    report = (await ctx.client.get("/api/v1/library/checkup", headers=headers)).json()
    assert sorted((d["title"], d["kind"], d["found"]) for d in report["damaged"]) == [
        ("Gone", "missing", 0),
        ("Half", "incomplete", 3),
    ]
    assert [s["title"] for s in report["stuck"]] == ["Slow"]


async def test_same_name_with_different_musicbrainz_ids_is_not_a_duplicate(ctx):
    """Paolo Conte has four albums called "Paolo Conte"."""
    headers = await ctx.login()
    for year in (1974, 1975, 1984):
        make_album(ctx, f"Paolo Conte/Paolo Conte ({year})", 1)
    await index(
        ctx,
        [
            song(1, "Paolo Conte", "Paolo Conte", f"{JF}/Paolo Conte/Paolo Conte (1974)", rg="g74", album_id="p1"),
            song(1, "Paolo Conte", "Paolo Conte", f"{JF}/Paolo Conte/Paolo Conte (1975)", rg="g75", album_id="p2"),
            song(1, "Paolo Conte", "Paolo Conte", f"{JF}/Paolo Conte/Paolo Conte (1984)", rg="g84", album_id="p3"),
        ],
    )
    report = (await ctx.client.get("/api/v1/library/checkup", headers=headers)).json()
    assert report["duplicates"] == []


async def test_request_for_another_album_with_the_same_name_goes_through(ctx):
    headers = await ctx.login()
    await index(ctx, [song(1, "Ágætis byrjun: Test", "Sigur Rós", None, rg="another-album")])
    response = await ctx.client.post("/api/v1/requests", json={"releaseGroupId": RG_ID}, headers=headers)
    assert response.status_code == 200, response.text


async def test_tagged_copies_with_different_names_are_one_album(ctx):
    headers = await ctx.login()
    make_album(ctx, "S/Takk (2005)", 1)
    make_album(ctx, "S/Takk... Deluxe", 1)
    await index(
        ctx,
        [
            song(1, "Takk", "S", f"{JF}/S/Takk (2005)", rg="g", album_id="a1"),
            song(1, "Different name", "S", f"{JF}/S/Takk... Deluxe", rg="g", album_id="a2"),
        ],
    )
    report = (await ctx.client.get("/api/v1/library/checkup", headers=headers)).json()
    assert len(report["duplicates"]) == 1
    assert report["duplicates"][0]["reason"] == "musicbrainz"


def test_spaces_and_guests_dont_hide_an_album():
    from jade_server.matching import LibraryEntry, match, same_artist

    assert album_key("Giorgiocanali & Rossofuoco") == album_key("Giorgio Canali & Rossofuoco")
    assert same_artist(artist_key("Giorgio Canali"), artist_key("Giorgio Canali & Rossofuoco"))
    assert not same_artist(artist_key("Mina"), artist_key("Minaeff"))
    library = [LibraryEntry("a1", "Rojo", "Giorgio Canali", None)]
    assert match(library, "rg-rojo", "Giorgio Canali & Rossofuoco", "Rojo") is not None
    assert match(library, "rg-x", "Giorgio Canali & Rossofuoco", "Venti") is None


async def test_checkup_groups_an_artist_with_and_without_guests(ctx):
    headers = await ctx.login()
    make_album(ctx, "Giorgio Canali/Rojo", 1)
    make_album(ctx, "Giorgio Canali & Rossofuoco/Rojo (2011)", 1)
    await index(
        ctx,
        [
            song(1, "Rojo", "Giorgio Canali", f"{JF}/Giorgio Canali/Rojo", album_id="c1"),
            song(
                1, "Rojo", "Giorgio Canali & Rossofuoco", f"{JF}/Giorgio Canali & Rossofuoco/Rojo (2011)", album_id="c2"
            ),
        ],
    )
    report = (await ctx.client.get("/api/v1/library/checkup", headers=headers)).json()
    assert len(report["duplicates"]) == 1


async def test_one_folder_split_by_jellyfin_is_not_a_duplicate(ctx):
    """Songs with different album artist tags in one folder: Jellyfin makes two albums, the disk has one."""
    headers = await ctx.login()
    make_album(ctx, "Dutch Nazari/Guarda le luci", 2)
    folder = f"{JF}/Dutch Nazari/Guarda le luci"
    await index(
        ctx,
        [
            song(1, "Guarda le luci", "Dutch Nazari", folder, album_id="d1"),
            song(2, "Guarda le luci", "Dutch Nazari feat. Someone", folder, album_id="d2"),
        ],
    )
    report = (await ctx.client.get("/api/v1/library/checkup", headers=headers)).json()
    assert report["duplicates"] == []


async def test_a_moved_copy_disappears_at_once(ctx):
    headers = await ctx.login()
    await two_copies(ctx)
    loser = "Sigur Ros/Takk... [Deluxe]"
    await ctx.client.post(
        "/api/v1/library/checkup/move-to-trash", json={"folders": [loser], "confirm": True}, headers=headers
    )
    # The index still lists the moved folder (Jellyfin hasn't rescanned yet), but the checkup is clean.
    report = (await ctx.client.get("/api/v1/library/checkup", headers=headers)).json()
    assert report["duplicates"] == []
