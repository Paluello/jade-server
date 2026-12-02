"""Library checkup: the same album more than once, albums Jade-Server imported that lost songs, stuck requests.

Read-only, except for one action the person confirms: moving the copies they don't want to keep into
Jade-Server's trash. Nothing is deleted here; the trash is emptied after `trash_days`, and until then
every folder can go back where it was.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jade_server.config import Settings
from jade_server.matching import album_key, artist_key, same_artist
from jade_server.models import LibraryTrackRow, Request, RequestState

DISC_FOLDER = re.compile(r"^(disc|disk|cd)\s*\d+\b", re.IGNORECASE)
AUDIO = {"flac", "mp3", "m4a", "aac", "ogg", "opus", "wav", "aiff", "aif", "alac", "ape", "wv", "wma"}
LOSSLESS = {"flac", "wav", "aiff", "aif", "alac", "ape", "wv"}
STUCK_AFTER = timedelta(hours=24)
TRASH_PREFIX = "checkup-"
MANIFEST = "moved.json"


class CheckupError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def album_folder(path: PurePosixPath | Path) -> PurePosixPath | Path:
    """The album's folder for a song: its folder, or the one above for "CD 1", "Disc 2"..."""
    parent = path.parent
    return parent.parent if DISC_FOLDER.match(parent.name) else parent


class PathMapper:
    """Jellyfin and Jade-Server see the music folder at different paths (/media/musica vs /music).

    The first album folder found on disk tells us which leading part of Jellyfin's paths to swap for ours."""

    def __init__(self, music_dir: Path) -> None:
        self.music_dir = music_dir
        self.prefix: tuple[str, ...] | None = None

    def local(self, jellyfin_path: str | None) -> Path | None:
        if not jellyfin_path:
            return None
        parts = PurePosixPath(jellyfin_path).parts
        if self.prefix is not None and parts[: len(self.prefix)] == self.prefix:
            candidate = self.music_dir.joinpath(*parts[len(self.prefix) :])
            return candidate if candidate.exists() else None
        for i in range(1, len(parts)):
            candidate = self.music_dir.joinpath(*parts[i:])
            if candidate.exists():
                self.prefix = parts[:i]
                return candidate
        return None

    def gone(self, jellyfin_path: str) -> bool:
        """Inside the music folder, but not on disk any more: moved or deleted since the last index."""
        parts = PurePosixPath(jellyfin_path).parts
        if self.prefix is None or parts[: len(self.prefix)] != self.prefix:
            return False
        return not self.music_dir.joinpath(*parts[len(self.prefix) :]).exists()


@dataclass
class Copy:
    folder: PurePosixPath | None  # as Jellyfin sees it
    album_id: str | None
    name: str = ""
    artist: str = ""
    release_groups: set[str] = field(default_factory=set)
    tracks: int = 0
    local: Path | None = None
    size: int = 0
    formats: Counter = field(default_factory=Counter)
    request: Request | None = None

    @property
    def lossless(self) -> bool:
        total = sum(self.formats.values())
        return total > 0 and sum(n for f, n in self.formats.items() if f in LOSSLESS) == total


def _scan(folder: Path) -> tuple[int, Counter]:
    size, formats = 0, Counter()
    for root, _dirs, files in os.walk(folder):
        for name in files:
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext in AUDIO:
                formats[ext] += 1
                try:
                    size += (Path(root) / name).stat().st_size
                except OSError:
                    pass
    return size, formats


def _group(copies: list[Copy]) -> list[list[Copy]]:
    """Copies that are the same album: same MusicBrainz release group, or same loose artist and title.

    Same name but different release groups are different albums (four "Paolo Conte" by Paolo Conte), so
    a name joins copies only when at most one release group is among them; untagged copies of a name
    shared by several tagged albums are left alone, since we can't tell which one they are."""
    by_name: dict[tuple[str, str], list[Copy]] = {}
    for c in copies:
        title = album_key(c.name) or c.name
        artist = artist_key(c.artist)
        # "Giorgio Canali" and "Giorgio Canali & Rossofuoco" with the same title: one bucket.
        bucket = next((k for k in by_name if k[1] == title and same_artist(k[0], artist)), (artist, title))
        by_name.setdefault(bucket, []).append(c)
    groups: list[list[Copy]] = []
    used: set[int] = set()
    for same_name in by_name.values():
        ids = {rg for c in same_name for rg in c.release_groups}
        if len(ids) <= 1:
            if len(same_name) > 1:
                groups.append(same_name)
                used.update(id(c) for c in same_name)
            continue
        for rg in ids:
            tagged = [c for c in same_name if rg in c.release_groups]
            if len(tagged) > 1:
                groups.append(tagged)
                used.update(id(c) for c in tagged)
    # Same release group under different names ("Takk" and "Takk... (Deluxe)" both tagged).
    by_id: dict[str, list[Copy]] = {}
    for c in copies:
        for rg in c.release_groups:
            by_id.setdefault(rg, []).append(c)
    for same_id in by_id.values():
        if len(same_id) > 1 and not all(id(c) in used for c in same_id):
            fresh = [c for c in same_id if id(c) not in used]
            merged = next((g for g in groups if any(c in g for c in same_id)), None)
            if merged is not None:
                merged.extend(fresh)
            else:
                groups.append(same_id)
            used.update(id(c) for c in same_id)
    return groups


def _keep_first(group: list[Copy]) -> list[Copy]:
    """Best copy first: more songs, then lossless, then bigger files, then the one that was there before Jade."""
    return sorted(group, key=lambda c: (c.tracks, c.lossless, c.size, c.request is None), reverse=True)


async def build(session: AsyncSession, settings: Settings, now: datetime) -> dict:
    music_dir = settings.music_dir
    mapper = PathMapper(music_dir)
    rows = await session.execute(
        select(
            LibraryTrackRow.album_id,
            LibraryTrackRow.album,
            LibraryTrackRow.album_artist,
            LibraryTrackRow.release_group_mbid,
            LibraryTrackRow.path,
        )
    )
    copies: dict[tuple, Copy] = {}
    for album_id, album, album_artist, rg, path in rows:
        if not album:
            continue
        folder = album_folder(PurePosixPath(path)) if path else None
        # One folder is one copy, even when Jellyfin splits it into two albums (songs with different
        # album artist tags): that is a tagging problem, not a duplicate.
        key = (str(folder), None) if folder else (None, album_id)
        c = copies.get(key)
        if c is None:
            c = copies[key] = Copy(folder=folder, album_id=album_id, name=album, artist=album_artist or "")
        c.tracks += 1
        if rg:
            c.release_groups.add(rg.lower())

    requests = list(await session.scalars(select(Request).where(Request.library_path.is_not(None))))
    by_library_path = {r.library_path: r for r in requests}

    # Where each copy is on our disk. Copies whose folder is gone (moved to the trash, deleted) since the
    # last index are left out, so a fixed duplicate disappears at once instead of at the next index.
    present = []
    for c in copies.values():
        if c.folder:
            local = mapper.local(str(c.folder))
            c.local = local if local and local != music_dir and local.is_dir() else None
        present.append(c)
    present = [c for c in present if c.local or not (c.folder and mapper.gone(str(c.folder)))]

    duplicates = []
    for group in _group(present):
        for c in group:
            if c.local:
                c.size, c.formats = _scan(c.local)
                c.request = by_library_path.get(str(c.local))
        ordered = _keep_first(group)
        duplicates.append(
            {
                "artist": ordered[0].artist,
                "title": ordered[0].name,
                "reason": "musicbrainz" if set.intersection(*(c.release_groups for c in group)) else "name",
                "copies": [
                    {
                        "id": str(c.local.relative_to(music_dir)) if c.local else None,
                        "name": c.name,
                        "artist": c.artist,
                        "albumId": c.album_id,
                        "tracks": c.tracks,
                        "formats": sorted(c.formats),
                        "sizeBytes": c.size,
                        "recommended": i == 0,
                        "addedByJade": {
                            "requestId": c.request.id,
                            "at": c.request.finished_at.isoformat() + "Z" if c.request.finished_at else None,
                        }
                        if c.request
                        else None,
                        "canMove": bool(c.local),
                    }
                    for i, c in enumerate(ordered)
                ],
            }
        )
    duplicates.sort(key=lambda d: (artist_key(d["artist"]), album_key(d["title"])))

    damaged = []
    for r in requests:
        if r.state not in (RequestState.APPROVED, RequestState.AWAITING_APPROVAL):
            continue
        folder = Path(r.library_path)
        if not folder.is_dir():
            damaged.append(_damaged(r, "missing", 0))
            continue
        _size, formats = _scan(folder)
        found = sum(formats.values())
        if found < r.track_count:
            damaged.append(_damaged(r, "incomplete", found))

    stuck_rows = await session.scalars(
        select(Request).where(Request.state.in_(RequestState.WORKING), Request.updated_at < now - STUCK_AFTER)
    )
    stuck = [
        {
            "requestId": r.id,
            "artist": r.artist,
            "title": r.title,
            "state": r.state,
            "since": r.updated_at.isoformat() + "Z",
        }
        for r in stuck_rows
    ]
    return {
        "duplicates": duplicates,
        "damaged": damaged,
        "stuck": stuck,
        "pathsKnown": any(c.folder for c in copies.values()),
    }


def _damaged(r: Request, kind: str, found: int) -> dict:
    return {
        "kind": kind,
        "requestId": r.id,
        "artist": r.artist,
        "title": r.title,
        "expected": r.track_count,
        "found": found,
    }


# ----- the trash -----


def _inside(root: Path, path: Path) -> bool:
    root, path = root.resolve(), path.resolve()
    return path != root and root in path.parents


def move_copies(settings: Settings, report: dict, folders: list[str], now: datetime) -> list[dict]:
    """Moves the chosen copies into the trash. Refuses anything that is not a movable copy of a duplicate,
    and never takes every copy of an album."""
    wanted = list(dict.fromkeys(folders))
    if not wanted:
        raise CheckupError("nothing_chosen", "Choose at least one copy to move", 400)
    movable = {c["id"] for g in report["duplicates"] for c in g["copies"] if c["id"] and c["canMove"]}
    for folder in wanted:
        if folder not in movable:
            raise CheckupError("not_a_duplicate", f"{folder} is not a copy of a duplicate album (any more)", 409)
    for group in report["duplicates"]:
        remaining = [c for c in group["copies"] if c["id"] not in wanted]
        if not remaining:
            raise CheckupError("would_remove_all", f"Keep at least one copy of {group['title']}", 409)

    music_dir = settings.music_dir
    batch = settings.trash_dir / f"{TRASH_PREFIX}{now.strftime('%Y%m%d-%H%M%S')}"
    moved = []
    for folder in wanted:
        source = music_dir / folder
        if not _inside(music_dir, source) or not source.is_dir():
            raise CheckupError("not_found", f"{folder} is no longer in the library", 404)
        target = batch / folder
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        try:
            source.parent.rmdir()  # the artist folder, only if now empty
        except OSError:
            pass
        moved.append({"folder": folder, "movedAt": now.isoformat() + "Z"})
        (batch / MANIFEST).write_text(json.dumps(moved, ensure_ascii=False))
    return [{**m, "batch": batch.name} for m in moved]


def list_trash(settings: Settings, now: datetime) -> list[dict]:
    items = []
    trash = settings.trash_dir
    if not trash.is_dir():
        return items
    for batch in sorted(trash.glob(f"{TRASH_PREFIX}*"), reverse=True):
        try:
            entries = json.loads((batch / MANIFEST).read_text())
            age_days = (now.timestamp() - batch.stat().st_mtime) / 86400
        except (OSError, ValueError):
            continue
        for entry in entries:
            if (batch / entry["folder"]).is_dir():
                items.append(
                    {
                        "batch": batch.name,
                        "folder": entry["folder"],
                        "movedAt": entry.get("movedAt"),
                        "daysLeft": max(0, round(settings.trash_days - age_days)),
                    }
                )
    return items


def restore(settings: Settings, batch_name: str, folder: str) -> str:
    trash = settings.trash_dir
    batch = trash / batch_name
    source = batch / folder
    target = settings.music_dir / folder
    if not batch_name.startswith(TRASH_PREFIX) or not _inside(trash, source) or not source.is_dir():
        raise CheckupError("not_found", "This folder is not in the trash", 404)
    if not _inside(settings.music_dir, target):
        raise CheckupError("not_found", "This folder is not in the trash", 404)
    if target.exists():
        raise CheckupError("already_exists", f"{folder} is already in the library", 409)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(target))
    return folder
