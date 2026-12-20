"""GitHub's REST API for issue sources (#252, services/issues.py): issues and comments of a repository read with
ETags (a 304 costs no rate limit), a comment written, an assignee set, an issue's status set or the issue closed. Only HTTP, no database; every failure is a
``GitHubError`` that the caller records on the source and retries later, never one that stops other work."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

API = "https://api.github.com"
TIMEOUT = 20
STATUS_API_VERSION = "2026-03-10"  # the REST version that documents issue statuses
MAX_PAGES = 10  # 1000 issues or comments per poll; the rest come with the next one


class GitHubError(Exception):
    def __init__(self, message: str, retry_at: datetime | None = None):
        super().__init__(message)
        self.retry_at = retry_at  # GitHub's rate limit: not before then


@dataclass
class Page:
    items: list[dict[str, Any]] = field(default_factory=list)
    etag: str = ""
    unchanged: bool = False  # 304: nothing changed since the ETag
    complete: bool = True  # False: more pages than MAX_PAGES


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).replace(tzinfo=None)
    except ValueError:
        return None


def iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


class GitHub:
    name = "GitHub"

    def __init__(self, token: str | None, transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "plainboard", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(base_url=API, headers=headers, timeout=TIMEOUT, transport=transport)

    async def __aenter__(self) -> GitHub:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    async def _send(self, method: str, url: str, ok: tuple[int, ...] = (), **kw: Any) -> httpx.Response:
        try:
            resp = await self._client.request(method, url, **kw)
        except httpx.HTTPError as exc:
            raise GitHubError(f"{self.name} is not reachable: {type(exc).__name__} {exc}".strip()) from exc
        if resp.status_code in (403, 429) and (resp.headers.get("x-ratelimit-remaining") == "0" or resp.headers.get("retry-after")):
            retry = None
            if reset := resp.headers.get("x-ratelimit-reset"):
                retry = datetime.fromtimestamp(int(reset), UTC).replace(tzinfo=None)
            elif after := resp.headers.get("retry-after"):
                retry = datetime.now(UTC).replace(tzinfo=None) + _seconds(after)
            raise GitHubError(f"{self.name}'s rate limit is used up", retry)
        if resp.is_redirect and resp.status_code != 304:
            raise GitHubError(f"{self.name} redirected the request. Check the server and repository.")
        if resp.status_code >= 400 and resp.status_code != 304 and resp.status_code not in ok:
            message = ""
            try:
                message = str(resp.json().get("message") or "")
            except ValueError:
                pass
            hint = " (the token may not read or write this repository's issues)" if resp.status_code in (401, 403, 404) else ""
            raise GitHubError(f"{self.name} answered {resp.status_code}{': ' + message[:200] if message else ''}{hint}")
        return resp

    async def pages(self, url: str, params: dict[str, Any], etag: str = "") -> Page:
        """All pages of a list (up to MAX_PAGES); the ETag is the first page's."""
        headers = {"If-None-Match": etag} if etag else {}
        resp = await self._send("GET", url, params=params, headers=headers)
        if resp.status_code == 304:
            return Page(etag=etag, unchanged=True)
        page = Page(items=list(resp.json()), etag=resp.headers.get("etag", ""))
        for _ in range(MAX_PAGES - 1):
            following = resp.links.get("next", {}).get("url")
            if not following:
                break
            resp = await self._send("GET", following)
            page.items.extend(resp.json())
        page.complete = not resp.links.get("next")
        return page

    async def issues(self, repo: str, since: datetime | None, etag: str = "", pulls: bool = False) -> Page:
        """Changed issues, oldest change first (pull requests only with ``pulls``). Without ``since``: the open ones."""
        params: dict[str, Any] = {"state": "all" if since else "open", "sort": "updated", "direction": "asc", "per_page": 100}
        if since:
            params["since"] = iso(since)
        page = await self.pages(f"/repos/{repo}/issues", params, etag)
        if not pulls:
            page.items = [i for i in page.items if "pull_request" not in i]
        return page

    async def open_pulls(self, repo: str, etag: str = "") -> Page:
        """The open pull requests with their branches and head commit (#258)."""
        return await self.pages(f"/repos/{repo}/pulls", {"state": "open", "sort": "updated", "direction": "desc", "per_page": 100}, etag)

    async def open_issues(self, repo: str, etag: str = "") -> Page:
        """The open issues and pull requests (#260: which known ones are gone)."""
        return await self.pages(f"/repos/{repo}/issues", {"state": "open", "per_page": 100}, etag)

    async def repository(self, repo: str) -> dict[str, Any]:
        return dict((await self._send("GET", f"/repos/{repo}")).json())

    async def issue(self, repo: str, number: str) -> tuple[int, dict[str, Any]]:
        """One issue or pull request and GitHub's status: 404 (not there) and 410 (deleted) don't raise."""
        resp = await self._send("GET", f"/repos/{repo}/issues/{number}", ok=(404, 410))
        try:
            data = resp.json()
        except ValueError:
            data = {}
        return resp.status_code, data if isinstance(data, dict) else {}

    async def reviews(self, repo: str, number: str) -> list[dict[str, Any]]:
        return list((await self._send("GET", f"/repos/{repo}/pulls/{number}/reviews", params={"per_page": 100})).json())

    async def checks(self, repo: str, sha: str, etag: str = "") -> tuple[list[dict[str, Any]] | None, str]:
        """The check runs of a commit and the ETag; None: unchanged since ``etag``."""
        resp = await self._send("GET", f"/repos/{repo}/commits/{sha}/check-runs", params={"per_page": 100}, headers={"If-None-Match": etag} if etag else {})
        if resp.status_code == 304:
            return None, etag
        return list(resp.json().get("check_runs") or []), resp.headers.get("etag", "")

    async def comments(self, repo: str, since: datetime, etag: str = "") -> Page:
        return await self.pages(f"/repos/{repo}/issues/comments", {"since": iso(since), "sort": "updated", "direction": "asc", "per_page": 100}, etag)

    async def comment(self, repo: str, number: str, body: str) -> dict[str, Any]:
        return (await self._send("POST", f"/repos/{repo}/issues/{number}/comments", json={"body": body})).json()

    async def login(self) -> str:
        return str((await self._send("GET", "/user")).json().get("login") or "")

    async def assign(self, repo: str, number: str, login: str) -> None:
        await self._send("POST", f"/repos/{repo}/issues/{number}/assignees", json={"assignees": [login]})

    async def close(self, repo: str, number: str, reason: str = "completed", *, pull: bool = False) -> dict[str, Any]:
        """Close an issue (with its reason) or a pull request (unmerged; it has no reason)."""
        if pull:
            return dict((await self._send("PATCH", f"/repos/{repo}/pulls/{number}", json={"state": "closed"})).json())
        return dict((await self._send("PATCH", f"/repos/{repo}/issues/{number}", json={"state": "closed", "state_reason": reason})).json())

    async def set_status(self, repo: str, number: str, status: str) -> str:
        """GitHub's issue status (#269, public preview: Backlog, Todo, In progress, ...); returns the status the issue has
        afterwards, "" for none: GitHub ignores ``status`` where the repository has no issue statuses."""
        resp = await self._send("PATCH", f"/repos/{repo}/issues/{number}", json={"status": status}, headers={"X-GitHub-Api-Version": STATUS_API_VERSION})
        return str((resp.json().get("status") or {}).get("name") or "")



def _seconds(value: str) -> timedelta:
    try:
        return timedelta(seconds=int(value))
    except ValueError:
        return timedelta(minutes=1)
