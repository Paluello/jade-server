"""Scoring candidate folders (from Soulseek or the import folder) against the edition that was asked for.

All weights live here so they can be tuned on real requests.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

AUDIO_EXTENSIONS = {"flac", "mp3", "m4a", "aac", "ogg", "opus", "wav", "aiff", "aif", "alac", "wv", "ape"}
DISC_FOLDER = re.compile(r"^(cd|disc|disk|disco)[\s._-]*\d+$", re.IGNORECASE)
DURATION_TOLERANCE_S = 3

WEIGHT_TRACKS = 40
WEIGHT_DURATIONS = 30
WEIGHT_FORMAT = (20, 14, 8, 4)
WEIGHT_FREE_SLOT = 15
WEIGHT_SPEED = 5
WEIGHT_TITLE_IN_PATH = 5
PENALTY_PER_MISSING_TRACK = 10
PENALTY_QUEUE = 15
# A user who refused a copy in the last weeks gets at least this penalty: never picked first on their own.
PEER_BLOCK = 40


@dataclass
class ScoredFolder:
    username: str
    folder: str
    files: list[dict[str, Any]]
    format: str
    score: float
    auto_ok: bool
    detail: dict[str, Any] = field(default_factory=dict)


def extension(filename: str) -> str:
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def basename(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def parent(path: str) -> str:
    normal = path.replace("/", "\\")
    return normal.rsplit("\\", 1)[0] if "\\" in normal else ""


def album_folder(filename: str) -> str:
    """The album's folder: the file's folder, or its parent when the file sits in a CD1/Disc 2 subfolder."""
    folder = parent(filename)
    if DISC_FOLDER.match(basename(folder)):
        folder = parent(folder)
    return folder


def natural_key(text: str) -> list[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def file_format(files: list[dict[str, Any]]) -> str:
    """ "flac", "mp3-320", "mp3-v0", "mp3-low", or the extension of the most common file."""
    exts = [extension(f["filename"]) for f in files]
    main = max(set(exts), key=exts.count)
    if main != "mp3":
        return main
    rates = [f.get("bitRate") for f in files if f.get("bitRate")]
    if not rates:
        return "mp3"
    low = min(rates)
    if low >= 315:
        return "mp3-320"
    if low >= 190:
        return "mp3-v0"
    return "mp3-low"


def _normal(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def group_folders(responses: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str, list[dict[str, Any]]]]:
    """(response, folder, audio files in play order) for every folder holding audio."""
    out = []
    for response in responses:
        folders: dict[str, list[dict[str, Any]]] = {}
        for f in response.get("files", []):
            if extension(f.get("filename", "")) in AUDIO_EXTENSIONS:
                folders.setdefault(album_folder(f["filename"]), []).append(f)
        for folder, files in folders.items():
            files.sort(key=lambda f: natural_key(f["filename"]))
            out.append((response, folder, files))
    return out


def score_folder(
    response: dict[str, Any],
    folder: str,
    files: list[dict[str, Any]],
    tracks: list[dict[str, Any]],
    preferred_formats: list[str],
    album_title: str,
) -> ScoredFolder:
    detail: dict[str, Any] = {}
    score = 0.0
    expected = len(tracks)

    tracks_match = len(files) == expected
    if tracks_match:
        score += WEIGHT_TRACKS
    else:
        score -= PENALTY_PER_MISSING_TRACK * abs(len(files) - expected)
    detail["tracks"] = {"found": len(files), "expected": expected, "match": tracks_match}

    durations_ok = False
    if tracks_match:
        pairs = [(f.get("length"), t.get("lengthMs")) for f, t in zip(files, tracks, strict=True)]
        known = [(a, b / 1000) for a, b in pairs if a and b]
        if known:
            within = sum(1 for a, b in known if abs(a - b) <= DURATION_TOLERANCE_S)
            score += WEIGHT_DURATIONS * within / len(known)
            durations_ok = within == len(known) and len(known) == len(pairs)
            detail["durations"] = {"checked": len(known), "within": within}
        else:
            detail["durations"] = {"checked": 0, "within": 0}

    fmt = file_format(files)
    format_ok = fmt in preferred_formats
    if format_ok:
        rank = preferred_formats.index(fmt)
        score += WEIGHT_FORMAT[min(rank, len(WEIGHT_FORMAT) - 1)]
    elif fmt == "mp3" and any(p.startswith("mp3") for p in preferred_formats):
        score += WEIGHT_FORMAT[-1]
    detail["format"] = {"value": fmt, "preferred": format_ok}

    # Whether the copy can arrive at all matters as much as its quality: a FLAC behind 400 people is worth
    # less than the same FLAC from someone with a free slot.
    free = bool(response.get("hasFreeUploadSlot"))
    if free:
        score += WEIGHT_FREE_SLOT
    speed = response.get("uploadSpeed") or 0
    score += min(WEIGHT_SPEED, speed / 1_000_000 * WEIGHT_SPEED)
    queue = response.get("queueLength") or 0
    score -= min(PENALTY_QUEUE, queue / 5)
    detail["freeSlot"] = free
    detail["queue"] = queue

    if _normal(album_title) and _normal(album_title) in _normal(folder):
        score += WEIGHT_TITLE_IN_PATH

    auto_ok = tracks_match and durations_ok and format_ok
    return ScoredFolder(
        username=response.get("username", ""),
        folder=folder,
        files=[
            {
                "filename": f["filename"],
                "size": f.get("size", 0),
                "length": f.get("length"),
                "bitRate": f.get("bitRate"),
                "extension": extension(f["filename"]),
            }
            for f in files
        ],
        format=fmt,
        score=round(score, 2),
        auto_ok=auto_ok,
        detail=detail,
    )


def score_responses(
    responses: list[dict[str, Any]],
    tracks: list[dict[str, Any]],
    preferred_formats: list[str],
    album_title: str,
    exclude: set[tuple[str, str]] = frozenset(),
    limit: int = 20,
    penalties: dict[str, float] | None = None,
) -> list[ScoredFolder]:
    """Best folders first. `exclude` holds (username, folder) pairs already tried and failed.

    `penalties` lowers the score of Soulseek users who refused or never sent a copy lately; one at
    PEER_BLOCK or more also loses its place among the copies that start on their own.
    """
    penalties = penalties or {}
    scored = []
    for response, folder, files in group_folders(responses):
        username = response.get("username", "")
        if (username, folder) in exclude:
            continue
        s = score_folder(response, folder, files, tracks, preferred_formats, album_title)
        penalty = penalties.get(username, 0)
        if penalty:
            s.score = round(s.score - penalty, 2)
            s.detail["peer"] = penalty
        scored.append(s)
    scored.sort(key=lambda s: (s.auto_ok and s.detail.get("peer", 0) < PEER_BLOCK, s.score), reverse=True)
    return scored[:limit]
