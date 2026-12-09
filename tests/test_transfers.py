from __future__ import annotations

from jade_server.transfers import Kind, classify, statuses


def test_classify_states():
    assert classify("Queued, Remotely") == Kind.QUEUED_REMOTE
    assert classify("Queued, Locally") == Kind.QUEUED_LOCAL
    assert classify("Requested") == Kind.REQUESTED
    assert classify("Initializing") == Kind.INITIALIZING
    assert classify("InProgress") == Kind.IN_PROGRESS
    assert classify("Completed, Succeeded") == Kind.SUCCEEDED
    assert classify("Completed, Rejected") == Kind.REJECTED
    assert classify("Completed, TimedOut") == Kind.TIMED_OUT
    assert classify("Completed, Errored") == Kind.ERRORED
    assert classify("Completed, Cancelled") == Kind.CANCELLED
    assert classify("Completed, Aborted") == Kind.ABORTED
    assert classify("") == Kind.REQUESTED
    assert classify(None) == Kind.REQUESTED


def test_statuses_marks_missing_and_reads_fields():
    transfers = [
        {"id": "t1", "filename": "a.flac", "state": "Queued, Remotely", "placeInQueue": 37, "bytesTransferred": 0},
        {"id": "t2", "filename": "b.flac", "state": "Completed, Rejected", "exception": "File not shared."},
    ]
    a, b, c = statuses(["a.flac", "b.flac", "c.flac"], transfers)
    assert (a.kind, a.place, a.bytes, a.transfer_id) == (Kind.QUEUED_REMOTE, 37, 0, "t1")
    assert (b.kind, b.reason) == (Kind.REJECTED, "File not shared.")
    assert c.kind == Kind.MISSING and c.transfer_id is None
