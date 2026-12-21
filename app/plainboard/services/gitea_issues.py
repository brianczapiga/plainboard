"""Gitea's REST API for issue sources (#283, services/issues.py): the same calls as ``GitHub`` (github_issues.py),
answered in GitHub's shape so reading, the outbox and closing stay one code. Only installations an admin trusts
(the setting ``gitea_instances``, base URLs) are asked: every request goes to the source's base URL, pages are
counted here instead of following the server's links, and redirects are not followed, so a source can't make
PlainBoard ask any other address. Gitea has no ETags on these lists (each read is a full one, in pages) and no issue
statuses; commit statuses (Gitea Actions report theirs there too) stand for a pull request's checks."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import httpx

from .errors import ServiceError
from .github_issues import MAX_PAGES, TIMEOUT, GitHub, GitHubError, Page

PER_PAGE = 50  # Gitea's usual most per page
MAX_INSTANCES = 50
REVIEW_STATES = {"APPROVED": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}  # PENDING, REQUEST_REVIEW: none yet


def normalize_base(value: str) -> str:
    """A Gitea installation's base URL as it is compared: http(s), host (and port, path), no trailing slash."""
    text = str(value or "").strip().rstrip("/")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ServiceError(f"Not a Gitea base URL: {text[:100]!r} (like https://gitea.example.com).", 422)
    return f"{parts.scheme}://{parts.netloc.lower()}{parts.path}".removesuffix("/api/v1")


def normalize_bases(values: Any) -> list[str]:
    """The admin's list (``gitea_instances``): each checked, without duplicates; empty lines dropped."""
    if isinstance(values, str):
        values = values.splitlines()
    if not isinstance(values, list):
        raise ServiceError("gitea_instances: a list of base URLs.", 422)
    out = list(dict.fromkeys(normalize_base(v) for v in values if str(v or "").strip()))
    if len(out) > MAX_INSTANCES:
        raise ServiceError(f"At most {MAX_INSTANCES} Gitea installations.", 422)
    return out


def _normal(item: Any) -> Any:
    """An item as GitHub has it: no ``pull_request`` key on an issue (Gitea sends null), a comment's issue in
    ``issue_url`` also on a pull request, a draft also where Gitea only marks the title."""
    if not isinstance(item, dict):
        return item
    if "pull_request" in item and not item["pull_request"]:
        del item["pull_request"]
    if not item.get("issue_url") and item.get("pull_request_url"):
        item["issue_url"] = item["pull_request_url"]
    if "head" in item and "draft" not in item:
        item["draft"] = str(item.get("title") or "").lower().startswith(("wip:", "[wip]"))
    return item


class Gitea(GitHub):
    name = "Gitea"

    def __init__(self, base_url: str, token: str | None, transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Accept": "application/json", "User-Agent": "plainboard"}
        if token:
            headers["Authorization"] = f"token {token}"
        self._client = httpx.AsyncClient(base_url=f"{base_url}/api/v1", headers=headers, timeout=TIMEOUT, transport=transport, follow_redirects=False)

    async def pages(self, url: str, params: dict[str, Any], etag: str = "") -> Page:
        """All pages of a list (up to MAX_PAGES), asked by number at the base URL (never at a link the server sends)."""
        params = {k: v for k, v in params.items() if k not in ("per_page", "sort", "direction")}
        page = Page(complete=False)
        for number in range(1, MAX_PAGES + 1):
            resp = await self._send("GET", url, params={**params, "limit": PER_PAGE, "page": number})
            items = resp.json()
            if not isinstance(items, list):
                raise GitHubError("Gitea answered with something else than a list")
            page.items.extend(_normal(x) for x in items)
            if not items or not resp.links.get("next"):
                page.complete = True
                break
        return page

    async def issues(self, repo: str, since: Any, etag: str = "", pulls: bool = False) -> Page:
        params: dict[str, Any] = {"state": "all" if since else "open"}
        if not pulls:
            params["type"] = "issues"
        if since:
            params["since"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        page = await self.pages(f"/repos/{repo}/issues", params)
        if not pulls:
            page.items = [i for i in page.items if "pull_request" not in i]
        return page

    async def issue(self, repo: str, number: str) -> tuple[int, dict[str, Any]]:
        status, data = await super().issue(repo, number)
        return status, _normal(data)

    async def reviews(self, repo: str, number: str) -> list[dict[str, Any]]:
        out = []
        for review in await super().reviews(repo, number):
            state = "DISMISSED" if review.get("dismissed") else REVIEW_STATES.get(str(review.get("state") or ""), "")
            out.append({**review, "state": state})
        return out

    async def checks(self, repo: str, sha: str, etag: str = "") -> tuple[list[dict[str, Any]] | None, str]:
        """The head commit's statuses (Gitea Actions' results among them) as check runs."""
        data = (await self._send("GET", f"/repos/{repo}/commits/{sha}/status")).json()
        runs = []
        for status in (data or {}).get("statuses") or []:
            state = str(status.get("status") or status.get("state") or "")
            if state == "pending":
                runs.append({"status": "in_progress", "conclusion": None})
            else:
                runs.append({"status": "completed", "conclusion": "failure" if state in ("failure", "error") else "success"})
        return runs, ""

    async def assign(self, repo: str, number: str, login: str) -> None:
        """Gitea sets the whole list: the issue's assignees and this account."""
        _, data = await super().issue(repo, number)
        have = [str(a.get("login")) for a in data.get("assignees") or [] if a.get("login")]
        await self._send("PATCH", f"/repos/{repo}/issues/{number}", json={"assignees": list(dict.fromkeys([*have, login]))})

    async def close(self, repo: str, number: str, reason: str = "completed", *, pull: bool = False) -> dict[str, Any]:
        """Closed (a pull request unmerged); Gitea keeps no reason."""
        return dict((await self._send("PATCH", f"/repos/{repo}/{'pulls' if pull else 'issues'}/{number}", json={"state": "closed"})).json())

    async def set_status(self, repo: str, number: str, status: str) -> str:
        raise GitHubError("Gitea has no issue statuses")
