import re
import urllib.parse
from typing import Any, Protocol

import httpx

from app.core.errors import PermanentError, TransientError

API_VERSION = "2022-11-28"
_NEXT_LINK = re.compile(r'<([^>]+)>;\s*rel="next"')


class GitHubAuth(Protocol):
    """Supplies the Authorization header. A GitHub App implementation (installation token
    minted from a JWT and refreshed on expiry) can replace TokenAuth without touching callers."""

    async def headers(self) -> dict[str, str]: ...


class TokenAuth:
    """Static token, e.g. a fine-grained personal access token."""

    def __init__(self, token: str):
        self._token = token

    async def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}


class GitHubClient:
    """Thin async GitHub REST client. Maps HTTP failures to Transient/Permanent errors.
    Error messages never include headers or bodies, so credentials cannot leak into logs."""

    def __init__(self, api_url: str, auth: GitHubAuth, *, transport: httpx.AsyncBaseTransport | None = None,
                 timeout: float = 30.0):
        self._auth = auth
        self._http = httpx.AsyncClient(
            base_url=api_url.rstrip("/"),
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION,
                     "User-Agent": "sentinel-review"},
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(self, method: str, path: str, *, accept: str | None = None, **kw: Any) -> httpx.Response:
        headers = {**(await self._auth.headers()), **({"Accept": accept} if accept else {})}
        try:
            resp = await self._http.request(method, path, headers=headers, **kw)
        except httpx.TransportError as e:
            raise TransientError(f"github transport error: {type(e).__name__}") from e
        if resp.status_code == 429 or resp.status_code >= 500 or self._rate_limited(resp):
            raise TransientError(f"github {resp.status_code} (rate limited or unavailable)")
        return resp

    @staticmethod
    def _rate_limited(resp: httpx.Response) -> bool:
        """Primary (remaining=0) and secondary (retry-after) limits both arrive as 403."""
        return resp.status_code == 403 and (
            resp.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in resp.headers)

    @staticmethod
    def fail(resp: httpx.Response) -> PermanentError:
        return PermanentError(f"github {resp.status_code} for {resp.request.method} {resp.request.url.path}")

    async def get_json(self, path: str, **params: Any) -> Any:
        resp = await self.request("GET", path, params=params or None)
        if resp.status_code != 200:
            raise self.fail(resp)
        return resp.json()

    async def get_paginated(self, path: str, *, max_pages: int = 30, **params: Any) -> list[Any]:
        items: list[Any] = []
        url: str | None = path
        query: dict[str, Any] | None = {**params, "per_page": 100}
        for _ in range(max_pages):
            resp = await self.request("GET", url, params=query)
            if resp.status_code != 200:
                raise self.fail(resp)
            items += resp.json()
            m = _NEXT_LINK.search(resp.headers.get("link", ""))
            if not m:
                break
            url, query = m.group(1), None  # next URL already carries its query string
        return items

    async def get_raw_file(self, repo: str, path: str, ref: str) -> str | None:
        enc = urllib.parse.quote(path, safe="/")
        resp = await self.request("GET", f"/repos/{repo}/contents/{enc}", params={"ref": ref},
                                  accept="application/vnd.github.raw+json")
        if resp.status_code in (404, 422):
            return None
        if resp.status_code == 403:  # "too_large" (>1MB) or blocked content
            return None
        if resp.status_code != 200:
            raise self.fail(resp)
        try:
            return resp.content.decode("utf-8")
        except UnicodeDecodeError:
            return None  # binary

    async def post_json(self, path: str, body: dict[str, Any]) -> httpx.Response:
        return await self.request("POST", path, json=body)
