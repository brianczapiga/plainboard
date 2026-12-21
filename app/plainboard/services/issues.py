"""Issues (#252): issues of outside systems in a project, turned into linked tickets by people or the manager.

A project has issue sources (``IssueSource``): a GitHub repository, read every few minutes by orchestration/issues.py
with ETags (its webhook requests an immediate read and can also report workflow failures, see services/pipelines.py), or "api": an own
system (a Discord bot, a help desk) that sends issues, comments and files with the source's key
(``POST /api/v1/issues``, api/issues.py) and reads back what PlainBoard tells it (``GET /api/v1/issue-events``:
replies, the linked ticket's status, the assignee). The token for GitHub is the source's own (#257: an account of its
own that reads, replies and assigns; set by owners, encrypted, never shown again), else the one of the project's
repository the source names, else the project's or the installation's GitHub token.

Nothing becomes a ticket by itself. The manager hears of new issues and comments in one note per bundle (every
``NOTE_EVERY``); a person or the manager turns an issue into a ticket (or links it to one). From then on its new
comments and files go to the ticket too, and the ticket's status goes back to the source: an open GitHub issue gets it
as its issue status (#269, GitHub's statuses are a preview there); done closes nothing, the manager does (``close``).

A Gitea repository (#283) is a source like a GitHub one (read, webhook, outbox, pull requests, closing; no issue
statuses), on an installation an admin trusts (the setting ``gitea_instances``: only those base URLs are ever asked)
and with the source's own token only (services/gitea_issues.py).

What PlainBoard writes outside on its own is off by default and set per project (``Project.issue_settings``): replies
from templates when an issue is taken up, worked on and done; PlainBoard as the issue's assignee once an agent works
on it; and the manager's tools that reply or assign. A person's reply in the UI is always sent. GitHub gets these
writes through an outbox (``IssueEvent``) the watcher works off: an outage of GitHub or a source never stops anything.

Pull requests (#258) are read too where a GitHub source wants them (``IssueSource.pulls``, off by default): an
``Issue`` of kind "pull" with its branches, merge and check state (``Issue.pull``) and its comments and reviews. The
manager hears of new ones and of their changes (merged, closed, checks passed or failing) in the same note. A person
(``take_over``: a linked ticket, the manager told and woken) or the manager (``to_ticket``) takes one over; the manager
closes one (without merging) like an issue. Nothing the manager writes goes to a pull request or its author: only the
pull request templates (``pull_templates``, each off while empty) are sent.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, BinaryIO

import httpx
from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..events import bus
from ..models import Assignment, Attachment, Issue, IssueComment, IssueEvent, IssueSource, Project, Repository, Task, TaskStatus, User, utcnow
from ..schemas import TaskCreate
from ..security import decrypt, encrypt
from . import board as board_service
from . import flow_log
from .docs_public import RateLimit
from .errors import NotFound, ServiceError
from . import settings as settings_service
from .gitea_issues import Gitea, normalize_base
from .github_issues import GitHub, GitHubError, parse_time
from .util import truncate

log = logging.getLogger(__name__)

KINDS = ("github", "gitea", "api")
POLLED = ("github", "gitea")  # read by the watcher, written through the outbox
LABELS = {"github": "GitHub", "gitea": "Gitea"}
PREFIX = "pbi_"  # PlainBoard, issues: an api source's key
WEBHOOK_PREFIX = "pbw_"
RATE = 120  # requests per api key a minute
MAX_SOURCES = 20  # per project
MAX_FILES = 10  # per request
MAX_FILES_PER_ISSUE = 50
MAX_BODY = 65_000
MAX_TICKET_COMMENTS = 20  # comments that go into a new ticket's text
POLL_EVERY = timedelta(minutes=2)
MAX_BACKOFF = timedelta(hours=1)
MAX_TRIES = 8  # an event that fails this often is given up (its error stays)
FIRST_COMMENTS = timedelta(days=7)  # the first read of a repository takes the comments of this long back
EVENTS_KEPT = timedelta(days=30)
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_URL = re.compile(r"github\.com[/:]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
FILTERS = ("attention", "new", "open", "linked", "closed", "all")

TEMPLATES = ("accepted", "in_progress", "done")
DEFAULT_TEMPLATES = {
    "accepted": "Thanks for reporting this. We have taken it up and will work on it.",
    "in_progress": "We are working on this now.",
    "done": "This has been resolved. Thanks again for reporting it.",
}
DEFAULT_PULL_TEMPLATES = {name: "" for name in TEMPLATES}  # pull requests: each off until it has a text
DEFAULT_SETTINGS: dict[str, Any] = {
    "manager_notifications": "wake",
    "auto_reply": False, "templates": DEFAULT_TEMPLATES, "set_assignee": False, "manager_manages": False, "pull_templates": DEFAULT_PULL_TEMPLATES,
}  # fmt: skip
KINDS_OF_ISSUES = ("issue", "pull")
MAX_REVIEW_READS = 20  # pull requests whose reviews are read per poll
MAX_CHECK_READS = 30  # open pull requests whose checks are read per poll (with ETags)
GONE_EVERY = timedelta(hours=1)  # a GitHub source looks this often for issues deleted there (#260)
MAX_GONE_READS = 30  # known open issues missing from GitHub's open list, read one by one per look (the rest next time)
MAX_REMOVED = 1000  # issues a person removed, remembered per source
GITHUB_STATUS = {"backlog": "Backlog", "todo": "Todo", "in_progress": "In progress", "review": "In review"}  # a ticket's status as GitHub's (#269)
STATUS_SETTLE = timedelta(minutes=1)  # a ticket's status goes to GitHub once it kept it this long: quick changes send only the last

LIMITS = RateLimit(RATE)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def publish(project_id: int) -> None:
    """Issues changed: the UI asks again (its list and its counts)."""
    bus.publish(project_id, "issues.changed", {})


# --- settings ---------------------------------------------------------------------------------------------------


def settings(project: Project) -> dict[str, Any]:
    stored = project.issue_settings or {}
    out = {**DEFAULT_SETTINGS, **{k: v for k, v in stored.items() if k in DEFAULT_SETTINGS}}
    out["templates"] = {**DEFAULT_TEMPLATES, **{k: v for k, v in (stored.get("templates") or {}).items() if k in TEMPLATES}}
    out["pull_templates"] = {**DEFAULT_PULL_TEMPLATES, **{k: v for k, v in (stored.get("pull_templates") or {}).items() if k in TEMPLATES}}
    return out


async def update_settings(session: AsyncSession, project: Project, changes: dict[str, Any]) -> dict[str, Any]:
    current = settings(project)
    if "manager_notifications" in changes:
        current["manager_notifications"] = changes["manager_notifications"]
    for name in ("auto_reply", "set_assignee", "manager_manages"):
        if changes.get(name) is not None:
            current[name] = bool(changes[name])
    for group in ("templates", "pull_templates"):
        for name, text in (changes.get(group) or {}).items():
            if name not in TEMPLATES:
                raise ServiceError(f"{group}: only {', '.join(TEMPLATES)}.", 422)
            current[group][name] = str(text or "")[:4000]
    project.issue_settings = current
    await session.commit()
    publish(project.id)
    return current


def template_text(conf: dict[str, Any], issue: Issue, event: str, task: Task | None) -> str:
    """The reply an event sends, "" for none: an issue's while auto replies are on, a pull request's if it has a text."""
    if issue.kind == "pull":
        return render(conf["pull_templates"].get(event) or "", issue, task)
    return render(conf["templates"][event], issue, task) if conf["auto_reply"] else ""


def render(template: str, issue: Issue, task: Task | None) -> str:
    values = {"title": issue.title, "number": issue.number or issue.external_id, "ticket": f"#{task.number}" if task else ""}
    return re.sub(r"\{(title|number|ticket)\}", lambda m: values[m[1]], template).strip()


# --- sources ----------------------------------------------------------------------------------------------------


async def sources(session: AsyncSession, project_id: int) -> list[IssueSource]:
    return list(await session.scalars(select(IssueSource).where(IssueSource.project_id == project_id).order_by(IssueSource.id)))


async def get_source(session: AsyncSession, project_id: int, source_id: int) -> IssueSource:
    source = await session.get(IssueSource, source_id)
    if source is None or source.project_id != project_id:
        raise NotFound("Issue source not found")
    return source


def _new_secret(source: IssueSource) -> str:
    if source.kind == "api":
        secret = PREFIX + secrets.token_urlsafe(32)
        source.secret_hash, source.secret_enc = _hash(secret), None
    else:
        secret = WEBHOOK_PREFIX + secrets.token_urlsafe(24)
        source.secret_hash, source.secret_enc = None, encrypt(secret)
    source.hint = secret[-4:]
    return secret


async def trusted_bases(session: AsyncSession) -> list[str]:
    """The Gitea installations an admin trusts (#283): no other address is ever asked."""
    return [normalize_base(v) for v in await settings_service.get(session, "gitea_instances") or []]


async def _connect(session: AsyncSession, kind: str, base_url: str, token: str | None, transport: httpx.AsyncBaseTransport | None) -> GitHub:
    """The client of a GitHub or Gitea source; a Gitea installation no longer trusted is refused (GitHubError)."""
    if kind != "gitea":
        return GitHub(token, transport)
    if base_url not in await trusted_bases(session):
        raise GitHubError(f"The Gitea installation {base_url} is not trusted by an admin (any more): Settings, Gitea installations.")
    return Gitea(base_url, token, transport)


async def client(session: AsyncSession, source: IssueSource, transport: httpx.AsyncBaseTransport | None = None) -> GitHub:
    return await _connect(session, source.kind, source.base_url, await token(session, source), transport)


async def _token_login(session: AsyncSession, kind: str, base_url: str, token: str, transport: httpx.AsyncBaseTransport | None) -> str:
    """The account of a token (``GET /user``); a token GitHub or Gitea refuses is not saved."""
    try:
        async with await _connect(session, kind, base_url, token, transport) as gh:
            return await gh.login()
    except GitHubError as exc:
        raise ServiceError(f"{LABELS[kind]} did not accept the token: {exc}", 422) from None


def _set_token(source: IssueSource, token: str, login: str) -> None:
    """Its own token, or none (""): the account it assigns is read again, and it is read again at once."""
    source.token_enc, source.login = (encrypt(token), login) if token else (None, "")
    if source.enabled:
        source.sync_due_at, source.failures, source.last_error = utcnow(), 0, ""


async def create_source(
    session: AsyncSession, project_id: int, kind: str, name: str = "", *, repo: str = "", repository_id: int | None = None, created_by: str = "",
    token: str = "", pulls: bool = False, base_url: str = "", transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[IssueSource, str]:  # fmt: skip
    """The source and its secret (an api source's key, a GitHub or Gitea source's webhook secret), shown this once.
    ``base_url``: a Gitea source's installation, one an admin trusts."""
    if kind not in KINDS:
        raise ServiceError(f"kind: one of {', '.join(KINDS)}.", 422)
    if len(await sources(session, project_id)) >= MAX_SOURCES:
        raise ServiceError(f"At most {MAX_SOURCES} issue sources per project.")
    repo = repo.strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if kind == "github":
        if repository_id is not None:
            repository = await session.get(Repository, repository_id)
            if repository is None or repository.project_id != project_id:
                raise NotFound("Repository not found")
            if not repo:
                m = GITHUB_URL.search(repository.url.strip())
                if not m:
                    raise ServiceError("This repository is not on GitHub: name the GitHub repository (owner/name).", 422)
                repo = m[1]
        if not REPO.match(repo):
            raise ServiceError("repo: the GitHub repository as owner/name.", 422)
        base_url = ""
    elif kind == "gitea":
        base_url = normalize_base(base_url)
        if base_url not in await trusted_bases(session):
            raise ServiceError("This Gitea installation is not trusted: an admin adds it in the settings (Gitea installations).", 422)
        repo, repository_id = repo.removeprefix(base_url.split("://", 1)[1] + "/").removeprefix(base_url + "/").strip("/"), None
        if not REPO.match(repo):
            raise ServiceError("repo: the Gitea repository as owner/name.", 422)
    else:
        repo, repository_id, base_url = "", None, ""
    token = token.strip() if kind in POLLED else ""
    login = await _token_login(session, kind, base_url, token, transport) if token else ""
    source = IssueSource(
        project_id=project_id, kind=kind, name=(name.strip() or repo or "API")[:200], repo=repo, repository_id=repository_id, created_by=created_by[:100],
        sync_due_at=utcnow() if kind in POLLED else None, pulls=pulls and kind in POLLED, base_url=base_url,
    )  # fmt: skip
    if token:
        _set_token(source, token, login)
    secret = _new_secret(source)
    session.add(source)
    await session.commit()
    publish(project_id)
    return source, secret


async def update_source(
    session: AsyncSession, source: IssueSource, *, name: str | None = None, enabled: bool | None = None, token: str | None = None,
    pulls: bool | None = None, transport: httpx.AsyncBaseTransport | None = None,
) -> IssueSource:  # fmt: skip
    """``token``: a GitHub or Gitea source's own token, "" removes it."""
    if token is not None:
        if source.kind not in POLLED:
            raise ServiceError("Only a GitHub or Gitea source has a token.", 422)
        token = token.strip()
        _set_token(source, token, await _token_login(session, source.kind, source.base_url, token, transport) if token else "")
    if pulls is not None and pulls != source.pulls:
        if source.kind not in POLLED:
            raise ServiceError("Only a GitHub or Gitea source reads pull requests.", 422)
        source.pulls = pulls
        if pulls and source.enabled:  # its open pull requests come with the next read
            source.sync_due_at = utcnow()
    if name is not None and name.strip():
        source.name = name.strip()[:200]
    if enabled is not None and enabled != source.enabled:
        source.enabled = enabled
        if enabled and source.kind in POLLED:
            source.sync_due_at, source.failures, source.last_error = utcnow(), 0, ""
    await session.commit()
    publish(source.project_id)
    return source


async def renew_secret(session: AsyncSession, source: IssueSource) -> str:
    secret = _new_secret(source)
    await session.commit()
    return secret


async def delete_source(session: AsyncSession, source: IssueSource) -> None:
    """With its issues and their files (a linked ticket keeps its own text)."""
    ids = list(await session.scalars(select(Issue.id).where(Issue.source_id == source.id)))
    await _delete_issues(session, ids)
    project_id = source.project_id
    await session.delete(source)
    await session.commit()
    publish(project_id)


async def _delete_issues(session: AsyncSession, ids: list[int]) -> None:
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        for attachment in await session.scalars(select(Attachment).where(Attachment.issue_id.in_(part))):
            if attachment.task_id is None:  # a linked ticket keeps its files
                board_service._remove_file(attachment)
        await session.execute(delete(Attachment).where(Attachment.issue_id.in_(part), Attachment.task_id.is_(None)))
        await session.execute(update(Attachment).where(Attachment.issue_id.in_(part)).values(issue_id=None, issue_comment_id=None).execution_options(synchronize_session=False))
        await session.execute(delete(IssueEvent).where(IssueEvent.issue_id.in_(part)))
        await session.execute(delete(IssueComment).where(IssueComment.issue_id.in_(part)))
        await session.execute(delete(Issue).where(Issue.id.in_(part)))


async def _remove(session: AsyncSession, issues: Sequence[Issue], source: IssueSource | None, how: str) -> list[int]:
    """Issues gone with their comments, events and files; a linked ticket stays and is told. Returns its ids."""
    task_ids = []
    for issue in issues:
        if issue.task_id and (task := await session.get(Task, issue.task_id)) is not None:
            await board_service.add_comment(session, task, f"{_what(issue)} {_ref(issue)} of {source.name if source else 'its source'} {how}; the link is gone.", author_kind="system")
            task_ids.append(task.id)
    await _delete_issues(session, [issue.id for issue in issues])
    return task_ids


async def remove(session: AsyncSession, project_id: int, issue_id: int) -> None:
    """A person removes an issue or pull request from PlainBoard (nothing is written outside). A GitHub source
    remembers it: reading brings it back only once it changes there."""
    issue = await get(session, project_id, issue_id)
    source = await session.get(IssueSource, issue.source_id)
    if source is not None and source.kind in POLLED:
        removed = {k: v for k, v in (source.removed or {}).items() if k != issue.external_id}
        removed[issue.external_id] = utcnow().isoformat()
        source.removed = dict(list(removed.items())[-MAX_REMOVED:])
    task_ids = await _remove(session, [issue], source, "was removed from PlainBoard")
    await session.commit()
    for task_id in task_ids:
        await board_service.publish_task_id(session, task_id)
    publish(project_id)


def _removed(source: IssueSource, data: IssueIn) -> bool:
    """Removed by a person and unchanged on GitHub since: not read. Changed since: read again (and forgotten)."""
    at = (source.removed or {}).get(data.external_id)
    if at is None:
        return False
    if data.updated_at is not None and data.updated_at <= datetime.fromisoformat(at):
        return True
    source.removed = {k: v for k, v in (source.removed or {}).items() if k != data.external_id}
    return False


async def poke(session: AsyncSession, source: IssueSource) -> None:
    """Read it at the watcher's next tick (a webhook came, or a person asked)."""
    source.sync_due_at = utcnow()
    await session.commit()


async def sender(session: AsyncSession, authorization: str | None) -> IssueSource:
    """The api source a request is sent with: 401 without a valid key, 429 over its budget."""
    scheme, _, secret = (authorization or "").partition(" ")
    secret = secret.strip()
    if scheme.lower() != "bearer" or not secret:
        raise ServiceError("An issue source key is needed: Authorization: Bearer <key>.", 401)
    source = await session.scalar(select(IssueSource).where(IssueSource.secret_hash == _hash(secret)))
    if source is None or source.kind != "api":
        raise ServiceError("This issue source key is not valid (renewed or deleted).", 401)
    if not source.enabled:
        raise ServiceError("This issue source is turned off in PlainBoard.", 403)
    who = f"i{source.id}"
    if not LIMITS.allow(who):
        raise ServiceError(f"Too many requests for this key (at most {RATE} a minute).", 429, {"Retry-After": str(LIMITS.retry_after(who))})
    now = utcnow()
    if source.last_used_at is None or now - source.last_used_at > timedelta(minutes=1):
        source.last_used_at = now
        await session.commit()
    return source


def webhook_valid(source: IssueSource, body: bytes, signature: str | None) -> bool:
    secret = decrypt(source.secret_enc)
    if not secret or not signature or not signature.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.removeprefix("sha256="))


async def counts_by_source(session: AsyncSession, project_id: int) -> dict[int, dict[str, int]]:
    rows = await session.execute(
        select(Issue.source_id, Issue.state, Issue.seen, func.count(Issue.id)).where(Issue.project_id == project_id).group_by(Issue.source_id, Issue.state, Issue.seen)
    )
    out: dict[int, dict[str, int]] = {}
    for source_id, state, seen, n in rows.all():
        c = out.setdefault(source_id, {"issues": 0, "open": 0, "new": 0})
        c["issues"] += n
        c["open"] += n if state == "open" else 0
        c["new"] += n if not seen and state == "open" else 0
    return out


# --- receiving --------------------------------------------------------------------------------------------------


@dataclass
class IssueIn:
    external_id: str
    title: str
    body: str = ""
    author: str = ""
    url: str = ""
    state: str = "open"
    labels: list[str] = field(default_factory=list)
    number: str | None = None
    assignee: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    comment_count: int | None = None
    kind: str = "issue"  # pull: a GitHub pull request (#258)
    pull: dict[str, Any] | None = None  # its state, merged into Issue.pull


@dataclass
class CommentIn:
    body: str
    author: str = ""
    external_id: str | None = None
    url: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class Upload:
    filename: str
    content_type: str
    data: bytes | BinaryIO


def _external(value: object, what: str = "external_id") -> str:
    text = str(value or "").strip()[:200]
    if not text:
        raise ServiceError(f"{what} is needed: the issue's id in the sending system.", 422)
    return text


async def upsert_issue(session: AsyncSession, source: IssueSource, data: IssueIn, *, commit: bool = True) -> tuple[Issue, bool]:
    """New or updated by its external id. True: new."""
    external_id = _external(data.external_id)
    title = " ".join((data.title or "").split())[:300]
    state = (data.state or "open").strip().lower()
    if state not in ("open", "closed"):
        raise ServiceError("state: open or closed.", 422)
    issue = await session.scalar(select(Issue).where(Issue.source_id == source.id, Issue.external_id == external_id))
    created = issue is None
    if issue is None:
        if not title:
            raise ServiceError("A new issue needs a title.", 422)
        issue = Issue(
            project_id=source.project_id, source_id=source.id, external_id=external_id, title=title, labels=[], external_created_at=data.created_at or utcnow(),
            kind=data.kind if data.kind in KINDS_OF_ISSUES else "issue", pull={} if data.kind == "pull" else None,
        )  # fmt: skip
        session.add(issue)
    elif title:
        issue.title = title
    before, merged_before = issue.state, bool((issue.pull or {}).get("merged"))
    if state == "closed":
        issue.attention_since = None
    elif created:
        issue.attention_since = issue.external_created_at
    elif before == "closed":
        require_attention(issue)
    elif data.pull and data.pull.get("sha") and data.pull["sha"] != (issue.pull or {}).get("sha"):
        require_attention(issue)
    if data.pull and issue.kind == "pull":
        issue.pull = {**(issue.pull or {}), **data.pull}
    if data.body or created:
        issue.body = (data.body or "")[:MAX_BODY]
    issue.state = state
    issue.author = (data.author or issue.author or "")[:200]
    issue.url = (data.url or issue.url or "")[:500]
    issue.labels = [str(x)[:80] for x in (data.labels or [])][:30] if (data.labels or created) else issue.labels
    issue.number = (data.number or issue.number or (external_id if source.kind in POLLED else None))
    if data.assignee is not None:
        issue.assignee = data.assignee[:200]
    if data.comment_count is not None:
        issue.comment_count = data.comment_count
    issue.external_updated_at = data.updated_at or utcnow()
    await session.flush()
    if not created and before != state:
        merged = bool((issue.pull or {}).get("merged")) and not merged_before
        what = "merged" if merged else "closed" if state == "closed" else "reopened"
        if issue.kind == "pull":
            news(issue, what)
        if issue.task_id and (task := await session.get(Task, issue.task_id)) is not None:
            await board_service.add_comment(session, task, f"{_what(issue)} {_ref(issue)} was {what} in {source.name}.", author_kind="system")
    if commit:
        await session.commit()
        publish(source.project_id)
    return issue, created


async def find_issue(session: AsyncSession, source: IssueSource, external_id: str) -> Issue:
    issue = await session.scalar(select(Issue).where(Issue.source_id == source.id, Issue.external_id == _external(external_id)))
    if issue is None:
        raise NotFound(f"No issue {external_id} from this source")
    return issue


def require_attention(issue: Issue) -> None:
    """A later green run must not clear a pending comment, review or push."""
    issue.attention_since = issue.attention_since or utcnow()
    if (issue.pull or {}).get("checks_only"):
        issue.pull = {k: v for k, v in issue.pull.items() if k != "checks_only"}


async def add_incoming_comment(session: AsyncSession, issue: Issue, data: CommentIn, *, commit: bool = True) -> tuple[IssueComment, bool]:
    """A comment from the source; one with a known external id is updated. True: new. On a linked issue it goes
    to the ticket too."""
    body = (data.body or "")[:MAX_BODY]
    found = None
    if data.external_id:
        found = await session.scalar(select(IssueComment).where(IssueComment.issue_id == issue.id, IssueComment.external_id == str(data.external_id)[:200]))
    if found is not None:
        if not found.outgoing and body and body != found.body:
            found.body, found.updated_at = body, data.updated_at or utcnow()
        if commit:
            await session.commit()
        return found, False
    if not body.strip():
        raise ServiceError("A comment needs a text.", 422)
    comment = IssueComment(
        issue_id=issue.id, external_id=str(data.external_id)[:200] if data.external_id else None, author=(data.author or "")[:200], body=body, url=(data.url or "")[:500],
        created_at=data.created_at or utcnow(), updated_at=data.updated_at or data.created_at or utcnow(),
    )  # fmt: skip
    session.add(comment)
    if issue.state == "open":
        require_attention(issue)
    await session.flush()
    issue.comment_count = await session.scalar(select(func.count(IssueComment.id)).where(IssueComment.issue_id == issue.id, IssueComment.outgoing.is_(False))) or 0
    if issue.task_id:
        task = await session.get(Task, issue.task_id)
        if task is not None:
            await board_service.add_comment(session, task, _forwarded(issue, comment), author_kind="system")
    if commit:
        await session.commit()
        publish(issue.project_id)
    return comment, True


def _ref(issue: Issue) -> str:
    return f"#{issue.number}" if issue.number else repr(issue.external_id)


def _what(issue: Issue) -> str:
    return "Pull request" if issue.kind == "pull" else "Issue"


def news(issue: Issue, what: str) -> None:
    """A change of a pull request its manager was told of before: he hears it with the next note. One he was not
    told of yet comes as new, as it is then."""
    pull = dict(issue.pull or {})
    if issue.delivered_at is None and not pull.get("news"):
        return
    pull["news"] = [*[x for x in pull.get("news") or [] if x != what], what][-6:]
    issue.pull, issue.delivered_at = pull, None


def _forwarded(issue: Issue, comment: IssueComment) -> str:
    """A source's comment on the linked ticket: an outside person's words, not the user's."""
    return f"**Comment on {_what(issue).lower()} {_ref(issue)} by {comment.author or 'someone'}** (outside reporter, not the user):\n\n{truncate(comment.body.strip(), 4000)}"


async def add_files(session: AsyncSession, issue: Issue, uploads: Sequence[Upload], comment: IssueComment | None = None) -> tuple[list[Attachment], int]:
    """Files of an issue (or its comment); a linked ticket shows them too. Returns them and how many were skipped."""
    if len(uploads) > MAX_FILES:
        raise ServiceError(f"At most {MAX_FILES} files per request.", 413)
    have = await session.scalar(select(func.count(Attachment.id)).where(Attachment.issue_id == issue.id)) or 0
    room = max(0, MAX_FILES_PER_ISSUE - have)
    stored = []
    for upload in uploads[:room]:
        attachment = await board_service.store_attachment(session, issue.project_id, upload.filename, upload.content_type, upload.data, task_id=issue.task_id)
        attachment.issue_id, attachment.issue_comment_id = issue.id, comment.id if comment else None
        stored.append(attachment)
    if stored:
        await session.commit()
        if issue.task_id:
            task = await session.get(Task, issue.task_id)
            if task is not None:
                names = ", ".join(a.filename for a in stored)
                await board_service.add_comment(session, task, f"New files on issue {_ref(issue)}: {names} (in the ticket's files).", author_kind="system")
        publish(issue.project_id)
    return stored, max(0, len(uploads) - room)


# --- reading ----------------------------------------------------------------------------------------------------


def is_new(issue: Issue) -> bool:
    """Not looked at yet and still open: one closed (a pull request merged) before anyone saw it needs nobody."""
    return not issue.seen and issue.state == "open"


@dataclass
class Filter:
    which: str = "open"  # FILTERS
    source_id: int | None = None
    query: str = ""
    ids: list[int] | None = None
    kind: str = "issue"  # issue | pull | "" (both)


def _where(project_id: int, f: Filter) -> list[ColumnElement[bool]]:
    where: list[ColumnElement[bool]] = [Issue.project_id == project_id]
    if f.which not in FILTERS:
        raise ServiceError(f"filter: one of {', '.join(FILTERS)}.", 422)
    if f.which == "attention":
        where.extend((Issue.state == "open", Issue.task_id.is_(None), Issue.attention_since.is_not(None)))
    elif f.which == "new":  # as is_new
        where.extend((Issue.seen.is_(False), Issue.state == "open"))
    elif f.which == "open":
        where.append(Issue.state == "open")
    elif f.which == "closed":
        where.append(Issue.state == "closed")
    elif f.which == "linked":
        where.append(Issue.task_id.is_not(None))
    if f.kind:
        where.append(Issue.kind == f.kind)
    if f.source_id is not None:
        where.append(Issue.source_id == f.source_id)
    if f.ids is not None:
        where.append(Issue.id.in_(f.ids))
    if q := f.query.strip().lower():
        where.append(or_(func.lower(Issue.title).contains(q, autoescape=True), func.lower(Issue.body).contains(q, autoescape=True), Issue.number == q.lstrip("#")))
    return where


async def listing(session: AsyncSession, project_id: int, f: Filter, offset: int = 0, limit: int = 50) -> tuple[list[Issue], int]:
    """Oldest pending first for attention, otherwise newest change first, a page of them, and how many match."""
    where = _where(project_id, f)
    total = await session.scalar(select(func.count(Issue.id)).where(*where)) or 0
    order = Issue.attention_since.asc() if f.which == "attention" else Issue.external_updated_at.desc()
    found = await session.scalars(select(Issue).where(*where).order_by(order, Issue.id.desc()).offset(offset).limit(limit))
    return list(found), total


async def menu_counts(session: AsyncSession, project_id: int) -> dict[str, int]:
    rows = await session.execute(
        select(Issue.kind, Issue.state, Issue.seen, Issue.task_id.is_(None), Issue.attention_since.is_not(None), func.count(Issue.id))
        .where(Issue.project_id == project_id)
        .group_by(Issue.kind, Issue.state, Issue.seen, Issue.task_id.is_(None), Issue.attention_since.is_not(None))
    )
    out = dict(total=0, open=0, new=0, attention=0, pull_attention=0)
    for kind, state, seen, unlinked, pending, n in rows:
        out["total"] += n
        if state == "open":
            out["open"] += n
            if not seen:
                out["new"] += n
            if pending and unlinked:
                out["attention"] += n
                if kind == "pull":
                    out["pull_attention"] += n
    return out


async def counts(session: AsyncSession, project_id: int, kind: str = "issue") -> dict[str, int]:
    out = {}
    for name in ("attention", "new", "open", "linked", "closed"):
        out[name] = await session.scalar(select(func.count(Issue.id)).where(*_where(project_id, Filter(name, kind=kind)))) or 0
    return out


async def get(session: AsyncSession, project_id: int, issue_id: int) -> Issue:
    issue = await session.get(Issue, issue_id)
    if issue is None or issue.project_id != project_id:
        raise NotFound(f"Issue {issue_id} not found")
    return issue


async def comments(session: AsyncSession, issue_id: int) -> list[IssueComment]:
    return list(await session.scalars(select(IssueComment).where(IssueComment.issue_id == issue_id).order_by(IssueComment.created_at, IssueComment.id)))


async def files(session: AsyncSession, issue_id: int) -> list[Attachment]:
    return list(await session.scalars(select(Attachment).where(Attachment.issue_id == issue_id).order_by(Attachment.id)))


async def tasks_of(session: AsyncSession, issues: Sequence[Issue]) -> dict[int, Task]:
    ids = [i.task_id for i in issues if i.task_id]
    if not ids:
        return {}
    return {t.id: t for t in await session.scalars(select(Task).where(Task.id.in_(ids)))}


async def source_names(session: AsyncSession, project_id: int) -> dict[int, IssueSource]:
    return {s.id: s for s in await sources(session, project_id)}


async def set_attention(session: AsyncSession, project_id: int, issue_id: int, pending: bool) -> None:
    issue = await get(session, project_id, issue_id)
    if issue.state != "open" or issue.task_id:
        raise ServiceError("Only open items without a ticket need triage.", 409)
    if pending:
        require_attention(issue)
    else:
        issue.attention_since = None
        issue.seen = True
    await session.commit()
    publish(project_id)


async def mark_seen(session: AsyncSession, project_id: int, ids: Sequence[int]) -> int:
    found = list(await session.scalars(select(Issue).where(Issue.project_id == project_id, Issue.id.in_(list(ids)), Issue.seen.is_(False))))
    for issue in found:
        issue.seen = True
    await session.commit()
    if found:
        publish(project_id)
    return len(found)


async def issues_of_tasks(session: AsyncSession, task_ids: Sequence[int]) -> dict[int, tuple[Issue, IssueSource]]:
    """For TaskOut.issue: per ticket its (first) linked issue."""
    if not task_ids:
        return {}
    rows = await session.execute(select(Issue, IssueSource).join(IssueSource, IssueSource.id == Issue.source_id).where(Issue.task_id.in_(list(task_ids))).order_by(Issue.id))
    out: dict[int, tuple[Issue, IssueSource]] = {}
    for issue, source in rows.all():
        out.setdefault(issue.task_id, (issue, source))
    return out


# --- tickets ----------------------------------------------------------------------------------------------------


def ticket_text(issue: Issue, source: IssueSource, items: list[IssueComment]) -> str:
    """What a new ticket takes over: the issue's text and its latest comments, marked as an outside reporter's."""
    where = f"[{source.name} {_ref(issue)}]({issue.url})" if issue.url else f"{source.name} {_ref(issue)}"
    head = f"From {_what(issue).lower()} {where} by {issue.author or 'someone'} (outside reporter, not the user)."
    pull = issue.pull or {}
    if issue.kind == "pull" and pull.get("head"):
        head += f" Branch `{pull['head']}` into `{pull.get('base') or '?'}`{' (draft)' if pull.get('draft') else ''}."
    parts = [head, truncate(issue.body.strip(), 8000) if issue.body.strip() else "(no text)"]
    incoming = [c for c in items if not c.outgoing]
    if incoming:
        shown = incoming[-MAX_TICKET_COMMENTS:]
        lines = [f"**{c.author or 'someone'}** ({c.created_at:%Y-%m-%d}): {truncate(c.body.strip(), 1500)}" for c in shown]
        more = f"({len(incoming) - len(shown)} older comments in the issue)\n\n" if len(incoming) > len(shown) else ""
        parts.append("**Comments**\n\n" + more + "\n\n".join(lines))
    return "\n\n---\n\n".join(parts)


async def to_ticket(
    session: AsyncSession, project_id: int, issue_id: int, *, title: str = "", priority: str = "medium", status: str = "backlog", labels: list[str] | None = None,
    ticket_number: int | None = None, by_agent_id: int | None = None, by: User | None = None,
) -> Task:  # fmt: skip
    """A new ticket of the issue (or ``ticket_number``'s), linked to it: its files show on the ticket, its later
    comments go there too. With auto replies on, the source hears that it was taken up."""
    issue = await get(session, project_id, issue_id)
    if issue.task_id and (linked := await session.get(Task, issue.task_id)) is not None:
        raise ServiceError(f"Issue {issue.id} is already linked to ticket #{linked.number}.")
    source = await session.get(IssueSource, issue.source_id)
    assert source is not None
    if ticket_number is not None:
        task = await board_service.get_task_by_number(session, project_id, ticket_number)
        await board_service.add_comment(session, task, ticket_text(issue, source, await comments(session, issue.id)), author_kind="agent" if by_agent_id else "user", agent_id=by_agent_id, by=by)
    else:
        task = await board_service.create_task(
            session, project_id, TaskCreate(title=(title.strip() or issue.title)[:300], description=ticket_text(issue, source, await comments(session, issue.id)),
                                            priority=priority, labels=labels or [], status=status), by_agent_id=by_agent_id,
        )  # fmt: skip
    issue.task_id, issue.seen, issue.task_status = task.id, True, task.status
    now = utcnow()
    for attachment in await files(session, issue.id):
        attachment.task_id = task.id
    for comment in await comments(session, issue.id):
        comment.delivered_at = comment.delivered_at or now
    issue.delivered_at = issue.delivered_at or now
    await session.commit()
    await _event(session, issue, source, "ticket", {"ticket": {"number": task.number, "status": task.status}})
    await _github_status(session, issue, source, task.status)
    project = await session.get(Project, project_id)
    if text := template_text(settings(project), issue, "accepted", task):
        await reply(session, issue, text, author="PlainBoard")
    await session.commit()
    await board_service.publish_task(session, task)
    publish(project_id)
    return task


async def take_over(session: AsyncSession, project_id: int, issue_id: int, by: User | None = None) -> tuple[Task, int | None]:
    """A person takes a pull request over: a linked ticket (or the one it has), and its manager is told (returns his
    id, to be woken). Nothing goes to the pull request but its "accepted" template, if one is set."""
    from ..orchestration import inbox
    from . import agents as agent_service

    issue = await get(session, project_id, issue_id)
    if issue.kind != "pull":
        raise ServiceError("Only a pull request is taken over; make a ticket of an issue.", 422)
    task = await session.get(Task, issue.task_id) if issue.task_id else None
    if task is None:
        task = await to_ticket(session, project_id, issue_id, status="todo", by=by)
    if get_config().runnerless:
        return task, None
    source = await session.get(IssueSource, issue.source_id)
    pull = issue.pull or {}
    branch = f" (branch `{pull['head']}` into `{pull.get('base') or '?'}`)" if pull.get("head") else ""
    try:
        manager = await agent_service.get_manager(session, project_id)
    except NotFound:
        return task, None
    who = by.name if by else "The user"
    await inbox.push(session, manager.id, (
        f"{who} wants pull request {source.name if source else ''} {_ref(issue)} {truncate(issue.title, 100)}{branch} taken over: ticket #{task.number}. "
        f"Have it reviewed, finished and landed. Never write to the pull request or its author: only the project's templates do."
    ))  # fmt: skip
    return task, manager.id


async def unlink(session: AsyncSession, project_id: int, issue_id: int) -> None:
    issue = await get(session, project_id, issue_id)
    if issue.task_id is None:
        return
    for attachment in await files(session, issue.id):
        if attachment.task_id == issue.task_id:
            attachment.task_id = None
    task_id = issue.task_id
    issue.task_id, issue.task_status = None, ""
    if issue.state == "open":
        issue.attention_since = None
        require_attention(issue)
    await session.commit()
    await board_service.publish_task_id(session, task_id)
    publish(project_id)


# --- writing outside --------------------------------------------------------------------------------------------


async def _event(session: AsyncSession, issue: Issue, source: IssueSource, kind: str, data: dict[str, Any]) -> IssueEvent | None:
    """An event for the source: GitHub and Gitea only get comments, assignees and (GitHub) issue statuses (the rest has no place there)."""
    if source.kind in POLLED and kind not in ("comment", "assigned", "status"):
        return None
    event = IssueEvent(project_id=issue.project_id, source_id=source.id, issue_id=issue.id, kind=kind, data=data)
    session.add(event)
    await session.commit()
    return event


async def reply(session: AsyncSession, issue: Issue, body: str, *, author: str = "") -> IssueComment:
    """A comment PlainBoard sends to the issue's source (through the outbox)."""
    body = body.strip()[:MAX_BODY]
    if not body:
        raise ServiceError("A reply needs a text.", 422)
    source = await session.get(IssueSource, issue.source_id)
    assert source is not None
    comment = IssueComment(issue_id=issue.id, author=author[:200], body=body, outgoing=True)
    session.add(comment)
    await session.flush()
    await _event(session, issue, source, "comment", {"comment_id": comment.id, "body": body, "author": comment.author})
    publish(issue.project_id)
    return comment


async def assign(session: AsyncSession, issue: Issue, assignee: str = "") -> None:
    """PlainBoard as the issue's assignee: on GitHub the token's account; an api source hears ``assignee``."""
    source = await session.get(IssueSource, issue.source_id)
    assert source is not None
    issue.assigned_at = utcnow()
    await _event(session, issue, source, "assigned", {"assignee": assignee or "PlainBoard"})


async def _github_status(session: AsyncSession, issue: Issue, source: IssueSource, task_status: str) -> None:
    """The linked ticket's status for an open GitHub issue (#269): only the latest waits to be sent, and nothing if
    GitHub has it from PlainBoard already. Done sends nothing: the manager closes the issue (``close``, then GitHub's
    status is "Done")."""
    if source.kind != "github" or issue.kind != "issue" or issue.state != "open":
        return
    await session.execute(delete(IssueEvent).where(IssueEvent.issue_id == issue.id, IssueEvent.kind == "status", IssueEvent.done_at.is_(None)))
    wanted = GITHUB_STATUS.get(str(task_status))
    last = await status_of(session, issue)
    if wanted and not (last and last["sent"] and last["status"] == wanted):
        await _event(session, issue, source, "status", {"status": wanted})


async def status_of(session: AsyncSession, issue: Issue) -> dict[str, Any] | None:
    """What PlainBoard last set as the GitHub issue's status: sent yet, and GitHub's refusal if any (the issue's view shows it)."""
    event = await session.scalar(select(IssueEvent).where(IssueEvent.issue_id == issue.id, IssueEvent.kind == "status").order_by(IssueEvent.id.desc()).limit(1))
    if event is None:
        return None
    return {"status": str(event.data.get("status") or ""), "sent": event.done_at is not None and not event.error, "error": event.error}


async def _status_failed(session: AsyncSession, event: IssueEvent, issue: Issue, error: str) -> None:
    """GitHub refused a status: in the flow log (the issue's view shows it from the event)."""
    await flow_log.record(session, issue.project_id, "issue.status_failed", commit=False, task_id=issue.task_id, issue_id=issue.id, status=event.data.get("status"), error=error[:300])


CLOSE_REASONS = ("completed", "not_planned")


async def close(session: AsyncSession, issue: Issue, *, reason: str = "completed", text: str = "", author: str = "", transport: httpx.AsyncBaseTransport | None = None) -> None:
    """The manager closes an issue of a GitHub (or Gitea) source at once (#266), with its token, an optional closing comment
    first; GitHub's refusal comes back as a ServiceError. A pull request is closed without a merge and without a
    comment (PlainBoard writes nothing to it but its templates). Api sources (no state to set) are refused."""
    what = _what(issue)
    if issue.kind == "pull" and text.strip():
        raise ServiceError("A pull request is closed without a comment: nothing of yours is written to it or its author.", 422)
    source = await session.get(IssueSource, issue.source_id)
    assert source is not None
    if source.kind not in POLLED:
        raise ServiceError(f"{what} {issue.id} comes from the api source {source.name!r}: PlainBoard cannot close it there (its own system closes it).")
    if issue.state != "open":
        raise ServiceError(f"{what} {issue.id} is already {'merged' if (issue.pull or {}).get('merged') else issue.state}.")
    if reason not in CLOSE_REASONS:
        raise ServiceError(f"The reason is one of {', '.join(CLOSE_REASONS)}.", 422)
    number, text, now = issue.number or issue.external_id, text.strip()[:MAX_BODY], utcnow()
    try:
        async with await client(session, source, transport) as gh:
            if text:
                answer = await gh.comment(source.repo, number, text)
                session.add(IssueComment(
                    issue_id=issue.id, author=author[:200], body=text, outgoing=True, external_id=str(answer.get("id") or "") or None,
                    url=str(answer.get("html_url") or ""), sent_at=now,
                ))  # fmt: skip
                await session.commit()
            await gh.close(source.repo, number, reason, pull=issue.kind == "pull")
    except GitHubError as exc:
        raise ServiceError(f"{LABELS[source.kind]} did not close {what.lower()} {issue.id}{' (the comment was posted)' if text else ''}: {exc}", 502) from exc
    issue.state = "closed"
    issue.attention_since = None
    if (issue.pull or {}).get("news"):  # a finished ticket's notice not told yet needs nobody any more
        if issue.kind == "pull":
            rest = [x for x in issue.pull["news"] if x != DONE_NEWS]
            issue.pull = {**{k: v for k, v in issue.pull.items() if k != "news"}, **({"news": rest} if rest else {})}
            issue.delivered_at = issue.delivered_at if rest else issue.delivered_at or now
        else:
            issue.pull = None
    await session.commit()
    publish(issue.project_id)


async def events_after(session: AsyncSession, source: IssueSource, after: int, limit: int = 100) -> list[tuple[IssueEvent, Issue]]:
    """An api source's events after its cursor; what it reads counts as sent."""
    rows = (await session.execute(
        select(IssueEvent, Issue).join(Issue, Issue.id == IssueEvent.issue_id).where(IssueEvent.source_id == source.id, IssueEvent.id > after).order_by(IssueEvent.id).limit(limit)
    )).all()  # fmt: skip
    now = utcnow()
    comment_ids = [e.data.get("comment_id") for e, _ in rows if e.kind == "comment" and e.data.get("comment_id")]
    for event, _ in rows:
        event.done_at = event.done_at or now
    if comment_ids:
        for comment in await session.scalars(select(IssueComment).where(IssueComment.id.in_(comment_ids), IssueComment.sent_at.is_(None))):
            comment.sent_at = now
    if rows:
        await session.commit()
    return [(e, i) for e, i in rows]


def event_out(event: IssueEvent, issue: Issue) -> dict[str, Any]:
    return {"id": event.id, "kind": event.kind, "issue_external_id": issue.external_id, "issue_id": issue.id, "at": event.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"), **event.data}


# --- the watcher's work (orchestration/issues.py) -----------------------------------------------------------------


async def token(session: AsyncSession, source: IssueSource) -> str | None:
    """The source's own token, else (GitHub) the named repository's, else the project's or the installation's GitHub
    token. A Gitea source has only its own."""
    from . import permissions

    if (own := decrypt(source.token_enc)) or source.kind != "github":
        return own
    if source.repository_id and (repository := await session.get(Repository, source.repository_id)) is not None:
        if repository.auth == "token" and (own := decrypt(repository.token_enc)):
            return own
    project = await session.get(Project, source.project_id)
    return (await permissions.credentials(session, project)).github_token if project else None


async def due_sources(session: AsyncSession, now: datetime) -> list[IssueSource]:
    return list(await session.scalars(
        select(IssueSource).where(IssueSource.kind.in_(POLLED), IssueSource.enabled.is_(True), or_(IssueSource.sync_due_at.is_(None), IssueSource.sync_due_at <= now))
    ))  # fmt: skip


def _number(item: dict[str, Any]) -> str:
    url = str(item.get("issue_url") or "")
    return url.rsplit("/", 1)[-1] if url else ""


def _issue_in(item: dict[str, Any], pull: dict[str, Any] | None = None) -> IssueIn:
    """A GitHub issue or pull request (from the issues or the pulls list) as PlainBoard takes it."""
    is_pull = "pull_request" in item or pull is not None
    if is_pull and pull is None:
        pull = {"draft": bool(item.get("draft")), "merged": bool((item.get("pull_request") or {}).get("merged_at"))}
    return IssueIn(
        external_id=str(item["number"]), number=str(item["number"]), title=item.get("title") or "(no title)", body=item.get("body") or "",
        author=(item.get("user") or {}).get("login") or "", url=item.get("html_url") or "", state=item.get("state") or "open",
        labels=[str(lab.get("name") if isinstance(lab, dict) else lab) for lab in item.get("labels") or []],
        assignee=", ".join(a.get("login") or "" for a in item.get("assignees") or []), created_at=parse_time(item.get("created_at")),
        updated_at=parse_time(item.get("updated_at")), kind="pull" if is_pull else "issue", pull=pull,
    )  # fmt: skip


async def sync(session: AsyncSession, source: IssueSource, gh: GitHub, now: datetime) -> tuple[int, int]:
    """One read of a GitHub source: changed issues (and pull requests), then new comments; with pull requests their
    open ones, new reviews and checks. Returns (issues, comments) new."""
    etags = dict(source.etags or {})
    new_issues = new_comments = 0
    changed_pulls: list[str] = []
    page = await gh.issues(source.repo, source.issues_since, etags.get("issues", ""), pulls=source.pulls)
    if not page.unchanged:
        newest = source.issues_since
        for item in page.items:
            data = _issue_in(item)
            if _removed(source, data):
                continue
            _, created = await upsert_issue(session, source, data, commit=False)
            new_issues += created
            if data.kind == "pull":
                changed_pulls.append(data.external_id)
            if data.updated_at and (newest is None or data.updated_at > newest):
                newest = data.updated_at
        source.issues_since = newest or now
        etags["issues"] = page.etag
    if source.pulls:
        new_issues += await _sync_pulls(session, source, gh, etags, changed_pulls)
    since = source.comments_since or (now - FIRST_COMMENTS)
    page = await gh.comments(source.repo, since, etags.get("comments", ""))
    if not page.unchanged:
        newest = since
        known = {i.external_id: i for i in await session.scalars(select(Issue).where(Issue.source_id == source.id, Issue.external_id.in_({_number(c) for c in page.items})))}
        for item in page.items:
            updated = parse_time(item.get("updated_at"))
            if updated and updated > newest:
                newest = updated
            issue = known.get(_number(item))
            if issue is None or not (item.get("body") or "").strip():
                continue  # a pull request's comment (not read), or one of an issue not read (closed before the first read)
            _, created = await add_incoming_comment(session, issue, CommentIn(
                body=item.get("body") or "", author=(item.get("user") or {}).get("login") or "", external_id=str(item.get("id")), url=item.get("html_url") or "",
                created_at=parse_time(item.get("created_at")), updated_at=updated,
            ), commit=False)  # fmt: skip
            new_comments += created
        source.comments_since = newest
        etags["comments"] = page.etag
    source.etags = etags
    source.last_sync_at, source.last_error, source.failures = now, "", 0
    source.sync_due_at = now + POLL_EVERY
    await session.commit()
    publish(source.project_id)
    return new_issues, new_comments


REVIEW_WORDS = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested", "COMMENTED": "commented", "DISMISSED": "dismissed"}


async def _sync_pulls(session: AsyncSession, source: IssueSource, gh: GitHub, etags: dict[str, Any], changed: list[str]) -> int:
    """The open pull requests (their branches and head commit; new ones too, e.g. once reading them was turned on),
    the reviews of the changed ones, and the checks of the open ones (ETags: unchanged costs no rate limit).
    Returns how many are new."""
    new = 0
    page = await gh.open_pulls(source.repo, etags.get("pulls", ""))
    if not page.unchanged:
        for item in page.items:
            pull = {"head": str((item.get("head") or {}).get("ref") or ""), "base": str((item.get("base") or {}).get("ref") or ""),
                    "sha": str((item.get("head") or {}).get("sha") or ""), "draft": bool(item.get("draft")), "merged": False}  # fmt: skip
            if _removed(source, data := _issue_in(item, pull)):
                continue
            _, created = await upsert_issue(session, source, data, commit=False)
            new += created
        etags["pulls"] = page.etag
    known = {i.external_id: i for i in await session.scalars(select(Issue).where(Issue.source_id == source.id, Issue.kind == "pull", Issue.external_id.in_(changed)))}
    for number in list(dict.fromkeys(reversed(changed)))[:MAX_REVIEW_READS]:  # newest change first
        if (issue := known.get(number)) is None:
            continue
        for review in await gh.reviews(source.repo, number):
            word = REVIEW_WORDS.get(str(review.get("state") or ""))
            body = str(review.get("body") or "").strip()
            if word is None or (word in ("commented", "dismissed") and not body):
                continue  # pending, or only line comments
            at = parse_time(review.get("submitted_at"))
            await add_incoming_comment(session, issue, CommentIn(
                body=f"**Review: {word}**" + (f"\n\n{body}" if body else ""), author=(review.get("user") or {}).get("login") or "", external_id=f"review-{review.get('id')}",
                url=review.get("html_url") or "", created_at=at, updated_at=at,
            ), commit=False)  # fmt: skip
    open_pulls = await session.scalars(
        select(Issue).where(Issue.source_id == source.id, Issue.kind == "pull", Issue.state == "open").order_by(Issue.external_updated_at.desc()).limit(MAX_CHECK_READS)
    )
    for issue in list(open_pulls):
        pull = dict(issue.pull or {})
        if not pull.get("sha"):
            continue
        runs, etag = await gh.checks(source.repo, pull["sha"], pull.get("checks_etag", "") if pull.get("checks_sha") == pull["sha"] else "")
        if runs is None:
            continue
        state = checks_state(runs)
        before = pull.get("checks", "")
        pull.update(checks=state, checks_etag=etag, checks_sha=pull["sha"])
        if state == "failure" and before != state and not issue.attention_since:
            issue.attention_since = utcnow()
            pull["checks_only"] = True
        elif state == "success" and pull.pop("checks_only", False):
            issue.attention_since = None
        issue.pull = pull
        if state != before and state in ("success", "failure"):
            news(issue, "checks passed" if state == "success" else "checks failing")
    return new


async def check_gone(session: AsyncSession, source: IssueSource, gh: GitHub, now: datetime) -> int:
    """Every GONE_EVERY: the open issues and pull requests PlainBoard knows that GitHub's open list lacks are read one
    by one; deleted (410) or missing (404) ones go here too (``_remove``: a linked ticket stays). Only once the list
    and the repository itself were read: a token that can't see them never removes anything. Returns how many went."""
    if source.gone_checked_at is None or now - source.gone_checked_at < GONE_EVERY:
        if source.gone_checked_at is None:  # the first read just brought the open ones: the first look comes later
            source.gone_checked_at = now
            await session.commit()
        return 0
    source.gone_checked_at = now
    gone: list[Issue] = []
    try:
        page = await gh.open_issues(source.repo)
        listed = {str(item.get("number")) for item in page.items}
        known = await session.scalars(select(Issue).where(Issue.source_id == source.id, Issue.state == "open").order_by(Issue.id))
        missing = [issue for issue in known if issue.external_id not in listed][:MAX_GONE_READS] if page.complete else []
        if missing:
            repository = await gh.repository(source.repo)
            if not repository.get("id") or str(repository.get("full_name") or "").lower() != source.repo.lower() or repository.get("has_issues") is False:
                missing = []  # moved, renamed or without issues: nothing is concluded
        for issue in missing:
            status, data = await gh.issue(source.repo, issue.number or issue.external_id)
            if status == 404 or (status == 410 and "disabled" not in str(data.get("message") or "").lower()):
                gone.append(issue)
            elif status == 200 and data.get("number"):
                await upsert_issue(session, source, _issue_in(data), commit=False)  # closed meanwhile
    except GitHubError as exc:
        log.info("Issue source %s: deleted issues could not be looked for: %s", source.id, exc)
        gone = []
    task_ids = await _remove(session, gone, source, f"was deleted on {LABELS[source.kind]}") if gone else []
    await session.commit()
    for task_id in task_ids:
        await board_service.publish_task_id(session, task_id)
    if gone:
        publish(source.project_id)
    return len(gone)


def checks_state(runs: list[dict[str, Any]]) -> str:
    """success, failure, pending, or "" without checks."""
    if not runs:
        return ""
    if any(r.get("conclusion") in ("failure", "timed_out", "cancelled", "action_required", "startup_failure") for r in runs):
        return "failure"
    return "pending" if any(r.get("status") != "completed" for r in runs) else "success"


async def failed(session: AsyncSession, source_id: int, error: GitHubError | Exception, now: datetime) -> None:
    """Recorded on the source; the next try waits longer each time (at most MAX_BACKOFF)."""
    await session.rollback()
    source = await session.get(IssueSource, source_id)
    if source is None:
        return
    source.failures += 1
    source.last_error = str(error)[:500] or type(error).__name__
    wait = min(POLL_EVERY * (2 ** min(source.failures, 6)), MAX_BACKOFF)
    retry_at = getattr(error, "retry_at", None)
    source.sync_due_at = max(now + wait, retry_at) if retry_at else now + wait
    await session.commit()
    publish(source.project_id)


async def pending_pushes(session: AsyncSession, now: datetime | None = None) -> list[tuple[IssueEvent, Issue, IssueSource]]:
    """What waits for GitHub; a status only once it settled (``STATUS_SETTLE``)."""
    settled = (now or utcnow()) - STATUS_SETTLE
    rows = await session.execute(
        select(IssueEvent, Issue, IssueSource).join(Issue, Issue.id == IssueEvent.issue_id).join(IssueSource, IssueSource.id == IssueEvent.source_id)
        .where(IssueSource.kind.in_(POLLED), IssueSource.enabled.is_(True), IssueEvent.done_at.is_(None), IssueEvent.tries < MAX_TRIES,
               or_(IssueEvent.kind != "status", IssueEvent.created_at <= settled)).order_by(IssueEvent.id).limit(50)
    )  # fmt: skip
    return [(e, i, s) for e, i, s in rows.all()]


async def push(session: AsyncSession, event: IssueEvent, issue: Issue, source: IssueSource, gh: GitHub, now: datetime) -> None:
    """One outbox event to GitHub. Raises GitHubError (the caller counts the try)."""
    number = issue.number or issue.external_id
    if event.kind == "comment":
        answer = await gh.comment(source.repo, number, str(event.data.get("body") or ""))
        if (comment := await session.get(IssueComment, event.data.get("comment_id"))) is not None:
            comment.external_id, comment.url, comment.sent_at = str(answer.get("id") or "") or None, str(answer.get("html_url") or ""), now
    elif event.kind == "assigned":
        if not source.login:
            source.login = await gh.login()
        if source.login:
            await gh.assign(source.repo, number, source.login)
            issue.assignee = ", ".join(x for x in {*filter(None, issue.assignee.split(", ")), source.login})
    elif event.kind == "status" and issue.task_id is not None and issue.state == "open":  # unlinked or closed since: nothing to set
        wanted = str(event.data.get("status") or "")
        got = await gh.set_status(source.repo, number, wanted)
        if got != wanted:  # GitHub ignores a status where the repository has none: told, not tried again
            error = f"GitHub kept the status {got!r}" if got else "GitHub set no status: issue statuses are not on for this repository (a GitHub preview)"
            event.done_at, event.error = now, error
            await _status_failed(session, event, issue, error)
            await session.commit()
            publish(issue.project_id)
            return
    event.done_at, event.error = now, ""
    await session.commit()
    publish(issue.project_id)


async def push_failed(session: AsyncSession, event_id: int, error: Exception) -> None:
    await session.rollback()
    event = await session.get(IssueEvent, event_id)
    if event is None:
        return
    event.tries += 1
    event.error = str(error)[:300] or type(error).__name__
    if event.kind == "status" and event.tries == 1 and (issue := await session.get(Issue, event.issue_id)) is not None:
        await _status_failed(session, event, issue, event.error)
        publish(issue.project_id)
    await session.commit()


async def follow_tickets(session: AsyncSession) -> int:
    """Linked tickets whose status changed: the source hears it, with a template reply if the project wants one;
    and PlainBoard becomes the assignee once an agent works on it (if wanted). Returns how many changed."""
    rows = (await session.execute(select(Issue, Task).join(Task, Task.id == Issue.task_id).where(Issue.task_id.is_not(None)))).all()
    changed = 0
    conf_of: dict[int, dict[str, Any]] = {}
    for issue, task in rows:
        if issue.project_id not in conf_of:
            project = await session.get(Project, issue.project_id)
            conf_of[issue.project_id] = settings(project)
        conf = conf_of[issue.project_id]
        if conf["set_assignee"] and issue.assigned_at is None and issue.state == "open":  # a pull request taken over too
            if await session.scalar(select(Assignment.id).where(Assignment.task_id == task.id).limit(1)) is not None:
                await assign(session, issue, "PlainBoard")
        if task.status == issue.task_status:
            continue
        before, issue.task_status = issue.task_status, task.status
        source = await session.get(IssueSource, issue.source_id)
        await _event(session, issue, source, "ticket", {"ticket": {"number": task.number, "status": task.status}})
        await _github_status(session, issue, source, task.status)
        template = {TaskStatus.IN_PROGRESS: "in_progress", TaskStatus.DONE: "done"}.get(task.status)
        if template and before != task.status and (text := template_text(conf, issue, template, task)):
            await reply(session, issue, text, author="PlainBoard")
        if task.status == TaskStatus.DONE and issue.state == "open":  # the manager hears it with the next note (#266)
            if issue.kind == "pull":
                pull = issue.pull or {}
                issue.pull = {**pull, "news": [*[x for x in pull.get("news") or [] if x != DONE_NEWS], DONE_NEWS][-6:]}
            else:
                issue.pull = {"news": [DONE_NEWS]}
            issue.delivered_at = None
        changed += 1
    await session.commit()
    return changed


async def undelivered(session: AsyncSession) -> dict[int, tuple[list[Issue], list[tuple[IssueComment, Issue]]]]:
    """Per project: issues and incoming comments no manager was told of yet."""
    found: dict[int, tuple[list[Issue], list[tuple[IssueComment, Issue]]]] = {}
    for issue in await session.scalars(select(Issue).where(Issue.delivered_at.is_(None)).order_by(Issue.id)):
        found.setdefault(issue.project_id, ([], []))[0].append(issue)
    rows = await session.execute(
        select(IssueComment, Issue).join(Issue, Issue.id == IssueComment.issue_id).where(IssueComment.delivered_at.is_(None), IssueComment.outgoing.is_(False)).order_by(IssueComment.id)
    )
    for comment, issue in rows.all():
        found.setdefault(issue.project_id, ([], []))[1].append((comment, issue))
    return found


HOW = "list_issues, get_issue for a text, issue_to_ticket where work follows. Nothing becomes a ticket by itself."
HOW_DONE = "get_issue to check each is really resolved, then close_issue (where the project lets you write to issues)."
DONE_NEWS = "ticket done"
HOW_PULLS = (
    "list_issues kind=pull, get_issue to read; issue_to_ticket takes one over, close_issue closes one without merging "
    "(where the project lets you write to issues). Never write to them or their authors."
)


def done_notice(issue: Issue) -> bool:
    """An issue or pull request whose linked ticket is done, its manager not told yet (#266)."""
    return DONE_NEWS in ((issue.pull or {}).get("news") or [])


def _pull_news(issue: Issue) -> list[str]:
    """A pull request's changes to tell, but a done ticket (told with the done ones)."""
    return [x for x in (issue.pull or {}).get("news") or [] if x != DONE_NEWS]


def note(issues: list[Issue], items: list[tuple[IssueComment, Issue]], tickets: dict[int, int], sources: dict[int, str] | None = None) -> str:
    """The manager's note of a bundle: lines for a few, counts for many; never a text. Pull requests in their own
    part, open issues and pull requests whose ticket is done in theirs (one closed meanwhile needs nobody)."""
    pulls = [i for i in issues if i.kind == "pull" and (_pull_news(i) or not done_notice(i))]
    pull_items = [(c, i) for c, i in items if i.kind == "pull"]
    done = [i for i in issues if done_notice(i) and i.state == "open"]
    issues = [i for i in issues if i.kind != "pull" and not done_notice(i)]
    items = [(c, i) for c, i in items if i.kind != "pull"]
    out = []
    if issues or items:
        out.append("Issues: " + _bundle(issues, items, tickets) + f"\n{HOW}")
    if done:
        shown = done[:10]
        lines = "\n".join(f"- {i.id} {(sources or {}).get(i.source_id, '?')} {'pull request ' if i.kind == 'pull' else ''}{_ref(i)} {truncate(i.title, 100)} (ticket #{tickets.get(i.task_id or 0, '?')})" for i in shown)
        more = f"\n(+{len(done) - len(shown)} more: list_issues filter=linked)" if len(done) > len(shown) else ""
        out.append(f"Issues whose ticket is done, still open:\n{lines}{more}\n{HOW_DONE}")
    if pulls or pull_items:
        changed = [i for i in pulls if _pull_news(i)]
        fresh = [i for i in pulls if not (i.pull or {}).get("news")]
        text = _bundle(fresh, pull_items, tickets, "pull requests")
        if changed:
            shown = changed[:10]
            text += (" " if text else "") + "Changed: " + "; ".join(f"{i.id} #{i.number} {', '.join(_pull_news(i))}" for i in shown)
            text += f" (+{len(changed) - len(shown)} more)." if len(changed) > len(shown) else "."
        out.append("Pull requests: " + text + f"\n{HOW_PULLS}")
    return "\n".join(out)


def _bundle(issues: list[Issue], items: list[tuple[IssueComment, Issue]], tickets: dict[int, int], what: str = "issues") -> str:
    parts = []
    if issues:
        if len(issues) <= 8:
            parts.append(f"{len(issues)} new:\n" + "\n".join(f"- {i.id} {_ref(i)} {truncate(i.title, 100)} ({i.author or '?'}, {i.state})" for i in issues))
        else:
            parts.append(f"{len(issues)} new ({sum(1 for i in issues if i.state == 'open')} open).")
    if items:
        on_tickets = sorted({tickets[i.task_id] for _, i in items if i.task_id in tickets})
        unlinked = {i.id for _, i in items if not i.task_id}
        line = f"{len(items)} new comments"
        if unlinked:
            line += f" on {len(unlinked)} {what} without a ticket ({', '.join(str(x) for x in sorted(unlinked)[:10])})"
        if on_tickets:
            line += f"{';' if unlinked else ''} on linked tickets {', '.join(f'#{n}' for n in on_tickets[:10])} (copied there)"
        parts.append(line + ".")
    return " ".join(parts)


async def mark_delivered(session: AsyncSession, issues: list[Issue], items: list[tuple[IssueComment, Issue]], now: datetime) -> None:
    for issue in issues:
        issue.delivered_at = now
        if (issue.pull or {}).get("news"):
            issue.pull = {k: v for k, v in issue.pull.items() if k != "news"} if issue.kind == "pull" else None
    for comment, _ in items:
        comment.delivered_at = now
    await session.commit()


async def tidy(session: AsyncSession, now: datetime) -> None:
    """Events done or given up a while ago go."""
    await session.execute(delete(IssueEvent).where(IssueEvent.created_at < now - EVENTS_KEPT, or_(IssueEvent.done_at.is_not(None), IssueEvent.tries >= MAX_TRIES)))
    await session.commit()
