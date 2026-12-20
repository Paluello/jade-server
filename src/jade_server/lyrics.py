"""Lyrics: finds the songs that have none, and notices the ones that belong to another song.

It runs in the background, a song at a time, most played songs first. For each song it asks LRCLIB for
the lyrics of exactly that song (same title, artist and a length within 2 seconds), then:

- no lyrics in Jellyfin: the ones from LRCLIB are given to Jellyfin;
- lyrics that look wrong (lines after the end of the song, another title or artist in the lyrics file,
  text unlike the right version, or people closing them at once in the app): replaced with LRCLIB's,
  or marked doubtful when there is nothing better, so the app can say so;
- plain lyrics where LRCLIB has the same words synced: replaced with the synced ones.

Nothing about who listens leaves the server: LRCLIB only sees title, artist, album and length.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from sqlalchemy import func, select

from jade_server.clients.jellyfin import JellyfinError, JellyfinUnreachable, SongLyrics
from jade_server.clients.lrclib import LrclibClient, LrclibLyrics, LyricsUnavailable
from jade_server.models import LibraryTrackRow, LyricsCheck, LyricsSignal, UserTrackStat
from jade_server.worker import Services

log = logging.getLogger("jade_server.lyrics")

# Seconds a synced line may start after the end of the song before the lyrics count as another version.
LATE_LINE_SECONDS = 2.0
# Seconds the length written in a lyrics file may differ from the song.
LENGTH_SECONDS = 5.0
# Word similarity under which two lyrics are different songs, and over which they are the same words.
DIFFERENT = 0.35
SAME = 0.8
# Plain lyrics are swapped for synced ones only when the words match at least this much.
UPGRADE = 0.6
# Hints from the app that make the server look at a song again: from 2 people, or 3 different days.
SIGNAL_PEOPLE = 2
SIGNAL_DAYS = 3
MISSING_RECHECK = timedelta(days=30)
DOUBTFUL_RECHECK = timedelta(days=14)
SIGNAL_KINDS = ("closed_quickly",)

OK, ADDED, IMPROVED, REPLACED, DOUBTFUL, MISSING, INSTRUMENTAL = (
    "ok",
    "added",
    "improved",
    "replaced",
    "doubtful",
    "missing",
    "instrumental",
)


# ----- comparing -----


def _loose(text: str | None) -> str:
    return "".join(c for c in (text or "").casefold() if c.isalnum())


_EXTRA = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]|\s+-\s+.*$")


def core_title(title: str | None) -> str:
    """The title without "(Remastered 2011)", "[Live]" or "- Single Version"."""
    text = title or ""
    stripped = _EXTRA.sub("", text)
    return _loose(stripped) or _loose(text)


def same_title(a: str | None, b: str | None) -> bool:
    ca, cb = core_title(a), core_title(b)
    if not ca or not cb:
        return True
    return ca == cb or ca in cb or cb in ca


_ARTIST_SPLIT = re.compile(
    r"\s*(?:,|&|;|/|\+|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b| e | and | x )\s*", re.IGNORECASE
)


def same_artist(name: str | None, artists: list[str]) -> bool:
    """True when the artist in the lyrics is one of the song's artists (or contains one)."""
    wanted = [_loose(a) for a in artists if _loose(a)]
    parts = [_loose(p) for p in _ARTIST_SPLIT.split(name or "") if _loose(p)]
    if not wanted or not parts:
        return True
    return any(p == w or p in w or w in p for p in parts for w in wanted)


def words(text: str | None) -> list[str]:
    return re.findall(r"\w+", (text or "").casefold())


def similarity(a: str | None, b: str | None) -> float:
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    return SequenceMatcher(None, wa, wb, autojunk=False).ratio()


_STAMP = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")
_TAG = re.compile(r"^\[[a-z#]+:.*\]$", re.IGNORECASE)


def parse_lrc(text: str | None) -> list[tuple[str, float | None]]:
    """Lines of an LRC file with the second each starts; a line with several stamps is repeated."""
    lines: list[tuple[str, float | None]] = []
    for raw in (text or "").splitlines():
        raw = raw.strip()
        if not raw or _TAG.match(raw):
            continue
        stamps = _STAMP.findall(raw)
        body = _STAMP.sub("", raw).strip()
        if not stamps:
            lines.append((body, None))
            continue
        for minutes, seconds in stamps:
            lines.append((body, int(minutes) * 60 + float(seconds.replace(":", "."))))
    lines.sort(key=lambda line: (line[1] is None, line[1] or 0))
    return lines


def lrclib_text(found: LrclibLyrics) -> str:
    if (found.synced or "").strip():
        return "\n".join(text for text, _ in parse_lrc(found.synced))
    return found.plain or ""


def _artists(track: LibraryTrackRow) -> list[str]:
    return [a for a in [*(track.artists or []), track.album_artist] if a]


def problems(track: LibraryTrackRow, current: SongLyrics) -> list[str]:
    """Why the lyrics Jellyfin has look like another song's (or another version's)."""
    reasons: list[str] = []
    duration = track.duration_seconds
    if duration and current.is_synced:
        starts = [start for _, start in current.lines if start is not None]
        if starts and max(starts) > duration + LATE_LINE_SECONDS:
            reasons.append("too_long")
    if duration and current.length_seconds and abs(current.length_seconds - duration) > LENGTH_SECONDS:
        reasons.append("other_length")
    if current.title and not same_title(current.title, track.name):
        reasons.append("other_title")
    if current.artist and not same_artist(current.artist, _artists(track)):
        reasons.append("other_artist")
    return reasons


def fits(track: LibraryTrackRow, found: LrclibLyrics) -> bool:
    """LRCLIB's lyrics are for this song: words, same title and artist, same length, no line after the end."""
    if not found.has_text or found.instrumental:
        return False
    if not same_title(found.track_name, track.name) or not same_artist(found.artist_name, _artists(track)):
        return False
    duration = track.duration_seconds
    if duration and found.duration_seconds and abs(found.duration_seconds - duration) > LATE_LINE_SECONDS:
        return False
    if duration and (found.synced or "").strip():
        starts = [start for _, start in parse_lrc(found.synced) if start is not None]
        if starts and max(starts) > duration + LATE_LINE_SECONDS:
            return False
    return True


# ----- the background job -----


@dataclass
class Found:
    lyrics: LrclibLyrics | None
    # LRCLIB says this exact song has no words.
    instrumental: bool = False


class LyricsKeeper:
    def __init__(self, services: Services, lrclib: LrclibClient) -> None:
        self.s = services
        self.lrclib = lrclib
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.sleep = asyncio.sleep

    # ----- running -----

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="jade-lyrics")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        # The library index starts after 30 seconds: give it time to list the songs first.
        await self.sleep(120)
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - the loop must never die
                log.exception("lyrics check failed")
            await self.sleep(self.s.settings.lyrics_interval_hours * 3600)

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def run_once(self) -> dict[str, int]:
        """Checks every song that is due. Stops early, keeping what it did, when LRCLIB or Jellyfin are down."""
        async with self._lock:
            counts: dict[str, int] = defaultdict(int)
            for track_id in await self.due():
                async with self.s.sessions() as session:
                    track = await session.get(LibraryTrackRow, track_id)
                if track is None:
                    continue
                try:
                    status = await self.check(track)
                except (LyricsUnavailable, JellyfinUnreachable) as error:
                    log.warning("lyrics check paused, resumes next round: %s", error)
                    break
                except JellyfinError as error:
                    log.warning("lyrics of %s: %s", track_id, error)
                    continue
                counts[status] += 1
            if counts:
                log.info("lyrics checked: %s", dict(counts))
            return dict(counts)

    async def due(self) -> list[str]:
        """Songs to look at now: those with hints from the app first, then those never checked (most played
        first), then those whose lyrics appeared or vanished, and old missing or doubtful ones."""
        now = self.s.clock()
        async with self.s.sessions() as session:
            tracks = {
                tid: has for tid, has in await session.execute(select(LibraryTrackRow.id, LibraryTrackRow.has_lyrics))
            }
            checks = {c.track_id: c for c in await session.scalars(select(LyricsCheck))}
            plays = dict(
                (
                    await session.execute(
                        select(UserTrackStat.track_id, func.sum(UserTrackStat.play_count)).group_by(
                            UserTrackStat.track_id
                        )
                    )
                ).all()
            )
            signals = await session.execute(
                select(LyricsSignal.track_id, LyricsSignal.user_id, LyricsSignal.day, LyricsSignal.at)
            )
        hinted: set[str] = set()
        people: dict[str, set[str]] = defaultdict(set)
        days: dict[str, set[str]] = defaultdict(set)
        for track_id, user_id, day, at in signals:
            check = checks.get(track_id)
            if check is None or at > check.checked_at:
                people[track_id].add(user_id)
                days[track_id].add(day)
        for track_id in people:
            if len(people[track_id]) >= SIGNAL_PEOPLE or len(days[track_id]) >= SIGNAL_DAYS:
                hinted.add(track_id)

        def is_due(track_id: str, has_lyrics: bool | None) -> bool:
            check = checks.get(track_id)
            if check is None or track_id in hinted:
                return True
            if has_lyrics is not None and has_lyrics != check.had_lyrics:
                return True
            if check.status == MISSING:
                return check.checked_at < now - MISSING_RECHECK
            if check.status == DOUBTFUL:
                return check.checked_at < now - DOUBTFUL_RECHECK
            return False

        todo = [tid for tid, has in tracks.items() if is_due(tid, has)]
        todo.sort(key=lambda tid: (tid not in hinted, tid in checks, -(plays.get(tid) or 0), tid))
        return todo

    async def find(self, track: LibraryTrackRow) -> Found:
        """LRCLIB's lyrics for exactly this song, or the closest other version that still fits it."""
        artist = (track.artists or [None])[0] or track.album_artist or ""
        exact = await self.lrclib.get(
            title=track.name, artist=artist, album=track.album, duration_seconds=track.duration_seconds
        )
        if exact is not None and exact.instrumental and fits_metadata(track, exact):
            return Found(None, instrumental=True)
        if exact is not None and fits(track, exact):
            return Found(exact)
        options = [found for found in await self.lrclib.search(title=track.name, artist=artist) if fits(track, found)]
        if not options:
            return Found(None)
        duration = track.duration_seconds or 0
        options.sort(
            key=lambda f: (not (f.synced or "").strip(), abs((f.duration_seconds or duration) - duration), f.id)
        )
        return Found(options[0])

    async def check(self, track: LibraryTrackRow) -> str:
        now = self.s.clock()
        current = await self.s.jellyfin.lyrics(track.id) if track.has_lyrics is not False else None
        found = await self.find(track)
        best = found.lyrics
        best_text = lrclib_text(best) if best else ""
        reasons: list[str] = []
        status = OK
        changed = False

        if current is None:
            if best is not None:
                await self.save(track.id, best, replace=False)
                status, changed = ADDED, True
            else:
                status = INSTRUMENTAL if found.instrumental else MISSING
        else:
            reasons = problems(track, current)
            alike = similarity(current.text, best_text) if best else None
            if alike is not None and alike < DIFFERENT and "differs" not in reasons:
                reasons.append("differs")
            if found.instrumental and len([t for t, _ in current.lines if t.strip()]) > 3:
                reasons.append("instrumental")
            if await self._hinted(track.id):
                reasons.append("listeners")
            if reasons:
                if best is not None and (alike or 0) < SAME:
                    await self.save(track.id, best, replace=True)
                    status, changed = REPLACED, True
                else:
                    status = DOUBTFUL
            elif best is not None and not current.is_synced and (best.synced or "").strip() and (alike or 0) >= UPGRADE:
                await self.save(track.id, best, replace=True)
                status, changed = IMPROVED, True

        async with self.s.sessions() as session:
            check = await session.get(LyricsCheck, track.id) or LyricsCheck(track_id=track.id)
            if status == OK and check.status in (ADDED, IMPROVED, REPLACED):
                # Checked again after the server changed them, and they are fine: keep saying what was done.
                status, reasons = check.status, list(check.reasons or [])
            check.status = status
            check.reasons = reasons
            # After adding lyrics Jellyfin has them: the next index says so, and the song is checked once more.
            check.had_lyrics = current is not None
            check.lrclib_id = best.id if best else None
            check.checked_at = now
            if changed:
                check.changed_at = now
            session.add(check)
            await session.commit()
        return status

    async def _hinted(self, track_id: str) -> bool:
        async with self.s.sessions() as session:
            check = await session.get(LyricsCheck, track_id)
            query = select(LyricsSignal.user_id, LyricsSignal.day).where(LyricsSignal.track_id == track_id)
            if check is not None:
                query = query.where(LyricsSignal.at > check.checked_at)
            rows = (await session.execute(query)).all()
        return len({u for u, _ in rows}) >= SIGNAL_PEOPLE or len({d for _, d in rows}) >= SIGNAL_DAYS

    async def save(self, track_id: str, found: LrclibLyrics, *, replace: bool) -> None:
        if replace:
            await self.s.jellyfin.delete_lyrics(track_id)
        if (found.synced or "").strip():
            await self.s.jellyfin.save_lyrics(track_id, found.synced or "", "lrc")
        else:
            await self.s.jellyfin.save_lyrics(track_id, found.plain or "", "txt")


def fits_metadata(track: LibraryTrackRow, found: LrclibLyrics) -> bool:
    """Same title, artist and length, whatever the words (for songs LRCLIB marks instrumental)."""
    duration = track.duration_seconds
    if duration and found.duration_seconds and abs(found.duration_seconds - duration) > LATE_LINE_SECONDS:
        return False
    return same_title(found.track_name, track.name) and same_artist(found.artist_name, _artists(track))


def signal_day(at: datetime) -> str:
    return at.date().isoformat()
