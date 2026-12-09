from __future__ import annotations

from jade_server.naming import album_dir, clean, track_path
from jade_server.scoring import album_folder, score_responses
from jade_server.worker import search_text

TRACKS = [{"disc": 1, "position": i + 1, "title": f"T{i}", "lengthMs": 200_000} for i in range(12)]


def response(user, folder, count=12, ext="flac", length=200, bitrate=None, free=True, queue=0):
    return {
        "username": user,
        "hasFreeUploadSlot": free,
        "uploadSpeed": 1_000_000,
        "queueLength": queue,
        "files": [
            {"filename": f"{folder}\\{i + 1:02d} t.{ext}", "size": 1, "length": length, "bitRate": bitrate}
            for i in range(count)
        ]
        + [{"filename": f"{folder}\\cover.jpg", "size": 1}, {"filename": f"{folder}\\rip.log", "size": 1}],
    }


def test_eleven_of_twelve_tracks_is_never_automatic():
    [scored] = score_responses([response("a", "x\\Album", count=11)], TRACKS, ["flac", "mp3-320"], "Album")
    assert scored.auto_ok is False


def test_complete_flac_beats_mp3_128():
    scored = score_responses(
        [response("low", "x\\Album", ext="mp3", bitrate=128), response("hi", "y\\Album", free=False, queue=20)],
        TRACKS,
        ["flac", "mp3-320"],
        "Album",
    )
    assert scored[0].username == "hi" and scored[0].auto_ok
    assert scored[1].format == "mp3-low" and not scored[1].auto_ok


def test_durations_out_of_range_block_auto():
    [scored] = score_responses([response("a", "x\\Album", length=150)], TRACKS, ["flac"], "Album")
    assert not scored.auto_ok


def test_images_and_logs_do_not_count_as_tracks():
    [scored] = score_responses([response("a", "x\\Album")], TRACKS, ["flac"], "Album")
    assert scored.detail["tracks"] == {"found": 12, "expected": 12, "match": True}


def test_disc_subfolders_are_one_album():
    disc1 = response("a", "x\\Album\\CD1", count=6)["files"]
    disc2 = response("a", "x\\Album\\CD 2", count=6)["files"]
    [scored] = score_responses(
        [{"username": "a", "files": disc1 + disc2, "hasFreeUploadSlot": True}], TRACKS, ["flac"], "Album"
    )
    assert scored.folder == "x\\Album"
    assert len(scored.files) == 12
    assert scored.files[0]["filename"].endswith("CD1\\01 t.flac")
    assert scored.files[6]["filename"].endswith("CD 2\\01 t.flac")


def test_excluded_folders_are_skipped():
    scored = score_responses([response("a", "x\\Album")], TRACKS, ["flac"], "Album", exclude={("a", "x\\Album")})
    assert scored == []


def test_album_folder():
    assert album_folder("@@u\\Music\\A\\B\\Disc 1\\01.flac") == "@@u\\Music\\A\\B"
    assert album_folder("@@u\\Music\\A\\B\\01.flac") == "@@u\\Music\\A\\B"


def test_clean_names():
    assert clean('AC/DC: "Back" <in> *Black*?') == "AC_DC_ _Back_ _in_ _Black__"
    assert clean("...") == "_"
    assert clean("  Sigur Rós ") == "Sigur Rós"
    assert clean("坂本龍一") == "坂本龍一"
    assert len(clean("é" * 200).encode()) <= 120


def test_album_and_track_paths():
    assert str(album_dir("Various Artists", "Now 1", None)) == "Various Artists/Now 1"
    assert str(album_dir("A", "B", 2001)) == "A/B (2001)"
    track = {"disc": 2, "position": 3, "title": "Song/Part 2"}
    assert str(track_path(track, "FLAC", disc_count=2)) == "Disc 2/03 - Song_Part 2.flac"
    assert str(track_path(track, "mp3", disc_count=1)) == "03 - Song_Part 2.mp3"


def test_search_text():
    assert search_text("Fontaines D.C.", "Romance (Deluxe)") == "Fontaines D C Romance Deluxe"


def test_free_slot_beats_long_queue_for_the_same_copy():
    busy = response("busy", "x\\Album", free=False, queue=400)
    free = response("free", "y\\Album", free=True, queue=0)
    scored = score_responses([busy, free], TRACKS, ["flac"], "Album")
    assert [s.username for s in scored] == ["free", "busy"]
    assert scored[0].score - scored[1].score >= 25
    assert scored[0].detail["freeSlot"] is True and scored[1].detail["queue"] == 400


def test_peer_who_rejected_goes_last_even_with_a_better_copy():
    refused = response("refused", "x\\Album", free=True)
    other = response("other", "y\\Album", free=False, queue=50)
    scored = score_responses([refused, other], TRACKS, ["flac"], "Album", penalties={"refused": 40})
    assert [s.username for s in scored] == ["other", "refused"]
    assert scored[1].detail["peer"] == 40


def test_simplified_text_drops_editions():
    from jade_server.worker import simplified_text

    assert simplified_text("Muse", "Absolution (Deluxe Edition) [Remastered]") == "Muse Absolution"
    assert simplified_text("Muse", "Absolution") == "Absolution"
