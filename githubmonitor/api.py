"""Small GitHub REST client. Async, no blocking HTTP."""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

API = "https://api.github.com"
USER_AGENT = "Red-GitHubMonitor/1.0 (+https://github.com/Shadcodez/Red-cog-testing)"


class GitHubError(Exception):
    def __init__(self, status: int, message: str, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


async def _request(
    session: aiohttp.ClientSession,
    url: str,
    *,
    token: Optional[str] = None,
    etag: Optional[str] = None,
    params: Optional[Dict[str, str]] = None,
) -> Tuple[int, Optional[str], Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = "Bearer {}".format(token)
    if etag:
        headers["If-None-Match"] = etag
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with session.get(url, headers=headers, params=params, timeout=timeout) as resp:
            if resp.status == 304:
                return 304, resp.headers.get("ETag"), None
            text = await resp.text()
            remaining = resp.headers.get("X-RateLimit-Remaining")
            if resp.status in {403, 429} and remaining == "0":
                reset = resp.headers.get("X-RateLimit-Reset")
                retry_after = None
                if reset and reset.isdigit():
                    retry_after = max(1.0, int(reset) - time.time())
                raise GitHubError(resp.status, "GitHub rate limit reached. Trying again later.", retry_after)
            if resp.status >= 400:
                message = text[:300] or resp.reason or "GitHub request failed"
                try:
                    payload = json.loads(text)
                    if isinstance(payload, dict) and payload.get("message"):
                        message = str(payload["message"])[:300]
                except json.JSONDecodeError:
                    pass
                raise GitHubError(resp.status, message)
            if not text:
                return resp.status, resp.headers.get("ETag"), None
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise GitHubError(resp.status, "GitHub returned invalid JSON.") from exc
            return resp.status, resp.headers.get("ETag"), data
    except aiohttp.ClientError as exc:
        raise GitHubError(0, "Could not reach GitHub ({})".format(exc.__class__.__name__)) from exc


async def get_repo(
    session: aiohttp.ClientSession, owner: str, repo: str, *, token: Optional[str] = None
) -> Dict[str, Any]:
    _status, _etag, data = await _request(
        session, "{}/repos/{}/{}".format(API, owner, repo), token=token
    )
    if not isinstance(data, dict):
        raise GitHubError(502, "Unexpected repository response from GitHub.")
    return data


async def get_releases(
    session: aiohttp.ClientSession,
    owner: str,
    repo: str,
    *,
    token: Optional[str] = None,
    etag: Optional[str] = None,
    per_page: int = 10,
) -> Tuple[Optional[str], Optional[List[Dict[str, Any]]]]:
    """Return ``(etag, releases)``. Releases is ``None`` when GitHub says nothing changed."""
    _status, new_etag, data = await _request(
        session,
        "{}/repos/{}/{}/releases".format(API, owner, repo),
        token=token,
        etag=etag,
        params={"per_page": str(max(1, min(per_page, 30)))},
    )
    if _status == 304:
        return new_etag or etag, None
    if not isinstance(data, list):
        raise GitHubError(502, "Unexpected releases response from GitHub.")
    return new_etag, [item for item in data if isinstance(item, dict)]
