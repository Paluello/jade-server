"""Similar artists from ListenBrainz: artists people listen to in the same sessions.

Only an artist's MusicBrainz id is sent, never anything about who is listening. At most one call per
second, as ListenBrainz asks.
"""

from __future__ import annotations

from typing import Any

import httpx

from jade_server.clients.musicbrainz import USER_AGENT, RateLimiter


class SimilarUnavailable(Exception):
    def __init__(self, message: str, passing: bool = False) -> None:
        super().__init__(message)
        # True for troubles that go away by themselves: a dropped connection, a busy server.
        self.passing = passing


# Seconds waited before the second and third try of a call.
RETRY_PAUSES = (5.0, 30.0)
PASSING = {429, 500, 502, 503, 504}


def _walk(value: Any):
    """Yields every object in the answer that names a similar artist, however it is nested."""
    if isinstance(value, dict):
        if value.get("similar_artist_mbid"):
            yield value
        else:
            for child in value.values():
                yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def similar_from_radio(seed: str, data: Any) -> list[dict[str, Any]]:
    """Similar artists in the order ListenBrainz gives them (most similar first), the seed left out.
    The score goes from 1 (first) down towards 0."""
    seen: dict[str, str] = {}
    for item in _walk(data):
        mbid = str(item["similar_artist_mbid"]).lower()
        if mbid != seed.lower() and mbid not in seen:
            seen[mbid] = item.get("similar_artist_name") or ""
    total = len(seen)
    return [
        {"id": mbid, "name": name, "score": round(1 - i / max(total, 1), 4)}
        for i, (mbid, name) in enumerate(seen.items())
    ]


# The session-based similarity that ListenBrainz shows on its artist pages.
LABS_ALGORITHM = "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"


def similar_from_labs(seed: str, data: Any) -> list[dict[str, Any]]:
    """Labs answer: [{"artist_mbid", "name", "score"}], most similar first. Scores become 1 for the
    first and smaller for the rest, like the radio answer."""
    if not isinstance(data, list):
        return []
    items = [
        item
        for item in data
        if isinstance(item, dict) and item.get("artist_mbid") and str(item["artist_mbid"]).lower() != seed.lower()
    ]
    top = max((float(item.get("score") or 0) for item in items), default=0.0)
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, item in enumerate(items):
        mbid = str(item["artist_mbid"]).lower()
        if mbid in seen:
            continue
        seen.add(mbid)
        raw = float(item.get("score") or 0)
        score = raw / top if top > 0 else 1 - i / len(items)
        result.append({"id": mbid, "name": item.get("name") or "", "score": round(score, 4)})
    return result


class ListenBrainzClient:
    def __init__(
        self,
        base_url: str = "https://api.listenbrainz.org",
        http: httpx.AsyncClient | None = None,
        limiter: RateLimiter | None = None,
        labs_url: str | None = "https://labs.api.listenbrainz.org",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.labs_url = labs_url.rstrip("/") if labs_url else None
        self.http = http or httpx.AsyncClient(timeout=20)
        self.limiter = limiter or RateLimiter()

    async def similar_artists(self, artist_mbid: str, limit: int = 25) -> list[dict[str, Any]]:
        """Up to `limit` artists similar to this one, as [{"id", "name", "score"}]. Asks the labs
        similarity first (a ranked list with scores); if it fails or has nothing, the artist radio."""
        if self.labs_url:
            try:
                labs = await self._labs(artist_mbid)
            except SimilarUnavailable:
                labs = []
            if labs:
                return labs[:limit]
        return await self._radio(artist_mbid, limit)

    async def _labs(self, artist_mbid: str) -> list[dict[str, Any]]:
        await self.limiter.wait()
        try:
            response = await self.http.get(
                f"{self.labs_url}/similar-artists/json",
                params={"artist_mbids": artist_mbid, "algorithm": LABS_ALGORITHM},
                headers={"User-Agent": USER_AGENT},
            )
        except httpx.TransportError as error:
            raise SimilarUnavailable(str(error) or type(error).__name__) from error
        if response.status_code >= 400:
            raise SimilarUnavailable(f"HTTP {response.status_code}")
        try:
            return similar_from_labs(artist_mbid, response.json())
        except ValueError as error:
            raise SimilarUnavailable("not JSON") from error

    async def _radio(self, artist_mbid: str, limit: int) -> list[dict[str, Any]]:
        await self.limiter.wait()
        try:
            response = await self.http.get(
                f"{self.base_url}/1/lb-radio/artist/{artist_mbid}",
                params={
                    "mode": "easy",
                    "max_similar_artists": str(limit),
                    "max_recordings_per_artist": "1",
                    "pop_begin": "0",
                    "pop_end": "100",
                },
                headers={"User-Agent": USER_AGENT},
            )
        except httpx.TransportError as error:
            raise SimilarUnavailable(str(error) or type(error).__name__) from error
        if response.status_code in (400, 404):
            return []
        if response.status_code >= 400:
            raise SimilarUnavailable(f"HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as error:
            raise SimilarUnavailable("not JSON") from error
        return similar_from_radio(artist_mbid, data)[:limit]

    # ----- recordings: popularity, tags, similar recordings -----

    async def _json(self, method: str, url: str, **kwargs: Any) -> Any:
        """One call, tried again after a pause when the connection drops or the server is busy: over an
        hour of calls, one hiccup must not end the whole run."""
        for wait in (*RETRY_PAUSES, None):
            try:
                return await self._json_once(method, url, **kwargs)
            except SimilarUnavailable as error:
                if wait is None or not error.passing:
                    raise
                await self.limiter.sleep(wait)
        raise AssertionError("unreachable")

    async def _json_once(self, method: str, url: str, **kwargs: Any) -> Any:
        await self.limiter.wait()
        try:
            response = await self.http.request(method, url, headers={"User-Agent": USER_AGENT}, **kwargs)
        except httpx.TransportError as error:
            raise SimilarUnavailable(str(error) or type(error).__name__, passing=True) from error
        if response.status_code >= 400:
            raise SimilarUnavailable(f"HTTP {response.status_code}", passing=response.status_code in PASSING)
        try:
            return response.json()
        except ValueError as error:
            raise SimilarUnavailable("not JSON") from error

    async def recording_popularity(self, mbids: list[str]) -> dict[str, tuple[int, int]]:
        """Listens and listeners on ListenBrainz for each recording: {mbid: (listens, people)}."""
        data = await self._json("POST", f"{self.base_url}/1/popularity/recording", json={"recording_mbids": mbids})
        return popularity_from(data)

    async def recording_tags(self, mbids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Tags of each recording, its own first and then its artist's: {mbid: [{"name", "count"}]}."""
        data = await self._json(
            "POST", f"{self.base_url}/1/metadata/recording/", json={"recording_mbids": mbids, "inc": "tag"}
        )
        return tags_from(data)

    async def similar_recordings(self, mbid: str, algorithm: str) -> list[dict[str, Any]]:
        """Recordings heard in the same sessions as this one, as [{"id", "score"}] with scores from 1 down."""
        if not self.labs_url:
            return []
        data = await self._json(
            "GET",
            f"{self.labs_url}/similar-recordings/json",
            params={"recording_mbids": mbid, "algorithm": algorithm},
        )
        return similar_recordings_from(mbid, data)

    async def search_recordings(self, title: str, artist: str) -> list[dict[str, Any]]:
        """Recordings matching a title and an artist, best first: [{"id", "title", "artist", "album"}]."""
        if not self.labs_url:
            return []
        data = await self._json(
            "GET", f"{self.labs_url}/recording-search/json", params={"query": f"{title} {artist}".strip()}
        )
        return [
            {
                "id": str(item["recording_mbid"]).lower(),
                "title": str(item.get("recording_name") or ""),
                "artist": str(item.get("artist_credit_name") or ""),
                "album": str(item.get("release_name") or ""),
            }
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict) and item.get("recording_mbid")
        ]


def popularity_from(data: Any) -> dict[str, tuple[int, int]]:
    found: dict[str, tuple[int, int]] = {}
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict) and item.get("recording_mbid"):
            found[str(item["recording_mbid"]).lower()] = (
                int(item.get("total_listen_count") or 0),
                int(item.get("total_user_count") or 0),
            )
    return found


def tags_from(data: Any) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for mbid, entry in (data if isinstance(data, dict) else {}).items():
        groups = entry.get("tag") if isinstance(entry, dict) else None
        if not isinstance(groups, dict):
            continue
        tags: dict[str, int] = {}
        # The recording's own tags count in full; the artist's fill in when a song has few.
        for level, weight in (("recording", 1.0), ("release_group", 0.7), ("artist", 0.5)):
            for tag in groups.get(level) or []:
                name = str(tag.get("tag") or "").strip().casefold() if isinstance(tag, dict) else ""
                if name:
                    tags[name] = max(tags.get(name, 0), round(max(int(tag.get("count") or 1), 1) * weight * 10))
        ranked = sorted(tags.items(), key=lambda kv: (-kv[1], kv[0]))[:15]
        found[str(mbid).lower()] = [{"name": name, "count": count} for name, count in ranked]
    return found


def _walk_recordings(value: Any):
    if isinstance(value, dict):
        if value.get("recording_mbid") and "score" in value:
            yield value
        else:
            for child in value.values():
                yield from _walk_recordings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_recordings(child)


def similar_recordings_from(seed: str, data: Any) -> list[dict[str, Any]]:
    """The labs answer changes shape between versions: every object with a recording id and a score counts."""
    best: dict[str, float] = {}
    for item in _walk_recordings(data):
        mbid = str(item["recording_mbid"]).lower()
        try:
            score = float(item.get("score") or 0)
        except (TypeError, ValueError):
            continue
        if mbid != seed.lower() and score > best.get(mbid, 0):
            best[mbid] = score
    top = max(best.values(), default=0.0)
    ranked = sorted(best.items(), key=lambda kv: -kv[1])
    return [{"id": mbid, "score": round(score / top, 4)} for mbid, score in ranked] if top > 0 else []
