"""The library index: what is in Jellyfin, who listened to what, and what MusicBrainz says about the artists.

It runs in the background a few times a day. Suggestions read only from these tables, so they keep
working when Jellyfin or MusicBrainz are slow or down. Listening data never leaves the server: the only
calls to MusicBrainz are "tell me about this artist id".
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert

from jade_server.clients.jellyfin import JellyfinError
from jade_server.clients.listenbrainz import SimilarUnavailable
from jade_server.clients.musicbrainz import CatalogUnavailable, NotFound
from jade_server.models import (
    ArtistProfile,
    LibraryTrackRow,
    Meta,
    RecordingFact,
    SimilarArtist,
    SimilarFetch,
    SimilarRecording,
    SimilarRecordingFetch,
    User,
    UserTrackStat,
)
from jade_server.worker import Services

log = logging.getLogger("jade_server.library")

PROFILE_DAYS = 30
FACT_DAYS = 60
FACT_BATCH = 100
SIMILAR_ARTISTS_PER_PERSON = 50
LAST_INDEX = "library_indexed_at"


class LibraryIndexer:
    def __init__(self, services: Services) -> None:
        self.s = services
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.sleep = asyncio.sleep

    # ----- running -----

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="jade-library")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        # Give the server a moment to start before the first, longer, index.
        await self.sleep(30)
        while True:
            try:
                await self.run_once()
            except Exception:  # noqa: BLE001 - the loop must never die
                log.exception("library index failed")
            await self.sleep(self.s.settings.library_interval_hours * 3600)

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def run_once(self) -> dict[str, int]:
        """Library, then plays, then artist profiles and similar artists. Each part keeps what it managed
        if a later one fails."""
        async with self._lock:
            tracks = await self.sync_library()
            await self.sync_user_stats()
            profiles = await self.fetch_artist_profiles()
            await self.fetch_similar_artists()
            await self.fetch_recording_facts()
            await self.fetch_similar_recordings()
            async with self.s.sessions() as session:
                await session.merge(Meta(key=LAST_INDEX, value=self.s.clock().isoformat()))
                await session.commit()
            log.info("library indexed: %s songs, %s new artist profiles", tracks, profiles)
            return {"tracks": tracks, "profiles": profiles}

    # ----- parts -----

    async def sync_library(self) -> int:
        """Copies the songs of Jellyfin, with their MusicBrainz ids. Songs no longer there are dropped."""
        started = self.s.clock()
        count = 0
        async for page in self.s.jellyfin.library_tracks():
            rows = [
                {
                    "id": t.id,
                    "name": t.name,
                    "album_id": t.album_id,
                    "album": t.album,
                    "album_artist": t.album_artist,
                    "artists": t.artists,
                    "duration_seconds": t.duration_seconds,
                    "genres": t.genres,
                    "recording_mbid": t.recording_mbid,
                    "artist_mbids": t.artist_mbids,
                    "album_artist_mbids": t.album_artist_mbids,
                    "release_group_mbid": t.release_group_mbid,
                    "path": t.path,
                    "has_lyrics": t.has_lyrics,
                    "seen_at": started,
                }
                for t in page
            ]
            if not rows:
                continue
            statement = insert(LibraryTrackRow).values(rows)
            columns = {c: statement.excluded[c] for c in rows[0] if c != "id"}
            async with self.s.sessions() as session:
                await session.execute(statement.on_conflict_do_update(index_elements=["id"], set_=columns))
                await session.commit()
            count += len(rows)
        # Only after a complete listing: a failure halfway must not empty the index.
        async with self.s.sessions() as session:
            await session.execute(delete(LibraryTrackRow).where(LibraryTrackRow.seen_at < started))
            await session.commit()
        return count

    async def sync_user_stats(self) -> None:
        """Plays and hearts from Jellyfin, for everyone who has signed in to Jade-Server."""
        async with self.s.sessions() as session:
            user_ids = list(await session.scalars(select(User.id)))
        for user_id in user_ids:
            try:
                data = await self.s.jellyfin.user_track_data(user_id)
            except JellyfinError as error:
                log.warning("play data for %s: %s", user_id, error)
                continue
            async with self.s.sessions() as session:
                await session.execute(delete(UserTrackStat).where(UserTrackStat.user_id == user_id))
                if data:
                    await session.execute(
                        insert(UserTrackStat).values(
                            [
                                {
                                    "user_id": user_id,
                                    "track_id": d.track_id,
                                    "play_count": d.play_count,
                                    "last_played_at": d.last_played_at,
                                    "is_favorite": d.is_favorite,
                                }
                                for d in data
                            ]
                        )
                    )
                await session.commit()

    async def fetch_artist_profiles(self, limit: int | None = None) -> int:
        """Asks MusicBrainz about artists in the library it doesn't know yet, or known over 30 days ago.
        Slowly, with a pause between artists, so searches in the app stay quick."""
        async with self.s.sessions() as session:
            wanted: set[str] = set()
            for artist_ids, album_artist_ids in await session.execute(
                select(LibraryTrackRow.artist_mbids, LibraryTrackRow.album_artist_mbids)
            ):
                wanted.update(artist_ids or [])
                wanted.update(album_artist_ids or [])
            stale = self.s.clock() - timedelta(days=PROFILE_DAYS)
            fresh = set(await session.scalars(select(ArtistProfile.mbid).where(ArtistProfile.fetched_at >= stale)))
        todo = sorted(wanted - fresh)
        if limit is not None:
            todo = todo[:limit]
        done = 0
        for mbid in todo:
            try:
                profile = await self.s.musicbrainz.artist_profile(mbid)
                values = {
                    "name": profile["name"],
                    "tags": profile["tags"],
                    "genres": profile["genres"],
                    "relations": profile["relations"],
                    "missing": False,
                }
            except NotFound:
                values = {"name": "", "tags": [], "genres": [], "relations": [], "missing": True}
            except CatalogUnavailable as error:
                log.warning("MusicBrainz unavailable, artist profiles resume next time: %s", error)
                break
            async with self.s.sessions() as session:
                await session.merge(ArtistProfile(mbid=mbid, fetched_at=self.s.clock(), **values))
                await session.commit()
            done += 1
            await self.sleep(self.s.settings.profile_pause_seconds)
        return done

    async def fetch_similar_artists(self) -> int:
        """Similar artists (ListenBrainz) for the artists each person listens to most, every 30 days."""
        client = self.s.listenbrainz
        if client is None:
            return 0
        from jade_server.recommend import load_snapshot, top_artists

        wanted: set[str] = set()
        async with self.s.sessions() as session:
            user_ids = list(await session.scalars(select(User.id)))
            for user_id in user_ids:
                snap = await load_snapshot(session, user_id, self.s.clock())
                wanted.update(k for k in top_artists(snap, SIMILAR_ARTISTS_PER_PERSON) if not k.startswith("name:"))
            stale = self.s.clock() - timedelta(days=PROFILE_DAYS)
            fresh = set(await session.scalars(select(SimilarFetch.artist_mbid).where(SimilarFetch.fetched_at >= stale)))
        done = 0
        for mbid in sorted(wanted - fresh):
            try:
                similar = await client.similar_artists(mbid)
            except SimilarUnavailable as error:
                log.warning("ListenBrainz unavailable, similar artists resume next time: %s", error)
                break
            async with self.s.sessions() as session:
                await session.execute(delete(SimilarArtist).where(SimilarArtist.artist_mbid == mbid))
                for item in similar:
                    session.add(
                        SimilarArtist(artist_mbid=mbid, similar_mbid=item["id"], name=item["name"], score=item["score"])
                    )
                await session.merge(SimilarFetch(artist_mbid=mbid, fetched_at=self.s.clock()))
                await session.commit()
            done += 1
        return done

    async def fetch_recording_facts(self) -> int:
        """Popularity and tags (ListenBrainz) for the tagged songs of the library, a hundred at a time,
        every 60 days. Only recording ids are sent."""
        client = self.s.listenbrainz
        if client is None:
            return 0
        async with self.s.sessions() as session:
            wanted = {
                m.lower()
                for m in await session.scalars(
                    select(LibraryTrackRow.recording_mbid).where(LibraryTrackRow.recording_mbid.is_not(None))
                )
                if m
            }
            stale = self.s.clock() - timedelta(days=FACT_DAYS)
            fresh = set(await session.scalars(select(RecordingFact.mbid).where(RecordingFact.fetched_at >= stale)))
        todo = sorted(wanted - fresh)
        done = 0
        for start in range(0, len(todo), FACT_BATCH):
            batch = todo[start : start + FACT_BATCH]
            try:
                popularity = await client.recording_popularity(batch)
            except SimilarUnavailable as error:
                log.warning("ListenBrainz unavailable, song popularity resumes next time: %s", error)
                break
            try:
                tags = await client.recording_tags(batch)
            except SimilarUnavailable as error:
                log.warning("ListenBrainz tags unavailable for this batch: %s", error)
                tags = {}
            async with self.s.sessions() as session:
                for mbid in batch:
                    listens, people = popularity.get(mbid, (0, 0))
                    await session.merge(
                        RecordingFact(
                            mbid=mbid,
                            listen_count=listens,
                            user_count=people,
                            tags=tags.get(mbid, []),
                            fetched_at=self.s.clock(),
                        )
                    )
                await session.commit()
            done += len(batch)
        return done

    async def fetch_similar_recordings(self) -> int:
        """Similar songs (ListenBrainz) for the songs each person likes most, every 60 days. Kept only
        when the similar song is in the library too."""
        client = self.s.listenbrainz
        if client is None:
            return 0
        from jade_server.recommend import load_snapshot

        algorithm = self.s.settings.listenbrainz_recordings_algorithm
        per_person = self.s.settings.similar_recordings_per_run
        wanted: list[str] = []
        async with self.s.sessions() as session:
            rows = (
                await session.execute(
                    select(LibraryTrackRow.id, LibraryTrackRow.recording_mbid).where(
                        LibraryTrackRow.recording_mbid.is_not(None)
                    )
                )
            ).all()
            mbid_of = {track_id: mbid.lower() for track_id, mbid in rows if mbid}
            in_library = set(mbid_of.values())
            stale = self.s.clock() - timedelta(days=FACT_DAYS)
            fresh = set(
                await session.scalars(
                    select(SimilarRecordingFetch.mbid).where(SimilarRecordingFetch.fetched_at >= stale)
                )
            )
            for user_id in list(await session.scalars(select(User.id))):
                snap = await load_snapshot(session, user_id, self.s.clock())
                liked = sorted((t for t, v in snap.affinity.items() if v > 0), key=lambda t: -snap.affinity[t])
                todo = [mbid_of[t] for t in liked if t in mbid_of and mbid_of[t] not in fresh]
                wanted.extend(todo[:per_person])
        done = 0
        for mbid in dict.fromkeys(wanted):
            try:
                similar = await client.similar_recordings(mbid, algorithm)
            except SimilarUnavailable as error:
                log.warning("ListenBrainz unavailable, similar songs resume next time: %s", error)
                break
            async with self.s.sessions() as session:
                await session.execute(delete(SimilarRecording).where(SimilarRecording.mbid == mbid))
                for item in similar:
                    if item["id"] in in_library:
                        session.add(SimilarRecording(mbid=mbid, similar_mbid=item["id"], score=item["score"]))
                await session.merge(SimilarRecordingFetch(mbid=mbid, fetched_at=self.s.clock()))
                await session.commit()
            done += 1
        return done


async def last_indexed(session) -> datetime | None:
    value = await session.scalar(select(Meta.value).where(Meta.key == LAST_INDEX))
    return datetime.fromisoformat(value) if value else None
