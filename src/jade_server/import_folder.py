"""The import folder: albums you already own (bought, ripped from a CD) waiting to be filed.

It is read like a Soulseek search: every folder with audio files becomes a candidate, scored
against the edition that was asked for. Files are moved into the library only when they match.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import mutagen

from jade_server.scoring import AUDIO_EXTENSIONS


def scan(import_dir: Path) -> list[dict[str, Any]]:
    """One search-like response holding every audio file under the folder, with paths relative to it."""
    if not import_dir.is_dir():
        return []
    files: list[dict[str, Any]] = []
    for path in sorted(import_dir.rglob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix.lstrip(".").lower() not in AUDIO_EXTENSIONS:
            continue
        length = bitrate = None
        try:
            audio = mutagen.File(path)
            if audio is not None and getattr(audio, "info", None):
                length = round(audio.info.length)
                rate = getattr(audio.info, "bitrate", None)
                bitrate = round(rate / 1000) if rate else None
        except Exception:  # noqa: BLE001 - an unreadable file simply does not match
            pass
        files.append(
            {
                "filename": path.relative_to(import_dir).as_posix(),
                "size": path.stat().st_size,
                "length": length,
                "bitRate": bitrate,
            }
        )
    if not files:
        return []
    return [{"username": "", "files": files, "hasFreeUploadSlot": True}]


def locate(import_dir: Path, files: list[dict[str, Any]]) -> list[Path] | None:
    paths = [import_dir / f["filename"] for f in files]
    return paths if all(p.is_file() for p in paths) else None
