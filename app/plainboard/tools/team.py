"""Team tools: agents, assignments (work orders) and inter-agent communication."""

from __future__ import annotations

import time
from typing import Literal

from plainboard_protocol import ProviderInfo
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..models import ACTIVE_RUN_STATUSES, Agent, Assignment, Run, Task, TaskStatus
from ..schemas import AgentCreate, AgentUpdate, ToolsetName
from ..services import accounts as account_service
from ..services import agents as agent_service
from ..services import board as board_service
from ..services import landings as landing_service
from ..services import limits
from ..services import projects as project_service
from ..services import repositories as repo_service
from ..services.errors import NotFound
from ..orchestration.context import render_message
from ..orchestration.runner_client import RunnerError
from ..services.util import truncate
from .registry import ALL, MANAGER, ToolContext, ToolError, tool
from .repos import apply_repo_access


class AgentRef(BaseModel):
    agent: str = Field(description="Agent slug, name or id")


class CreateAgentArgs(BaseModel):
    name: str
    role: str = Field(description="Short job title, e.g. 'Backend Developer'")
    description: str = Field(description="Area of responsibility; keep it narrow")
    instructions: str = Field(default="", description="Extra standing instructions")
    provider: str | None = Field(default=None, description="a provider of list_models; default from settings")
    model: str | None = Field(default=None, description="Model id of that provider; default from settings")
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    toolset: ToolsetName = Field(default="full", description="full = coding agent; board = coordination and small tasks, smaller prompt")
    context_limit_tokens: int | None = Field(default=None, ge=5000, description="Compress context above this size")
    repositories: list[str] | None = Field(default=None, description="Repository names it may use; ['*'] = all (default)")


class UpdateAgentArgs(BaseModel):
    agent: str
    name: str | None = None
    role: str | None = None
    description: str | None = None
    instructions: str | None = None
    provider: str | None = Field(default=None, description="a provider of list_models")
    model: str | None = None
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    toolset: ToolsetName | None = None
    context_limit_tokens: int | None = Field(default=None, ge=5000)
    summary_model: str | None = None
    enabled: bool | None = None
    repositories: list[str] | None = Field(default=None, description="Repository names it may use; ['*'] = all")


class DelegateArgs(BaseModel):
    agent: str = Field(description="Assignee slug, name or id")
    title: str = Field(description="Short title of the work order")
    instructions: str = Field(description="Self-contained: goal, expected result, files or places you know, constraints")
    ticket_number: int | None = Field(default=None, description="The ticket this is for; set it whenever there is one")
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = Field(
        default=None, description="Reasoning effort for this assignment only; omit to use the agent's setting"
    )
    parallel: bool = Field(default=False, description="Only if the ticket already has open work and this is another, independent part of it")
    finish_on_landing: bool = Field(default=False, description="Set true for a whole ticket finished by one branch, with no follow-up, review or message owed. PlainBoard can then close it on landing if the member confirms.")
    base_repair: bool = Field(default=False, description="This repairs a base branch that fails its checks: its branch lands while the others wait")


class ListAssignmentsArgs(BaseModel):
    ticket_number: int | None = None
    agent: str | None = None
    status: Literal["queued", "running", "done", "failed", "cancelled"] | None = None
    limit: int = Field(default=20, ge=1, le=100)


class AssignmentRef(BaseModel):
    assignment_id: int


class AskArgs(BaseModel):
    agent: str
    question: str


class MessageArgs(BaseModel):
    agent: str
    message: str


class StopAgentArgs(BaseModel):
    agent: str
    reason: str = Field(default="", description="Why, in a few words; they see it")
    now: bool = Field(default=False, description="Abort at once, without a chance to save anything")
    pause: bool = Field(default=True, description="They take no new work until update_agent enabled=true")


class ReadChatArgs(BaseModel):
    agent: str
    limit: int = Field(default=20, ge=1, le=100)
    before_id: int | None = Field(default=None, description="Older messages: the id of the oldest one you have")
    include_tools: bool = False


class ListRunsArgs(BaseModel):
    agent: str | None = None
    limit: int = Field(default=10, ge=1, le=50)


async def _catalog(ctx: ToolContext, provider: str | None) -> list[ProviderInfo] | None:
    if not provider:
        return None
    try:
        catalog = await account_service.catalog(ctx.session, await ctx.runs.runner.providers())
    except RunnerError:
        return None
    if provider not in {p.name for p in catalog}:
        raise ToolError(f"Unknown provider '{provider}'. Available: {', '.join(p.name for p in catalog)}")
    return catalog


CLASSES = ("xlarge", "large", "medium", "small")  # strongest first


@tool("list_models", "The models an agent can run on, per provider, each with its class (xlarge > large > medium > small).", roles=(MANAGER,))
async def list_models(ctx: ToolContext, _args) -> str:
    try:
        catalog = await account_service.catalog(ctx.session, await ctx.runs.runner.providers())
    except RunnerError as exc:
        raise ToolError("The models cannot be read right now: the runner does not answer. Try again later.") from exc
    subscribed = {a.provider for a in await account_service.list_accounts(ctx.session) if a.enabled}
    lines = []
    for provider in catalog:
        models = sorted(provider.models, key=lambda m: CLASSES.index(m.tier) if m.tier in CLASSES else len(CLASSES))
        listed = ", ".join(f"{m.id} ({m.tier})" for m in models) or "-"
        lines.append(f"{provider.name}{'' if provider.name in subscribed else ' [no subscription set up]'}: {listed}")
    return "\n".join(lines) or "No provider."


@tool("subscription_limits", "Last reported percentage remaining per project subscription for 5 hours and the week.", roles=(MANAGER,))
async def subscription_limits(ctx: ToolContext, _args) -> str:
    def percent(value: float | None) -> str:
        return "unknown" if value is None else f"{value:g}%"

    accounts = await account_service.for_project(ctx.session, ctx.project, ctx.runs.runners.where(ctx.project.id))
    windows = await limits.windows(ctx.session)
    lines = []
    for account in accounts:
        if account.enabled and account_service.has_plan(account):
            found = windows.get(account.key, [])
            five = limits.remaining_percent(found, "five_hour")
            week = limits.remaining_percent(found, "seven_day")
            lines.append(f"{account.label} remaining: 5h {percent(five)}, week {percent(week)}")
    return "\n".join(lines) or "No subscriptions available."


@tool("list_agents", "List the team: slug, role, model, status and area.")
async def list_agents(ctx: ToolContext, _args) -> str:
    agents = await agent_service.list_for_project(ctx.session, ctx.project.id, doc_agents=False)
    outs = await agent_service.to_out(ctx.session, agents)
    repos = await repo_service.list_for_project(ctx.session, ctx.project.id)
    names = {a.id: ", ".join(r.name for r in repo_service.accessible(a, repos)) for a in agents}
    return "\n".join(
        f"{a.slug} | {a.name} | {a.role} | {a.model} | {a.status}{'' if a.enabled else ' (disabled)'} | {truncate(a.description, 120)}"
        + (f" | repos: {names[a.id] or 'none'}" if repos and not a.is_manager else "")
        for a in outs
    )


@tool("get_agent", "Full configuration of one agent.", AgentRef, roles=(MANAGER,))
async def get_agent(ctx: ToolContext, args: AgentRef) -> str:
    agent = await agent_service.resolve(ctx.session, ctx.project.id, args.agent)
    (out,) = await agent_service.to_out(ctx.session, [agent])
    return out.model_dump_json(exclude={"project_id", "color"}, indent=1)


@tool("create_agent", "Add an agent for an area of the product nobody covers yet.", CreateAgentArgs, roles=(MANAGER,))
async def create_agent(ctx: ToolContext, args: CreateAgentArgs) -> str:
    agent = await agent_service.create(ctx.session, ctx.project.id, AgentCreate(**args.model_dump(exclude={"repositories"})), catalog=await _catalog(ctx, args.provider))
    access = await apply_repo_access(ctx, agent, args.repositories) if args.repositories is not None else "all repositories"
    members = len([a for a in await agent_service.list_for_project(ctx.session, ctx.project.id, doc_agents=False) if not a.is_manager])
    crowded = " Each member starts without context and adds handovers: keep the team to those whose area nobody else covers." if members > 4 else ""
    return f"Created agent {agent.slug} ({agent.model}; {access}). The team now has {members} members.{crowded}"


@tool("update_agent", "Change an agent's configuration (model, role, instructions, enabled ...).", UpdateAgentArgs, roles=(MANAGER,))
async def update_agent(ctx: ToolContext, args: UpdateAgentArgs) -> str:
    agent = await agent_service.resolve(ctx.session, ctx.project.id, args.agent)
    was_enabled = agent.enabled
    agent = await agent_service.update(
        ctx.session, agent, AgentUpdate(**args.model_dump(exclude_unset=True, exclude={"agent", "repositories"})), await _catalog(ctx, args.provider)
    )
    if args.repositories is not None:
        await apply_repo_access(ctx, agent, args.repositories)
    if args.enabled is False and agent.id != ctx.agent.id:
        await ctx.runs.wind_down(ctx.session, agent)
    elif args.enabled and not was_enabled:
        await ctx.runs.resume(ctx.session, agent)
        return f"Updated agent {agent.slug}. Its open assignments go on by themselves: don't delegate them again."
    return f"Updated agent {agent.slug}."


@tool("delete_agent", "Remove an agent from the team.", AgentRef, roles=(MANAGER,))
async def delete_agent(ctx: ToolContext, args: AgentRef) -> str:
    agent = await agent_service.resolve(ctx.session, ctx.project.id, args.agent)
    await agent_service.delete(ctx.session, agent)
    return f"Deleted agent {args.agent}."


@tool(
    "delegate",
    "Assign work asynchronously. Final report arrives as an update.",
    DelegateArgs,
    roles=(MANAGER,),
)
async def delegate(ctx: ToolContext, args: DelegateArgs) -> str:
    target = await agent_service.resolve(ctx.session, ctx.project.id, args.agent)
    task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.ticket_number) if args.ticket_number else None
    # The manager's memory is not the record of what is ordered: the database is. Without this, work
    # gets ordered twice after a long turn or a compressed context.
    if task and not args.parallel and (open_work := await board_service.open_assignments(ctx.session, task.id)):
        names = await board_service.agent_names(ctx.session, ctx.project.id)
        listed = "; ".join(f'#{a.id} "{truncate(a.title, 60)}" with {names.get(a.agent_id, "?")} ({a.status})' for a in open_work[:5])
        raise ToolError(
            f"Ticket #{task.number} already has open work: {listed}. Its report comes by itself; a second assignment would do the work twice. "
            "If this is another, independent part of the ticket, repeat the call with parallel=true and say in the instructions what the other part covers."
        )
    same = select(Assignment).where(Assignment.agent_id == target.id, Assignment.title == args.title, Assignment.status.in_(board_service.OPEN_ASSIGNMENT_STATUSES))
    if not args.parallel and (twin := await ctx.session.scalar(same.limit(1))):
        raise ToolError(f"{target.slug} already has the open assignment #{twin.id} with this title ({twin.status}). Its report comes by itself.")
    was_busy = bool(await ctx.session.scalar(select(Run.id).where(Run.agent_id == target.id, Run.status.in_(ACTIVE_RUN_STATUSES)).limit(1)))
    # A repair of a red base branch belongs to the batch that failed: PlainBoard then orders none of its own for
    # it, and lets its branch land while the other finished branches wait.
    red = await landing_service.latest_red(ctx.session, ctx.project.id) if args.base_repair else None
    assignment = await ctx.runs.delegate(
        ctx.session, ctx.agent, target, args.title, args.instructions, task, effort=args.effort, train_id=red.id if red else None,
        finish_on_landing=args.finish_on_landing and not args.parallel and not args.base_repair,
    )
    effort = f" (effort {args.effort})" if args.effort else ""
    limit = await project_service.parallel_limit(ctx.session, ctx.project)
    capacity = await board_service.capacity(
        ctx.session, ctx.project.id, limit, except_run_id=ctx.run.run_id, waiting=ctx.runs.waiting_for_job(), backlog=ctx.project.continue_with_backlog
    )
    use = f"{capacity.working} of {limit} parallel agents in use"
    if not target.enabled:
        state = f"{target.slug} is paused: it starts when the agent is enabled again (update_agent enabled=true, or resume_team)."
    elif limit < 1:
        state = "Members are paused by the user (limit 0): it starts when they raise it."
    elif was_busy:
        state = f"It starts after {target.slug}'s current work ({use})."
    elif capacity.over:
        state = f"{target.slug} has to wait for a free slot: {use}. Don't start further agents until one finishes."
    else:
        state = f"{use[0].upper()}{use[1:]}." + ("" if capacity.free else " That is the limit: don't start further agents until one finishes.")
    if task and task.status in (TaskStatus.BACKLOG, TaskStatus.TODO):
        # "queued" while the turn starts right away: a manager who moves the ticket itself undoes the move to in progress.
        state += f" PlainBoard moves #{task.number} to in progress itself when the work starts."
    split = await board_service.split_hint(ctx.session, task) if task else ""
    repair = ""
    if args.base_repair:
        repair = f" Its branch lands on {red.base} while the other finished branches wait." if red else " No base branch fails its checks right now: ordered as usual."
    return f"Assignment #{assignment.id} queued for {target.slug}{effort}. {state}{split}{repair}"


@tool("list_assignments", "List work orders, optionally by ticket, agent or status.", ListAssignmentsArgs)
async def list_assignments(ctx: ToolContext, args: ListAssignmentsArgs) -> str:
    q = select(Assignment).where(Assignment.project_id == ctx.project.id)
    if args.ticket_number:
        task = await board_service.get_task_by_number(ctx.session, ctx.project.id, args.ticket_number)
        q = q.where(Assignment.task_id == task.id)
    if args.agent:
        q = q.where(Assignment.agent_id == (await agent_service.resolve(ctx.session, ctx.project.id, args.agent)).id)
    if args.status:
        q = q.where(Assignment.status == args.status)
    rows = (await ctx.session.scalars(q.order_by(Assignment.id.desc()).limit(args.limit))).all()
    names = {a.id: a.slug for a in await agent_service.list_for_project(ctx.session, ctx.project.id)}
    tickets = {t.id: t.number for t in (await ctx.session.scalars(select(Task).where(Task.project_id == ctx.project.id))).all()}
    lines = []
    for a in rows:
        ticket = f" ticket #{tickets[a.task_id]}" if a.task_id in tickets else ""
        result = f" → {truncate(a.result, 300)}" if a.result else ""
        effort = f" (effort {a.effort})" if a.effort else ""
        lines.append(f"#{a.id} [{a.status}] {names.get(a.agent_id, a.agent_id)}{ticket}{effort}: {a.title}{result}")
    return "\n".join(lines) or "No assignments."


@tool("cancel_assignment", "Cancel a queued or running work order.", AssignmentRef, roles=(MANAGER,))
async def cancel_assignment(ctx: ToolContext, args: AssignmentRef) -> str:
    assignment = await ctx.session.get(Assignment, args.assignment_id)
    if assignment is None or assignment.project_id != ctx.project.id:
        raise NotFound(f"Assignment #{args.assignment_id} not found")
    if await ctx.runs.cancel_assignment(ctx.session, assignment):
        return f"Cancelling assignment #{assignment.id}."
    return f"Assignment #{assignment.id} is not active ({assignment.status})."


@tool("ask_agent", "Ask a teammate and wait for an answer.", AskArgs, roles=ALL)
async def ask_agent(ctx: ToolContext, args: AskArgs) -> str:
    target = await agent_service.resolve(ctx.session, ctx.project.id, args.agent)
    await ctx.session.commit()  # don't hold a DB transaction while waiting
    started = time.monotonic()
    answer = await ctx.runs.ask(ctx.run, ctx.agent, target, args.question)
    waited = time.monotonic() - started
    # A question is a wait like any other: say what it cost.
    return target.name + (f" (after {round(waited / 60)} min)" if waited >= 90 else "") + f": {answer}"


@tool("message_agent", "Notify a teammate without waiting. For questions use ask_agent.", MessageArgs, roles=ALL)
async def message_agent(ctx: ToolContext, args: MessageArgs) -> str:
    target = await agent_service.resolve(ctx.session, ctx.project.id, args.agent)
    await ctx.runs.message(ctx.session, ctx.agent, target, args.message)
    return f"Message sent to {target.slug}. No answer comes back unless they send one" + ("; for work use delegate." if ctx.agent.is_manager else ".")


@tool(
    "stop_agent",
    "Stop or pause a teammate. They finish to a safe point and save their work. Stop: they report to you and queued work is dropped. Pause: their assignments stay open and go on when enabled again.",
    StopAgentArgs,
    roles=(MANAGER,),
)
async def stop_agent(ctx: ToolContext, args: StopAgentArgs) -> str:
    target = await agent_service.resolve(ctx.session, ctx.project.id, args.agent)
    if target.id == ctx.agent.id:
        raise ToolError("You cannot stop yourself")
    if args.pause:
        await agent_service.update(ctx.session, target, AgentUpdate(enabled=False))
    paused = " Paused until enabled again." if args.pause else ""
    if args.now:
        stopped = await ctx.runs.stop_agent(ctx.session, target)
        return f"Aborted {stopped} run(s) and job(s) of {target.slug}.{paused}"
    if await ctx.runs.wind_down(ctx.session, target, args.reason):
        if args.pause:
            return f"{target.slug} was told to wrap up after its current step. Paused until enabled again: its assignments stay open and go on by themselves then."
        return f"{target.slug} was told to wrap up after its current step; its report comes as an update."
    return f"{target.slug} is not working.{paused}"


class PauseTeamArgs(BaseModel):
    reason: str = Field(default="", max_length=300)


@tool(
    "pause_team",
    "Pause all members at once: they finish their current step, their assignments stay open. resume_team continues everything. Not needed for a restart or update of PlainBoard: work goes on by itself after one.",
    PauseTeamArgs,
    roles=(MANAGER,),
)
async def pause_team(ctx: ToolContext, args: PauseTeamArgs) -> str:
    members = await agent_service.pause_team(ctx.session, ctx.project.id)
    if not members:
        return "No member to pause: all are off already."
    wrapping_up = [m.slug for m in members if await ctx.runs.wind_down(ctx.session, m, args.reason)]
    working = f" Finishing their current step: {', '.join(wrapping_up)}." if wrapping_up else " None of them was working."
    return f"Paused {len(members)} members.{working} Their assignments stay open; resume_team continues them."


@tool("resume_team", "Continue after pause_team: the members it paused work on, with what they had open.", roles=(MANAGER,))
async def resume_team(ctx: ToolContext, _args) -> str:
    members = await agent_service.resume_team(ctx.session, ctx.project.id)
    if not members:
        return "No member was paused with pause_team."
    for member in members:
        await ctx.runs.resume(ctx.session, member)
    return f"Resumed {', '.join(m.slug for m in members)}. Their open assignments go on by themselves: don't delegate them again."


@tool("read_chat", "Read a teammate's conversation, newest messages last.", ReadChatArgs, roles=ALL)
async def read_chat(ctx: ToolContext, args: ReadChatArgs) -> str:
    target = await agent_service.resolve(ctx.session, ctx.project.id, args.agent)
    conv = await agent_service.conversation_for(ctx.session, target.id)
    kinds = ("text", "tool") if args.include_tools else ("text",)
    rows = await agent_service.messages(ctx.session, conv, before_id=args.before_id, limit=args.limit, kinds=kinds)
    return chr(10).join(f"#{m.id} {truncate(render_message(m), 1500)}" for m in reversed(rows)) or "No messages."


@tool("list_runs", "Recent or active agent runs (who is working on what).", ListRunsArgs, roles=(MANAGER,))
async def list_runs(ctx: ToolContext, args: ListRunsArgs) -> str:
    q = select(Run).where(Run.project_id == ctx.project.id)
    if args.agent:
        q = q.where(Run.agent_id == (await agent_service.resolve(ctx.session, ctx.project.id, args.agent)).id)
    rows = (await ctx.session.scalars(q.order_by(Run.id.desc()).limit(args.limit))).all()
    names = {a.id: a.slug for a in (await ctx.session.scalars(select(Agent).where(Agent.project_id == ctx.project.id))).all()}
    return "\n".join(
        f"run {r.id} [{r.status}] {names.get(r.agent_id, r.agent_id)} ({r.trigger}): {truncate(r.input_text, 80)}" + (f" ! {truncate(r.error, 120)}" if r.error else "")
        for r in rows
    ) or "No runs."
