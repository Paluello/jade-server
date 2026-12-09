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

from jade_server import history, import_folder
from jade_server.clients.jellyfin import JellyfinClient, JellyfinError
from jade_server.clients.listenbrainz import ListenBrainzClient
from jade_server.clients.musicbrainz import MusicBrainzClient
from jade_server.clients.slskd import PeerUnavailable, SlskdClient, SlskdError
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
from jade_server.scoring import PEER_BLOCK, basename, score_responses
from jade_server.serialize import request_json
from jade_server.transfers import RETRYABLE, Kind, statuses

log = logging.getLogger("jade_server.worker")

WAIT_REMOTE = "remote_queue"
WAIT_SERVICE = "service"
# How often to ask the other user for the place in their queue, when slskd doesn't say on its own.
PLACE_EVERY = timedelta(minutes=5)
# slskd errors in a row on one request (about 30 seconds) before it stops waiting for them.
STEP_ERRORS = 10
# Problems that are about the user, not the folder: their other folders are not tried on their own.
PEER_GONE = re.compile(r"offline|timed out|timeout|refused|unreachable|not connected", re.IGNORECASE)
PEER_PROBLEMS = ("peer_offline", "peer_rejected", "peer_refused", "peer_queue_too_long")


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


EDITION_WORDS = re.compile(
    r"\b(deluxe|remaster(ed)?|edition|expanded|anniversary|bonus|version|reissue)\b", re.IGNORECASE
)


def simplified_text(artist: str, title: str) -> str:
    """The second search, when the first found nothing: no parentheses, no edition words.

    When the title is already plain, the artist is dropped instead (some folders don't name it).
    """
    plain = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", title)
    plain = EDITION_WORDS.sub(" ", plain)
    plain = re.sub(r"\s+", " ", plain).strip() or title
    if search_text(artist, plain) != search_text(artist, title):
        return search_text(artist, plain)
    return search_text("", plain)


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
            rows = (
                await session.execute(
                    select(Request.wait_kind, func.count())
                    .where(Request.state.in_(RequestState.BUSY))
                    .group_by(Request.wait_kind)
                )
            ).all()
        if not ids:
            return
        # Albums waiting in another user's queue don't hold an active place, so two slow users can't stop
        # the whole queue; they have their own, larger limit.
        waiting = sum(n for kind, n in rows if kind == WAIT_REMOTE)
        active = sum(n for kind, n in rows if kind != WAIT_REMOTE)
        down = await self._soulseek_down()
        for request_id in ids:
            try:
                active, waiting = await self._tick_one(request_id, down, active, waiting)
            except Exception:  # noqa: BLE001 - one broken request must not stop the others
                log.exception("request %s: step failed", request_id)

    async def _tick_one(self, request_id: int, down: str | None, active: int, waiting: int) -> tuple[int, int]:
        """One step for one request. Returns the place counts, updated."""
        settings = self.s.settings
        async with self.s.sessions() as session:
            request = await session.get(Request, request_id)
            if request is None or request.state not in RequestState.WORKING:
                return active, waiting
            if request.state == RequestState.QUEUED:
                if active >= settings.max_active_requests or active + waiting >= (
                    settings.max_active_requests + settings.max_waiting_requests
                ):
                    return active, waiting
                active += 1
            before = (request.state, request.progress, request.step_detail, request.wait_kind, request.wait_detail)
            was_waiting = request.wait_kind == WAIT_REMOTE
            if down and self._uses_soulseek(request):
                self._hold_for_service(request, down)
            else:
                if request.wait_kind == WAIT_SERVICE:
                    self._service_back(request)
                try:
                    await self.step(session, request)
                except SlskdError as error:
                    log.warning("request %s: %s", request.id, error)
                    await self._step_error(session, request, error)
                except JellyfinError as error:
                    # Services that are down are not the album's fault: try again on the next tick.
                    log.warning("request %s: %s", request.id, error)
                    request.step_detail = "service_unavailable"
                else:
                    request.step_errors = 0
            now_waiting = request.wait_kind == WAIT_REMOTE and request.state in RequestState.BUSY
            if was_waiting != now_waiting:
                waiting += 1 if now_waiting else -1
                active += -1 if now_waiting else 1
            await session.commit()
            after = (request.state, request.progress, request.step_detail, request.wait_kind, request.wait_detail)
            if after != before:
                self.publish(request)
        return active, waiting

    async def _soulseek_down(self) -> str | None:
        """ "slskd" when slskd doesn't answer, "soulseek" when it is not on the network, None when fine."""
        if not self.s.settings.slskd_enabled:
            return None
        try:
            state = await self.s.slskd.server_state()
        except SlskdError:
            return "slskd"
        return None if state.get("isLoggedIn", True) else "soulseek"

    async def _step_error(self, session: AsyncSession, r: Request, error: SlskdError) -> None:
        """slskd answers, but not about this request (a search it lost, a user it can't list).

        After STEP_ERRORS in a row the request stops waiting: a lost search starts again, a download
        moves to the next copy.
        """
        r.step_errors = (r.step_errors or 0) + 1
        r.step_detail = "service_unavailable"
        if r.step_errors < STEP_ERRORS:
            return
        r.step_errors = 0
        if r.state == RequestState.SEARCHING and r.slskd_search_id:
            history.log(r, "search_lost", self._now())
            r.slskd_search_id = None
        elif r.state == RequestState.SEARCHING:
            self._needs_you(r, "search_failed", f"Soulseek searches fail: {error}")
        elif r.state == RequestState.DOWNLOADING and (chosen := self._chosen(r)) is not None:
            await self._candidate_failed(
                r, chosen, "download_failed", "slskd could not follow this download", str(error)
            )

    def _uses_soulseek(self, r: Request) -> bool:
        if r.state == RequestState.SEARCHING:
            return self.s.settings.slskd_enabled
        if r.state == RequestState.DOWNLOADING:
            chosen = self._chosen(r)
            return chosen is not None and chosen.source == Source.SOULSEEK
        return False

    def _hold_for_service(self, r: Request, service: str) -> None:
        """The request waits without spending its timers; they move forward when the service is back."""
        now = self._now()
        if r.wait_kind != WAIT_SERVICE:
            history.log(r, "service_down", now, service=service)
            r.wait_detail = {**(r.wait_detail or {}), "service": service, "resume": r.wait_kind}
            r.wait_kind = WAIT_SERVICE
            r.wait_since = now
        elif (r.wait_detail or {}).get("service") != service:
            r.wait_detail = {**(r.wait_detail or {}), "service": service}
        r.step_detail = "service_unavailable"

    def _service_back(self, r: Request) -> None:
        now = self._now()
        paused = now - (r.wait_since or now)
        for name in ("give_up_at", "last_progress_at", "search_started_at"):
            value = getattr(r, name)
            if value is not None:
                setattr(r, name, value + paused)
        detail = dict(r.wait_detail or {})
        r.wait_kind = detail.pop("resume", None)
        detail.pop("service", None)
        r.wait_detail = detail or None
        r.wait_since = now if r.wait_kind else None
        history.log(r, "service_back", now)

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

    def _clear_wait(self, r: Request) -> None:
        r.wait_kind = None
        r.wait_detail = None
        r.wait_since = None
        r.give_up_at = None

    def _fail(self, r: Request, code: str, message: str) -> None:
        r.state = RequestState.FAILED
        r.error_code = code
        r.error_message = message
        r.step_detail = None
        r.progress = None
        r.finished_at = self._now()
        self._clear_wait(r)

    def _needs_you(self, r: Request, code: str | None, message: str | None) -> None:
        """Nothing more the server can try on its own: the person decides (pick a copy, search again)."""
        r.state = RequestState.NEEDS_PICK
        r.error_code = code
        r.error_message = message
        r.step_detail = None
        r.progress = None
        self._clear_wait(r)
        if code:
            history.log(r, "needs_you", self._now(), code=code)

    def _choose(self, r: Request, candidate: Candidate, by_you: bool = False) -> None:
        candidate.status = CandidateStatus.TRIED
        r.chosen_candidate_id = candidate.id
        r.download_enqueued = False
        r.local_files = None
        r.state = RequestState.DOWNLOADING
        r.step_detail = "queued_download"
        r.progress = 0.0
        r.last_progress_at = self._now()
        r.enqueued_at = None
        r.place_asked_at = None
        r.bytes_done = 0
        r.file_retries = None
        r.requeues = 0
        r.attempts += 1
        self._clear_wait(r)
        history.log(
            r,
            "copy_chosen",
            self._now(),
            username=candidate.username or None,
            source=candidate.source,
            byYou=by_you or None,
            freeSlot=candidate.score_detail.get("freeSlot"),
            queue=candidate.score_detail.get("queue"),
        )

    def _chosen(self, r: Request) -> Candidate | None:
        return next((c for c in r.candidates if c.id == r.chosen_candidate_id), None)

    def _reset_search(self, r: Request) -> None:
        r.state = RequestState.SEARCHING
        r.slskd_search_id = None
        r.search_started_at = None
        r.search_round = 0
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
        self._clear_wait(r)

    @staticmethod
    def _startable(candidates: list[Candidate]) -> list[Candidate]:
        """Copies that may start without asking: sure to be right, from someone who hasn't refused lately."""
        return [
            c
            for c in candidates
            if c.status == CandidateStatus.NEW
            and c.auto_ok
            and not c.problem
            and c.score_detail.get("peer", 0) < PEER_BLOCK
        ]

    async def _candidate_failed(
        self, r: Request, candidate: Candidate, code: str, message: str, detail: str | None = None
    ) -> None:
        candidate.status = CandidateStatus.FAILED
        candidate.problem = code
        candidate.problem_detail = detail
        await self._cancel_transfers(candidate)
        history.log(r, "copy_failed", self._now(), username=candidate.username or None, code=code, reason=detail)
        if code in PEER_PROBLEMS and candidate.username:
            for other in r.candidates:
                if other.status == CandidateStatus.NEW and other.username == candidate.username:
                    other.problem = "same_user"  # still pickable by hand, never started alone
        r.error_code, r.error_message = code, message
        startable = self._startable(r.candidates)
        fresh = [c for c in r.candidates if c.status == CandidateStatus.NEW]
        if r.attempts < self.s.settings.max_candidates_per_request and startable:
            self._choose(r, startable[0])
        elif fresh:
            self._needs_you(r, code, message)
        else:
            self._needs_you(r, "copies_exhausted", f"{r.attempts} copies were tried and none arrived")

    async def _cancel_transfers(self, candidate: Candidate, only: set[str] | None = None) -> None:
        if candidate.source != Source.SOULSEEK:
            return
        try:
            wanted = only or {f["filename"] for f in candidate.files}
            for transfer in await self.s.slskd.downloads(candidate.username):
                if transfer.get("filename") in wanted and "Succeeded" not in str(transfer.get("state", "")):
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

    def _scored(
        self, r: Request, source: str, responses: list, penalties: dict[str, float] | None = None
    ) -> list[Candidate]:
        settings = self.s.settings
        exclude = {
            (c.username, c.folder) for c in r.candidates if c.source == source and c.status != CandidateStatus.NEW
        }
        scored = score_responses(responses, r.tracks, settings.preferred_formats, r.title, exclude, penalties=penalties)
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
        new.sort(
            key=lambda c: (
                c.auto_ok and c.score_detail.get("peer", 0) < PEER_BLOCK,
                c.source == Source.IMPORT,
                c.score,
            ),
            reverse=True,
        )
        r.candidates.extend(new)
        await session.flush()  # gives the candidates their ids

        startable = self._startable(new)
        history.log(r, "search_done", self._now(), found=len(new), auto=len(startable))
        if startable:
            self._choose(r, startable[0])
        elif new:
            self._needs_you(r, None, None)
        else:
            self._needs_you(r, "no_results", "No copy of this album was found in the sources")

    async def step_searching(self, session: AsyncSession, r: Request) -> None:
        settings = self.s.settings
        if not r.slskd_search_id:
            # The import folder first: what you already own wins over any download.
            local = await self._local_candidates(r)
            if any(c.auto_ok for c in local) or not settings.slskd_enabled:
                await self._finish_search(session, r, local)
                return
            text = search_text(r.artist, r.title) if r.search_round == 0 else simplified_text(r.artist, r.title)
            r.slskd_search_id = await self.s.slskd.start_search(text)
            r.search_started_at = self._now()
            r.step_detail = "searching"
            history.log(r, "search_started", self._now(), text=text, round=r.search_round + 1)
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
        penalties = await history.peer_penalties(session, self._now(), settings.peer_memory_days)
        new = local + self._scored(r, Source.SOULSEEK, responses, penalties)
        if not new and r.search_round == 0:
            # Nothing: one more try with fewer words ("Deluxe Edition", "Remastered" and the like removed).
            history.log(r, "search_done", self._now(), found=0, auto=0)
            r.search_round = 1
            return
        await self._finish_search(session, r, new)

    # ----- downloading from Soulseek -----

    def _remote_wait(self) -> timedelta:
        return timedelta(minutes=self.s.settings.remote_queue_minutes)

    async def _enqueue(
        self, session: AsyncSession, r: Request, candidate: Candidate, files: list[dict], retry: bool = False
    ) -> bool:
        """Asks the user for these files. False when the copy had to be dropped (offline, refused)."""
        try:
            refused = await self.s.slskd.enqueue(candidate.username, files)
        except PeerUnavailable as error:
            # slskd answers 500 for its own troubles too: only an offline user is the user's fault.
            if PEER_GONE.search(str(error)):
                await history.peer_problem(session, candidate.username, "unresponsive", str(error), self._now())
            await self._candidate_failed(
                r, candidate, "peer_offline", "The user sharing this copy is offline", str(error)
            )
            return False
        if refused:
            if retry:
                # Asked again right after a cancel: slskd may still hold the old transfer. Not a refusal.
                await self._candidate_failed(r, candidate, "download_failed", "The download failed")
                return False
            await history.peer_problem(session, candidate.username, "rejected", "files not queued", self._now())
            await self._candidate_failed(
                r, candidate, "peer_refused", "The user sharing this copy did not accept the request"
            )
            return False
        return True

    async def _retry_files(
        self,
        session: AsyncSession,
        r: Request,
        candidate: Candidate,
        names: list[str],
        code: str,
        message: str,
        reason: str | None = None,
    ) -> None:
        """Asks again for files that failed or stopped, once each; the second time the copy is dropped."""
        retries = dict(r.file_retries or {})
        if any(retries.get(name, 0) >= 1 for name in names):
            await self._candidate_failed(r, candidate, code, message, reason)
            return
        await self._cancel_transfers(candidate, only=set(names))
        files = [f for f in candidate.files if f["filename"] in set(names)]
        if not await self._enqueue(session, r, candidate, files, retry=True):
            return
        for name in names:
            retries[name] = retries.get(name, 0) + 1
        r.file_retries = retries
        r.last_progress_at = self._now()
        r.bytes_done = 0  # the files start again from zero: count from what arrives next
        for name in names:
            history.log(r, "file_retry", self._now(), username=candidate.username, file=basename(name), code=code)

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
        now = self._now()
        username = candidate.username
        if not r.download_enqueued:
            if not await self._enqueue(session, r, candidate, candidate.files):
                return
            r.download_enqueued = True
            r.enqueued_at = r.last_progress_at = r.wait_since = now
            r.give_up_at = now + self._remote_wait()
            r.wait_kind = WAIT_REMOTE
            r.wait_detail = {"username": username}
            r.step_detail = f"downloading:0/{len(candidate.files)}"
            history.log(r, "download_requested", now, username=username)
            return

        wanted = [f["filename"] for f in candidate.files]
        files = statuses(wanted, await self.s.slskd.downloads(username))

        rejected = next((f for f in files if f.kind == Kind.REJECTED), None)
        if rejected:
            await history.peer_problem(session, username, "rejected", rejected.reason, now)
            await self._candidate_failed(
                r, candidate, "peer_rejected", "The user sharing this copy refused to send it", rejected.reason
            )
            return

        missing = [f for f in files if f.kind == Kind.MISSING]
        if len(missing) == len(files):
            # slskd forgot the whole download (restarted, cleared): ask again once.
            if r.requeues < 1:
                r.requeues += 1
                r.download_enqueued = False
                r.bytes_done = 0
                history.log(r, "requeued", now, username=username)
            else:
                await self._candidate_failed(r, candidate, "download_lost", "slskd lost track of this download")
            return

        broken = [f for f in files if f.kind in RETRYABLE or f.kind == Kind.MISSING]
        if broken:
            reason = next((f.reason for f in broken if f.reason), None)
            await self._retry_files(
                session, r, candidate, [f.filename for f in broken], "download_failed", "The download failed", reason
            )
            return

        done = sum(1 for f in files if f.kind == Kind.SUCCEEDED)
        total_size = sum(f.get("size") or 0 for f in candidate.files)
        transferred = sum(f.bytes for f in files)
        if total_size:
            progress = round(min(transferred / total_size, 1.0), 3)
        else:
            progress = round(done / len(files), 3) if files else 0.0
        r.progress = max(progress, r.progress or 0)
        r.step_detail = f"downloading:{done}/{len(files)}"
        if done == len(files):
            await history.peer_success(session, username, now)
            self._clear_wait(r)
            r.state = RequestState.VERIFYING
            r.step_detail = "verifying"
            r.progress = 1.0
            history.log(r, "downloaded", now, username=username)
            return

        started = any(f.kind in (Kind.IN_PROGRESS, Kind.SUCCEEDED) or f.bytes > 0 for f in files)
        if not started:
            await self._wait_in_queue(session, r, candidate, files)
            return

        if r.wait_kind == WAIT_REMOTE:
            self._clear_wait(r)
            history.log(r, "download_started", now, username=username)
        if transferred > (r.bytes_done or 0):
            r.bytes_done = transferred
            r.last_progress_at = now
        elif now - (r.last_progress_at or now) > timedelta(minutes=self.s.settings.stall_minutes):
            stuck = [f.filename for f in files if f.kind != Kind.SUCCEEDED]
            await self._retry_files(session, r, candidate, stuck, "download_stalled", "The download stopped moving")

    async def _wait_in_queue(self, session: AsyncSession, r: Request, candidate: Candidate, files: list) -> None:
        """Nothing has started: the files sit in the other user's queue. Give up when the place stops improving."""
        now = self._now()
        places = [f.place for f in files if f.place is not None]
        place = min(places) if places else None
        if r.place_asked_at is None or now - r.place_asked_at >= PLACE_EVERY:
            # slskd keeps the last answer on the transfer: ask again so the place stays fresh.
            first = next((f for f in files if f.transfer_id and f.kind == Kind.QUEUED_REMOTE), None)
            if first is not None:
                asked = await self.s.slskd.place_in_queue(candidate.username, first.transfer_id)
                r.place_asked_at = now
                if asked is not None:
                    place = asked if place is None else min(place, asked)
        detail = dict(r.wait_detail or {})
        detail["username"] = candidate.username
        if place is not None:
            best = detail.get("bestPlace")
            if best is not None and place < best:
                r.give_up_at = now + self._remote_wait()  # moving forward: keep waiting
            if best is None or place < best:
                detail["bestPlace"] = place
            detail["place"] = place
        if r.wait_kind != WAIT_REMOTE:
            r.wait_kind = WAIT_REMOTE
            r.wait_since = now
            r.give_up_at = r.give_up_at or now + self._remote_wait()
        if detail != (r.wait_detail or {}):
            if "place" in detail and "place" not in (r.wait_detail or {}):
                history.log(r, "waiting_queue", now, username=candidate.username, place=detail["place"])
            r.wait_detail = detail
        if any(f.kind == Kind.QUEUED_LOCAL for f in files):
            # Waiting for one of slskd's own download slots, not for the other user: no blame, no clock.
            r.give_up_at = now + self._remote_wait()
        if r.give_up_at and now > r.give_up_at:
            await history.peer_problem(session, candidate.username, "unresponsive", "never sent the files", now)
            await self._candidate_failed(
                r,
                candidate,
                "peer_queue_too_long",
                "The user sharing this copy never started sending it",
                f"place {detail['place']}" if detail.get("place") is not None else None,
            )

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

    def _album_info(self, r: Request) -> AlbumInfo:
        return AlbumInfo(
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
        history.log(r, "approved", self._now())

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
        history.log(r, "rejected", self._now(), reason=reason, tryAnother=try_another or None)
        if try_another:
            self._reset_search(r)
            self.wake()
        else:
            r.state = RequestState.REJECTED
            r.library_path = None
            r.finished_at = self._now()

    async def pick(self, session: AsyncSession, r: Request, candidate_id: int) -> None:
        """Picks a copy: while the request waits for one, after a failure, or instead of the one downloading."""
        if r.state not in (RequestState.NEEDS_PICK, RequestState.FAILED, RequestState.DOWNLOADING):
            raise ActionError("invalid_state", "A copy can only be picked while the request waits for one")
        candidate = next((c for c in r.candidates if c.id == candidate_id), None)
        if candidate is None or candidate.status not in (CandidateStatus.NEW, CandidateStatus.FAILED):
            raise ActionError("unknown_candidate", "This copy is not available", status=404)
        if r.state == RequestState.DOWNLOADING:
            current = self._chosen(r)
            if current is not None:
                if r.download_enqueued:
                    await self._cancel_transfers(current)
                current.status = CandidateStatus.FAILED
                current.problem = "changed_by_you"
        r.error_code = r.error_message = None
        r.finished_at = None
        self._choose(r, candidate, by_you=True)
        self.wake()

    async def retry(self, session: AsyncSession, r: Request) -> None:
        if r.state not in (RequestState.FAILED, RequestState.REJECTED, RequestState.CANCELLED, RequestState.NEEDS_PICK):
            raise ActionError("invalid_state", "Only a failed, rejected or cancelled request can be retried")
        if r.error_code == "already_in_library":
            # "Try again" on an album you already have means "I want this copy too".
            r.allow_duplicate = True
        self._reset_search(r)
        history.log(r, "retried", self._now())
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
        self._clear_wait(r)
        history.log(r, "cancelled", self._now())

    def clean_trash(self) -> None:
        """Deletes rejected albums that have been in the trash longer than `trash_days`."""
        trash = self.s.settings.trash_dir
        if not trash.exists():
            return
        limit = time.time() - self.s.settings.trash_days * 86400
        for folder in trash.iterdir():
            if folder.is_dir() and folder.stat().st_mtime < limit:
                shutil.rmtree(folder, ignore_errors=True)
