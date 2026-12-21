"""Mixes: playlists made for one person, each with a name, a reason to exist and an order.

Where `recommend` answers "which songs might you like", this module turns the answer into things you
can open: the mix for this time of day, one mix per side of your taste, a weekly mix of songs you own
and hardly know, what you have on repeat, your most played songs of a genre, and mixes made on request
from a mood.

Every mix goes through the same steps:
1. Candidates: songs you know (with how much you like them) and songs you don't (with why they may fit).
2. Balance: a share of known and new songs set by the kind of mix, a cap per artist, no genre taking
   over a mix meant to cover everything, and less weight for songs proposed lately and never played.
3. Order: it opens with a song you love, then intensity rises and falls gently instead of jumping.

Moods come from tags and genres for now (five keys: chill, energy, focus, melancholy, party). They are
a ranking, not a label: a mix leans towards a mood, it doesn't swear by it.
"""

from __future__ import annotations

import math
import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from functools import lru_cache
from typing import Any

import numpy as np

from jade_server.recommend import (
    Because,
    Snapshot,
    Track,
    artist_affinity,
    artist_tags,
    genre_pool,
    neighbours,
    rediscover,
    spread,
    top_artists,
)
from jade_server.sound import CENTROID, FEATURES, LOUDNESS, LOUDNESS_STD, TEMPO, ZCR

MOODS = ("chill", "energy", "focus", "melancholy", "party")
DAYPARTS = ("morning", "afternoon", "evening", "night")
# Used until there are enough plays at that time of day to know better.
DAYPART_MOOD = {"morning": "focus", "afternoon": "energy", "evening": "chill", "night": "chill"}
MIN_SLOT_PLAYS = 15

# Genre families, most specific first: a tag belongs to the first family with a word it contains.
FAMILIES: dict[str, tuple[str, ...]] = {
    "songwriter": ("cantautor", "singer-songwriter", "singer songwriter", "chanson", "canzone d'autore"),
    "hiphop": ("hip hop", "hip-hop", "rap", "trap", "grime", "drill"),
    "metal": ("metal", "grindcore", "hardcore punk", "djent"),
    "punk": ("punk", "emo", "ska"),
    "electronic": (
        "electro", "techno", "house", "trance", "edm", "drum and bass", "dubstep", "synth", "idm",
        "downtempo", "trip hop", "trip-hop", "dance", "disco", "eurodance", "garage", "breakbeat",
    ),
    "ambient": ("ambient", "new age", "drone", "post-rock", "post rock", "minimal"),
    "jazz": ("jazz", "bossa", "swing", "bebop", "fusion"),
    "classical": ("classical", "classica", "baroque", "opera", "orchestra", "symphon", "piano"),
    "soundtrack": ("soundtrack", "score", "colonna sonora", "ost", "video game"),
    "soul": ("soul", "r&b", "rnb", "funk", "motown", "gospel"),
    "reggae": ("reggae", "dub", "dancehall"),
    "latin": ("latin", "salsa", "reggaeton", "bachata", "tango", "flamenco", "mpb", "samba"),
    "blues": ("blues",),
    "country": ("country", "americana", "bluegrass"),
    "folk": ("folk", "world", "celtic", "traditional", "acoustic"),
    "indie": ("indie", "alternative", "shoegaze", "dream pop", "lo-fi", "lofi", "new wave", "post-punk"),
    "rock": ("rock", "grunge", "prog", "psychedelic", "britpop"),
    "pop": ("pop", "schlager", "italo"),
}  # fmt: skip

# What a family usually sounds like, when a song has no mood word among its tags.
FAMILY_MOODS: dict[str, dict[str, float]] = {
    "songwriter": {"melancholy": 0.5, "chill": 0.5, "focus": 0.2},
    "hiphop": {"energy": 0.6, "party": 0.5},
    "metal": {"energy": 1.0},
    "punk": {"energy": 0.9, "party": 0.3},
    "electronic": {"party": 0.7, "energy": 0.6, "focus": 0.3},
    "ambient": {"focus": 0.9, "chill": 0.8},
    "jazz": {"chill": 0.7, "focus": 0.6},
    "classical": {"focus": 0.9, "chill": 0.5, "melancholy": 0.2},
    "soundtrack": {"focus": 0.8, "chill": 0.3},
    "soul": {"chill": 0.5, "party": 0.5},
    "reggae": {"chill": 0.7, "party": 0.4},
    "latin": {"party": 0.8, "energy": 0.5},
    "blues": {"melancholy": 0.6, "chill": 0.4},
    "country": {"chill": 0.5, "melancholy": 0.3},
    "folk": {"chill": 0.7, "melancholy": 0.4, "focus": 0.3},
    "indie": {"chill": 0.4, "melancholy": 0.4, "energy": 0.3},
    "rock": {"energy": 0.7, "party": 0.2},
    "pop": {"party": 0.5, "energy": 0.4, "chill": 0.2},
}

# Words in tags that say something about mood, whatever the genre.
MOOD_WORDS: dict[str, dict[str, float]] = {
    "chill": {"chill": 1.0}, "relax": {"chill": 1.0}, "calm": {"chill": 1.0, "focus": 0.4},
    "mellow": {"chill": 1.0}, "soft": {"chill": 0.8}, "easy listening": {"chill": 0.9},
    "lounge": {"chill": 0.9}, "smooth": {"chill": 0.8}, "acoustic": {"chill": 0.6, "melancholy": 0.2},
    "downtempo": {"chill": 0.9, "focus": 0.5}, "lo-fi": {"chill": 0.8, "focus": 0.7},
    "lofi": {"chill": 0.8, "focus": 0.7}, "dream": {"chill": 0.7, "melancholy": 0.3},
    "ballad": {"melancholy": 0.7, "chill": 0.5}, "sad": {"melancholy": 1.0},
    "melanchol": {"melancholy": 1.0}, "malincon": {"melancholy": 1.0}, "dark": {"melancholy": 0.7},
    "gothic": {"melancholy": 0.7}, "slowcore": {"melancholy": 0.9, "chill": 0.4},
    "bittersweet": {"melancholy": 0.8}, "nostalg": {"melancholy": 0.6}, "heartbreak": {"melancholy": 0.9},
    "instrumental": {"focus": 0.9}, "ambient": {"focus": 0.9, "chill": 0.8}, "minimal": {"focus": 0.8},
    "study": {"focus": 1.0}, "piano": {"focus": 0.7, "chill": 0.5}, "post-rock": {"focus": 0.7},
    "modern classical": {"focus": 0.9}, "atmospheric": {"focus": 0.6, "chill": 0.5},
    "energetic": {"energy": 1.0}, "energy": {"energy": 1.0}, "hard": {"energy": 0.8},
    "heavy": {"energy": 0.9}, "aggressive": {"energy": 1.0}, "fast": {"energy": 0.8},
    "workout": {"energy": 1.0}, "anthem": {"energy": 0.7, "party": 0.4}, "upbeat": {"energy": 0.7, "party": 0.6},
    "party": {"party": 1.0}, "dance": {"party": 0.9, "energy": 0.5}, "club": {"party": 1.0},
    "disco": {"party": 1.0}, "funk": {"party": 0.8}, "happy": {"party": 0.7, "energy": 0.4},
    "summer": {"party": 0.7}, "fun": {"party": 0.7}, "groov": {"party": 0.7, "chill": 0.2},
}  # fmt: skip


@dataclass
class Feel:
    """What a song is like: its genre family and moods from tags, and its intensity from the sound
    when the file has been analysed."""

    family: str | None
    moods: dict[str, float]
    known: bool  # False when nothing at all is known: the song fits every mood a little.
    # From 0 (the quietest songs of the library) to 1 (the most intense), when analysed.
    energy: float | None = None

    def fit(self, mood: str | None) -> float:
        if mood is None:
            return 0.5
        return self.moods.get(mood, 0.0) if self.known else 0.3

    @property
    def intensity(self) -> float:
        if self.energy is not None:
            return 2 * self.energy - 1
        m = self.moods
        return m.get("energy", 0) + 0.6 * m.get("party", 0) - m.get("chill", 0) - 0.5 * m.get("melancholy", 0)


class Sounds:
    """The analysed songs as one table of numbers, to rank them and to find the ones that sound alike."""

    def __init__(self, sounds: dict[str, list[float]]) -> None:
        self.ids = list(sounds)
        self.index = {track_id: i for i, track_id in enumerate(self.ids)}
        raw = np.asarray([sounds[t] for t in self.ids], dtype=np.float32).reshape(len(self.ids), FEATURES)
        if self.ids:
            # Each number is measured against the library: 0 is the usual value, 1 a clearly high one.
            spread = raw.std(axis=0)
            self.matrix = np.clip((raw - raw.mean(axis=0)) / np.where(spread > 0, spread, 1), -3, 3)
            m = self.matrix
            # Loud, bright, noisy and fast: what makes a song feel intense.
            self.energy = self._rank(
                0.45 * m[:, LOUDNESS] + 0.25 * m[:, CENTROID] + 0.15 * m[:, ZCR] + 0.15 * m[:, TEMPO]
            )
            self.tempo = self._rank(raw[:, TEMPO])
            # A song that keeps the same level throughout is easier to work to.
            self.steady = 1 - self._rank(raw[:, LOUDNESS_STD])
        else:
            self.matrix = raw

    @staticmethod
    def _rank(values: np.ndarray) -> np.ndarray:
        """Each value's place in the library, from 0 (lowest) to 1 (highest)."""
        order = values.argsort().argsort().astype(np.float32)
        return order / max(len(values) - 1, 1)

    def nearest(self, track_id: str, count: int = 30) -> list[tuple[str, float]]:
        """The songs that sound most like this one, as (track, closeness from 1 down to 0)."""
        i = self.index.get(track_id)
        if i is None or len(self.ids) < 2:
            return []
        distance = np.linalg.norm(self.matrix - self.matrix[i], axis=1)
        distance[i] = np.inf
        count = min(count, len(self.ids) - 1)
        nearest = np.argpartition(distance, count - 1)[:count]
        # How far "far" is depends on the library: a song at the median distance scores 0.
        usual = float(np.median(distance[np.isfinite(distance)])) or 1.0
        found = [(self.ids[j], max(0.0, 1 - float(distance[j]) / usual)) for j in nearest]
        return sorted((f for f in found if f[1] > 0), key=lambda f: -f[1])


@lru_cache(maxsize=20000)
def family_of_tag(tag: str) -> str | None:
    for family, words in FAMILIES.items():
        if any(word in tag for word in words):
            return family
    return None


@lru_cache(maxsize=20000)
def moods_of_tag(tag: str) -> tuple[tuple[str, float], ...]:
    """The moods a tag speaks of, one entry per mood word it contains."""
    return tuple((mood, value) for word, values in MOOD_WORDS.items() if word in tag for mood, value in values.items())


class Feels:
    """Family and moods of each song, worked out once per request."""

    def __init__(self, snap: Snapshot) -> None:
        self.snap = snap
        self._cache: dict[str, Feel] = {}
        self._artist_tags: dict[str, set[str]] = {}
        self.sounds = Sounds(snap.sounds)

    def tags(self, track: Track) -> dict[str, float]:
        """Tags from 0 to 1: the recording's own (ListenBrainz), then the artist's, then Jellyfin's genres."""
        found: dict[str, float] = {}
        fact = self.snap.facts.get(track.recording_mbid or "")
        if fact and fact.tags:
            top = max((t.get("count", 1) for t in fact.tags), default=1) or 1
            for tag in fact.tags:
                if tag.get("name"):
                    found[tag["name"]] = max(tag.get("count", 1) / top, 0.2)
        if track.artist_key not in self._artist_tags:
            self._artist_tags[track.artist_key] = artist_tags(self.snap, track.artist_key)
        for tag in self._artist_tags[track.artist_key]:
            found.setdefault(tag, 0.5)
        for genre in track.genres:
            found.setdefault(genre.casefold(), 0.6)
        return found

    def of(self, track_id: str) -> Feel:
        if track_id in self._cache:
            return self._cache[track_id]
        tags = self.tags(self.snap.tracks[track_id])
        families: dict[str, float] = defaultdict(float)
        moods: dict[str, float] = defaultdict(float)
        worded = 0.0
        for tag, weight in tags.items():
            family = family_of_tag(tag)
            if family:
                families[family] += weight
            spoken = moods_of_tag(tag)
            if spoken:
                worded += weight
            for mood, value in spoken:
                moods[mood] += weight * value
        family = max(families, key=lambda f: families[f]) if families else None
        if worded:
            top = max(moods.values())
            moods = defaultdict(float, {m: v / top for m, v in moods.items()})
        if family:
            # Mood words, when there are any, count for more than what the genre usually sounds like.
            share = 0.35 if worded else 1.0
            for mood, value in FAMILY_MOODS[family].items():
                moods[mood] = min(1.0, moods[mood] * (1 - share if worded else 1) + value * share)
        feel = Feel(family, dict(moods), known=bool(family or worded))
        i = self.sounds.index.get(track_id)
        if i is not None:
            self._hear(feel, float(self.sounds.energy[i]), float(self.sounds.tempo[i]), float(self.sounds.steady[i]))
        self._cache[track_id] = feel
        return feel

    @staticmethod
    def _hear(feel: Feel, energy: float, tempo: float, steady: float) -> None:
        """Corrects the moods with what the song sounds like. Sound says how intense a song is, not
        whether it is happy or sad: melancholy still comes from tags, and is only toned down for loud songs."""
        tags = feel.moods if feel.known else {}
        calm = 1 - energy
        feel.moods = {
            "energy": 0.4 * tags.get("energy", energy) + 0.6 * energy,
            "chill": 0.4 * tags.get("chill", calm) + 0.6 * calm,
            "focus": 0.6 * tags.get("focus", 0.5 * calm) + 0.4 * calm * (0.5 + 0.5 * steady),
            "party": 0.7 * tags.get("party", 0.6 * energy * tempo) + 0.3 * energy * (0.5 + 0.5 * tempo),
            "melancholy": tags.get("melancholy", 0.0) * (1 - 0.5 * energy),
        }
        feel.energy = energy
        feel.known = True


# ----- time -----


def daypart_of(local: datetime) -> str:
    hour = local.hour
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 18:
        return "afternoon"
    if 18 <= hour < 23:
        return "evening"
    return "night"


def daypart_end(local: datetime) -> datetime:
    """When the current part of the day ends, in the same local time."""
    day = local.replace(minute=0, second=0, microsecond=0)
    for hour in (5, 11, 18, 23):
        if local.hour < hour:
            return day.replace(hour=hour)
    return (day + timedelta(days=1)).replace(hour=5)


@dataclass
class When:
    """Now, for one person: the server's clock (UTC, naive) and their time zone."""

    now: datetime
    zone: tzinfo

    def local(self, moment: datetime | None = None) -> datetime:
        from datetime import UTC

        return (moment or self.now).replace(tzinfo=UTC).astimezone(self.zone).replace(tzinfo=None)

    def utc(self, local: datetime) -> datetime:
        return self.now + (local - self.local())

    @property
    def day(self) -> str:
        """The local day, which starts at 5 in the morning: a late night belongs to the day before."""
        return (self.local() - timedelta(hours=5)).date().isoformat()

    @property
    def week(self) -> str:
        local = self.local()
        return (local - timedelta(days=local.weekday())).date().isoformat()

    def next_day(self) -> datetime:
        local = self.local() - timedelta(hours=5)
        return self.utc(local.replace(hour=5, minute=0, second=0, microsecond=0) + timedelta(days=1))

    def next_week(self) -> datetime:
        local = self.local()
        monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        return self.utc(monday + timedelta(days=7))


# ----- candidates -----

Pool = dict[str, tuple[float, Because]]


@dataclass
class Engine:
    snap: Snapshot
    when: When
    # Songs proposed in recent mixes and not played since: {track: times}.
    exposed: Counter = field(default_factory=Counter)

    def __post_init__(self) -> None:
        self.feels = Feels(self.snap)
        self.artist_likes = artist_affinity(self.snap)
        self._discovery: Pool | None = None
        self._best_known: dict[str, int] = {}
        self._together: dict[str, Counter] | None = None
        self._family_share: dict[str, float] | None = None

    # -- what you know --

    def known(self) -> Pool:
        pool: Pool = {}
        for track_id, value in self.snap.affinity.items():
            track = self.snap.tracks[track_id]
            if value <= 0 or self.snap.is_unwanted(track):
                continue
            because = (
                Because("favorite") if track_id in self.snap.favorites else Because("top", artist=track.artist_name)
            )
            pool[track_id] = (value, because)
        return pool

    def is_new(self, track_id: str) -> bool:
        return self.snap.play_counts[track_id] <= 1 and track_id not in self.snap.favorites

    def popularity(self, track: Track) -> float:
        """From 0 to 1 within the artist: 1 is the artist's most listened song among those in the library."""
        fact = self.snap.facts.get(track.recording_mbid or "")
        if not fact or not fact.user_count:
            return 0.0
        if track.artist_key not in self._best_known:
            self._best_known[track.artist_key] = max(
                (
                    self.snap.facts[t.recording_mbid].user_count
                    for t in (self.snap.tracks[i] for i in self.snap.by_artist[track.artist_key])
                    if t.recording_mbid in self.snap.facts
                ),
                default=0,
            )
        best = self._best_known[track.artist_key]
        return math.log1p(fact.user_count) / math.log1p(best) if best else 0.0

    # -- what you don't --

    def discovery(self) -> Pool:
        """Songs you own and hardly know, each with the strongest reason it may fit: it is heard together
        with a song you love, it is by an artist close to yours, or it is one you never played by an
        artist you love. Among an artist's songs, the better known come first."""
        if self._discovery is not None:
            return self._discovery
        snap = self.snap
        pool: Pool = {}

        def add(track_id: str, value: float, because: Because) -> None:
            if value <= 0 or not self.is_new(track_id) or snap.is_unwanted(snap.tracks[track_id]):
                return
            value *= 0.7 + 0.6 * self.popularity(snap.tracks[track_id])
            if track_id not in pool or value > pool[track_id][0]:
                pool[track_id] = (value, because)

        loved = sorted(((v, t) for t, v in snap.affinity.items() if v > 0), reverse=True)[:200]
        top = loved[0][0] if loved else 1.0
        for value, source in loved:
            origin = snap.tracks[source]
            for target, score in snap.similar_tracks.get(source, []):
                add(
                    target,
                    1.6 * score * value / top,
                    Because("similar_track", artist=origin.artist_name, track=origin.name),
                )
        # Songs that sound like the ones you love most.
        for value, source in loved[:60]:
            origin = snap.tracks[source]
            for target, closeness in self.feels.sounds.nearest(source, 12):
                if snap.tracks[target].artist_key != origin.artist_key:
                    because = Because("sounds_like", artist=origin.artist_name, track=origin.name)
                    add(target, 1.2 * closeness * value / top, because)
        # Songs you played right after, or right before, the ones you love.
        together = self.played_together()
        for value, source in loved:
            origin = snap.tracks[source]
            for target, times in together.get(source, {}).items():
                if times >= 2:
                    because = Because("played_with", artist=origin.artist_name, track=origin.name)
                    add(target, min(times, 5) / 5 * 1.4 * value / top, because)
        seeds = top_artists(snap)
        for artist, (score, because) in neighbours(snap, seeds).items():
            for track_id in snap.by_artist[artist]:
                add(track_id, score, because)
        for artist, strength in seeds.items():
            for track_id in snap.by_artist[artist]:
                add(track_id, 0.8 * strength, Because("more_from", artist=snap.artist_names.get(artist)))
        if len(pool) < 40:
            for track_id, value, because in genre_pool(snap, seeds, set(pool)):
                add(track_id, value, because)
        self._discovery = pool
        return pool

    def played_together(self) -> dict[str, Counter]:
        """Your own listening sessions: how many times two songs were played within three songs of each
        other, with less than half an hour between one and the next. It never leaves the server."""
        if self._together is None:
            together: dict[str, Counter] = defaultdict(Counter)
            session: list[tuple[str, datetime]] = []
            for track_id, started, _ in self.snap.events:
                if track_id not in self.snap.tracks:
                    continue
                if session and started - session[-1][1] > timedelta(minutes=30):
                    session = []
                for other, _ in session[-3:]:
                    if other != track_id:
                        together[other][track_id] += 1
                        together[track_id][other] += 1
                session.append((track_id, started))
            self._together = together
        return self._together

    def family_share(self) -> dict[str, float]:
        """How your listening splits across genre families, from 0 to 1."""
        if self._family_share is None:
            totals: dict[str, float] = defaultdict(float)
            for track_id, value in self.snap.affinity.items():
                family = self.feels.of(track_id).family
                if value > 0 and family:
                    totals[family] += value
            whole = sum(totals.values())
            self._family_share = {f: v / whole for f, v in totals.items()} if whole else {}
        return self._family_share

    # -- balance --

    def weigh(self, pool: Pool, penalties: dict[str, float] | None = None) -> list[tuple[str, float, Because]]:
        out = []
        for track_id, (value, because) in pool.items():
            value *= 0.6 ** min(self.exposed[track_id], 3)
            if penalties:
                value *= penalties.get(track_id, 1.0)
            if value > 0:
                out.append((track_id, value, because))
        return out

    def pick(
        self,
        known: Pool,
        new: Pool,
        limit: int,
        new_share: float,
        rng: random.Random,
        *,
        per_artist: int = 2,
        calibrate: bool = False,
        penalties: dict[str, float] | None = None,
    ) -> list[tuple[str, Because]]:
        """Draws `limit` songs, about `new_share` of them new. With `calibrate`, no family gets much
        more room than it has in your listening."""
        artists: Counter = Counter()
        families: Counter = Counter()
        caps: dict[str, int] = {}
        # With few artists to draw from (a small library, a mix of one genre), each gets more room.
        around = len({self.snap.tracks[t].artist_key for t in (*known, *new)})
        per_artist = max(per_artist, math.ceil(limit * 1.5 / around)) if around else per_artist
        if calibrate:
            share = self.family_share()
            caps = {f: math.ceil(limit * (s * 1.5 + 0.1)) for f, s in share.items()}
        chosen: list[tuple[str, Because]] = []
        taken: set[str] = set()

        def draw(pool: Pool, count: int) -> None:
            items = [p for p in self.weigh(pool, penalties) if p[0] not in taken]
            # Efraimidis-Spirakis: one random key per song, highest keys win. Same seed, same mix.
            for track_id, _, because in sorted(items, key=lambda p: -(rng.random() ** (1 / p[1]))):
                if count <= 0:
                    return
                track = self.snap.tracks[track_id]
                family = self.feels.of(track_id).family
                if artists[track.artist_key] >= per_artist:
                    continue
                if caps and family and families[family] >= caps.get(family, math.ceil(limit * 0.1)):
                    continue
                artists[track.artist_key] += 1
                families[family or ""] += 1
                taken.add(track_id)
                chosen.append((track_id, because))
                count -= 1

        want_new = min(round(limit * new_share), len(new))
        draw(known, limit - want_new)
        draw(new, limit - len(chosen))
        draw(known, limit - len(chosen))
        if len(chosen) < limit and caps:
            caps.clear()
            draw(new, limit - len(chosen))
            draw(known, limit - len(chosen))
        return chosen

    # -- order --

    def order(self, picks: list[tuple[str, Because]]) -> list[tuple[str, Because]]:
        """Opens with the song you love most, then intensity climbs for two thirds of the mix and comes
        down, with the same artist kept apart."""
        if len(picks) < 3:
            return picks
        opener = max(picks, key=lambda p: self.snap.affinity.get(p[0], 0))
        rest = sorted((p for p in picks if p is not opener), key=lambda p: self.feels.of(p[0]).intensity)
        # Every third song goes to the way down, so the peak sits at about two thirds.
        down = rest[::3]
        up = [p for i, p in enumerate(rest) if i % 3]
        return self.apart(spread(self.snap, [opener, *up, *reversed(down)]))

    def apart(self, picks: list[tuple[str, Because]]) -> list[tuple[str, Because]]:
        """Spreading leaves an artist's last songs together at the end when there were many: each is
        moved to the nearest earlier place between two other artists."""
        artist = lambda p: self.snap.tracks[p[0]].artist_key  # noqa: E731
        out = list(picks)
        i = len(out) - 1
        while i > 1:
            moved = False
            if artist(out[i]) == artist(out[i - 1]):
                for j in range(i - 2, 0, -1):
                    if artist(out[j]) != artist(out[i]) and artist(out[j - 1]) != artist(out[i]):
                        out.insert(j, out.pop(i))
                        moved = True
                        break
            # After a move another song sits at this place: look at it again.
            if not moved:
                i -= 1
        return out

    # ----- the mixes -----

    def today(self, rng: random.Random, limit: int = 30, penalties: dict[str, float] | None = None) -> Built:
        """What you usually play at this time of day, leaning towards the mood of those plays."""
        local = self.when.local()
        part = daypart_of(local)
        weekend = local.weekday() >= 5
        slot: dict[str, float] = defaultdict(float)
        plays = 0
        for track_id, started, _ in self.snap.events:
            if track_id not in self.snap.tracks:
                continue
            then = self.when.local(started)
            if daypart_of(then) != part:
                continue
            age = max((self.when.now - started).total_seconds() / 86400, 0)
            slot[track_id] += 0.5 ** (age / 90) * (1.5 if (then.weekday() >= 5) == weekend else 1.0)
            plays += 1
        learned = plays >= MIN_SLOT_PLAYS
        mood = DAYPART_MOOD[part]
        slot_artists: dict[str, float] = defaultdict(float)
        if learned:
            profile: dict[str, float] = defaultdict(float)
            for track_id, value in slot.items():
                slot_artists[self.snap.tracks[track_id].artist_key] += value
                for name, score in self.feels.of(track_id).moods.items():
                    profile[name] += value * score
            if profile:
                mood = max(MOODS, key=lambda m: profile[m])
            top = max(slot_artists.values())
            slot_artists = defaultdict(float, {a: v / top for a, v in slot_artists.items()})

        def lean(track_id: str) -> float:
            return 0.4 + self.feels.of(track_id).fit(mood)

        known: Pool = {}
        for track_id, (value, because) in self.known().items():
            here = slot.get(track_id, 0.0)
            if self.snap.last_played.get(track_id, datetime.min) > self.when.now - timedelta(days=2):
                continue
            if learned and here > 0:
                because = Because("time_of_day", daypart=part, artist=self.snap.tracks[track_id].artist_name)
            elif self.feels.of(track_id).fit(mood) >= 0.6 and self.feels.of(track_id).known:
                because = Because("mood", mood=mood, artist=self.snap.tracks[track_id].artist_name)
            known[track_id] = ((value + 1.5 * here) * lean(track_id), because)
        new: Pool = {
            t: (v * lean(t) * (1 + slot_artists.get(self.snap.tracks[t].artist_key, 0.0)), b)
            for t, (v, b) in self.discovery().items()
        }
        picks = self.pick(known, new, limit, 0.3, rng, penalties=penalties)
        params = {"daypart": part, "weekend": weekend, "learned": learned, "artists": self.anchors(picks)}
        return Built("today", self.order(picks), mood, params)

    def taste(
        self, family: str, rng: random.Random, limit: int = 40, penalties: dict[str, float] | None = None
    ) -> Built:
        """One side of your taste: the songs of a genre family you love, with some you don't know yet."""
        inside = lambda t: self.feels.of(t).family == family  # noqa: E731
        recent = self.when.now - timedelta(days=3)
        known = {
            t: p for t, p in self.known().items() if inside(t) and self.snap.last_played.get(t, datetime.min) <= recent
        }
        new = {t: p for t, p in self.discovery().items() if inside(t)}
        picks = self.pick(known, new, limit, 0.35, rng, per_artist=3, penalties=penalties)
        moods: dict[str, float] = defaultdict(float)
        for track_id, _ in picks:
            for name, score in self.feels.of(track_id).moods.items():
                moods[name] += score
        mood = max(MOODS, key=lambda m: moods[m]) if moods else None
        return Built("taste", self.order(picks), mood, {"family": family, "artists": self.anchors(picks)})

    def taste_families(self, most: int = 6) -> list[str]:
        """The families worth a mix of their own: at least 8% of your listening and 12 songs to draw from."""
        sizes: Counter = Counter()
        for track_id in self.snap.tracks:
            family = self.feels.of(track_id).family
            if family:
                sizes[family] += 1
        ranked = sorted(self.family_share().items(), key=lambda kv: -kv[1])
        return [f for f, share in ranked if share >= 0.08 and sizes[f] >= 12][:most]

    def weekly(self, rng: random.Random, limit: int = 30, penalties: dict[str, float] | None = None) -> Built:
        """Mostly songs you own and never really played, close to what you like, across all your genres."""
        picks = self.pick(self.known(), self.discovery(), limit, 0.85, rng, calibrate=True, penalties=penalties)
        new = sum(1 for t, _ in picks if self.is_new(t))
        if new < min(8, limit // 3):
            return Built("weekly", [], None, {})
        return Built("weekly", self.order(picks), None, {"artists": self.anchors(picks), "new": new})

    def on_repeat(self, limit: int = 30) -> Built:
        """What you played most in the last 30 days."""
        since = self.when.now - timedelta(days=30)
        counts: Counter = Counter(t for t, started, _ in self.snap.events if started >= since and t in self.snap.tracks)
        ranked = [(t, n) for t, n in counts.most_common() if n >= 2 and not self.snap.is_hidden(self.snap.tracks[t])][
            :limit
        ]
        if len(ranked) < 5:
            return Built("on-repeat", [], None, {})
        picks = [(t, Because("on_repeat", artist=self.snap.tracks[t].artist_name)) for t, _ in ranked]
        return Built("on-repeat", spread(self.snap, picks), None, {"artists": self.anchors(picks)})

    def rediscover(self, skip: set[str], limit: int = 30) -> Built:
        picks = [p for p in rediscover(self.snap, self.when.now, limit + len(skip)) if p[0] not in skip][:limit]
        if len(picks) < 5:
            return Built("rediscover", [], None, {})
        return Built("rediscover", picks, None, {"artists": self.anchors(picks)})

    def genre_top(self, family: str, limit: int = 25) -> Built:
        """Your most played songs of a genre family, most played first."""
        ranked = sorted(
            (
                (self.snap.play_counts[t], self.snap.affinity.get(t, 0), t)
                for t in self.snap.tracks
                if self.snap.play_counts[t] >= 2
                and self.feels.of(t).family == family
                and not self.snap.is_hidden(self.snap.tracks[t])
            ),
            reverse=True,
        )[:limit]
        if len(ranked) < 8:
            return Built("genre-top", [], None, {"family": family})
        picks = [(t, Because("top_genre", tag=family)) for _, _, t in ranked]
        return Built("genre-top", picks, None, {"family": family, "artists": self.anchors(picks)})

    def custom(self, mood: str | None, seed: dict[str, str] | None, minutes: int, rng: random.Random) -> Built:
        """A mix made on request: a mood, where to start from (a genre, an artist, your most played) and
        how long it should last."""
        seed = seed or {"kind": "top"}
        kind, value = seed.get("kind", "top"), (seed.get("value") or "").strip().casefold()
        if kind == "genre":
            family = value if value in FAMILIES else family_of_tag(value)
            if family:
                inside = lambda t: self.feels.of(t).family == family  # noqa: E731
            else:
                inside = lambda t: any(value in tag for tag in self.feels.tags(self.snap.tracks[t]))  # noqa: E731
        elif kind == "artist":
            from jade_server.recommend import loose

            wanted = loose(value)
            keys = {k for k, name in self.snap.artist_names.items() if loose(name) == wanted}
            near = neighbours(self.snap, dict.fromkeys(keys, 1.0)) if keys else {}
            inside = lambda t: self.snap.tracks[t].artist_key in keys or self.snap.tracks[t].artist_key in near  # noqa: E731
        else:
            inside = lambda t: True  # noqa: E731

        def lean(track_id: str) -> float:
            """How well a song fits the mood asked for. Songs known to be far from it are left out:
            a shorter mix is better than a calm one with metal in it."""
            if not mood:
                return 1.0
            fit = self.feels.of(track_id).fit(mood)
            return (0.15 + fit) ** 2 if fit >= 0.25 else 0.0

        def why(track_id: str, because: Because) -> Because:
            if mood and self.feels.of(track_id).known and self.feels.of(track_id).fit(mood) >= 0.6:
                return Because("mood", mood=mood, artist=self.snap.tracks[track_id].artist_name)
            return because

        known = {t: (v * lean(t), why(t, b)) for t, (v, b) in self.known().items() if inside(t)}
        new: Pool = {t: (v * lean(t), why(t, b)) for t, (v, b) in self.discovery().items() if inside(t)}
        if kind != "top":
            # Anything of that genre or artist may come in, known or not: you asked for it.
            for track_id, track in self.snap.tracks.items():
                if track_id not in known and track_id not in new and inside(track_id):
                    if not self.snap.is_unwanted(track):
                        new[track_id] = (0.3 * lean(track_id), why(track_id, Because("seed")))
        limit = max(5, min(150, round(minutes * 60 / 215)))
        picks = self.pick(known, new, limit, 0.0 if kind == "top" else 0.4, rng)
        picks = self.order(picks)
        # Trim to the length asked for, by the songs' real durations.
        total, kept = 0.0, []
        for pick in picks:
            if total >= minutes * 60 and len(kept) >= 5:
                break
            kept.append(pick)
            total += self.snap.tracks[pick[0]].duration_seconds or 215
        params = {"seed": {"kind": kind, "value": seed.get("value") or ""}, "minutes": minutes}
        params["artists"] = self.anchors(kept)
        return Built("custom", kept, mood, params)

    def anchors(self, picks: list[tuple[str, Because]], count: int = 3) -> list[str]:
        """The artists that say best what is inside: the ones you like most among those in the mix."""
        names: dict[str, float] = {}
        for track_id, _ in picks:
            track = self.snap.tracks[track_id]
            names[track.artist_name] = self.artist_likes.get(track.artist_key, 0.0)
        return [n for n, _ in sorted(names.items(), key=lambda kv: -kv[1]) if n][:count]


@dataclass
class Built:
    kind: str
    picks: list[tuple[str, Because]]
    mood: str | None
    params: dict[str, Any]

    @property
    def tracks(self) -> list[dict[str, Any]]:
        return [{"trackId": track_id, "because": because.json()} for track_id, because in self.picks]


# ----- words -----

FAMILY_NAMES = {
    "songwriter": ("Cantautori", "Singer-songwriters"), "hiphop": ("Hip hop", "Hip hop"),
    "metal": ("Metal", "Metal"), "punk": ("Punk", "Punk"), "electronic": ("Elettronica", "Electronic"),
    "ambient": ("Ambient", "Ambient"), "jazz": ("Jazz", "Jazz"), "classical": ("Classica", "Classical"),
    "soundtrack": ("Colonne sonore", "Soundtracks"), "soul": ("Soul e funk", "Soul & funk"),
    "reggae": ("Reggae", "Reggae"), "latin": ("Latina", "Latin"), "blues": ("Blues", "Blues"),
    "country": ("Country", "Country"), "folk": ("Folk", "Folk"), "indie": ("Indie", "Indie"),
    "rock": ("Rock", "Rock"), "pop": ("Pop", "Pop"),
}  # fmt: skip
MOOD_NAMES = {
    "chill": ("Calmo", "Chill"), "energy": ("Energia", "Energy"), "focus": ("Concentrazione", "Focus"),
    "melancholy": ("Malinconia", "Melancholy"), "party": ("Festa", "Party"),
}  # fmt: skip
MOOD_LINES = {
    "chill": ("Per rallentare", "To slow down"), "energy": ("Per darsi una spinta", "To get going"),
    "focus": ("Per restare concentrati", "To stay focused"), "melancholy": ("Per i pensieri", "For the quiet thoughts"),
    "party": ("Per muoversi", "To move"),
}  # fmt: skip
DAYPART_TITLES = {
    "morning": ("Mix del mattino", "Morning mix"), "afternoon": ("Mix del pomeriggio", "Afternoon mix"),
    "evening": ("Mix della sera", "Evening mix"), "night": ("Mix della notte", "Night mix"),
}  # fmt: skip
DAYPART_WORDS = {
    "morning": ("la mattina", "in the morning"), "afternoon": ("il pomeriggio", "in the afternoon"),
    "evening": ("la sera", "in the evening"), "night": ("la notte", "at night"),
}  # fmt: skip


def _names(artists: list[str], lang: int) -> str:
    if not artists:
        return ""
    if len(artists) == 1:
        return artists[0]
    return ", ".join(artists[:-1]) + (" e " if lang == 0 else " and ") + artists[-1]


def words(kind: str, params: dict[str, Any], mood: str | None, lang: str) -> dict[str, str]:
    """Title, subtitle (the artists inside) and a one-line description, in Italian or English."""
    i = 0 if lang == "it" else 1
    artists = _names(params.get("artists") or [], i)
    family = FAMILY_NAMES.get(params.get("family", ""), (params.get("family", ""),) * 2)[i]
    feel = MOOD_NAMES[mood][i] if mood in MOOD_NAMES else ""
    line = MOOD_LINES[mood][i] if mood in MOOD_LINES else ""
    if kind == "today":
        part = params.get("daypart", "evening")
        title = DAYPART_TITLES[part][i]
        if params.get("learned"):
            what = ("da quello che ascolti " if i == 0 else "from what you play ") + DAYPART_WORDS[part][i]
        else:
            what = "dai tuoi preferiti" if i == 0 else "from your favourites"
        description = f"{line}, {what}" if line else what.capitalize()
    elif kind == "taste":
        title = f"Mix {family}"
        description = (
            f"Il lato {family.lower()} dei tuoi ascolti, con qualcosa che non conosci ancora",
            f"The {family.lower()} side of your listening, with a few songs you don't know yet",
        )[i]
    elif kind == "weekly":
        title = ("Mix della settimana", "Weekly mix")[i]
        description = (
            "Brani che hai in libreria e non hai quasi mai ascoltato, scelti sui tuoi gusti. Nuovo ogni lunedì",
            "Songs you own and hardly ever played, picked on your taste. New every Monday",
        )[i]
    elif kind == "on-repeat":
        title = ("In ripetizione", "On repeat")[i]
        description = (
            "I brani che hai ascoltato di più negli ultimi 30 giorni",
            "What you played most in the last 30 days",
        )[i]
    elif kind == "rediscover":
        title = ("Riscopri", "Rediscover")[i]
        description = ("Brani che amavi e non senti da mesi", "Songs you loved and haven't played for months")[i]
    elif kind == "genre-top":
        title = (f"I tuoi più ascoltati: {family}", f"Your most played: {family}")[i]
        description = ("La tua classifica personale, dal più ascoltato", "Your own chart, most played first")[i]
    else:
        seed = params.get("seed") or {}
        value = (seed.get("value") or "").strip()
        if seed.get("kind") == "genre" and value:
            value = FAMILY_NAMES.get(value.casefold(), (value, value))[i]
        title = " · ".join(p for p in (feel, value) if p) or ("Il tuo mix", "Your mix")[i]
        minutes = params.get("minutes")
        length = f"{minutes} min" if minutes else ""
        made = ("Creato da te", "Made by you")[i]
        description = ", ".join(p for p in (line or made, length) if p)
    return {"title": title, "subtitle": artists, "description": description}
