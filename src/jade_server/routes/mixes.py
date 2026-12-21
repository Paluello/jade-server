"""Mixes: the playlists the server makes for each person. See `jade_server.mixes` for how."""

from __future__ import annotations

import random
import secrets
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from jade_server.deps import ServicesDep, SessionDep, UserDep, api_error
from jade_server.mixes import MOODS, Built, Engine, When, daypart_end, daypart_of, words
from jade_server.models import Mix
from jade_server.recommend import Because, load_snapshot, top_artists, track_json

router = APIRouter()

KEEP_DAYS = 30
MEMORY_DAYS = 14
CUSTOM_DAYS = 7
MAX_CUSTOM = 12
Lang = Literal["it", "en"]


def _when(services, tz: str | None, tz_offset: int | None) -> When:
    """The person's time zone: the name the app sends, or its offset in minutes, or the server's setting."""
    now = services.clock()
    if tz_offset is not None:
        return When(now, timezone(timedelta(minutes=tz_offset)))
    for name in (tz, services.settings.timezone):
        if name:
            try:
                return When(now, ZoneInfo(name))
            except (ZoneInfoNotFoundError, ValueError):
                continue
    return When(now, UTC)


def _json(mix: Mix, lang: str, featured: bool = False) -> dict[str, Any]:
    ids = [t["trackId"] for t in mix.tracks]
    return {
        "id": mix.id,
        "kind": mix.kind,
        **words(mix.kind, mix.params, mix.mood, lang),
        "mood": mix.mood,
        "status": mix.status,
        "featured": featured,
        "trackCount": len(ids),
        "coverTrackIds": _covers(mix),
        "updatedAt": mix.generated_at.isoformat() + "Z",
        "expiresAt": mix.expires_at.isoformat() + "Z",
    }


def _covers(mix: Mix) -> list[str]:
    """Up to four songs from different albums, for the cover. The app knows each song's album."""
    seen: set[str] = set()
    covers: list[str] = []
    for item in mix.tracks:
        album = item.get("albumId") or item["trackId"]
        if album not in seen:
            seen.add(album)
            covers.append(item["trackId"])
        if len(covers) == 4:
            break
    return covers


async def _engine(session, user_id: str, when: When) -> Engine:
    snap = await load_snapshot(session, user_id, when.now)
    engine = Engine(snap, when)
    # What was proposed in the last two weeks and not played since weighs less: no mix insists.
    since = when.now - timedelta(days=MEMORY_DAYS)
    rows = await session.scalars(select(Mix).where(Mix.user_id == user_id, Mix.generated_at >= since))
    for row in rows:
        for item in row.tracks:
            if snap.last_played.get(item["trackId"], datetime.min) < row.generated_at:
                engine.exposed[item["trackId"]] += 1
    return engine


def _store(
    session, user_id: str, mix_id: str, built: Built, engine: Engine, position: int, expires: datetime, version=0
):
    tracks = []
    for item in built.tracks:
        track = engine.snap.tracks[item["trackId"]]
        tracks.append({**item, "albumId": track.album_id})
    if built.picks:
        status = "ok"
    else:
        status = "learning" if not top_artists(engine.snap) else "empty"
    return session.merge(
        Mix(
            user_id=user_id,
            id=mix_id,
            kind=built.kind,
            params=built.params,
            mood=built.mood,
            status=status,
            tracks=tracks,
            position=position,
            version=version,
            generated_at=engine.when.now,
            expires_at=expires,
        )
    )


def _rng(user_id: str, mix_id: str, version: int = 0) -> random.Random:
    return random.Random(f"{user_id}:{mix_id}:{version}")


def _ids(when: When) -> dict[str, str]:
    local = when.local()
    return {
        "today": f"today-{when.day}-{daypart_of(local)}",
        "daily": f"on-repeat-{when.day}",
        "weekly": f"weekly-{when.week}",
        "rediscover": f"rediscover-{(local - timedelta(hours=5)).toordinal() // 5}",
    }


async def _fill(session, user_id: str, when: When) -> None:
    """Makes the mixes that are due: the one for this part of the day, the daily ones, the weekly ones.
    Mixes of the same day lean away from each other's songs."""
    ids = _ids(when)
    have = set(await session.scalars(select(Mix.id).where(Mix.user_id == user_id, Mix.id.in_(ids.values()))))
    if have >= set(ids.values()):
        return
    engine = await _engine(session, user_id, when)
    used: dict[str, float] = {}

    def note(built: Built) -> None:
        for track_id, _ in built.picks:
            used[track_id] = 0.3

    live = await session.scalars(select(Mix).where(Mix.user_id == user_id, Mix.expires_at > when.now))
    for row in live:
        for item in row.tracks:
            used[item["trackId"]] = 0.3

    if ids["today"] not in have:
        built = engine.today(_rng(user_id, ids["today"]), penalties=used)
        await _store(session, user_id, ids["today"], built, engine, 0, when.utc(daypart_end(when.local())))
        note(built)
    if ids["daily"] not in have:
        repeat = engine.on_repeat()
        await _store(session, user_id, ids["daily"], repeat, engine, 30, when.next_day())
        for n, family in enumerate(engine.taste_families()):
            mix_id = f"taste-{family}-{when.day}"
            built = engine.taste(family, _rng(user_id, mix_id), penalties=used)
            await _store(session, user_id, mix_id, built, engine, 10 + n, when.next_day())
            note(built)
    if ids["weekly"] not in have:
        built = engine.weekly(_rng(user_id, ids["weekly"]), penalties=used)
        await _store(session, user_id, ids["weekly"], built, engine, 20, when.next_week())
        for n, family in enumerate(engine.taste_families(most=3)):
            mix_id = f"genre-top-{family}-{when.week}"
            await _store(session, user_id, mix_id, engine.genre_top(family), engine, 50 + n, when.next_week())
    if ids["rediscover"] not in have:
        repeat = await session.get(Mix, (user_id, ids["daily"]))
        skip = {t["trackId"] for t in repeat.tracks} if repeat else set()
        period_end = when.utc(
            datetime.fromordinal(((when.local() - timedelta(hours=5)).toordinal() // 5 + 1) * 5) + timedelta(hours=5)
        )
        await _store(session, user_id, ids["rediscover"], engine.rediscover(skip), engine, 40, period_end)
    await session.execute(delete(Mix).where(Mix.expires_at < when.now - timedelta(days=KEEP_DAYS)))
    await session.commit()


@router.get("/mixes")
async def list_mixes(
    session: SessionDep,
    user: UserDep,
    services: ServicesDep,
    lang: Lang = "it",
    tz: str | None = Query(default=None, max_length=64),
    tz_offset: int | None = Query(default=None, alias="tzOffset", ge=-840, le=840),
) -> dict:
    """The mixes of the moment, in the order the Home should show them: the first is the mix for this
    part of the day. A mix keeps the same songs until `expiresAt`."""
    when = _when(services, tz, tz_offset)
    await _fill(session, user.id, when)
    rows = list(
        await session.scalars(
            select(Mix).where(Mix.user_id == user.id, Mix.expires_at > when.now).order_by(Mix.position, Mix.id)
        )
    )
    today = _ids(when)["today"]
    # Custom mixes come last, newest first.
    rows.sort(key=lambda m: (m.position, -m.generated_at.timestamp() if m.kind == "custom" else 0, m.id))
    shown = [m for m in rows if m.status == "ok" or m.id == today]
    return {"generatedAt": when.now.isoformat() + "Z", "mixes": [_json(m, lang, featured=m.id == today) for m in shown]}


@router.get("/mixes/options")
async def mix_options(session: SessionDep, user: UserDep, services: ServicesDep, lang: Lang = "it") -> dict:
    """What "Crea un mix" can offer this person: the moods, and the genres they actually have."""
    from jade_server.mixes import FAMILY_NAMES, MOOD_NAMES

    i = 0 if lang == "it" else 1
    engine = await _engine(session, user.id, _when(services, None, None))
    sizes: dict[str, int] = {}
    for track_id in engine.snap.tracks:
        family = engine.feels.of(track_id).family
        if family:
            sizes[family] = sizes.get(family, 0) + 1
    share = engine.family_share()
    genres = sorted((f for f, n in sizes.items() if n >= 12), key=lambda f: (-share.get(f, 0), -sizes[f]))
    return {
        "moods": [{"key": m, "name": MOOD_NAMES[m][i]} for m in MOODS],
        "genres": [{"key": f, "name": FAMILY_NAMES[f][i], "trackCount": sizes[f]} for f in genres],
        "minutes": [30, 60, 120],
    }


async def _detail(session, mix: Mix, user_id: str, when: When, lang: str) -> dict:
    snap = await load_snapshot(session, user_id, when.now)
    tracks = [
        track_json(snap, item["trackId"], Because(**item["because"]))
        for item in mix.tracks
        if item["trackId"] in snap.tracks
    ]
    return {**_json(mix, lang, featured=mix.kind == "today"), "tracks": tracks}


@router.get("/mixes/{mix_id}")
async def get_mix(mix_id: str, session: SessionDep, user: UserDep, services: ServicesDep, lang: Lang = "it") -> dict:
    """A mix with its songs, each with why it is there. Songs no longer in the library are left out."""
    mix = await session.get(Mix, (user.id, mix_id))
    if mix is None:
        raise api_error(404, "not_found", "This mix does not exist any more")
    return await _detail(session, mix, user.id, _when(services, None, None), lang)


@router.post("/mixes/{mix_id}/refresh")
async def refresh_mix(
    mix_id: str,
    session: SessionDep,
    user: UserDep,
    services: ServicesDep,
    lang: Lang = "it",
    tz: str | None = Query(default=None, max_length=64),
    tz_offset: int | None = Query(default=None, alias="tzOffset", ge=-840, le=840),
) -> dict:
    """ "Altri brani": the same mix made again with other songs. On repeat, Rediscover and the charts
    are what they are, and stay the same."""
    mix = await session.get(Mix, (user.id, mix_id))
    if mix is None:
        raise api_error(404, "not_found", "This mix does not exist any more")
    when = _when(services, tz, tz_offset)
    if mix.kind in ("today", "taste", "weekly", "custom"):
        engine = await _engine(session, user.id, when)
        version = mix.version + 1
        rng = _rng(user.id, mix.id, version)
        avoid = {item["trackId"]: 0.05 for item in mix.tracks}
        if mix.kind == "today":
            built = engine.today(rng, penalties=avoid)
        elif mix.kind == "taste":
            built = engine.taste(mix.params.get("family", ""), rng, penalties=avoid)
        elif mix.kind == "weekly":
            built = engine.weekly(rng, penalties=avoid)
        else:
            engine.exposed.update(avoid.keys())
            built = engine.custom(mix.mood, mix.params.get("seed"), mix.params.get("minutes") or 60, rng)
        if built.picks:
            mix = await _store(session, user.id, mix.id, built, engine, mix.position, mix.expires_at, version)
            await session.commit()
    return await _detail(session, mix, user.id, when, lang)


class SeedIn(BaseModel):
    kind: Literal["genre", "artist", "top"] = "top"
    value: str = Field(default="", max_length=200)


class MixIn(BaseModel):
    mood: Literal["chill", "energy", "focus", "melancholy", "party"] | None = None
    seed: SeedIn | None = None
    minutes: int = Field(default=60, ge=15, le=480)


@router.post("/mixes")
async def create_mix(body: MixIn, session: SessionDep, user: UserDep, services: ServicesDep, lang: Lang = "it") -> dict:
    """ "Crea un mix dal tuo umore": a mood, where to start from (a genre, an artist, your most played)
    and how long. It stays in the list for a week."""
    when = _when(services, None, None)
    engine = await _engine(session, user.id, when)
    mix_id = f"custom-{secrets.token_hex(5)}"
    seed = body.seed.model_dump() if body.seed else None
    built = engine.custom(body.mood, seed, body.minutes, _rng(user.id, mix_id))
    if not built.picks:
        if not top_artists(engine.snap) and (seed or {}).get("kind", "top") == "top":
            raise api_error(409, "learning", "There aren't enough plays yet to make this mix")
        raise api_error(404, "nothing_found", "No songs in the library fit this request")
    mix = await _store(session, user.id, mix_id, built, engine, 60, when.now + timedelta(days=CUSTOM_DAYS))
    old = list(
        await session.scalars(
            select(Mix)
            .where(Mix.user_id == user.id, Mix.kind == "custom", Mix.expires_at > when.now)
            .order_by(Mix.generated_at.desc())
        )
    )
    for extra in old[MAX_CUSTOM:]:
        extra.expires_at = when.now
    await session.commit()
    return await _detail(session, mix, user.id, when, lang)


@router.delete("/mixes/{mix_id}")
async def delete_mix(mix_id: str, session: SessionDep, user: UserDep, services: ServicesDep) -> dict:
    """Removes a mix you made from the list."""
    mix = await session.get(Mix, (user.id, mix_id))
    if mix is None or mix.kind != "custom":
        raise api_error(404, "not_found", "Only mixes you made can be removed")
    mix.expires_at = services.clock()
    await session.commit()
    return {"deleted": True}
