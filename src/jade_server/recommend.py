"""Suggestions from your own library: "Per te", "Riscopri" and radios.

Everything here reads the tables filled by the library index and the plays sent by the app. Each
suggestion carries the reason it was picked ("because"), so the app can say it in a line; a song we
cannot explain is not suggested.

How it works, in short:
1. Taste: each song gets a weight from Jellyfin play counts, recent plays in Jade (a play loses half
   its weight every 60 days), hearts, and skips (which count against). Artists add up their songs.
2. Neighbours: artists close to the ones you like, from three sources: ListenBrainz (people listen to
   them together), MusicBrainz links (members, collaborations) and tags or genres in common.
3. Picking: songs are drawn at random, weighted, with a fixed seed per person and day for "Per te"
   (the mix doesn't change every time you open the app), never two songs of the same artist in a row.
"""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jade_server.models import (
    ArtistProfile,
    HiddenItem,
    LibraryTrackRow,
    Play,
    RecordingFact,
    SimilarArtist,
    SimilarRecording,
    TrackSound,
    UserTrackStat,
)
from jade_server.routes.plays import grade

HALF_LIFE_DAYS = 60
SKIP_WINDOW_DAYS = 90
TOP_ARTISTS = 30
MAX_PER_ARTIST = 3
FAMILIAR_SHARE = 0.4
RESTING_DAYS = 14
REDISCOVER_DAYS = 90

# How much each kind of neighbour counts.
WEIGHT_SIMILAR = 1.0
WEIGHT_RELATION_CLOSE = 0.8
WEIGHT_RELATION = 0.5
WEIGHT_TAGS = 0.6
# A song you went looking for says more about you than one that came up by itself.
CHOSEN_CONTEXTS = ("search", "album", "playlist")
WEIGHT_CHOSEN = 1.25
# A song left in its first seconds counts as half a skip.
BOUNCE_AS_SKIP = 0.5
CLOSE_RELATIONS = {"member of band", "subgroup", "collaboration", "is person", "artistic director"}


def loose(text: str | None) -> str:
    return "".join(c for c in (text or "").casefold() if c.isalnum())


def artist_key_of(row: LibraryTrackRow) -> tuple[str, str]:
    """The artist a song belongs to: its MusicBrainz id when tagged, else its name. With the name to show."""
    name = row.album_artist or (row.artists[0] if row.artists else "")
    if row.album_artist_mbids:
        return row.album_artist_mbids[0], name
    if row.artist_mbids:
        return row.artist_mbids[0], (row.artists[0] if row.artists else name)
    return "name:" + loose(name), name


@dataclass(frozen=True)
class Because:
    """Why a song is suggested. The app turns it into a sentence."""

    # top, favorite, similar, related, tags, genre, rediscover, same_artist, seed, and for mixes:
    # similar_track, sounds_like, played_with, more_from, time_of_day, mood, on_repeat, top_genre
    kind: str
    artist: str | None = None
    tag: str | None = None
    months: int | None = None
    relation: str | None = None
    track: str | None = None
    mood: str | None = None
    daypart: str | None = None

    def json(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class Track:
    id: str
    name: str
    album_id: str | None
    album: str | None
    artist_key: str
    artist_name: str
    genres: list[str]
    recording_mbid: str | None = None
    duration_seconds: float | None = None


@dataclass
class Snapshot:
    tracks: dict[str, Track] = field(default_factory=dict)
    by_artist: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    artist_names: dict[str, str] = field(default_factory=dict)
    affinity: dict[str, float] = field(default_factory=dict)
    plays: Counter = field(default_factory=Counter)
    last_played: dict[str, datetime] = field(default_factory=dict)
    skips: Counter = field(default_factory=Counter)
    favorites: set[str] = field(default_factory=set)
    profiles: dict[str, ArtistProfile] = field(default_factory=dict)
    similar: dict[str, list[tuple[str, float]]] = field(default_factory=lambda: defaultdict(list))
    hidden: set[tuple[str, str]] = field(default_factory=set)
    # Plays heard through, oldest first: (track, when, where it was playing from).
    events: list[tuple[str, datetime, str | None]] = field(default_factory=list)
    # Plays ever, as Jellyfin counts them (every app) or as Jade sent them, whichever is higher.
    play_counts: Counter = field(default_factory=Counter)
    # ListenBrainz: listeners and tags per recording, and songs of the library heard together.
    facts: dict[str, RecordingFact] = field(default_factory=dict)
    similar_tracks: dict[str, list[tuple[str, float]]] = field(default_factory=lambda: defaultdict(list))
    # What analysed songs sound like: 23 numbers each (see `jade_server.sound`).
    sounds: dict[str, list[float]] = field(default_factory=dict)

    def is_hidden(self, track: Track) -> bool:
        return (
            ("track", track.id) in self.hidden
            or ("album", track.album_id or "") in self.hidden
            or ("artist", loose(track.artist_name)) in self.hidden
            or ("artist", track.artist_key) in self.hidden
        )

    def is_unwanted(self, track: Track) -> bool:
        """Hidden by the person, or skipped at least twice lately and never liked."""
        return self.is_hidden(track) or (self.skips[track.id] >= 2 and track.id not in self.favorites)


async def load_snapshot(session: AsyncSession, user_id: str, now: datetime) -> Snapshot:
    snap = Snapshot()
    for row in await session.scalars(select(LibraryTrackRow)):
        key, name = artist_key_of(row)
        snap.tracks[row.id] = Track(
            row.id,
            row.name,
            row.album_id,
            row.album,
            key,
            name,
            row.genres or [],
            row.recording_mbid.lower() if row.recording_mbid else None,
            row.duration_seconds,
        )
        snap.by_artist[key].append(row.id)
        snap.artist_names.setdefault(key, name)

    weight: dict[str, float] = defaultdict(float)
    for stat in await session.scalars(select(UserTrackStat).where(UserTrackStat.user_id == user_id)):
        if stat.play_count:
            weight[stat.track_id] += math.log1p(stat.play_count)
            snap.play_counts[stat.track_id] = stat.play_count
        if stat.is_favorite:
            snap.favorites.add(stat.track_id)
            weight[stat.track_id] += 2.0
        if stat.last_played_at:
            snap.last_played[stat.track_id] = stat.last_played_at

    skip_since = now - timedelta(days=SKIP_WINDOW_DAYS)
    plays = await session.scalars(select(Play).where(Play.user_id == user_id).order_by(Play.started_at))
    for play in plays:
        previous = snap.last_played.get(play.track_id)
        if previous is None or play.started_at > previous:
            snap.last_played[play.track_id] = play.started_at
        how = grade(play.seconds_played, play.duration_seconds, play.skipped)
        if how == "full":
            snap.plays[play.track_id] += 1
            snap.events.append((play.track_id, play.started_at, play.context))
            age = max((now - play.started_at).total_seconds() / 86400, 0)
            chosen = (play.context or "").split(":")[0] in CHOSEN_CONTEXTS
            weight[play.track_id] += 0.5 ** (age / HALF_LIFE_DAYS) * (WEIGHT_CHOSEN if chosen else 1.0)
        elif play.skipped and play.started_at >= skip_since:
            snap.skips[play.track_id] += BOUNCE_AS_SKIP if how == "bounce" else 1
    for track_id, count in snap.plays.items():
        snap.play_counts[track_id] = max(snap.play_counts[track_id], count)
    for track_id, skips in snap.skips.items():
        weight[track_id] -= 0.7 * min(skips, 3)
    snap.affinity = {t: w for t, w in weight.items() if t in snap.tracks}

    keys = {k for k in snap.by_artist if not k.startswith("name:")}
    if keys:
        for profile in await session.scalars(select(ArtistProfile).where(ArtistProfile.mbid.in_(keys))):
            snap.profiles[profile.mbid] = profile
        for sim in await session.scalars(select(SimilarArtist).where(SimilarArtist.artist_mbid.in_(keys))):
            snap.similar[sim.artist_mbid].append((sim.similar_mbid, sim.score))
    for item in await session.scalars(select(HiddenItem).where(HiddenItem.user_id == user_id)):
        snap.hidden.add((item.kind, item.key))

    for sound in await session.scalars(select(TrackSound).where(TrackSound.features.is_not(None))):
        if sound.track_id in snap.tracks:
            snap.sounds[sound.track_id] = sound.features

    by_recording: dict[str, list[str]] = defaultdict(list)
    for track in snap.tracks.values():
        if track.recording_mbid:
            by_recording[track.recording_mbid].append(track.id)
    if by_recording:
        for fact in await session.scalars(select(RecordingFact)):
            if fact.mbid in by_recording:
                snap.facts[fact.mbid] = fact
        for sim in await session.scalars(select(SimilarRecording)):
            for source in by_recording.get(sim.mbid, []):
                for target in by_recording.get(sim.similar_mbid, []):
                    snap.similar_tracks[source].append((target, sim.score))
    return snap


# ----- taste -----


def artist_affinity(snap: Snapshot) -> dict[str, float]:
    """Artists you like, from 0 to 1 (the favourite one is 1)."""
    totals: dict[str, float] = defaultdict(float)
    for track_id, value in snap.affinity.items():
        if value > 0:
            totals[snap.tracks[track_id].artist_key] += value
    if not totals:
        return {}
    top = max(totals.values())
    return {k: v / top for k, v in totals.items()}


def top_artists(snap: Snapshot, limit: int = TOP_ARTISTS) -> dict[str, float]:
    ranked = sorted(artist_affinity(snap).items(), key=lambda kv: -kv[1])[:limit]
    return dict(ranked)


def artist_tags(snap: Snapshot, key: str) -> set[str]:
    """Tags and genres of an artist: from MusicBrainz when known, else the genres in Jellyfin."""
    profile = snap.profiles.get(key)
    if profile and not profile.missing:
        named = sorted((profile.genres or []) + (profile.tags or []), key=lambda t: -t.get("count", 0))
        found = {t["name"].casefold() for t in named[:10] if t.get("name")}
        if found:
            return found
    return {g.casefold() for t in snap.by_artist.get(key, []) for g in snap.tracks[t].genres}


def neighbours(snap: Snapshot, seeds: dict[str, float]) -> dict[str, tuple[float, Because]]:
    """Library artists close to the seeds, with a score and the strongest reason. Seeds are left out."""
    scores: dict[str, float] = defaultdict(float)
    best: dict[str, tuple[float, Because]] = {}

    def add(candidate: str, value: float, because: Because) -> None:
        if candidate in seeds or candidate not in snap.by_artist or value <= 0:
            return
        scores[candidate] += value
        if candidate not in best or value > best[candidate][0]:
            best[candidate] = (value, because)

    seed_tags = {s: artist_tags(snap, s) for s in seeds}
    library_tags = {a: artist_tags(snap, a) for a in snap.by_artist}
    for seed, strength in seeds.items():
        name = snap.artist_names.get(seed)
        for other, score in snap.similar.get(seed, []):
            add(other, strength * WEIGHT_SIMILAR * score, Because("similar", artist=name))
        profile = snap.profiles.get(seed)
        for rel in (profile.relations if profile else None) or []:
            close = rel.get("type") in CLOSE_RELATIONS
            add(
                rel.get("id", ""),
                strength * (WEIGHT_RELATION_CLOSE if close else WEIGHT_RELATION),
                Because("related", artist=name, relation=rel.get("type")),
            )
        tags = seed_tags[seed]
        if not tags:
            continue
        for other, other_tags in library_tags.items():
            shared = tags & other_tags
            if not shared:
                continue
            jaccard = len(shared) / len(tags | other_tags)
            add(other, strength * WEIGHT_TAGS * jaccard, Because("tags", artist=name, tag=sorted(shared)[0]))
    # Links stored on the other side (e.g. the band lists the member) count too.
    for other, profile in snap.profiles.items():
        for rel in profile.relations or []:
            seed = rel.get("id", "")
            if seed in seeds:
                close = rel.get("type") in CLOSE_RELATIONS
                add(
                    other,
                    seeds[seed] * (WEIGHT_RELATION_CLOSE if close else WEIGHT_RELATION),
                    Because("related", artist=snap.artist_names.get(seed), relation=rel.get("type")),
                )
    return {k: (v, best[k][1]) for k, v in scores.items()}


# ----- picking -----


def weighted_pick(rng: random.Random, pool: list[tuple[str, float, Because]], count: int, per_artist: dict, snap):
    """Draws up to `count` songs from (track, weight, because), at most MAX_PER_ARTIST per artist."""
    chosen: list[tuple[str, Because]] = []
    items = [p for p in pool if p[1] > 0]
    # Efraimidis-Spirakis: one random key per item, highest keys win. Same seed, same mix.
    keyed = sorted(items, key=lambda p: -(rng.random() ** (1 / p[1])))
    for track_id, _, because in keyed:
        if len(chosen) >= count:
            break
        artist = snap.tracks[track_id].artist_key
        if per_artist[artist] >= MAX_PER_ARTIST:
            continue
        per_artist[artist] += 1
        chosen.append((track_id, because))
    return chosen


def spread(snap: Snapshot, picks: list[tuple[str, Because]]) -> list[tuple[str, Because]]:
    """Reorders so the same artist never plays twice in a row when it can be avoided."""
    left = list(picks)
    out: list[tuple[str, Because]] = []
    while left:
        last = snap.tracks[out[-1][0]].artist_key if out else None
        index = next((i for i, p in enumerate(left) if snap.tracks[p[0]].artist_key != last), 0)
        out.append(left.pop(index))
    return out


def for_you(snap: Snapshot, now: datetime, limit: int, rng: random.Random) -> list[tuple[str, Because]]:
    """A mix of songs you love that have rested a while, and songs of nearby artists you hardly know."""
    seeds = top_artists(snap)
    if not seeds:
        return []
    resting = now - timedelta(days=RESTING_DAYS)
    familiar: list[tuple[str, float, Because]] = []
    for track_id, value in snap.affinity.items():
        track = snap.tracks[track_id]
        if value <= 0 or snap.is_unwanted(track):
            continue
        if snap.last_played.get(track_id, datetime.min) > resting:
            continue
        because = Because("favorite") if track_id in snap.favorites else Because("top", artist=track.artist_name)
        familiar.append((track_id, value, because))

    discovery: list[tuple[str, float, Because]] = []
    for artist, (score, because) in neighbours(snap, seeds).items():
        for track_id in snap.by_artist[artist]:
            track = snap.tracks[track_id]
            if snap.plays[track_id] > 1 or snap.is_unwanted(track):
                continue
            discovery.append((track_id, score, because))
    if len(discovery) < limit:
        discovery += genre_pool(snap, seeds, {t for t, _, _ in discovery})

    per_artist: Counter = Counter()
    want_familiar = round(limit * FAMILIAR_SHARE)
    picks = weighted_pick(rng, familiar, want_familiar, per_artist, snap)
    taken = {t for t, _ in picks}
    picks += weighted_pick(rng, [p for p in discovery if p[0] not in taken], limit - len(picks), per_artist, snap)
    if len(picks) < limit:
        taken = {t for t, _ in picks}
        picks += weighted_pick(rng, [p for p in familiar if p[0] not in taken], limit - len(picks), per_artist, snap)
    rng.shuffle(picks)
    return spread(snap, picks)


def genre_pool(snap: Snapshot, seeds: dict[str, float], skip: set[str]) -> list[tuple[str, float, Because]]:
    """Songs never played whose Jellyfin genres match the genres you listen to most. For untagged libraries."""
    taste: Counter = Counter()
    for track_id, value in snap.affinity.items():
        if value > 0:
            for genre in snap.tracks[track_id].genres:
                taste[genre.casefold()] += value
    if not taste:
        return []
    top = max(taste.values())
    pool = []
    for track_id, track in snap.tracks.items():
        if track_id in skip or track_id in snap.affinity or track.artist_key in seeds or snap.is_unwanted(track):
            continue
        matches = [(taste[g.casefold()], g) for g in track.genres if g.casefold() in taste]
        if matches:
            value, genre = max(matches)
            pool.append((track_id, 0.3 * value / top, Because("genre", tag=genre)))
    return pool


def rediscover(snap: Snapshot, now: datetime, limit: int) -> list[tuple[str, Because]]:
    """Songs you loved (heart or many plays) that you haven't played for at least three months."""
    cutoff = now - timedelta(days=REDISCOVER_DAYS)
    found = []
    for track_id, value in snap.affinity.items():
        track = snap.tracks[track_id]
        last = snap.last_played.get(track_id)
        loved = track_id in snap.favorites or value >= 1.5
        if not loved or last is None or last > cutoff or snap.is_unwanted(track):
            continue
        months = max(int((now - last).days / 30), 3)
        found.append((value, track_id, Because("rediscover", artist=track.artist_name, months=months)))
    found.sort(key=lambda f: -f[0])
    per_artist: Counter = Counter()
    out = []
    for _, track_id, because in found:
        artist = snap.tracks[track_id].artist_key
        if per_artist[artist] >= 2:
            continue
        per_artist[artist] += 1
        out.append((track_id, because))
        if len(out) >= limit:
            break
    return spread(snap, out)


def radio(
    snap: Snapshot, seed_tracks: list[str], seed_artists: list[str], limit: int, rng: random.Random
) -> list[tuple[str, Because]]:
    """A radio from songs, an album or an artist: the seed artist, then the artists closest to it."""
    seeds: dict[str, float] = {a: 1.0 for a in seed_artists}
    for track_id in seed_tracks:
        if track_id in snap.tracks:
            seeds[snap.tracks[track_id].artist_key] = 1.0
    if not seeds:
        return []
    near = sorted(neighbours(snap, seeds).items(), key=lambda kv: -kv[1][0])[:15]
    likes = artist_affinity(snap)
    pool: list[tuple[str, float, Because]] = []
    for artist in seeds:
        for track_id in snap.by_artist.get(artist, []):
            if track_id in seed_tracks or snap.is_unwanted(snap.tracks[track_id]):
                continue
            pool.append((track_id, 1.0 + max(snap.affinity.get(track_id, 0), 0), Because("same_artist")))
    for artist, (score, because) in near:
        for track_id in snap.by_artist[artist]:
            if snap.is_unwanted(snap.tracks[track_id]):
                continue
            bonus = 0.5 * likes.get(artist, 0) + 0.3 * max(snap.affinity.get(track_id, 0), 0)
            pool.append((track_id, score * 2 + bonus, because))
    if len(near) < 3:
        pool += genre_pool(snap, seeds, {p[0] for p in pool} | set(seed_tracks))

    first = [(t, Because("seed")) for t in seed_tracks[:1] if t in snap.tracks]
    per_artist: Counter = Counter()
    # The seed artist may fill up to a third of the radio, the others three songs each.
    for artist in seeds:
        per_artist[artist] = MAX_PER_ARTIST - max(limit // 3, 1)
    picks = weighted_pick(rng, pool, limit - len(first), per_artist, snap)
    rng.shuffle(picks)
    return first + spread(snap, picks)


def track_json(snap: Snapshot, track_id: str, because: Because) -> dict[str, Any]:
    track = snap.tracks[track_id]
    return {
        "trackId": track_id,
        "name": track.name,
        "artist": track.artist_name,
        "albumId": track.album_id,
        "because": because.json(),
    }
