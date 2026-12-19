"""Support agents (#253, services/support.py): the manager names and instructs them; a support agent's turn asks the
manager. Permissions, limits, webhook and key are set by people of the project only: no tool here touches them."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field

from ..schemas import SupportAgentConfig
from ..services import support as support_service
from .registry import MANAGER, SUPPORT, ToolContext, ToolError, tool


class AskManagerArgs(BaseModel):
    question: str = Field(min_length=1, max_length=4000)


@tool("ask_manager", "Ask the project's manager and wait for the answer. Only for what you cannot look up.", AskManagerArgs, roles=(SUPPORT,))
async def ask_manager(ctx: ToolContext, args: AskManagerArgs) -> str:
    if ctx.run.support is None:
        raise ToolError("Not available.")
    await ctx.session.commit()  # no transaction is held while waiting
    return "Manager: " + await ctx.runs.support.ask_manager(ctx.run, args.question)


class SupportAgentsArgs(BaseModel):
    action: Literal["list", "create", "update"] = "list"
    agent: str = Field(default="", description="update: id or name")
    name: str | None = Field(default=None, max_length=100)
    model: str | None = Field(default=None, max_length=100, description='"" = default small model')
    effort: str | None = Field(default=None, max_length=20)
    instructions: str | None = Field(default=None, max_length=20000)
    notes: list[Annotated[str, Field(max_length=1000)]] | None = Field(default=None, max_length=50, description="Replaces its notes: what it must (not) do or reveal")
    enabled: bool | None = None
    only_relevant: bool | None = Field(default=None, description="Leaves messages not for it unanswered (no_reply)")
    context_tokens: int | None = Field(default=None, ge=5000, le=1_000_000, description="A conversation past this context starts a fresh session with a recap")
    idle_minutes: int | None = Field(default=None, ge=1, le=1440, description="... as after this long without a turn")
    batch_seconds: int | None = Field(default=None, ge=0, le=300, description="Messages this close together make one turn")


def _line(agent) -> str:
    allowed = ",".join(p for p in support_service.PERMISSIONS if (agent.permissions or {}).get(p)) or "none"
    key = "key" if agent.key_hash else "no key"
    return f"#{agent.id} {agent.name} [{'on' if agent.enabled else 'off'}, {key}{', only relevant' if agent.only_relevant else ''}] {agent.model or 'default model'}; may: {allowed}; notes: {len(agent.notes or [])}; fresh past {agent.context_tokens} tokens or {agent.idle_minutes} min, batch {agent.batch_seconds}s"


@tool(
    "support_agents",
    "Support agents answer outside questions via API (briefing support). List, create or update name, model, effort, instructions, notes, only_relevant, context limits, batching; permissions, rate limits and keys only people set.",
    SupportAgentsArgs,
    roles=(MANAGER,),
)
async def support_agents(ctx: ToolContext, args: SupportAgentsArgs) -> str:
    fields = args.model_dump(exclude_unset=True, exclude={"action", "agent"})
    config = SupportAgentConfig(**fields)
    if args.action == "list":
        return "\n".join(_line(a) for a in await support_service.list_for_project(ctx.session, ctx.project.id)) or "No support agents."
    if args.action == "create":
        if not args.name:
            raise ToolError("Give a name.")
        agent, _ = await support_service.create(ctx.session, ctx.project.id, config, with_key=False)
        return f"Created {_line(agent)}. People of the project give it permissions and a key under Support."
    if not args.agent:
        raise ToolError("Give agent (id or name).")
    agent = await support_service.resolve(ctx.session, ctx.project.id, args.agent)
    return "Updated " + _line(await support_service.update(ctx.session, agent, config))
