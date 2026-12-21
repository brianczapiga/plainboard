"""Issues (#252, services/issues.py): issues of outside systems, turned into linked tickets.

From outside, with an "api" source's key (``Authorization: Bearer pbi_...``; the source follows from the key):
- ``POST /api/v1/issues``: JSON ``{external_id, title, body, author, url, state: open|closed, labels}``: made or
  updated by ``external_id`` → ``{id, created}`` (201 new, 200 updated).
- ``POST /api/v1/issues/{external_id}/comments``: JSON ``{body, author, external_id}`` or multipart with the same
  fields and files (``file``) → ``{id, created, files}``.
- ``POST /api/v1/issues/{external_id}/files``: multipart ``file`` (up to 10) → ``{files, files_skipped}``.
- ``GET /api/v1/issues/{external_id}``: the issue with its comments and its ticket's number and status.
- ``GET /api/v1/issue-events?after=<cursor>&limit=``: what PlainBoard tells the source, oldest first:
  ``{events: [{id, kind: comment|ticket|assigned, issue_external_id, issue_id, at, body?, author?, ticket?: {number,
  status}, assignee?}], cursor}``. Keep ``cursor`` and ask with it next time.
- ``POST /api/v1/issue-sources/{id}/github``: a GitHub source's webhook (signed with its secret): reads it at once.
- ``POST /api/v1/issue-sources/{id}/gitea``: the same for a Gitea source (#283; ``X-Gitea-Signature``).

For people (services/access.py): sources (owners make, change and delete them, and set a GitHub or Gitea source's own token,
which is never shown again: only whether one is set and its account), issues and pull requests (``kind``), tickets
of them, replies, taking a pull request over (its manager is told and woken) and the project's settings.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from ..models import Issue, IssueComment, IssueSource, Task
from ..schemas import (
    AttachmentOut, IssueAttentionIn, IssueCommentOut, IssueDetail, IssueIdsIn, IssueOut, IssuePage, IssueReplyIn, IssueSettingsIn, IssueSettingsOut, IssueSourceIn, IssueSourceOut,
    IssueGithubStatus, IssuePull, IssueSourcePatch, IssueTicketIn, TaskOut,
)  # fmt: skip
from ..services import board as board_service
from ..services import issues as issue_service
from ..services import pipelines as pipeline_service
from ..services import projects as project_service
from ..services.errors import ServiceError
from .deps import Runs, Session, Who
from .docs_public import _origin

router = APIRouter(prefix="/api", tags=["issues"])

ISSUE_FIELDS = ("external_id", "title", "body", "author", "url", "state")
COMMENT_FIELDS = ("body", "author", "external_id", "url")


async def _body(request: Request, fields: tuple[str, ...]) -> tuple[dict, list[issue_service.Upload]]:
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind in ("multipart/form-data", "application/x-www-form-urlencoded"):
        form = await request.form(max_files=issue_service.MAX_FILES + 1)
        values: dict = {}
        for name in fields:
            value = form.get(name)
            if isinstance(value, UploadFile):
                value = (await value.read(issue_service.MAX_BODY * 4 + 1)).decode("utf-8", "replace")
            values[name] = value or ""
        if labels := form.getlist("labels"):
            values["labels"] = [str(x) for x in labels if isinstance(x, str)]
        uploads = [issue_service.Upload(f.filename or "file", f.content_type or "application/octet-stream", f.file) for f in form.getlist("file") if isinstance(f, UploadFile)]
        return values, uploads
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        raise ServiceError("The body is neither JSON nor a form.", 422) from None
    if not isinstance(body, dict):
        raise ServiceError("The body must be a JSON object.", 422)
    values = {name: str(body.get(name) or "") for name in fields}
    if isinstance(body.get("labels"), list):
        values["labels"] = [str(x) for x in body["labels"]]
    return values, []


@router.post("/v1/issues")
async def send_issue(request: Request, session: Session) -> JSONResponse:
    source = await issue_service.sender(session, request.headers.get("authorization"))
    values, uploads = await _body(request, ISSUE_FIELDS)
    issue, created = await issue_service.upsert_issue(session, source, issue_service.IssueIn(**{k: v for k, v in values.items()}))
    answer: dict = {"id": issue.id, "created": created}
    if uploads:
        stored, skipped = await issue_service.add_files(session, issue, uploads)
        answer["files"] = len(stored)
        if skipped:
            answer["files_skipped"] = skipped
    return JSONResponse(answer, status_code=201 if created else 200)


@router.post("/v1/issues/{external_id}/comments")
async def send_comment(external_id: str, request: Request, session: Session) -> JSONResponse:
    source = await issue_service.sender(session, request.headers.get("authorization"))
    issue = await issue_service.find_issue(session, source, external_id)
    values, uploads = await _body(request, COMMENT_FIELDS)
    comment, created = await issue_service.add_incoming_comment(session, issue, issue_service.CommentIn(**values))
    stored, skipped = await issue_service.add_files(session, issue, uploads, comment) if uploads else ([], 0)
    answer: dict = {"id": comment.id, "created": created, "files": len(stored)}
    if skipped:
        answer["files_skipped"] = skipped
    return JSONResponse(answer, status_code=201 if created else 200)


@router.post("/v1/issues/{external_id}/files")
async def send_files(external_id: str, request: Request, session: Session) -> JSONResponse:
    source = await issue_service.sender(session, request.headers.get("authorization"))
    issue = await issue_service.find_issue(session, source, external_id)
    _, uploads = await _body(request, ())
    if not uploads:
        raise ServiceError("No file: send them as multipart, field file.", 422)
    stored, skipped = await issue_service.add_files(session, issue, uploads)
    return JSONResponse({"files": len(stored), "files_skipped": skipped}, status_code=201)


@router.get("/v1/issues/{external_id}")
async def read_issue(external_id: str, request: Request, session: Session) -> dict:
    source = await issue_service.sender(session, request.headers.get("authorization"))
    issue = await issue_service.find_issue(session, source, external_id)
    task = await session.get(Task, issue.task_id) if issue.task_id else None
    items = await issue_service.comments(session, issue.id)
    return {
        "id": issue.id, "external_id": issue.external_id, "title": issue.title, "body": issue.body, "state": issue.state, "author": issue.author, "url": issue.url,
        "labels": issue.labels, "assignee": issue.assignee, "ticket": {"number": task.number, "status": task.status} if task else None,
        "comments": [{"id": c.id, "external_id": c.external_id, "author": c.author, "body": c.body, "outgoing": c.outgoing, "at": c.created_at.strftime("%Y-%m-%dT%H:%M:%SZ")} for c in items],
    }  # fmt: skip


@router.get("/v1/issue-events")
async def read_events(request: Request, session: Session, after: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=500)) -> dict:
    source = await issue_service.sender(session, request.headers.get("authorization"))
    rows = await issue_service.events_after(session, source, after, limit)
    return {"events": [issue_service.event_out(e, i) for e, i in rows], "cursor": rows[-1][0].id if rows else after}


@router.post("/v1/issue-sources/{source_id}/github", status_code=204)
async def github_webhook(source_id: int, request: Request, session: Session, pipelines: bool = False) -> Response:
    source = await session.get(IssueSource, source_id)
    body = await request.body()
    if source is None or source.kind != "github" or not issue_service.webhook_valid(source, body, request.headers.get("x-hub-signature-256")):
        raise ServiceError("Unknown source or wrong signature.", 401)
    event = request.headers.get("x-github-event")
    if source.enabled and pipelines and event == "workflow_run":
        await pipeline_service.receive(session, source, body)
    if event in ("issues", "issue_comment", "pull_request", "pull_request_review", "check_run") and source.enabled:
        await issue_service.poke(session, source)
    return Response(status_code=204)


@router.post("/v1/issue-sources/{source_id}/gitea", status_code=204)
async def gitea_webhook(source_id: int, request: Request, session: Session, pipelines: bool = False) -> Response:
    """Gitea signs with ``X-Gitea-Signature`` (the hex HMAC-SHA256 of the body); its events of issues, pull requests,
    their reviews and comments, and commit statuses or Actions runs make the next read come at once."""
    source = await session.get(IssueSource, source_id)
    body = await request.body()
    signature = request.headers.get("x-gitea-signature")
    if source is None or source.kind != "gitea" or not issue_service.webhook_valid(source, body, f"sha256={signature}" if signature else None):
        raise ServiceError("Unknown source or wrong signature.", 401)
    event = request.headers.get("x-gitea-event") or ""
    if source.enabled and pipelines and event == "workflow_run":
        await pipeline_service.receive(session, source, body)
    if (event.startswith(("issue", "pull_request")) or event in ("status", "workflow_run", "workflow_job")) and source.enabled:
        await issue_service.poke(session, source)
    return Response(status_code=204)


# --- for people ------------------------------------------------------------------------------------------------------


async def _source_outs(session, request: Request, project_id: int, items: list[IssueSource]) -> list[IssueSourceOut]:  # noqa: ANN001
    counts = await issue_service.counts_by_source(session, project_id)
    origin = _origin(request)
    out = []
    for s in items:
        c = counts.get(s.id, {})
        out.append(IssueSourceOut(
            id=s.id, kind=s.kind, name=s.name, repo=s.repo, base_url=s.base_url, repository_id=s.repository_id, enabled=s.enabled, last_sync_at=s.last_sync_at, last_error=s.last_error,
            issue_count=c.get("issues", 0), open_count=c.get("open", 0), new_count=c.get("new", 0), hint=s.hint, created_at=s.created_at,
            webhook_url=f"{origin}/api/v1/issue-sources/{s.id}/{s.kind}" if s.kind in issue_service.POLLED else "",
            token_set=bool(s.token_enc), token_login=s.login if s.token_enc else "", pulls=s.pulls,
        ))  # fmt: skip
    return out


@router.get("/projects/{project_id}/issue-sources", response_model=list[IssueSourceOut])
async def list_sources(project_id: int, request: Request, session: Session) -> list[IssueSourceOut]:
    return await _source_outs(session, request, project_id, await issue_service.sources(session, project_id))


@router.get("/projects/{project_id}/issue-sources/gitea-instances", response_model=list[str])
async def gitea_instances(project_id: int, session: Session) -> list[str]:
    """The Gitea installations an admin trusts (#283): only their repositories can be connected."""
    return await issue_service.trusted_bases(session)


@router.post("/projects/{project_id}/issue-sources", response_model=IssueSourceOut, status_code=201)
async def create_source(project_id: int, body: IssueSourceIn, request: Request, session: Session, who: Who) -> IssueSourceOut:
    """The answer carries the secret (an api source's key, a GitHub source's webhook secret), this once."""
    source, secret = await issue_service.create_source(
        session, project_id, body.kind, body.name, repo=body.repo, repository_id=body.repository_id, created_by=who.name, token=body.token or "",
        pulls=body.pulls, base_url=body.base_url, transport=request.app.state.issues.transport,
    )  # fmt: skip
    (out,) = await _source_outs(session, request, project_id, [source])
    return out.model_copy(update={"secret": secret})


@router.patch("/projects/{project_id}/issue-sources/{source_id}", response_model=IssueSourceOut)
async def update_source(project_id: int, source_id: int, body: IssueSourcePatch, request: Request, session: Session) -> IssueSourceOut:
    source = await issue_service.update_source(
        session, await issue_service.get_source(session, project_id, source_id), name=body.name, enabled=body.enabled, token=body.token,
        pulls=body.pulls, transport=request.app.state.issues.transport,
    )  # fmt: skip
    return (await _source_outs(session, request, project_id, [source]))[0]


@router.delete("/projects/{project_id}/issue-sources/{source_id}", status_code=204)
async def delete_source(project_id: int, source_id: int, session: Session) -> Response:
    await issue_service.delete_source(session, await issue_service.get_source(session, project_id, source_id))
    return Response(status_code=204)


@router.post("/projects/{project_id}/issue-sources/{source_id}/secret")
async def renew_secret(project_id: int, source_id: int, session: Session) -> dict[str, str]:
    return {"secret": await issue_service.renew_secret(session, await issue_service.get_source(session, project_id, source_id))}


@router.post("/projects/{project_id}/issue-sources/{source_id}/sync", status_code=204)
async def sync_source(project_id: int, source_id: int, session: Session) -> Response:
    source = await issue_service.get_source(session, project_id, source_id)
    if source.kind not in issue_service.POLLED:
        raise ServiceError("Only a GitHub or Gitea source is read by PlainBoard; an api source sends its issues itself.")
    await issue_service.poke(session, source)
    return Response(status_code=204)


async def _outs(session, project_id: int, items: list[Issue]) -> list[IssueOut]:  # noqa: ANN001
    sources = await issue_service.source_names(session, project_id)
    tasks = await issue_service.tasks_of(session, items)
    out = []
    for i in items:
        source, task = sources[i.source_id], tasks.get(i.task_id or 0)
        out.append(IssueOut(
            attention_since=i.attention_since if i.state == "open" and not i.task_id else None,
            id=i.id, source_id=i.source_id, source_name=source.name, source_kind=source.kind, number=i.number, title=i.title, state=i.state, new=issue_service.is_new(i),
            author=i.author, url=i.url, labels=i.labels or [], assignee=i.assignee, comment_count=i.comment_count, task_id=i.task_id,
            task_number=task.number if task else None, task_status=task.status if task else None,
            created_at=i.external_created_at or i.created_at, updated_at=i.external_updated_at or i.updated_at, kind=i.kind,
            pull=IssuePull(**{k: v for k, v in (i.pull or {}).items() if k in IssuePull.model_fields}) if i.kind == "pull" else None,
        ))  # fmt: skip
    return out


@router.get("/projects/{project_id}/issues", response_model=IssuePage)
async def list_issues(
    project_id: int, session: Session, filter: str = Query(default="open", pattern="^(attention|new|open|linked|closed|all)$"), source_id: int | None = None,
    q: str = Query(default="", max_length=200), offset: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=200),
    kind: str = Query(default="issue", pattern="^(issue|pull)$"),
) -> IssuePage:  # fmt: skip
    items, total = await issue_service.listing(session, project_id, issue_service.Filter(filter, source_id, q, kind=kind), offset, limit)
    return IssuePage(items=await _outs(session, project_id, items), total=total, counts=await issue_service.counts(session, project_id, kind))


@router.get("/projects/{project_id}/issues/count")
async def count_issues(project_id: int, session: Session) -> dict[str, int]:
    return await issue_service.menu_counts(session, project_id)


@router.put("/projects/{project_id}/issues/{issue_id}/attention", status_code=204)
async def attention(project_id: int, issue_id: int, body: IssueAttentionIn, session: Session) -> Response:
    await issue_service.set_attention(session, project_id, issue_id, body.pending)
    return Response(status_code=204)


@router.post("/projects/{project_id}/issues/seen", status_code=204)
async def seen(project_id: int, body: IssueIdsIn, session: Session) -> Response:
    await issue_service.mark_seen(session, project_id, body.ids)
    return Response(status_code=204)


@router.get("/projects/{project_id}/issues/{issue_id}", response_model=IssueDetail)
async def get_issue(project_id: int, issue_id: int, session: Session) -> IssueDetail:
    issue = await issue_service.get(session, project_id, issue_id)
    if not issue.seen:
        await issue_service.mark_seen(session, project_id, [issue.id])
    files = await issue_service.files(session, issue.id)
    by_comment: dict[int, list[AttachmentOut]] = {}
    for a in files:
        if a.issue_comment_id:
            by_comment.setdefault(a.issue_comment_id, []).append(AttachmentOut.model_validate(a))
    comments = [_comment_out(c, by_comment.get(c.id, [])) for c in await issue_service.comments(session, issue.id)]
    (base,) = await _outs(session, project_id, [issue])
    status = await issue_service.status_of(session, issue)
    return IssueDetail(
        **base.model_dump(), body=issue.body, comments=comments, attachments=[AttachmentOut.model_validate(a) for a in files if not a.issue_comment_id],
        github_status=IssueGithubStatus(**status) if status else None,
    )


def _comment_out(c: IssueComment, files: list[AttachmentOut]) -> IssueCommentOut:
    return IssueCommentOut(id=c.id, author=c.author, body=c.body, created_at=c.created_at, url=c.url, outgoing=c.outgoing, sent=c.sent_at is not None if c.outgoing else None, attachments=files)


@router.post("/projects/{project_id}/issues/{issue_id}/ticket", response_model=TaskOut)
async def issue_to_ticket(project_id: int, issue_id: int, body: IssueTicketIn, session: Session, who: Who) -> TaskOut:
    task = await issue_service.to_ticket(session, project_id, issue_id, title=body.title, priority=body.priority, status=body.status, ticket_number=body.ticket_number, by=who.user)
    return (await board_service.task_outs(session, [task]))[0]


@router.post("/projects/{project_id}/issues/{issue_id}/take-over", response_model=TaskOut)
async def take_over(project_id: int, issue_id: int, session: Session, who: Who, runs: Runs) -> TaskOut:
    """A pull request taken over: its linked ticket, and the manager told and woken."""
    task, manager_id = await issue_service.take_over(session, project_id, issue_id, by=who.user)
    if manager_id is not None:
        await runs.request_wake(session, manager_id)
    return (await board_service.task_outs(session, [task]))[0]


@router.delete("/projects/{project_id}/issues/{issue_id}/ticket", status_code=204)
async def unlink_ticket(project_id: int, issue_id: int, session: Session) -> Response:
    await issue_service.unlink(session, project_id, issue_id)
    return Response(status_code=204)


@router.delete("/projects/{project_id}/issues/{issue_id}", status_code=204)
async def remove_issue(project_id: int, issue_id: int, session: Session) -> Response:
    """Removed from PlainBoard only (nothing is written outside); a linked ticket stays."""
    await issue_service.remove(session, project_id, issue_id)
    return Response(status_code=204)


@router.post("/projects/{project_id}/issues/{issue_id}/reply", response_model=IssueCommentOut, status_code=201)
async def reply(project_id: int, issue_id: int, body: IssueReplyIn, session: Session, who: Who) -> IssueCommentOut:
    comment = await issue_service.reply(session, await issue_service.get(session, project_id, issue_id), body.body, author=who.name)
    await session.commit()
    return _comment_out(comment, [])


@router.get("/projects/{project_id}/issue-settings", response_model=IssueSettingsOut)
async def get_settings(project_id: int, session: Session) -> IssueSettingsOut:
    return IssueSettingsOut(**issue_service.settings(await project_service.get(session, project_id)))


@router.put("/projects/{project_id}/issue-settings", response_model=IssueSettingsOut)
async def put_settings(project_id: int, body: IssueSettingsIn, session: Session) -> IssueSettingsOut:
    changes = body.model_dump(exclude_none=True)
    for group in ("templates", "pull_templates"):
        if (value := getattr(body, group)) is not None:
            changes[group] = value.model_dump(exclude_none=True)
    return IssueSettingsOut(**await issue_service.update_settings(session, await project_service.get(session, project_id), changes))

