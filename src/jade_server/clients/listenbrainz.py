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


class ListenBrainzClient:
    def __init__(
        self,
        base_url: str = "https://api.listenbrainz.org",
        http: httpx.AsyncClient | None = None,
        limiter: RateLimiter | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = http or httpx.AsyncClient(timeout=20)
        self.limiter = limiter or RateLimiter()

    async def similar_artists(self, artist_mbid: str, limit: int = 25) -> list[dict[str, Any]]:
        """Up to `limit` artists similar to this one, as [{"id", "name", "score"}]."""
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
