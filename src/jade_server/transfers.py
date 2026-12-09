"""What slskd says about each file of a download, in a form the worker can decide on.

slskd reports a transfer's state as flags joined by commas, e.g. "Queued, Remotely" (waiting in the
other user's queue) or "Completed, Rejected" (the other user refused it, the reason is in "exception").
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class Kind(StrEnum):
    REQUESTED = "requested"
    QUEUED_REMOTE = "queued_remote"
    QUEUED_LOCAL = "queued_local"
    INITIALIZING = "initializing"
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    ERRORED = "errored"
    ABORTED = "aborted"
    MISSING = "missing"


# Ended without the file: worth one more try with the same user.
RETRYABLE = (Kind.ERRORED, Kind.TIMED_OUT, Kind.ABORTED, Kind.CANCELLED)
# Not started yet: the file is waiting somewhere.
WAITING = (Kind.REQUESTED, Kind.QUEUED_REMOTE, Kind.QUEUED_LOCAL, Kind.INITIALIZING)


@dataclass
class FileStatus:
    filename: str
    kind: Kind
    place: int | None = None
    bytes: int = 0
    reason: str | None = None
    transfer_id: str | None = None


def classify(state: str | None) -> Kind:
    words = {w.strip().lower() for w in (state or "").split(",") if w.strip()}
    if "completed" in words or words & {"succeeded", "rejected", "cancelled", "timedout", "errored", "aborted"}:
        for word, kind in (
            ("succeeded", Kind.SUCCEEDED),
            ("rejected", Kind.REJECTED),
            ("timedout", Kind.TIMED_OUT),
            ("errored", Kind.ERRORED),
            ("aborted", Kind.ABORTED),
            ("cancelled", Kind.CANCELLED),
        ):
            if word in words:
                return kind
        return Kind.ERRORED
    if "inprogress" in words:
        return Kind.IN_PROGRESS
    if "initializing" in words:
        return Kind.INITIALIZING
    if "queued" in words:
        return Kind.QUEUED_LOCAL if "locally" in words else Kind.QUEUED_REMOTE
    return Kind.REQUESTED


def statuses(wanted: list[str], transfers: list[dict[str, Any]]) -> list[FileStatus]:
    """One status per wanted file, in order. A file slskd no longer knows about is MISSING."""
    by_name = {t.get("filename"): t for t in transfers}
    result = []
    for name in wanted:
        t = by_name.get(name)
        if t is None:
            result.append(FileStatus(name, Kind.MISSING))
            continue
        place = t.get("placeInQueue")
        result.append(
            FileStatus(
                filename=name,
                kind=classify(t.get("state")),
                place=place if isinstance(place, int) else None,
                bytes=int(t.get("bytesTransferred") or 0),
                reason=t.get("exception") or None,
                transfer_id=str(t["id"]) if t.get("id") is not None else None,
            )
        )
    return result
