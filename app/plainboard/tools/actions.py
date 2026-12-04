"""Actions (#213): scripts the user starts with one click, without a model."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..orchestration import actions as action_flow
from ..schemas import ActionOption
from ..services import actions as action_service
from ..services.util import truncate
from .registry import ToolContext, tool


class SaveActionArgs(BaseModel):
    id: int = Field(default=0, description="Change this action; 0 = new")
    name: str = ""
    description: str = ""
    command: str = Field(default="", description="Shell script; runs in your workspace on your runner, project secrets as env vars")
    repository: str = Field(default="", description="Repository folder to run in")
    options: list[ActionOption] | None = Field(default=None, description="Set before a run, reach the script as env vars (never put them into the command)")
    next: list[int] | None = Field(default=None, description="Actions started when this one succeeded")


class ActionRef(BaseModel):
    id: int


class RunActionArgs(BaseModel):
    id: int
    values: dict[str, str] = Field(default_factory=dict, description="Option key -> value; missing: default")


@tool("list_actions", "The project's actions (one-click scripts) and their latest runs.")
async def list_actions(ctx: ToolContext, _args) -> str:
    actions = await action_service.list_for_project(ctx.session, ctx.project.id)
    nexts = await action_service.next_map(ctx.session, ctx.project.id)
    lines = []
    for a in actions:
        options = ", ".join(f"{o['key']}({o['type']}{'=' + o['default'] if o.get('default') else ''})" for o in a.options or [])
        then = f" → then {', '.join(map(str, nexts[a.id]))}" if a.id in nexts else ""
        lines.append(f"{a.id}: {a.name}{' in ' + a.repository if a.repository else ''}{then}{' | options: ' + options if options else ''}\n  {truncate(a.command, 200)}")
    runs = await action_service.recent_runs(ctx.session, ctx.project.id, 5)
    if runs:
        lines.append("Latest runs: " + "; ".join(f"#{r.id} action {r.action_id} {r.status} by {r.started_by}" for r in runs))
    return "\n".join(lines) or "No actions."


@tool("save_action", "Create or change an action: a script the user runs with one click (no model, no tokens). Show it in chat as [Label](action:ID).", SaveActionArgs)
async def save_action(ctx: ToolContext, args: SaveActionArgs) -> str:
    by = ctx.agent.name
    if not args.id:
        action = await action_service.create(
            ctx.session,
            ctx.project.id,
            name=args.name,
            command=args.command,
            description=args.description,
            repository=args.repository,
            options=args.options,
            next_ids=args.next,
            agent_id=ctx.agent.id,
            by=by,
        )
        return f"Action {action.id} created. Button in chat: [{action.name}](action:{action.id})"
    action = await action_service.get(ctx.session, ctx.project.id, args.id)
    fields = {k: getattr(args, k) or None for k in ("name", "description", "command", "repository")}
    fields |= {"options": args.options, "next_ids": args.next}
    if "description" in args.model_fields_set:
        fields["description"] = args.description
    if "repository" in args.model_fields_set:
        fields["repository"] = args.repository
    await action_service.update(ctx.session, action, fields, by=by)
    return f"Action {action.id} saved."


@tool("delete_action", "Delete an action.", ActionRef)
async def delete_action(ctx: ToolContext, args: ActionRef) -> str:
    await action_service.remove(ctx.session, await action_service.get(ctx.session, ctx.project.id, args.id))
    return f"Action {args.id} deleted."


@tool("run_action", "Run an action now, as a job. A failure reaches the manager as a note.", RunActionArgs)
async def run_action(ctx: ToolContext, args: RunActionArgs) -> str:
    action = await action_service.get(ctx.session, ctx.project.id, args.id)
    run = await action_flow.start(ctx.session, ctx.runs, ctx.project, action, args.values, ctx.agent.name)
    return f"Run #{run.id} of {action.name} started; its output is on the Actions page."
