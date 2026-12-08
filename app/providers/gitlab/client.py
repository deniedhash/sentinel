import urllib.parse
from typing import Any

import httpx

from app.core.errors import PermanentError, TransientError


class GitLabClient:
    """Thin async GitLab REST v4 client. Maps HTTP failures to Transient/Permanent errors."""

    def __init__(self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 30.0):
        self._http = httpx.AsyncClient(
            base_url=f"{base_url.rstrip('/')}/api/v4",
            headers={"PRIVATE-TOKEN": token},
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            resp = await self._http.request(method, path, **kw)
        except httpx.TransportError as e:
            raise TransientError(f"gitlab transport error: {type(e).__name__}") from e
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"gitlab {resp.status_code}")
        return resp

    @staticmethod
    def _fail(resp: httpx.Response) -> PermanentError:
        return PermanentError(f"gitlab {resp.status_code} for {resp.request.method} {resp.request.url.path}")

    async def get_json(self, path: str, **params: Any) -> Any:
        resp = await self._request("GET", path, params=params or None)
        if resp.status_code != 200:
            raise self._fail(resp)
        return resp.json()

    async def get_paginated(self, path: str, *, max_pages: int = 20, **params: Any) -> list[Any]:
        items: list[Any] = []
        page = 1
        while page and page <= max_pages:
            resp = await self._request("GET", path, params={**params, "per_page": 100, "page": page})
            if resp.status_code != 200:
                raise self._fail(resp)
            items += resp.json()
            nxt = resp.headers.get("x-next-page", "")
            page = int(nxt) if nxt.isdigit() else 0
        return items

    async def get_raw_file(self, project_id: str, path: str, ref: str) -> str | None:
        enc = urllib.parse.quote(path, safe="")
        resp = await self._request("GET", f"/projects/{project_id}/repository/files/{enc}/raw", params={"ref": ref})
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise self._fail(resp)
        try:
            return resp.content.decode("utf-8")
        except UnicodeDecodeError:
            return None  # binary

    async def post_json(self, path: str, data: dict[str, Any]) -> httpx.Response:
        return await self._request("POST", path, data=data)
