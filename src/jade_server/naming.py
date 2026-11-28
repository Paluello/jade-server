"""File and folder names in the library: Artist/Album (Year)/NN - Title.ext"""

from __future__ import annotations

import re
import unicodedata
from pathlib import PurePosixPath
from typing import Any

FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
MAX_BYTES = 120


def clean(component: str) -> str:
    text = unicodedata.normalize("NFC", component)
    text = FORBIDDEN.sub("_", text).strip().rstrip(".").strip()
    while len(text.encode("utf-8")) > MAX_BYTES:
        text = text[:-1]
    text = text.rstrip(". ")
    if not text or text in {".", ".."}:
        return "_"
    return text


def album_dir(artist: str, title: str, year: int | None) -> PurePosixPath:
    album = f"{title} ({year})" if year else title
    return PurePosixPath(clean(artist or "Unknown Artist"), clean(album))


def track_path(track: dict[str, Any], ext: str, disc_count: int) -> PurePosixPath:
    name = clean(f"{int(track['position']):02d} - {track['title']}") + f".{ext.lower()}"
    if disc_count > 1:
        return PurePosixPath(f"Disc {int(track['disc'])}", name)
    return PurePosixPath(name)
