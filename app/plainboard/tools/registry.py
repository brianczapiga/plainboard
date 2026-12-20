"""Tool registry: the single place where agent tools are defined.

A tool = name + description + pydantic args model + async handler + roles. Tool definitions are
sent to the runner with every run (provider-agnostic JSON schema); calls come back through the
internal API and are executed here with the same services the REST API uses.

Add a tool: create a function in one of the modules of this package and decorate it with
``@tool(...)``. Nothing else is required.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from plainboard_protocol import ToolCallResult, ToolDef
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Agent, Project
from ..services.errors import ServiceError

if TYPE_CHECKING:
    from ..orchestration.run_manager import RunContext, RunManager

log = logging.getLogger(__name__)

MANAGER = "manager"
WORKER = "worker"
DOC_AGENT = "doc_agent"  # the agent of a doc site (Agent.doc_site_id): a worker that also writes its site's pages
VISITOR = "doc_visitor"  # a doc site's assistant for visitors (orchestration/docs_assistant.py): nothing else, and no agent has it
SUPPORT = "support"  # a support agent's turn (orchestration/support.py): only with ``RunContext.support``, and no agent has it
ALL = (MANAGER, WORKER)
SEARCH = "search"  # a feature: tools of it go only to agents whose project has it (``RunManager`` names them)
DOCS = "docs"  # the project has a doc site (services/docs.py)


@dataclass
class ToolContext:
    session: AsyncSession
    project: Project
    agent: Agent
    run: RunContext
    runs: RunManager


class ToolError(Exception):
    pass


class NoArgs(BaseModel):
    pass


Handler = Callable[[ToolContext, Any], Awaitable[str]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Handler | None
    roles: frozenset[str]
    local: bool = False
    feature: str | None = None  # only where this feature is on

    def definition(self) -> ToolDef:
        return ToolDef(name=self.name, description=self.description, input_schema=clean_schema(self.args_model.model_json_schema()), local=self.local)


_TOOLS: dict[str, Tool] = {}


def tool(name: str, description: str, args: type[BaseModel] = NoArgs, roles: tuple[str, ...] = ALL, local: bool = False, feature: str | None = None):
    def register(fn: Handler | None) -> Handler | None:
        if name in _TOOLS:
            raise RuntimeError(f"Duplicate tool {name}")
        _TOOLS[name] = Tool(name, description, args, fn, frozenset(roles), local, feature)
        return fn

    return register


def local_tool(name: str, description: str, args: type[BaseModel], roles: tuple[str, ...] = ALL, feature: str | None = None) -> None:
    """Declare a tool that the runner executes itself (needs the agent's filesystem)."""
    tool(name, description, args, roles, local=True, feature=feature)(None)


def clean_schema(node: Any, mapping: bool = False) -> Any:
    """Make pydantic schemas compact - they are sent with every request.

    Drops auto-generated titles and ``default: null`` and turns ``anyOf: [X, null]`` (optional
    fields) into plain ``X``; optionality is already expressed by ``required``.
    """
    if isinstance(node, dict):
        if not mapping:
            variants = node.get("anyOf")
            if isinstance(variants, list) and len(variants) == 2 and {"type": "null"} in variants:
                (inner,) = [v for v in variants if v != {"type": "null"}]
                node = {**{k: v for k, v in node.items() if k != "anyOf"}, **inner}
            if node.get("default", 0) is None:
                node = {k: v for k, v in node.items() if k != "default"}
        out = {}
        for key, value in node.items():
            if mapping:
                out[key] = clean_schema(value)
            elif key == "title" and isinstance(value, str):
                continue
            else:
                out[key] = clean_schema(value, mapping=key in ("properties", "$defs"))
        return out
    if isinstance(node, list):
        return [clean_schema(item) for item in node]
    return node


def role_of(agent: Agent) -> str:
    return MANAGER if agent.is_manager else WORKER


def roles_of(agent: Agent) -> frozenset[str]:
    if getattr(agent, "doc_site_id", None) is not None:
        return frozenset((WORKER, DOC_AGENT))
    return frozenset((role_of(agent),))


def tools_for(agent: Agent, features: frozenset[str] = frozenset()) -> list[Tool]:
    roles = roles_of(agent)
    return [t for t in _TOOLS.values() if roles & t.roles and (t.feature is None or t.feature in features)]


# Keep the common workflow typed. Specialist tools cost their schema only on demand,
# or when the assignment explicitly calls for them. Runner-local tools must stay direct.
_DEFER = frozenset("""
    list_actions save_action delete_action run_action list_schedules create_schedule update_schedule delete_schedule
    customer_text_todo set_customer_texts list_dashboards get_dashboard save_dashboard test_source get_values
    manage_doc_site manage_doc_version doc_api_keys doc_assistant_stats order_docs
    forget_branch hold_branch release_branch return_branch time_report flow_check
    list_ideas get_idea set_idea_customer_texts take_ideas leave_out_ideas ticket_to_idea
    list_mcp_servers create_mcp_server update_mcp_server delete_mcp_server member_notes edit_member_note
    get_project update_project set_parallel_agents share_preview add_repository update_repository remove_repository
    set_agent_repositories promotion_preview promote_branch list_signals get_signal update_signals close_signals
    signal_to_ticket signal_keys signal_rules list_issues get_issue issue_to_ticket dismiss_issues reply_issue assign_issue close_issue issue_templates list_skills update_skill remove_skill list_cleanup delete_cleanup
    list_models subscription_limits get_agent create_agent update_agent delete_agent stop_agent pause_team resume_team
    sort_tickets color_label list_runs read_chat support_agents
""".split())
_MEMBER_DEFER = frozenset({"create_tasks", "list_assignments", "get_board_summary"})


class ExtraArgs(BaseModel):
    name: str = ""
    arguments: dict[str, Any] | None = None


def tool_profile(agent: Agent, features: frozenset[str], task: str) -> dict[str, list[str]]:
    named = set(re.findall(r"\w+", task))
    direct, extra = [], []
    roles = roles_of(agent)
    for t in _TOOLS.values():
        if not roles & t.roles:
            continue
        # A manager can create the first site mid-session. Its browser tools cannot be
        # proxied through extra_tool, and both validate access to the site on every call.
        if t.feature and t.feature not in features and not (agent.is_manager and t.local and t.feature == DOCS):
            continue
        defer = t.name in _DEFER or (not agent.is_manager and t.name in _MEMBER_DEFER)
        (extra if defer and not t.local and t.name not in named else direct).append(t.name)
    return {"direct": direct, "extra": extra}


def tool_defs_for(agent: Agent, features: frozenset[str] = frozenset(), *, profile: dict[str, list[str]] | None = None) -> list[ToolDef]:
    profile = profile or tool_profile(agent, features, "")
    roles = roles_of(agent)
    direct = [t.definition() for name in profile["direct"] if (t := _TOOLS.get(name)) and roles & t.roles]
    names = [name for name in profile["extra"] if (t := _TOOLS.get(name)) and roles & t.roles]
    schema = clean_schema(ExtraArgs.model_json_schema())
    schema["properties"]["name"]["description"] = ", ".join(names)
    direct.append(
        ToolDef(
            name="extra_tool",
            description="Name alone shows the schema. Pass arguments ({} for none) to run. Omit both for current catalog.",
            input_schema=schema,
        )
    )
    return direct


def resolve_extra(agent: Agent, features: frozenset[str], raw: dict[str, Any]) -> ToolCallResult | tuple[str, dict[str, Any]]:
    """Resolve before normal validation and output paging. Never proxy a runner-local tool."""
    try:
        args = ExtraArgs.model_validate(raw)
    except ValidationError:
        return ToolCallResult(text="Use name (string) and optional arguments (object).", is_error=True)
    available = {t.name: t for t in tools_for(agent, features) if not t.local}
    if not args.name:
        return ToolCallResult(text=", ".join(available))
    if args.name not in available:
        return ToolCallResult(text=f"Tool {args.name} is not available via extra_tool", is_error=True)
    if args.arguments is None:
        return ToolCallResult(text=available[args.name].definition().model_dump_json(exclude={"local"}))
    return args.name, args.arguments


def all_tools() -> list[Tool]:
    return list(_TOOLS.values())


async def execute(name: str, ctx: ToolContext, raw_args: dict[str, Any] | None) -> ToolCallResult:
    tool_ = _TOOLS.get(name)
    if tool_ is None or tool_.handler is None:
        return ToolCallResult(text=f"Unknown tool: {name}", is_error=True)
    roles = frozenset((VISITOR,)) if getattr(ctx.run, "doc_chat", None) is not None else roles_of(ctx.agent)
    if getattr(ctx.run, "support", None) is not None:
        roles |= {SUPPORT}  # its token allows only the tools of its permissions (``RunContext.tools``)
    if not roles & tool_.roles:
        return ToolCallResult(text=f"Tool {name} is not available to you", is_error=True)
    try:
        args = tool_.args_model.model_validate(raw_args or {})
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        return ToolCallResult(text=f"Invalid arguments: {problems}", is_error=True)
    try:
        return ToolCallResult(text=await tool_.handler(ctx, args))
    except (ServiceError, ToolError) as exc:
        return ToolCallResult(text=str(exc), is_error=True)
    except Exception as exc:
        log.exception("Tool %s crashed", name)
        return ToolCallResult(text=f"Internal error in {name}: {exc}", is_error=True)


def _load_modules() -> None:
    from . import actions, automation, board, customer_texts, dashboards, docs, docs_assistant, docs_theme, flow, ideas, integrations, issues, jobs, knowledge, project, repos, search, signals, skills, storage, support, team, todos, scratchpad  # noqa: F401


_load_modules()


class ReadOutputArgs(BaseModel):
    id: str
    find: str = Field(default="", description="Jump to this literal text")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=4000, ge=1, le=12000)


@tool("read_output", "More of a board result by id from this turn. Offset and limit in characters.", ReadOutputArgs)
async def read_output(ctx: ToolContext, args: ReadOutputArgs) -> str:
    return ctx.run.outputs.read(args.id, args.offset, args.limit, args.find, lambda name: bool(_TOOLS[name].roles & roles_of(ctx.agent)))
