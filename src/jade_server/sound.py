"""What songs sound like: a slow, light analysis of the audio files, one small batch at a time.

Each song becomes 16 numbers: tempo, loudness and dynamics, brightness, noisiness, and which notes
sound together (see `sound_worker`). Nothing leaves the server. From those numbers the mixes get three
things tags cannot give: how intense a song is compared with the rest of the library, which songs
sound alike, and an order that flows.

It starts from the songs people play, uses one low-priority process, pauses between batches, and picks
up where it left off. Mixes work from the start and get better as the analysis goes on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path

from sqlalchemy import delete, func, select

from jade_server.checkup import PathMapper
from jade_server.models import LibraryTrackRow, TrackSound, UserTrackStat
from jade_server.worker import Services

log = logging.getLogger("jade_server.sound")

FEATURES = 16
# Positions in the 16 numbers.
TEMPO, ZCR, CENTROID, LOUDNESS, LOUDNESS_STD = 0, 1, 2, 8, 9
# Raised when the numbers change meaning: songs analysed by an older version are analysed again.
VERSION = 1
BATCH_TIMEOUT_SECONDS = 900
RETRY_AFTER = timedelta(days=7)

Analyze = Callable[[list[str]], Awaitable[dict[str, list[float] | str | None]]]


async def analyze_in_process(paths: list[str]) -> dict[str, list[float] | None]:
    """Runs the worker on these files. A file that cannot be read comes back as None; files the worker
    never got to (it crashed, or ran out of time) are left out, and are tried again later."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "jade_server.sound_worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(json.dumps(paths).encode()), BATCH_TIMEOUT_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        log.warning("sound analysis: a batch of %s songs took too long and was stopped", len(paths))
        return {}
    if process.returncode:
        # Said out loud: a worker that dies on every batch would otherwise look like "nothing to do".
        why = err.decode(errors="replace").strip()[-600:]
        log.warning("sound analysis: the worker ended with code %s: %s", process.returncode, why)
    found: dict[str, list[float] | str | None] = {}
    for line in out.decode(errors="replace").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        features = item.get("features")
        ok = isinstance(features, list) and len(features) == FEATURES
        found[item.get("path", "")] = features if ok else str(item.get("error") or "no answer")[:300]
    return found


class SoundKeeper:
    def __init__(self, services: Services, analyze: Analyze | None = None) -> None:
        self.s = services
        self.analyze = analyze or analyze_in_process
        self.mapper = PathMapper(services.settings.music_dir)
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.sleep = asyncio.sleep

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="jade-sound")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        # After the library index (30 seconds) and the lyrics check (2 minutes) had their turn.
        await self.sleep(300)
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - the loop must never die
                log.exception("sound analysis failed")
            await self.sleep(self.s.settings.sound_interval_minutes * 60)

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def todo(self) -> list[tuple[str, str]]:
        """Songs not analysed yet, or moved since: (id, Jellyfin's path), the most played first."""
        async with self.s.sessions() as session:
            await session.execute(delete(TrackSound).where(TrackSound.track_id.not_in(select(LibraryTrackRow.id))))
            await session.commit()
            plays = (
                select(UserTrackStat.track_id, func.sum(UserTrackStat.play_count).label("plays"))
                .group_by(UserTrackStat.track_id)
                .subquery()
            )
            rows = await session.execute(
                select(LibraryTrackRow.id, LibraryTrackRow.path)
                .outerjoin(TrackSound, TrackSound.track_id == LibraryTrackRow.id)
                .outerjoin(plays, plays.c.track_id == LibraryTrackRow.id)
                .where(LibraryTrackRow.path.is_not(None))
                .where(
                    (TrackSound.track_id.is_(None))
                    | (TrackSound.path != LibraryTrackRow.path)
                    | (TrackSound.version != VERSION)
                    # A file that could not be read may have been away for a moment: tried again later.
                    | (TrackSound.features.is_(None) & (TrackSound.analysed_at < self.s.clock() - RETRY_AFTER))
                )
                .order_by(func.coalesce(plays.c.plays, 0).desc(), LibraryTrackRow.id)
            )
            return [(track_id, path) for track_id, path in rows]

    async def run_once(self, limit: int | None = None) -> dict[str, int]:
        """Analyses up to `limit` songs (all that are left when None), a batch at a time."""
        settings = self.s.settings
        done = failed = 0
        async with self._lock:
            todo = await self.todo()
            if limit is not None:
                todo = todo[:limit]
            for start in range(0, len(todo), settings.sound_batch):
                batch = todo[start : start + settings.sound_batch]
                local: dict[str, tuple[str, str]] = {}
                missing: list[tuple[str, str]] = []
                for track_id, path in batch:
                    found = await asyncio.to_thread(self.mapper.local, path)
                    if found is None or not Path(found).is_file():
                        missing.append((track_id, path))
                    else:
                        local[str(found)] = (track_id, path)
                results = await self.analyze(list(local)) if local else {}
                async with self.s.sessions() as session:
                    for track_id, path in missing:
                        await session.merge(self._row(track_id, path, None, "file not found"))
                    for file, result in results.items():
                        if file in local:
                            track_id, path = local[file]
                            features = result if isinstance(result, list) else None
                            error = None if features else (result if isinstance(result, str) else "not read")
                            await session.merge(self._row(track_id, path, features, error))
                            done += features is not None
                            failed += features is None
                    await session.commit()
                failed += len(missing)
                if local and not results:
                    log.warning("sound analysis: a batch gave nothing back, it will be tried again later")
                    break
                await self.sleep(settings.sound_pause_seconds)
        if done or failed:
            log.info("sound analysis: %s songs analysed, %s could not be read", done, failed)
        return {"analysed": done, "failed": failed}

    def _row(self, track_id: str, path: str, features: list[float] | None, error: str | None = None) -> TrackSound:
        return TrackSound(
            track_id=track_id,
            path=path,
            features=features,
            version=VERSION,
            error=error,
            analysed_at=self.s.clock(),
        )


async def summary(session) -> dict[str, int]:
    total = await session.scalar(select(func.count()).select_from(LibraryTrackRow)) or 0
    analysed = await session.scalar(
        select(func.count()).select_from(TrackSound).where(TrackSound.features.is_not(None))
    )
    rows = await session.scalar(select(func.count()).select_from(TrackSound)) or 0
    why = await session.execute(
        select(func.coalesce(TrackSound.error, "not read"), func.count())
        .where(TrackSound.features.is_(None))
        .group_by(TrackSound.error)
        .order_by(func.count().desc())
        .limit(8)
    )
    return {
        "tracks": total,
        "analysed": analysed or 0,
        "unreadable": rows - (analysed or 0),
        "reasons": [{"reason": reason, "tracks": count} for reason, count in why],
    }
