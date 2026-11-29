"""slskd REST API: the optional Soulseek source (searches and downloads)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx


class SlskdError(Exception):
    pass


class SlskdClient:
    def __init__(self, base_url: str, api_key: str = "", http: httpx.AsyncClient | None = None) -> None:
        self.base_url = base_url.rstrip("/") + "/api/v0"
        self.http = http or httpx.AsyncClient(timeout=30)
        self.headers = {"X-API-Key": api_key} if api_key else {}

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = await self.http.request(method, self.base_url + path, headers=self.headers, **kwargs)
        except httpx.TransportError as error:
            raise SlskdError(f"slskd unreachable: {error}") from error
        if response.status_code >= 400:
            raise SlskdError(f"slskd {method} {path}: HTTP {response.status_code}")
        return response

    async def ping(self) -> bool:
        try:
            await self._request("GET", "/application", timeout=3)
        except SlskdError:
            return False
        return True

    async def start_search(self, text: str) -> str:
        search_id = str(uuid.uuid4())
        response = await self._request("POST", "/searches", json={"id": search_id, "searchText": text})
        return response.json().get("id", search_id)

    async def search_state(self, search_id: str) -> dict[str, Any]:
        """{"isComplete": bool, "responseCount": int, ...}"""
        return (await self._request("GET", f"/searches/{search_id}")).json()

    async def search_responses(self, search_id: str) -> list[dict[str, Any]]:
        return (await self._request("GET", f"/searches/{search_id}/responses")).json()

    async def delete_search(self, search_id: str) -> None:
        try:
            await self._request("DELETE", f"/searches/{search_id}")
        except SlskdError:
            pass

    async def enqueue(self, username: str, files: list[dict[str, Any]]) -> None:
        payload = [{"filename": f["filename"], "size": f["size"]} for f in files]
        await self._request("POST", f"/transfers/downloads/{username}", json=payload)

    async def downloads(self, username: str) -> list[dict[str, Any]]:
        """Every transfer from this user, flattened: [{"id", "filename", "state", "percentComplete", ...}]."""
        try:
            data = (await self._request("GET", f"/transfers/downloads/{username}")).json()
        except SlskdError as error:
            if "HTTP 404" in str(error):
                return []
            raise
        files: list[dict[str, Any]] = []
        for directory in data.get("directories", []):
            files.extend(directory.get("files", []))
        return files

    async def cancel(self, username: str, transfer_id: str) -> None:
        try:
            await self._request("DELETE", f"/transfers/downloads/{username}/{transfer_id}", params={"remove": "true"})
        except SlskdError:
            pass
