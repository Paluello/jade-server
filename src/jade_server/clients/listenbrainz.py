"""Similar artists from ListenBrainz: artists people listen to in the same sessions.

Only an artist's MusicBrainz id is sent, never anything about who is listening. At most one call per
second, as ListenBrainz asks.
"""

from __future__ import annotations

from typing import Any

import httpx

from jade_server.clients.musicbrainz import USER_AGENT, RateLimiter


class SimilarUnavailable(Exception):
    pass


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
