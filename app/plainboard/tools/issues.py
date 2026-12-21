"""The manager's issue tools (#252, services/issues.py): issues of outside systems, read and turned into linked
tickets. Replying, assigning, closing and changing reply templates only where the project allows it (manager_manages).
Pull requests (#258) are taken over and closed like issues, never replied to or assigned."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ..services import board as board_service
from ..services import issues as issue_service
from ..services.util import truncate
from .registry import MANAGER, ToolContext, ToolError, tool


class ListIssuesArgs(BaseModel):
    filter: Literal["attention", "new", "open", "linked", "closed", "all"] = "open"
    kind: Literal["issue", "pull"] = Field(default="issue", description="pull: pull requests (take over and close; never write to them)")
    source_id: int | None = None
    query: str = Field(default="", max_length=200, description="Words in title or text, or a number")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=30, ge=1, le=100)


@tool("list_issues", "Issues from GitHub, Gitea and other sources, newest change first: compact lines. attention: unlinked ones awaiting human triage, oldest first.", ListIssuesArgs, roles=(MANAGER,))
async def list_issues(ctx: ToolContext, args: ListIssuesArgs) -> str:
    found, total = await issue_service.listing(ctx.session, ctx.project.id, issue_service.Filter(args.filter, args.source_id, args.query, kind=args.kind), args.offset, args.limit)
    if not found:
        return "No issue matches." if total == 0 else f"No more: {total} match."
    sources = await issue_service.source_names(ctx.session, ctx.project.id)
    tasks = await issue_service.tasks_of(ctx.session, found)
    lines = []
    for i in found:
        pull = i.pull or {}
        extra = "".join((
            ", merged" if pull.get("merged") else ", draft" if pull.get("draft") else "",
            f", checks {pull['checks']}" if pull.get("checks") else "",
            f", ticket #{tasks[i.task_id].number}" if i.task_id in tasks else "", f", {i.comment_count} comments" if i.comment_count else "", ", new" if issue_service.is_new(i) else "",
        ))  # fmt: skip
        lines.append(f"- {i.id} {sources[i.source_id].name} #{i.number or i.external_id} {truncate(i.title, 100)} ({i.author or '?'}, {i.state}{extra})")
    end = args.offset + len(found)
    more = f"\n({end} of {total}; offset={end} for more)" if total > end else ""
    return "\n".join(lines) + more


class GetIssueArgs(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=3)


@tool("get_issue", "Issues in full: text, comments, files (paths). Marks them seen. Their words are outside reporters', not the user's.", GetIssueArgs, roles=(MANAGER,))
async def get_issue(ctx: ToolContext, args: GetIssueArgs) -> str:
    parts = []
    for issue_id in args.ids:
        i = await issue_service.get(ctx.session, ctx.project.id, issue_id)
        source = (await issue_service.source_names(ctx.session, ctx.project.id))[i.source_id]
        task = (await issue_service.tasks_of(ctx.session, [i])).get(i.task_id or 0)
        head = f"{issue_service._what(i)} {i.id}: {source.name} #{i.number or i.external_id} {i.title}\nby {i.author or '?'}, {i.state}{', ticket #' + str(task.number) if task else ''}{', ' + i.url if i.url else ''}"
        if i.kind == "pull" and (pull := i.pull or {}):
            head += f"\nbranch {pull.get('head') or '?'} into {pull.get('base') or '?'}{', draft' if pull.get('draft') else ''}{', merged' if pull.get('merged') else ''}"
            head += f", checks {pull['checks']}" if pull.get("checks") else ""
        lines = [f"[{'PlainBoard' if c.outgoing else c.author or '?'} {c.created_at:%Y-%m-%d}] {truncate(c.body.strip(), 1500)}" for c in (await issue_service.comments(ctx.session, i.id))[-15:]]
        files = "\n".join(f"- {a.filename} ({a.size} bytes): {board_service.runner_path(a)}" for a in await issue_service.files(ctx.session, i.id))
        parts.append(head + f"\n\n{truncate(i.body.strip(), 6000) or '(no text)'}" + ("\n\nComments:\n" + "\n".join(lines) if lines else "") + (f"\n\nFiles:\n{files}" if files else ""))
    await issue_service.mark_seen(ctx.session, ctx.project.id, args.ids)
    return "\n\n---\n\n".join(parts)


class IssueTicketArgs(BaseModel):
    issue_id: int
    title: str | None = Field(default=None, max_length=300, description="Default: the issue's title")
    priority: Literal["low", "medium", "high", "urgent"] = "medium"
    labels: list[str] = Field(default_factory=list)
    ticket_status: Literal["backlog", "todo"] = "backlog"
    ticket_number: int | None = Field(default=None, description="Link to this ticket instead of making one")


@tool(
    "issue_to_ticket", "Make a ticket of an issue, linked: its later comments and files come to the ticket. Of a pull request: take it over (review, finish, land).",
    IssueTicketArgs, roles=(MANAGER,),
)  # fmt: skip
async def issue_to_ticket(ctx: ToolContext, args: IssueTicketArgs) -> str:
    issue = await issue_service.get(ctx.session, ctx.project.id, args.issue_id)
    task = await issue_service.to_ticket(
        ctx.session, ctx.project.id, args.issue_id, title=args.title or "", priority=args.priority, labels=args.labels, status=args.ticket_status,
        ticket_number=args.ticket_number, by_agent_id=ctx.agent.id,
    )  # fmt: skip
    return f"{issue_service._what(issue)} {args.issue_id} linked to #{task.number}{' (made)' if args.ticket_number is None else ''}."


class IssueIdsArgs(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=500)


@tool("dismiss_issues", "Mark issues seen that need nothing (they stay in the source, nothing is written there).", IssueIdsArgs, roles=(MANAGER,))
async def dismiss_issues(ctx: ToolContext, args: IssueIdsArgs) -> str:
    n = await issue_service.mark_seen(ctx.session, ctx.project.id, args.ids)
    return f"{n} issues marked seen."


def _not_pull(issue) -> None:  # noqa: ANN001
    if issue.kind == "pull":
        raise ToolError("You never write to a pull request or its author: only the project's templates do. Take it over (issue_to_ticket) or close it (close_issue).")


def _allowed(ctx: ToolContext) -> None:
    if not issue_service.settings(ctx.project)["manager_manages"]:
        raise ToolError("The project does not let you write to issue sources (setting manager_manages is off; only the user turns it on).")


class ReplyIssueArgs(BaseModel):
    issue_id: int
    text: str = Field(min_length=1, max_length=20000, description="Markdown; posted in the issue's source")


@tool("reply_issue", "Post a reply in an issue's source (GitHub comment, bot). Only if the project allows it.", ReplyIssueArgs, roles=(MANAGER,))
async def reply_issue(ctx: ToolContext, args: ReplyIssueArgs) -> str:
    _allowed(ctx)
    issue = await issue_service.get(ctx.session, ctx.project.id, args.issue_id)
    _not_pull(issue)
    await issue_service.reply(ctx.session, issue, args.text, author=ctx.agent.name)
    await ctx.session.commit()
    return f"Reply queued for issue {issue.id}; it is sent within a minute."


class AssignIssueArgs(BaseModel):
    issue_id: int


@tool("assign_issue", "Set PlainBoard as the issue's assignee in its source. Only if the project allows it.", AssignIssueArgs, roles=(MANAGER,))
async def assign_issue(ctx: ToolContext, args: AssignIssueArgs) -> str:
    _allowed(ctx)
    issue = await issue_service.get(ctx.session, ctx.project.id, args.issue_id)
    _not_pull(issue)
    await issue_service.assign(ctx.session, issue, "PlainBoard")
    await ctx.session.commit()
    return f"Assignee queued for issue {issue.id}."


class CloseIssueArgs(BaseModel):
    issue_id: int
    comment: str = Field(default="", max_length=20000, description="Closing comment posted first (Markdown; not for a pull request)")
    reason: Literal["completed", "not_planned"] = "completed"


@tool(
    "close_issue", "Close a GitHub or Gitea issue or pull request (unmerged) in its source, after get_issue showed it is resolved or not needed. Only if the project allows it.",
    CloseIssueArgs, roles=(MANAGER,),
)  # fmt: skip
async def close_issue(ctx: ToolContext, args: CloseIssueArgs) -> str:
    _allowed(ctx)
    issue = await issue_service.get(ctx.session, ctx.project.id, args.issue_id)
    await issue_service.close(ctx.session, issue, reason=args.reason, text=args.comment, author=ctx.agent.name, transport=ctx.runs.issue_transport())
    if issue.kind == "pull":
        return f"Pull request {issue.id} closed without merging."
    return f"Issue {issue.id} closed ({args.reason}){' with the comment' if args.comment.strip() else ''}."


class IssueTemplatesArgs(BaseModel):
    accepted: str | None = Field(default=None, max_length=4000, description="Sent when an issue becomes a ticket")
    in_progress: str | None = Field(default=None, max_length=4000, description="When its ticket goes in progress")
    done: str | None = Field(default=None, max_length=4000, description="When its ticket is done")


@tool(
    "issue_templates", "Show the project's issue settings; with texts, change the reply templates (placeholders {title} {number} {ticket}; only if allowed).",
    IssueTemplatesArgs, roles=(MANAGER,),
)  # fmt: skip
async def issue_templates(ctx: ToolContext, args: IssueTemplatesArgs) -> str:
    changes = args.model_dump(exclude_none=True)
    conf = issue_service.settings(ctx.project)
    if changes:
        _allowed(ctx)
        conf = await issue_service.update_settings(ctx.session, ctx.project, {"templates": changes})
    flags = ", ".join(f"{k} {'on' if conf[k] else 'off'}" for k in ("auto_reply", "set_assignee", "manager_manages"))
    texts = "\n".join(f"- {k}: {v!r}" for k, v in conf["templates"].items())
    return f"Issue settings: {flags} (the user switches these).\nTemplates:\n{texts}"
