"""Database tables."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Naive UTC: SQLite does not keep time zones, so everything is stored and compared as UTC."""
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON, datetime: DateTime()}


class RequestState:
    QUEUED = "queued"
    SEARCHING = "searching"
    NEEDS_PICK = "needs_pick"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    IMPORTING = "importing"
    REFRESHING = "refreshing"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    FAILED = "failed"
    CANCELLED = "cancelled"

    # States the worker moves forward on its own.
    WORKING = (QUEUED, SEARCHING, DOWNLOADING, VERIFYING, IMPORTING, REFRESHING)
    # States that hold a slot (a search or a download).
    BUSY = (SEARCHING, DOWNLOADING, VERIFYING, IMPORTING, REFRESHING)
    # A new request for the same album is not needed while one of these exists.
    ALIVE = (*WORKING, NEEDS_PICK, AWAITING_APPROVAL, APPROVED)


class Source:
    """Where a copy comes from. Shown to the app with a human name."""

    IMPORT = "import"
    SOULSEEK = "soulseek"

    NAMES = {IMPORT: "Cartella di importazione", SOULSEEK: "Soulseek"}


class CandidateStatus:
    NEW = "new"
    TRIED = "tried"
    FAILED = "failed"
    REJECTED = "rejected"


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    last_seen: Mapped[datetime] = mapped_column(default=utcnow)


class Request(Base):
    __tablename__ = "requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)

    release_group_id: Mapped[str] = mapped_column(String, index=True)
    release_id: Mapped[str] = mapped_column(String)
    artist: Mapped[str] = mapped_column(String)
    artist_id: Mapped[str | None] = mapped_column(String, nullable=True)
    title: Mapped[str] = mapped_column(String)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    track_count: Mapped[int] = mapped_column(Integer)
    # [{"disc", "position", "title", "lengthMs", "recordingId", "artist"}], ordered by disc then position.
    tracks: Mapped[list[Any]] = mapped_column(JSON, default=list)

    state: Mapped[str] = mapped_column(String, index=True, default=RequestState.QUEUED)
    step_detail: Mapped[str | None] = mapped_column(String, nullable=True)
    progress: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    refresh_attempts: Mapped[int] = mapped_column(Integer, default=0)

    slskd_search_id: Mapped[str | None] = mapped_column(String, nullable=True)
    search_started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    chosen_candidate_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    download_enqueued: Mapped[bool] = mapped_column(Boolean, default=False)
    last_progress_at: Mapped[datetime | None] = mapped_column(nullable=True)
    local_files: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    checks: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    library_path: Mapped[str | None] = mapped_column(String, nullable=True)
    trash_path: Mapped[str | None] = mapped_column(String, nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # True when the person asked for it even though the library already has this album.
    allow_duplicate: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # What the request is waiting for, when it waits: "remote_queue" (another user's queue), "service"
    # (slskd or Soulseek is down). detail: {"username", "place", "bestPlace", "service"}.
    wait_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    wait_detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    wait_since: Mapped[datetime | None] = mapped_column(nullable=True)
    # When the copy being waited for is dropped for the next one.
    give_up_at: Mapped[datetime | None] = mapped_column(nullable=True)
    enqueued_at: Mapped[datetime | None] = mapped_column(nullable=True)
    place_asked_at: Mapped[datetime | None] = mapped_column(nullable=True)
    bytes_done: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # {filename: times retried} for the chosen copy.
    file_retries: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    requeues: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    search_round: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # slskd errors in a row on this request while slskd itself looks fine (a lost search, a broken user).
    step_errors: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)

    user: Mapped[User] = relationship(lazy="joined")
    candidates: Mapped[list[Candidate]] = relationship(
        back_populates="request", cascade="all, delete-orphan", lazy="selectin", order_by="Candidate.score.desc()"
    )
    events: Mapped[list[RequestEvent]] = relationship(
        cascade="all, delete-orphan", lazy="selectin", order_by="RequestEvent.id"
    )


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String, default=Source.SOULSEEK, server_default=Source.SOULSEEK)
    # The Soulseek user sharing the copy; empty for the import folder.
    username: Mapped[str] = mapped_column(String)
    folder: Mapped[str] = mapped_column(String)
    # [{"filename", "size", "length", "bitRate", "extension"}], in play order.
    files: Mapped[list[Any]] = mapped_column(JSON)
    format: Mapped[str] = mapped_column(String)
    score: Mapped[float] = mapped_column(Float)
    score_detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    auto_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String, default=CandidateStatus.NEW)
    # Why this copy was dropped: peer_offline, peer_rejected, peer_queue_too_long, download_failed, ...
    problem: Mapped[str | None] = mapped_column(String, nullable=True)
    problem_detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    request: Mapped[Request] = relationship(back_populates="candidates")


class RequestEvent(Base):
    """One line of a request's story: what the server tried and why it changed course."""

    __tablename__ = "request_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(default=utcnow)
    kind: Mapped[str] = mapped_column(String)
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Peer(Base):
    """A Soulseek user who refused a download or never sent one (or did send one, later)."""

    __tablename__ = "peers"

    username: Mapped[str] = mapped_column(String, primary_key=True)
    rejected: Mapped[int] = mapped_column(Integer, default=0)
    unresponsive: Mapped[int] = mapped_column(Integer, default=0)
    last_problem_at: Mapped[datetime | None] = mapped_column(nullable=True)
    last_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(nullable=True)


class Play(Base):
    __tablename__ = "plays"
    __table_args__ = (UniqueConstraint("user_id", "track_id", "started_at", name="uq_play"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    track_id: Mapped[str] = mapped_column(String, index=True)
    started_at: Mapped[datetime] = mapped_column()
    seconds_played: Mapped[float] = mapped_column(Float)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    skipped: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str | None] = mapped_column(String, nullable=True)
    # Where the song was playing from: "mix:<id>", "album:<id>", "playlist:<id>", "radio:<trackId>",
    # "shuffle", "search". A song picked by hand says more than one that came up in a mix.
    context: Mapped[str | None] = mapped_column(String, nullable=True)


# ----- Library index, for suggestions -----


class LibraryTrackRow(Base):
    """A song in Jellyfin as of the last library index, with its MusicBrainz ids when tagged."""

    __tablename__ = "library_tracks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    album_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    album: Mapped[str | None] = mapped_column(String, nullable=True)
    album_artist: Mapped[str | None] = mapped_column(String, nullable=True)
    artists: Mapped[list[Any]] = mapped_column(default=list)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    genres: Mapped[list[Any]] = mapped_column(default=list)
    # The recording id as checked by the library index (see Library.resolve_recordings).
    recording_mbid: Mapped[str | None] = mapped_column(String, nullable=True)
    # The id written in the file's tags, as Jellyfin gives it: a recording or a track of a release.
    tagged_mbid: Mapped[str | None] = mapped_column(String, nullable=True)
    # "tag" or "search" once checked; None with a check date means not found.
    recording_source: Mapped[str | None] = mapped_column(String, nullable=True)
    recording_checked_at: Mapped[datetime | None] = mapped_column(nullable=True)
    artist_mbids: Mapped[list[Any]] = mapped_column(default=list)
    album_artist_mbids: Mapped[list[Any]] = mapped_column(default=list)
    release_group_mbid: Mapped[str | None] = mapped_column(String, nullable=True)
    # The file as Jellyfin sees it (its own mount, not necessarily Jade-Server's).
    path: Mapped[str | None] = mapped_column(String, nullable=True)
    has_lyrics: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    seen_at: Mapped[datetime] = mapped_column(default=utcnow)


class UserTrackStat(Base):
    """Plays and hearts from Jellyfin (every app), per person and song."""

    __tablename__ = "user_track_stats"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    track_id: Mapped[str] = mapped_column(String, primary_key=True)
    play_count: Mapped[int] = mapped_column(Integer, default=0)
    last_played_at: Mapped[datetime | None] = mapped_column(nullable=True)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False)


class ArtistProfile(Base):
    """What MusicBrainz says about an artist: tags, genres, links to other artists. Kept for 30 days."""

    __tablename__ = "artist_profiles"

    mbid: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, default="")
    tags: Mapped[list[Any]] = mapped_column(default=list)
    genres: Mapped[list[Any]] = mapped_column(default=list)
    relations: Mapped[list[Any]] = mapped_column(default=list)
    missing: Mapped[bool] = mapped_column(Boolean, default=False)
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow)


class Meta(Base):
    """Small facts the server remembers, such as when the library was last indexed."""

    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class SimilarArtist(Base):
    """Artists people listen to together (ListenBrainz), for artists in the library."""

    __tablename__ = "similar_artists"

    artist_mbid: Mapped[str] = mapped_column(String, primary_key=True)
    similar_mbid: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, default="")
    score: Mapped[float] = mapped_column(Float)


class SimilarFetch(Base):
    """When similar artists were last asked for an artist (also when there were none). Kept for 30 days."""

    __tablename__ = "similar_fetches"

    artist_mbid: Mapped[str] = mapped_column(String, primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow)


class HiddenItem(Base):
    """ "Non mi interessa": an artist, album or song a person doesn't want suggested again."""

    __tablename__ = "hidden_items"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    key: Mapped[str] = mapped_column(String, primary_key=True)
    label: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(default=utcnow)


class RecordingFact(Base):
    """What ListenBrainz knows about a recording in the library: how much it is listened to, and its tags."""

    __tablename__ = "recording_facts"

    mbid: Mapped[str] = mapped_column(String, primary_key=True)
    listen_count: Mapped[int] = mapped_column(Integer, default=0)
    user_count: Mapped[int] = mapped_column(Integer, default=0)
    # [{"name", "count"}], the recording's own tags first.
    tags: Mapped[list[Any]] = mapped_column(default=list)
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow)


class SimilarRecording(Base):
    """Recordings people listen to in the same sessions (ListenBrainz). Only pairs where both are in
    the library are kept."""

    __tablename__ = "similar_recordings"

    mbid: Mapped[str] = mapped_column(String, primary_key=True)
    similar_mbid: Mapped[str] = mapped_column(String, primary_key=True)
    score: Mapped[float] = mapped_column(Float)


class SimilarRecordingFetch(Base):
    """When similar recordings were last asked for a recording (also when there were none)."""

    __tablename__ = "similar_recording_fetches"

    mbid: Mapped[str] = mapped_column(String, primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(default=utcnow)


class TrackSound(Base):
    """What a song sounds like: the 16 numbers worked out from the audio file (None when the file could
    not be read). Analysed again when the file moves or the analysis changes."""

    __tablename__ = "track_sounds"

    track_id: Mapped[str] = mapped_column(String, primary_key=True)
    path: Mapped[str] = mapped_column(String)
    features: Mapped[list[Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    # Why the file could not be read, when it could not.
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    analysed_at: Mapped[datetime] = mapped_column(default=utcnow)


class Mix(Base):
    """A playlist made for one person. It stays the same until it expires; old ones are kept a month,
    so the server remembers what it already proposed."""

    __tablename__ = "mixes"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String)
    # What the title and description are built from: {"family", "daypart", "artists", "mood", ...}.
    params: Mapped[dict[str, Any]] = mapped_column(default=dict)
    mood: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="ok")
    # [{"trackId", "because"}], in play order.
    tracks: Mapped[list[Any]] = mapped_column(default=list)
    position: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[int] = mapped_column(Integer, default=0)
    generated_at: Mapped[datetime] = mapped_column(default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(index=True)


# ----- Lyrics -----


class LyricsCheck(Base):
    """What the server found out about a song's lyrics the last time it looked."""

    __tablename__ = "lyrics_checks"

    track_id: Mapped[str] = mapped_column(String, primary_key=True)
    # ok, added, improved, replaced, doubtful, missing, instrumental
    status: Mapped[str] = mapped_column(String)
    # Why the lyrics look wrong (too_long, other_title, ...), for doubtful and replaced songs.
    reasons: Mapped[list[Any]] = mapped_column(default=list)
    # Whether Jellyfin had lyrics when the song was checked: when that changes, it is checked again.
    had_lyrics: Mapped[bool] = mapped_column(Boolean, default=False)
    lrclib_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(default=utcnow)
    # When the server last changed the lyrics in Jellyfin (added or replaced), so the apps fetch them again.
    changed_at: Mapped[datetime | None] = mapped_column(nullable=True, index=True)


class LyricsSignal(Base):
    """A hint from the app that a song's lyrics may be wrong (opened and closed at once), one per person,
    song and day."""

    __tablename__ = "lyrics_signals"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    track_id: Mapped[str] = mapped_column(String, primary_key=True, index=True)
    day: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String)
    at: Mapped[datetime] = mapped_column(default=utcnow)
