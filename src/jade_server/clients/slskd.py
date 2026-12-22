"""slskd REST API: the optional Soulseek source (searches and downloads)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx


class SlskdError(Exception):
    """slskd itself is unreachable or refuses to work: not the album's fault."""


class PeerUnavailable(Exception):
    """slskd works, but could not reach the user sharing the copy (offline, or refused the connection)."""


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

    async def enqueue(self, username: str, files: list[dict[str, Any]]) -> list[str]:
        """Asks the user for these files. Returns the files slskd could not queue.

        slskd answers 500 when it cannot reach the user ("User x appears to be offline"): that is the
        user's problem, so it is raised as PeerUnavailable, not SlskdError.
        """
        payload = [{"filename": f["filename"], "size": f["size"]} for f in files]
        try:
            response = await self.http.request(
                "POST", self.base_url + f"/transfers/downloads/{username}", headers=self.headers, json=payload
            )
        except httpx.TransportError as error:
            raise SlskdError(f"slskd unreachable: {error}") from error
        if response.status_code == 500:
            raise PeerUnavailable(response.text.strip().strip('"') or f"{username} is not reachable")
        if response.status_code >= 400:
            raise SlskdError(f"slskd POST /transfers/downloads: HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            return []
        failed = (data.get("failed") or data.get("Failed") or []) if isinstance(data, dict) else []
        return [f if isinstance(f, str) else str(f.get("filename", "")) for f in failed]

    async def server_state(self) -> dict[str, Any]:
        """{"isConnected", "isLoggedIn", ...}: whether slskd is on the Soulseek network."""
        return (await self._request("GET", "/server", timeout=5)).json()

    async def connect(self) -> None:
        """Asks slskd to join the Soulseek network with the account in its configuration."""
        await self._request("PUT", "/server", timeout=15)

    async def place_in_queue(self, username: str, transfer_id: str) -> int | None:
        """Asks the other user where this file is in their queue. None when they don't say."""
        try:
            data = (await self._request("GET", f"/transfers/downloads/{username}/{transfer_id}/position")).json()
        except (SlskdError, ValueError):
            return None
        if isinstance(data, int):
            return data
        if isinstance(data, dict) and isinstance(data.get("placeInQueue"), int):
            return data["placeInQueue"]
        return None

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
