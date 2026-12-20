"""Ticket tools. Status changes are reserved for the manager (it owns ticket flow)."""

from __future__ import annotations

from typing import Literal

from sqlalchemy import func, select
from pydantic import BaseModel, Field

from ..models import Assignment, Task, TaskStatus
from ..schemas import CUSTOMER_DESCRIPTION_MAX, CUSTOMER_TITLE_MAX, USER_ACTION_MAX, CustomerTextIn, DecisionOption, LanguageCode, LabelColor, Priority, Status, TaskCreate, TaskUpdate
from ..services import board as board_service
from ..services import decisions as decision_service
from ..services import projects as project_service
from .registry import ALL, MANAGER, ToolContext, ToolError, local_tool, tool


class ListTasksArgs(BaseModel):
    status: Status | None = None
    priority: Priority | None = None
    label: str | None = None
    query: str | None = Field(default=None, description="Text search in title/description")
    archived: bool = Field(default=False, description="true = only archived tickets (off the board)")
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class GetTaskArgs(BaseModel):
    number: int | None = None
    numbers: list[int] = Field(default_factory=list, max_length=10)
    include: list[Literal["get_board_summary", "list_assignments", "list_agents", "list_jobs", "list_notes"]] = Field(default_factory=list)


CUSTOMER_TEXTS = "The other customer languages: code -> {title, description}; customer_title/description are the default language's"


class CreateTaskArgs(BaseModel):
    title: str
    description: str = ""
    customer_title: str = Field(default="", max_length=CUSTOMER_TITLE_MAX, description="Public, for end users: says clearly what this is, simple words; empty = hidden")
    customer_description: str = Field(default="", max_length=CUSTOMER_DESCRIPTION_MAX, description="Public, for end users: 1-2 short sentences on what they get")
    customer_texts: dict[LanguageCode, CustomerTextIn] = Field(default_factory=dict, description=CUSTOMER_TEXTS)
    status: Status = "backlog"
    priority: Priority = "medium"
    labels: list[str] = Field(default_factory=list)


class CreateTasksArgs(BaseModel):
    tickets: list[CreateTaskArgs] = Field(min_length=1, max_length=50)


class TicketNumbers(BaseModel):
    numbers: list[int] = Field(min_length=1, max_length=200, description="Ticket numbers")


class UpdateTaskArgs(BaseModel, extra="forbid"):
    number: int
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    customer_title: str | None = Field(default=None, max_length=CUSTOMER_TITLE_MAX, description="Public, for end users: says clearly what this is, simple words; empty = hidden")
    customer_description: str | None = Field(default=None, max_length=CUSTOMER_DESCRIPTION_MAX, description="Public, for end users: 1-2 short sentences on what they get")
    customer_texts: dict[LanguageCode, CustomerTextIn] | None = Field(default=None, description=CUSTOMER_TEXTS)
    status: Status | None = None
    priority: Priority | None = None
    labels: list[str] | None = None
    user_action: str | None = Field(default=None, max_length=USER_ACTION_MAX, description="What only the user can do (e.g. test on a phone); highlights the ticket until done; empty = clear")
    archived: bool | None = None


class UpdateTasksArgs(BaseModel, extra="forbid"):
    numbers: list[int] = Field(default_factory=list, max_length=200)
    changes: list[UpdateTaskArgs] = Field(default_factory=list, max_length=50)
    status: Status | None = None
    priority: Priority | None = None
    add_labels: list[str] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)
    archived: bool | None = Field(default=None, description="true = take off the board, false = restore")


class SortTicketsArgs(BaseModel):
    status: Status
    numbers: list[int] = Field(min_length=1, description="Ticket numbers, top first; other tickets of the column follow below")


class ColorLabelArgs(BaseModel):
    label: str
    color: LabelColor | None = Field(default=None, description="Empty = default color")


class CommentArgs(BaseModel):
    number: int
    body: str = Field(description="Markdown")


class GetCommentsArgs(BaseModel):
    number: int
    offset: int = Field(default=0, ge=0, description="Skip this many newest comments (get_task shows the newest 10)")
    limit: int = Field(default=10, ge=1, le=50)


class AttachFileArgs(BaseModel):
    task_number: int
    path: str = Field(description="File path, absolute or relative to your workspace")


class RequestDecisionArgs(BaseModel):
    task_number: int
    question: str = Field(description="One short question in plain words, no jargon")
    details: str = Field(default="", description="Markdown: background the user needs")
    options: list[DecisionOption] = Field(default_factory=list, max_length=8, description="Choices to click; empty = free answer only")
    attachment_ids: list[int] = Field(default_factory=list, description="Files for the question as a whole")


class ResolveDecisionArgs(BaseModel):
    decision_id: int
    option: int | None = Field(default=None, ge=1, description="Number of the chosen option")
    note: str = Field(default="", description="The user's answer in their words")
    withdraw: bool = Field(default=False, description="The question is no longer needed")


def ticket_line(task: Task) -> str:
    labels = f" {{{', '.join(task.labels)}}}" if task.labels else ""
    waiting = f" (user to do: {task.user_action})" if task.user_action else ""
    return f"#{task.number} [{task.status}{', archived' if task.archived_at else ''}] ({task.priority}) {task.title}{labels}{waiting}"


def skip_asked(tasks: list[Task], asked: dict[int, int]) -> str:
    """What an agent learns when its user_action was left out: the open question is on the user's list already."""
    skipped = [f"#{t.number} (decision {asked[t.id]})" for t in tasks if t.id in asked]
    return f" user_action not set for {', '.join(skipped)}: the open decision is on the user's list already." if skipped else ""


async def keep_worked_on(ctx: ToolContext, tasks: list[Task], changes: dict[int, dict]) -> str:
    """Drops a move back to backlog or todo for a ticket an assignment is working on: PlainBoard moved it to
    in progress at the start, and a manager who saw it queued would undo that (#268)."""
    back = [t for t in tasks if changes[t.number].get("status") in (TaskStatus.BACKLOG, TaskStatus.TODO)]
    kept = [t for t in back if t.id in await board_service.worked_on(ctx.session, [t.id for t in back])]
    for task in kept:
        changes[task.number].pop("status")
    return "".join(f" #{t.number} stays {t.status.replace('_', ' ')}: an assignment is working on it." for t in kept)


REVIEW_HINT = " Review is only for what the user has to look at: set user_action with what to check, or move it to done."


def numbers_text(tasks: list[Task]) -> str:
    return ", ".join(f"#{t.number}" for t in tasks)


@tool("list_tasks", "List tickets on the board (compact). Filter by status, priority, label or text.", ListTasksArgs)
async def list_tasks(ctx: ToolContext, args: ListTasksArgs) -> str:
    tasks = await board_service.list_tasks(
        ctx.session, ctx.project.id, status=args.status, priority=args.priority, label=args.label, query=args.query, archived=args.archived
    )
    page = tasks[args.offset : args.offset + args.limit]
    if not page:
        return f"No tickets at offset {args.offset} ({len(tasks)} match)." if tasks else "No tickets."
    text = "\n".join(ticket_line(t) for t in page)
    if len(page) < len(tasks):
        text += f"\n(showing {args.offset + 1}-{args.offset + len(page)} of {len(tasks)})"
    return text


@tool("get_board_summary", "Ticket counts per status plus all open tickets.")
async def get_board_summary(ctx: ToolContext, _args) -> str:
    on_board = select(Task.status, func.count()).where(Task.project_id == ctx.project.id, Task.archived_at.is_(None)).group_by(Task.status)
    counts = ", ".join(f"{status}: {n}" for status, n in (await ctx.session.execute(on_board)).all()) or "empty board"
    archived = await ctx.session.scalar(select(func.count()).select_from(Task).where(Task.project_id == ctx.project.id, Task.archived_at.is_not(None)))
    counts += f", archived: {archived}" if archived else ""
    open_tasks = [t for t in await board_service.list_tasks(ctx.session, ctx.project.id) if t.status != "done"]
    colors = ", ".join(f"{label}={color}" for label, color in ctx.project.label_colors.items())
    more = f"\n(+{len(open_tasks) - 40} more open: list_tasks)" if len(open_tasks) > 40 else ""
    return f"Counts: {counts}\n" + (f"Label colors: {colors}\n" if colors else "") + "\n".join(ticket_line(t) for t in open_tasks[:40]) + more


@tool("get_task", "Full ticket(s) by number or numbers, including files, last 10 comments and recent reports. Bundle other reads with include.", GetTaskArgs)
async def get_task(ctx: ToolContext, args: GetTaskArgs) -> str:
    if args.number is not None and args.numbers:
        raise ToolError("Use number or numbers, not both.")
    numbers = list(dict.fromkeys(args.numbers)) if args.number is None else [args.number]
    if not numbers and not args.include:
        raise ToolError("Give number, numbers or include.")
    parts = []
    succeeded = False
    for name in dict.fromkeys(args.include):
        result = await ctx.runs.execute_tool(ctx.run, name, {})
        succeeded |= not result.is_error
        parts.append(f"{name}: {'Error: ' if result.is_error else ''}{result.text}")
    if numbers:
        tasks = await board_service.tasks_by_number(ctx.session, ctx.project.id, numbers)
        names = await board_service.agent_names(ctx.session, ctx.project.id) if tasks else {}
        for number in numbers:
            if number in tasks:
                parts.append(await board_service.ticket_text(ctx.session, tasks[number], comment_limit=10, names=names))
            else:
                parts.append(f"Ticket #{number} not found")
        succeeded |= bool(tasks)
    if not succeeded:
        raise ToolError("\n".join(parts))
    return "\n\n".join(parts)


@tool("get_comments", "Older ticket comments, page by page (newest first by offset).", GetCommentsArgs)
async def get_comments(ctx: ToolContext, args: GetCommentsArgs) -> str:
    from ..orchestration.prompts import comment_lines

    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.number)
    total = await board_service.count_comments(ctx.session, task.id)
    comments = await board_service.recent_comments(ctx.session, task.id, args.limit, offset=args.offset)
    if not comments:
        return f"No comments at offset {args.offset} ({total} total)."
    names = await board_service.agent_names(ctx.session, ctx.project.id)
    first = total - args.offset - len(comments) + 1
    head = f"Comments {first}-{first + len(comments) - 1} of {total} (oldest first)" + (f"; {first - 1} older: offset={args.offset + len(comments)}" if first > 1 else "")
    return head + ":\n" + "\n".join(comment_lines(comments, names, 2000))


@tool("create_tasks", "Create one or more tickets (e.g. follow-ups you discovered). They land in backlog unless status given.", CreateTasksArgs)
async def create_tasks(ctx: ToolContext, args: CreateTasksArgs) -> str:
    items = [TaskCreate(**t.model_dump()) for t in args.tickets]
    tasks = await board_service.create_tasks(ctx.session, ctx.project.id, items, by_agent_id=ctx.agent.id)
    return f"Created {numbers_text(tasks)}."


@tool("update_task", "Edit one ticket. For several use update_tasks.", UpdateTaskArgs, roles=(MANAGER,))
async def update_task(ctx: ToolContext, args: UpdateTaskArgs) -> str:
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.number)
    fields = args.model_dump(exclude_none=True, exclude={"number"})
    # Asking twice: a user_action while a decision is open would wait for a second click (#249).
    asked = await board_service.asked(ctx.session, [task.id]) if fields.get("user_action") else {}
    if asked:
        fields.pop("user_action")
    skipped = skip_asked([task], asked) + await keep_worked_on(ctx, [task], {task.number: fields})
    if not fields:
        return skipped.strip()
    task, _ = await board_service.update_task(ctx.session, task, TaskUpdate(**fields))
    unmarked = args.status == "review" and task in await board_service.unmarked_in_review(ctx.session, ctx.project.id)
    return f"Updated: {ticket_line(task)}" + (REVIEW_HINT if unmarked else "") + skipped


@tool("update_tasks", "Use numbers for one shared change, or changes for different edits (one per ticket).", UpdateTasksArgs, roles=(MANAGER,))
async def update_tasks(ctx: ToolContext, args: UpdateTasksArgs) -> str:
    fields = args.model_dump(exclude_none=True, exclude={"numbers", "changes", "add_labels", "remove_labels"})
    changes: dict[int, TaskUpdate] = {}
    if args.changes:
        if args.numbers or fields or args.add_labels or args.remove_labels:
            raise ToolError("Use changes alone, without numbers or shared fields.")
        for edit in args.changes:
            if edit.number in changes:
                raise ToolError(f"Combine changes for #{edit.number} in one entry.")
            data = edit.model_dump(exclude_none=True, exclude={"number"})
            if not data:
                raise ToolError(f"Nothing to change for #{edit.number}.")
            changes[edit.number] = TaskUpdate(**data)
    else:
        if not args.numbers or not (fields or args.add_labels or args.remove_labels):
            raise ToolError("Nothing to change.")
        changes = dict.fromkeys(args.numbers, TaskUpdate(**fields))
    found = await board_service.tasks_by_number(ctx.session, ctx.project.id, [n for n, change in changes.items() if change.user_action])
    asked = await board_service.asked(ctx.session, [t.id for t in found.values()])
    skipped = skip_asked(list(found.values()), asked)
    for task in found.values():
        if task.id in asked:
            rest = {k: v for k, v in changes[task.number].model_dump(exclude_unset=True).items() if k != "user_action"}
            if rest or args.add_labels or args.remove_labels:
                changes[task.number] = TaskUpdate(**rest)
            else:
                del changes[task.number]
    moving_back = [n for n, change in changes.items() if change.status in (TaskStatus.BACKLOG, TaskStatus.TODO)]
    if moving_back:
        back = list((await board_service.tasks_by_number(ctx.session, ctx.project.id, moving_back)).values())
        data = {t.number: changes[t.number].model_dump(exclude_unset=True) for t in back}
        skipped += await keep_worked_on(ctx, back, data)
        for number, rest in data.items():
            if rest or args.add_labels or args.remove_labels:
                changes[number] = TaskUpdate(**rest)
            else:
                del changes[number]
    tasks, missing = await board_service.update_tasks(
        ctx.session, ctx.project.id, changes, add_labels=args.add_labels, remove_labels=args.remove_labels
    )
    text = f"Updated {numbers_text(tasks)}." if tasks else "Nothing updated."
    if args.changes and tasks:
        text = "\n".join(f"Updated: {ticket_line(t)}" for t in tasks)
    text += skipped
    review = [t for t in tasks if changes[t.number].status == "review"]
    if review:
        unmarked = await board_service.unmarked_in_review(ctx.session, ctx.project.id)
        if needs_action := [t for t in review if t in unmarked]:
            text += f"\n{numbers_text(needs_action)}:" + REVIEW_HINT
    return text + (f" Not found: {', '.join(f'#{n}' for n in missing)}." if missing else "")


@tool("sort_tickets", "Set the order of tickets within a board column.", SortTicketsArgs, roles=(MANAGER,))
async def sort_tickets(ctx: ToolContext, args: SortTicketsArgs) -> str:
    await board_service.sort_column(ctx.session, ctx.project.id, args.status, args.numbers)
    return f"Sorted {args.status}."


@tool("color_label", "Give a label one color across the board.", ColorLabelArgs, roles=(MANAGER,))
async def color_label(ctx: ToolContext, args: ColorLabelArgs) -> str:
    await project_service.set_label_color(ctx.session, ctx.project, args.label, args.color)
    return f"Label {args.label}: {args.color or 'default'}."


@tool("delete_tasks", "Delete tickets permanently.", TicketNumbers, roles=(MANAGER,))
async def delete_tasks(ctx: ToolContext, args: TicketNumbers) -> str:
    tasks = await board_service.get_tasks_by_number(ctx.session, ctx.project.id, args.numbers)
    text = numbers_text(tasks)
    await board_service.delete_tasks(ctx.session, tasks)
    return f"Deleted {text}."


@tool("add_comment", "Comment on a ticket: what the user must know and no report says.", CommentArgs, roles=ALL)
async def add_comment(ctx: ToolContext, args: CommentArgs) -> str:
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.number)
    # The report of an assignment stays with its ticket: a comment next to it says the same thing twice.
    assignment = await ctx.session.get(Assignment, ctx.run.assignment_id) if ctx.run.assignment_id else None
    if assignment and assignment.task_id == task.id:
        raise ToolError(f"Not added: ticket #{args.number} shows the report of your assignment, so say it there, once.")
    comment = await board_service.add_comment(ctx.session, task, args.body, author_kind="agent", agent_id=ctx.agent.id)
    await ctx.runs.comment_added(ctx.session, task, comment)
    return f"Commented on #{args.number}."


class SendFilesArgs(BaseModel):
    paths: list[str] = Field(default_factory=list, description="Files in your workspace (absolute or relative)")
    attachment_ids: list[int] = Field(default_factory=list, description="Existing attachments, e.g. from a ticket")


local_tool("send_files", "Show files to the user in your chat; images appear inline.", SendFilesArgs)
local_tool("attach_file", "Attach a file from your workspace to a ticket (e.g. screenshot, report).", AttachFileArgs)


class WorkspaceSnapshotsArgs(BaseModel):
    repo: str = Field(default="", description="Repository folder; empty = all")
    restore: str = Field(default="", description="Snapshot id to restore; empty = list")
    mode: Literal["branch", "stash"] = Field(default="branch", description="Restore into a new branch or as a stash entry")
    branch: str = Field(default="", description="Name of the new branch")


local_tool(
    "workspace_snapshots",
    "Automatic snapshots of uncommitted work in your repositories (each turn, 7 days): list, or restore one into a new branch or a stash. Never touches the working tree.",
    WorkspaceSnapshotsArgs,
)


@tool("request_decision", "Ask the user to decide on a ticket; this marks the ticket on the board. Their answer arrives as an update.", RequestDecisionArgs, roles=(MANAGER,))
async def request_decision(ctx: ToolContext, args: RequestDecisionArgs) -> str:
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.task_number)
    decision = await decision_service.create(
        ctx.session, task, args.question, details=args.details, options=args.options, attachment_ids=args.attachment_ids, agent_id=ctx.agent.id
    )
    text = f"Decision {decision.id} is waiting for the user on ticket #{task.number}; it is on their list, no user_action needed."
    if task.user_action:
        text += f" #{task.number} also has user to do: {task.user_action!r}. If that only asks for this decision, clear it (update_task user_action \"\")."
    return text


@tool("resolve_decision", "Record the answer the user gave you directly, or withdraw the question.", ResolveDecisionArgs, roles=(MANAGER,))
async def resolve_decision(ctx: ToolContext, args: ResolveDecisionArgs) -> str:
    decision = await decision_service.get_in_project(ctx.session, ctx.project.id, args.decision_id)
    if args.withdraw:
        await decision_service.withdraw(ctx.session, decision)
        return f"Withdrew decision {decision.id}."
    option_index = args.option - 1 if args.option else None
    await decision_service.answer(ctx.session, decision, option_index=option_index, text=args.note, by="agent", agent_id=ctx.agent.id)
    if decision.requested_by_agent_id not in (None, ctx.agent.id):  # e.g. a doc agent's proposal (#156)
        await ctx.runs.decision_answered(ctx.session, decision)
    return f"Recorded decision {decision.id}."
