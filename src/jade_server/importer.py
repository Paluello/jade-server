"""Finding downloaded files, checking them, tagging them and moving them into the library."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, TXXX, UFID, ID3NoHeaderError
from mutagen.mp3 import MP3

from jade_server.naming import album_dir, track_path
from jade_server.scoring import DURATION_TOLERANCE_S, basename, parent


class ImportFailed(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class AlbumInfo:
    artist: str
    artist_id: str | None
    title: str
    year: int | None
    release_id: str
    release_group_id: str
    tracks: list[dict[str, Any]]
    # Album artist tag and folder; the full credit (`artist`) stays on the songs.
    album_artist: str | None = None

    @property
    def folder_artist(self) -> str:
        return self.album_artist or self.artist


def locate_files(downloads_dir: Path, remote_files: list[dict[str, Any]]) -> list[Path] | None:
    """Local paths of downloaded files, in the same order, or None if any is missing.

    slskd saves each file as <downloads>/<remote folder name>/<file name>; when that fails we look
    for the file name anywhere in the downloads folder and take the newest match.
    """
    found: list[Path] = []
    for remote in remote_files:
        name = basename(remote["filename"])
        direct = downloads_dir / basename(parent(remote["filename"])) / name
        if direct.is_file():
            found.append(direct)
            continue
        matches = [p for p in downloads_dir.rglob(name) if p.is_file()]
        if not matches:
            return None
        found.append(max(matches, key=lambda p: p.stat().st_mtime))
    return found


def verify(paths: list[Path], tracks: list[dict[str, Any]]) -> dict[str, Any]:
    """Opens every file and compares its duration with the edition. Raises ImportFailed on a mismatch."""
    if len(paths) != len(tracks):
        raise ImportFailed("verification_failed", f"{len(paths)} files for {len(tracks)} tracks")
    mismatches = []
    for path, track in zip(paths, tracks, strict=True):
        try:
            audio = mutagen.File(path)
        except Exception as error:  # noqa: BLE001 - mutagen raises many kinds
            raise ImportFailed("verification_failed", f"{path.name} is not readable: {error}") from error
        if audio is None or not getattr(audio, "info", None):
            raise ImportFailed("verification_failed", f"{path.name} is not an audio file")
        expected = (track.get("lengthMs") or 0) / 1000
        if expected and abs(audio.info.length - expected) > DURATION_TOLERANCE_S:
            mismatches.append(f"{path.name}: {audio.info.length:.0f}s instead of {expected:.0f}s")
    if mismatches:
        raise ImportFailed("verification_failed", "Durations do not match: " + "; ".join(mismatches[:3]))
    return {"tracksMatch": True, "durationsOk": True}


def _vorbis_tags(info: AlbumInfo, track: dict[str, Any], disc_count: int) -> dict[str, str]:
    tags = {
        "TITLE": track["title"],
        "ARTIST": track.get("artist") or info.artist,
        "ALBUM": info.title,
        "ALBUMARTIST": info.folder_artist,
        "TRACKNUMBER": str(track["position"]),
        "TRACKTOTAL": str(sum(1 for t in info.tracks if t["disc"] == track["disc"])),
        "DISCNUMBER": str(track["disc"]),
        "DISCTOTAL": str(disc_count),
        "MUSICBRAINZ_ALBUMID": info.release_id,
        "MUSICBRAINZ_RELEASEGROUPID": info.release_group_id,
    }
    if info.year:
        tags["DATE"] = str(info.year)
    if track.get("recordingId"):
        tags["MUSICBRAINZ_TRACKID"] = track["recordingId"]
    if info.artist_id:
        tags["MUSICBRAINZ_ALBUMARTISTID"] = info.artist_id
    return tags


def write_tags(path: Path, info: AlbumInfo, track: dict[str, Any], disc_count: int, cover: bytes | None) -> None:
    audio = mutagen.File(path)
    if isinstance(audio, FLAC):
        audio.delete()
        audio.clear_pictures()
        for key, value in _vorbis_tags(info, track, disc_count).items():
            audio[key] = value
        if cover:
            picture = Picture()
            picture.type = 3
            picture.mime = "image/jpeg"
            picture.data = cover
            audio.add_picture(picture)
        audio.save()
    elif isinstance(audio, MP3):
        try:
            tags = ID3(path)
            tags.delete(path)
        except ID3NoHeaderError:
            pass
        tags = ID3()
        tags.add(TIT2(encoding=3, text=track["title"]))
        tags.add(TPE1(encoding=3, text=track.get("artist") or info.artist))
        tags.add(TALB(encoding=3, text=info.title))
        tags.add(TPE2(encoding=3, text=info.folder_artist))
        tags.add(TRCK(encoding=3, text=str(track["position"])))
        tags.add(TPOS(encoding=3, text=f"{track['disc']}/{disc_count}"))
        if info.year:
            tags.add(TDRC(encoding=3, text=str(info.year)))
        tags.add(TXXX(encoding=3, desc="MusicBrainz Album Id", text=info.release_id))
        tags.add(TXXX(encoding=3, desc="MusicBrainz Release Group Id", text=info.release_group_id))
        if info.artist_id:
            tags.add(TXXX(encoding=3, desc="MusicBrainz Album Artist Id", text=info.artist_id))
        if track.get("recordingId"):
            tags.add(UFID(owner="http://musicbrainz.org", data=track["recordingId"].encode()))
        if cover:
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
        tags.save(path)
    else:
        # Other formats (Ogg, Opus, M4A): the common tags through mutagen's "easy" interface.
        easy = mutagen.File(path, easy=True)
        if easy is None:
            return
        if easy.tags is None:
            easy.add_tags()
        values = {
            "title": track["title"],
            "artist": track.get("artist") or info.artist,
            "album": info.title,
            "albumartist": info.folder_artist,
            "tracknumber": str(track["position"]),
            "discnumber": str(track["disc"]),
            "musicbrainz_albumid": info.release_id,
        }
        if info.year:
            values["date"] = str(info.year)
        for key, value in values.items():
            try:
                easy[key] = value
            except (KeyError, ValueError):
                continue
        easy.save()


def destination_for(info: AlbumInfo, music_dir: Path) -> Path:
    return music_dir / album_dir(info.folder_artist, info.title, info.year)


def import_album(
    request_id: int,
    paths: list[Path],
    info: AlbumInfo,
    music_dir: Path,
    tmp_root: Path,
    cover: bytes | None,
    previous_destination: str | None = None,
) -> Path:
    """Copies, tags and renames the album into the library. Returns the album folder.

    Safe to run again after a crash: the staging folder is rebuilt, and if the album folder already
    exists because this same request moved it there, that counts as done. An album folder that
    already exists for any other reason is never overwritten.
    """
    relative = album_dir(info.folder_artist, info.title, info.year)
    destination = music_dir / relative
    if destination.exists():
        if previous_destination and Path(previous_destination) == destination:
            return destination
        raise ImportFailed("already_exists", f"{relative} is already in the library")

    staging = tmp_root / str(request_id)
    if staging.exists():
        shutil.rmtree(staging)
    album_staging = staging / relative.name
    album_staging.mkdir(parents=True)

    disc_count = len({t["disc"] for t in info.tracks})
    for source, track in zip(paths, info.tracks, strict=True):
        target = album_staging / track_path(track, source.suffix.lstrip(".") or "audio", disc_count)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        try:
            write_tags(target, info, track, disc_count, cover)
        except Exception as error:  # noqa: BLE001
            raise ImportFailed("import_failed", f"Could not tag {target.name}: {error}") from error
    if cover:
        (album_staging / "cover.jpg").write_bytes(cover)

    destination.parent.mkdir(parents=True, exist_ok=True)
    os.rename(album_staging, destination)
    shutil.rmtree(staging, ignore_errors=True)
    return destination


def move_to_trash(album_path: Path, trash_dir: Path, request_id: int) -> Path:
    """Takes a rejected album out of the library. Nothing is deleted here."""
    target = trash_dir / str(request_id) / album_path.name
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(album_path), str(target))
    artist_dir = album_path.parent
    try:
        artist_dir.rmdir()  # only if now empty
    except OSError:
        pass
    return target


def remove_sources(paths: list[Path], downloads_dir: Path) -> None:
    """Deletes the source copies once the album is safely in the library (only inside `downloads_dir`)."""
    root = downloads_dir.resolve()
    folders = set()
    for path in paths:
        resolved = path.resolve()
        if root in resolved.parents and resolved.is_file():
            try:
                resolved.unlink()
            except OSError:
                continue  # read-only folder: the album is in the library anyway
            folders.add(resolved.parent)
    for folder in folders:
        try:
            if folder != root:
                folder.rmdir()
        except OSError:
            pass
