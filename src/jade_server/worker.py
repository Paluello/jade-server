"""The request worker: moves each request forward one step at a time.

Every step reads the request from the database, does one small piece of work and saves the new
state before the next step starts, so a restart at any moment picks up where it stopped.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jade_server import import_folder
from jade_server.clients.jellyfin import JellyfinClient, JellyfinError
from jade_server.clients.listenbrainz import ListenBrainzClient
from jade_server.clients.musicbrainz import MusicBrainzClient
from jade_server.clients.slskd import SlskdClient, SlskdError
from jade_server.config import Settings
from jade_server.events import EventBroker
from jade_server.importer import (
    AlbumInfo,
    ImportFailed,
    destination_for,
    import_album,
    locate_files,
    move_to_trash,
    remove_sources,
    verify,
)
from jade_server.models import Candidate, CandidateStatus, Request, RequestState, Source, utcnow
from jade_server.scoring import score_responses
from jade_server.serialize import request_json

log = logging.getLogger("jade_server.worker")

FAILED_TRANSFER = ("Errored", "Rejected", "TimedOut", "Cancelled", "Failed", "Aborted")


class ActionError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class Services:
    settings: Settings
    sessions: async_sessionmaker
    jellyfin: JellyfinClient
    musicbrainz: MusicBrainzClient
    slskd: SlskdClient
    events: EventBroker = field(default_factory=EventBroker)
    listenbrainz: ListenBrainzClient | None = None
    clock: Callable[[], datetime] = utcnow


def search_text(artist: str, title: str) -> str:
    text = f"{artist} {title}"
    text = re.sub(r"[\(\)\[\]\{\}:;/\\\-–—_,.!?\"'&+]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


class Worker:
    def __init__(self, services: Services) -> None:
        self.s = services
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._last_cleanup = 0.0

    # ----- running -----

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="jade-worker")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
                if time.monotonic() - self._last_cleanup > 3600:
                    self._last_cleanup = time.monotonic()
                    await asyncio.to_thread(self.clean_trash)
            except Exception:  # noqa: BLE001 - the loop must never die
                log.exception("worker tick failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.s.settings.worker_interval_seconds)
            except TimeoutError:
                pass

    async def tick(self) -> None:
        """Advances every unfinished request by one step."""
        async with self.s.sessions() as session:
            ids = list(
                await session.scalars(
                    select(Request.id).where(Request.state.in_(RequestState.WORKING)).order_by(Request.id)
                )
            )
            busy = await session.scalar(
                select(func.count()).select_from(Request).where(Request.state.in_(RequestState.BUSY))
            )
        for request_id in ids:
            async with self.s.sessions() as session:
                request = await session.get(Request, request_id)
                if request is None or request.state not in RequestState.WORKING:
                    continue
                if request.state == RequestState.QUEUED:
                    if busy >= self.s.settings.max_active_requests:
                        continue
                    busy += 1
                before = (request.state, request.progress, request.step_detail)
                try:
                    await self.step(session, request)
                except (SlskdError, JellyfinError) as error:
                    # Services that are down are not the album's fault: try again on the next tick.
                    log.warning("request %s: %s", request.id, error)
                    request.step_detail = "service_unavailable"
                await session.commit()
                if (request.state, request.progress, request.step_detail) != before:
                    self.publish(request)

    def publish(self, request: Request) -> None:
        self.s.events.publish(request.user_id, "request.updated", request_json(request, self.s.settings.coverart_url))

    async def step(self, session: AsyncSession, r: Request) -> None:
        handler = {
            RequestState.QUEUED: self.step_queued,
            RequestState.SEARCHING: self.step_searching,
            RequestState.DOWNLOADING: self.step_downloading,
            RequestState.VERIFYING: self.step_verifying,
            RequestState.IMPORTING: self.step_importing,
            RequestState.REFRESHING: self.step_refreshing,
        }[r.state]
        await handler(session, r)

    # ----- helpers -----

    def _now(self) -> datetime:
        return self.s.clock()

    def _fail(self, r: Request, code: str, message: str) -> None:
        r.state = RequestState.FAILED
        r.error_code = code
        r.error_message = message
        r.step_detail = None
        r.progress = None
        r.finished_at = self._now()

    def _choose(self, r: Request, candidate: Candidate) -> None:
        candidate.status = CandidateStatus.TRIED
        r.chosen_candidate_id = candidate.id
        r.download_enqueued = False
        r.local_files = None
        r.state = RequestState.DOWNLOADING
        r.step_detail = "queued_download"
        r.progress = 0.0
        r.last_progress_at = self._now()
        r.attempts += 1

    def _chosen(self, r: Request) -> Candidate | None:
        return next((c for c in r.candidates if c.id == r.chosen_candidate_id), None)

    def _reset_search(self, r: Request) -> None:
        r.state = RequestState.SEARCHING
        r.slskd_search_id = None
        r.search_started_at = None
        r.chosen_candidate_id = None
        r.download_enqueued = False
        r.local_files = None
        r.checks = None
        r.library_path = None
        r.progress = None
        r.error_code = None
        r.error_message = None
        r.finished_at = None
        r.attempts = 0
        r.refresh_attempts = 0
        r.step_detail = "searching"

    async def _candidate_failed(self, r: Request, candidate: Candidate, code: str, message: str) -> None:
        candidate.status = CandidateStatus.FAILED
        await self._cancel_transfers(candidate)
        r.error_code, r.error_message = code, message
        fresh = [c for c in r.candidates if c.status == CandidateStatus.NEW]
        auto = [c for c in fresh if c.auto_ok]
        if r.attempts < self.s.settings.max_candidates_per_request and auto:
            self._choose(r, auto[0])
        elif r.attempts < self.s.settings.max_candidates_per_request and fresh:
            r.state = RequestState.NEEDS_PICK
            r.step_detail = None
            r.progress = None
        else:
            self._fail(r, code, message)

    async def _cancel_transfers(self, candidate: Candidate) -> None:
        if candidate.source != Source.SOULSEEK:
            return
        try:
            wanted = {f["filename"] for f in candidate.files}
            for transfer in await self.s.slskd.downloads(candidate.username):
                if transfer.get("filename") in wanted and "Completed" not in str(transfer.get("state", "")):
                    await self.s.slskd.cancel(candidate.username, transfer["id"])
        except SlskdError:
            pass

    # ----- steps -----

    async def step_queued(self, session: AsyncSession, r: Request) -> None:
        # Checked again here, not only when asked: the library may have changed while the request
        # waited, and requests queued by older versions were never checked at all.
        if not r.allow_duplicate:
            from jade_server.matching import find_owned

            owned = await find_owned(session, self.s, r.release_group_id, r.artist, r.title)
            if owned:
                self._fail(
                    r,
                    "already_in_library",
                    f"{owned.artist} – {owned.name} is already in the library: nothing was downloaded",
                )
                return
        self._reset_search(r)

    def _scored(self, r: Request, source: str, responses: list) -> list[Candidate]:
        settings = self.s.settings
        exclude = {
            (c.username, c.folder) for c in r.candidates if c.source == source and c.status != CandidateStatus.NEW
        }
        scored = score_responses(responses, r.tracks, settings.preferred_formats, r.title, exclude)
        return [
            Candidate(
                source=source,
                username=s.username,
                folder=s.folder,
                files=s.files,
                format=s.format,
                score=s.score,
                score_detail=s.detail,
                auto_ok=s.auto_ok,
            )
            for s in scored
        ]

    async def _local_candidates(self, r: Request) -> list[Candidate]:
        import_dir = self.s.settings.import_dir
        if import_dir is None:
            return []
        responses = await asyncio.to_thread(import_folder.scan, import_dir)
        return self._scored(r, Source.IMPORT, responses)

    async def _finish_search(self, session: AsyncSession, r: Request, new: list[Candidate]) -> None:
        for stale in [c for c in r.candidates if c.status == CandidateStatus.NEW]:
            r.candidates.remove(stale)
        new.sort(key=lambda c: (c.auto_ok, c.source == Source.IMPORT, c.score), reverse=True)
        r.candidates.extend(new)
        await session.flush()  # gives the candidates their ids

        auto = [c for c in new if c.auto_ok]
        if auto:
            self._choose(r, auto[0])
        elif new:
            r.state = RequestState.NEEDS_PICK
            r.step_detail = None
        else:
            self._fail(r, "no_results", "No copy of this album was found in the sources")

    async def step_searching(self, session: AsyncSession, r: Request) -> None:
        settings = self.s.settings
        if not r.slskd_search_id:
            # The import folder first: what you already own wins over any download.
            local = await self._local_candidates(r)
            if any(c.auto_ok for c in local) or not settings.slskd_enabled:
                await self._finish_search(session, r, local)
                return
            r.slskd_search_id = await self.s.slskd.start_search(search_text(r.artist, r.title))
            r.search_started_at = self._now()
            r.step_detail = "searching"
            return
        state = await self.s.slskd.search_state(r.slskd_search_id)
        timed_out = self._now() - (r.search_started_at or self._now()) > timedelta(
            seconds=settings.search_timeout_seconds
        )
        if not state.get("isComplete") and not timed_out:
            return
        responses = await self.s.slskd.search_responses(r.slskd_search_id)
        await self.s.slskd.delete_search(r.slskd_search_id)
        r.slskd_search_id = None
        local = await self._local_candidates(r)
        await self._finish_search(session, r, local + self._scored(r, Source.SOULSEEK, responses))

    async def step_downloading(self, session: AsyncSession, r: Request) -> None:
        candidate = self._chosen(r)
        if candidate is None:
            self._reset_search(r)
            return
        if candidate.source == Source.IMPORT:
            # Already on this machine: nothing to download.
            r.state = RequestState.VERIFYING
            r.step_detail = "verifying"
            r.progress = 1.0
            return
        if not r.download_enqueued:
            await self.s.slskd.enqueue(candidate.username, candidate.files)
            r.download_enqueued = True
            r.last_progress_at = self._now()
            return

        wanted = [f["filename"] for f in candidate.files]
        transfers = {t.get("filename"): t for t in await self.s.slskd.downloads(candidate.username)}
        states = [str(transfers.get(name, {}).get("state", "")) for name in wanted]
        if any(any(word in s for word in FAILED_TRANSFER) for s in states):
            await self._candidate_failed(r, candidate, "download_failed", "The download failed")
            return
        progress = sum(float(transfers.get(name, {}).get("percentComplete") or 0) for name in wanted)
        progress = round(progress / (100 * len(wanted)), 3) if wanted else 0.0
        if progress > (r.progress or 0):
            r.progress = progress
            r.last_progress_at = self._now()
        done = sum(1 for s in states if "Succeeded" in s)
        r.step_detail = f"downloading:{done}/{len(wanted)}"
        if done == len(wanted):
            r.state = RequestState.VERIFYING
            r.step_detail = "verifying"
            r.progress = 1.0
            return
        stall = timedelta(hours=self.s.settings.download_stall_hours)
        if self._now() - (r.last_progress_at or self._now()) > stall:
            await self._candidate_failed(r, candidate, "download_failed", "The download stopped moving")

    async def step_verifying(self, session: AsyncSession, r: Request) -> None:
        candidate = self._chosen(r)
        if candidate is None:
            self._reset_search(r)
            return
        settings = self.s.settings
        if candidate.source == Source.IMPORT and settings.import_dir is not None:
            paths = await asyncio.to_thread(import_folder.locate, settings.import_dir, candidate.files)
        else:
            paths = await asyncio.to_thread(locate_files, settings.slskd_downloads_dir, candidate.files)
        if paths is None:
            await self._candidate_failed(r, candidate, "verification_failed", "The files of this copy are not there")
            return
        try:
            checks = await asyncio.to_thread(verify, paths, r.tracks)
        except ImportFailed as error:
            await self._candidate_failed(r, candidate, error.code, error.message)
            return
        r.local_files = [str(p) for p in paths]
        r.checks = checks
        r.state = RequestState.IMPORTING
        r.step_detail = "importing"

    def _album_artist(self, r: Request) -> str | None:
        """The main artist, with the spelling of an artist folder already in the library if there is one."""
        if self.s.settings.album_artist != "main":
            return None
        from jade_server.matching import artist_key, same_artist

        main = r.album_artist or r.artist
        wanted = artist_key(main)
        try:
            existing = [
                d.name
                for d in self.s.settings.music_dir.iterdir()
                if d.is_dir() and not d.name.startswith(".") and same_artist(artist_key(d.name), wanted)
            ]
        except OSError:
            existing = []
        # The shortest is the artist without guests: "Giorgio Canali" before "Giorgio Canali & Rossofuoco".
        return min(existing, key=lambda name: (len(artist_key(name)), name)) if existing else main

    def _album_info(self, r: Request) -> AlbumInfo:
        return AlbumInfo(
            album_artist=self._album_artist(r),
            artist=r.artist,
            artist_id=r.artist_id,
            title=r.title,
            year=r.year,
            release_id=r.release_id,
            release_group_id=r.release_group_id,
            tracks=r.tracks,
        )

    async def step_importing(self, session: AsyncSession, r: Request) -> None:
        settings = self.s.settings
        info = self._album_info(r)
        destination = destination_for(info, settings.music_dir)
        if destination.exists() and r.library_path != str(destination):
            self._fail(r, "already_exists", f"{destination.relative_to(settings.music_dir)} is already in the library")
            return
        if r.library_path != str(destination):
            # Saved before the move, so after a crash we know the folder is ours.
            r.library_path = str(destination)
            await session.commit()
        cover = await self.s.musicbrainz.cover(r.release_id, r.release_group_id)
        paths = [Path(p) for p in r.local_files or []]
        try:
            await asyncio.to_thread(
                import_album, r.id, paths, info, settings.music_dir, settings.tmp_dir, cover, r.library_path
            )
        except ImportFailed as error:
            r.library_path = None
            self._fail(r, error.code, error.message)
            return
        except FileNotFoundError as error:
            r.library_path = None
            self._fail(r, "import_failed", f"A downloaded file disappeared: {error}")
            return
        chosen = self._chosen(r)
        if chosen is not None and chosen.source == Source.IMPORT and settings.import_dir is not None:
            source_root = settings.import_dir
        else:
            source_root = settings.slskd_downloads_dir
        await asyncio.to_thread(remove_sources, paths, source_root)
        r.checks = {**(r.checks or {}), "tagged": True, "cover": cover is not None}
        r.state = RequestState.REFRESHING
        r.step_detail = "refreshing_jellyfin"
        r.refresh_attempts = 0

    async def step_refreshing(self, session: AsyncSession, r: Request) -> None:
        if r.refresh_attempts:
            wait = timedelta(seconds=10 * 2 ** (r.refresh_attempts - 1))
            if self._now() - r.updated_at < wait:
                return
        try:
            await self.s.jellyfin.refresh_library()
        except JellyfinError as error:
            r.refresh_attempts += 1
            if r.refresh_attempts < 3:
                r.step_detail = f"refreshing_jellyfin:retry{r.refresh_attempts}"
                return
            log.warning("request %s: Jellyfin refresh failed: %s", r.id, error)
            r.checks = {**(r.checks or {}), "jellyfinRefreshed": False}
        else:
            r.checks = {**(r.checks or {}), "jellyfinRefreshed": True}
        r.state = RequestState.AWAITING_APPROVAL
        r.step_detail = None
        r.progress = None
        r.finished_at = self._now()

    # ----- actions from the app -----

    async def approve(self, session: AsyncSession, r: Request) -> None:
        if r.state != RequestState.AWAITING_APPROVAL:
            raise ActionError("invalid_state", "Only an album waiting for approval can be approved")
        r.state = RequestState.APPROVED
        r.finished_at = self._now()

    async def reject(self, session: AsyncSession, r: Request, reason: str | None, try_another: bool) -> None:
        if r.state != RequestState.AWAITING_APPROVAL:
            raise ActionError("invalid_state", "Only an album waiting for approval can be rejected")
        if r.library_path and Path(r.library_path).exists():
            trash = await asyncio.to_thread(move_to_trash, Path(r.library_path), self.s.settings.trash_dir, r.id)
            r.trash_path = str(trash)
            try:
                await self.s.jellyfin.refresh_library()
            except JellyfinError:
                pass
        chosen = self._chosen(r)
        if chosen:
            chosen.status = CandidateStatus.REJECTED
        r.reject_reason = reason
        if try_another:
            self._reset_search(r)
            self.wake()
        else:
            r.state = RequestState.REJECTED
            r.library_path = None
            r.finished_at = self._now()

    async def pick(self, session: AsyncSession, r: Request, candidate_id: int) -> None:
        if r.state not in (RequestState.NEEDS_PICK, RequestState.FAILED):
            raise ActionError("invalid_state", "A copy can only be picked while the request waits for one")
        candidate = next((c for c in r.candidates if c.id == candidate_id), None)
        if candidate is None or candidate.status != CandidateStatus.NEW:
            raise ActionError("unknown_candidate", "This copy is not available", status=404)
        r.error_code = r.error_message = None
        r.finished_at = None
        self._choose(r, candidate)
        self.wake()

    async def retry(self, session: AsyncSession, r: Request) -> None:
        if r.state not in (RequestState.FAILED, RequestState.REJECTED, RequestState.CANCELLED):
            raise ActionError("invalid_state", "Only a failed, rejected or cancelled request can be retried")
        if r.error_code == "already_in_library":
            # "Try again" on an album you already have means "I want this copy too".
            r.allow_duplicate = True
        self._reset_search(r)
        self.wake()

    async def cancel(self, session: AsyncSession, r: Request) -> None:
        if r.state not in (*RequestState.WORKING, RequestState.NEEDS_PICK):
            raise ActionError("invalid_state", "This request can no longer be cancelled")
        if r.state == RequestState.IMPORTING:
            raise ActionError("busy", "The album is being moved into the library, try again in a moment")
        chosen = self._chosen(r)
        if chosen and r.download_enqueued:
            await self._cancel_transfers(chosen)
        if r.slskd_search_id:
            await self.s.slskd.delete_search(r.slskd_search_id)
            r.slskd_search_id = None
        r.state = RequestState.CANCELLED
        r.step_detail = None
        r.progress = None
        r.finished_at = self._now()

    def clean_trash(self) -> None:
        """Deletes rejected albums that have been in the trash longer than `trash_days`."""
        trash = self.s.settings.trash_dir
        if not trash.exists():
            return
        limit = time.time() - self.s.settings.trash_days * 86400
        for folder in trash.iterdir():
            if folder.is_dir() and folder.stat().st_mtime < limit:
                shutil.rmtree(folder, ignore_errors=True)
