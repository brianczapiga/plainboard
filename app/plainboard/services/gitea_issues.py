"""Gitea's REST API. Normalize responses before the shared issue watcher sees them."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config import get_config
from .github_issues import MAX_PAGES, TIMEOUT, GitHub, GitHubError, Page, iso


def servers() -> list[str]:
    """Only installation administrators choose destinations, including after a project import."""
    result = []
    for entry in get_config().gitea_servers.split(","):
        url = entry.strip().rstrip("/")
        if not url:
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme in ("http", "https") and parts.hostname and parts.username is None and not parts.query and not parts.fragment:
            result.append(url)
    return result


def normalize(item: dict[str, Any]) -> dict[str, Any]:
    if not item.get("pull_request"):
        item.pop("pull_request", None)
    else:
        item["draft"] = item["pull_request"].get("draft", False)
    return item


class Gitea(GitHub):
    """Shares the compatible repository, comment, assignee and user endpoints."""

    name = "Gitea"

    def __init__(self, server: str, token: str | None, transport: httpx.AsyncBaseTransport | None = None):
        if server not in servers():
            raise GitHubError("This server is not enabled in PLAINBOARD_GITEA_SERVERS.")
        headers = {"Accept": "application/json", "User-Agent": "plainboard"}
        if token:
            headers["Authorization"] = f"token {token}"
        self._client = httpx.AsyncClient(base_url=f"{server}/api/v1/", headers=headers, timeout=TIMEOUT, transport=transport)

    async def pages(self, url: str, params: dict[str, Any], etag: str = "") -> Page:
        # Rebuild page URLs locally. Never follow an absolute Link with the source's token.
        page = Page()
        for number in range(1, MAX_PAGES + 1):
            resp = await self._send("GET", url, params={**params, "limit": 50, "page": number})
            page.items.extend(resp.json() or [])
            if "next" not in resp.links:
                return page
        # Gitea can return newest first. Don't advance a cursor past unseen older entries.
        raise GitHubError("Gitea returned too many pages for one sync. The cursor has not advanced.")

    async def issues(self, repo: str, since: datetime | None, etag: str = "", pulls: bool = False) -> Page:
        params = {"state": "all" if since else "open"}
        if since:
            params["since"] = iso(since)
        if not pulls:
            params["type"] = "issues"
        page = await self.pages(f"/repos/{repo}/issues", params)
        page.items = [normalize(i) for i in page.items if pulls or not i.get("pull_request")]
        page.items.sort(key=lambda i: i.get("updated_at") or "")
        return page

    async def open_issues(self, repo: str, etag: str = "") -> Page:
        return await self.issues(repo, None, pulls=True)

    async def issue(self, repo: str, number: str) -> tuple[int, dict[str, Any]]:
        status, item = await super().issue(repo, number)
        return status, normalize(item)

    async def open_pulls(self, repo: str, etag: str = "") -> Page:
        return await self.pages(f"/repos/{repo}/pulls", {"state": "open", "sort": "recentupdate"})

    async def comments(self, repo: str, since: datetime, etag: str = "") -> Page:
        page = await self.pages(f"/repos/{repo}/issues/comments", {"since": iso(since)})
        for comment in page.items:
            comment["issue_url"] = comment.get("issue_url") or comment.get("pull_request_url")
        return page

    async def reviews(self, repo: str, number: str) -> list[dict[str, Any]]:
        page = await self.pages(f"/repos/{repo}/pulls/{number}/reviews", {})
        for review in page.items:
            state = str(review.get("state")).upper()
            review["state"] = {"REQUEST_CHANGES": "CHANGES_REQUESTED", "REQUESTED_CHANGES": "CHANGES_REQUESTED"}.get(state, state)
        return page.items

    async def close(self, repo: str, number: str, reason: str = "completed", *, pull: bool = False) -> dict[str, Any]:
        path = "pulls" if pull else "issues"
        return dict((await self._send("PATCH", f"/repos/{repo}/{path}/{number}", json={"state": "closed"})).json())

    async def checks(self, repo: str, sha: str, etag: str = "") -> tuple[list[dict[str, Any]], str]:
        if not re.fullmatch("[0-9a-fA-F]{7,64}", sha):
            return [], ""
        # Combined status includes external CI. Actions may be absent or separately permissioned.
        status = await self._send("GET", f"/repos/{repo}/commits/{sha}/status", ok=(401, 403, 404))
        checks = []
        if status.status_code == 200:
            data = status.json()
            if data.get("total_count") or data.get("statuses"):
                state = data.get("state")
                if state in ("success", "failure", "error", "warning"):
                    checks.append({"status": "completed", "conclusion": "success" if state == "success" else "failure"})
                else:
                    checks.append({"status": "pending"})
        runs = await self._send("GET", f"/repos/{repo}/actions/runs", params={"head_sha": sha, "limit": 50}, ok=(401, 403, 404))
        if runs.status_code == 200:
            latest = {}
            for run in runs.json().get("workflow_runs") or []:
                if run.get("head_sha") != sha:
                    continue
                key = (run.get("path") or run["id"], run.get("event"))
                if key not in latest or run["id"] > latest[key]["id"]:
                    latest[key] = run
            checks.extend(latest.values())
        return checks, ""
