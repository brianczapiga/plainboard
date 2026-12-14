"""Tool registry: the single place where agent tools are defined.

A tool = name + description + pydantic args model + async handler + roles. Tool definitions are
sent to the runner with every run (provider-agnostic JSON schema); calls come back through the
internal API and are executed here with the same services the REST API uses.

Add a tool: create a function in one of the modules of this package and decorate it with
``@tool(...)``. Nothing else is required.
"""

from __future__ import annotations

import logging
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


def tool_defs_for(agent: Agent, features: frozenset[str] = frozenset()) -> list[ToolDef]:
    return [t.definition() for t in tools_for(agent, features)]


def all_tools() -> list[Tool]:
    return list(_TOOLS.values())


async def execute(name: str, ctx: ToolContext, raw_args: dict[str, Any] | None) -> ToolCallResult:
    tool_ = _TOOLS.get(name)
    if tool_ is None or tool_.handler is None:
        return ToolCallResult(text=f"Unknown tool: {name}", is_error=True)
    roles = frozenset((VISITOR,)) if getattr(ctx.run, "doc_chat", None) is not None else roles_of(ctx.agent)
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
    from . import actions, automation, board, customer_texts, dashboards, docs, docs_assistant, docs_theme, flow, ideas, integrations, jobs, knowledge, project, repos, search, signals, skills, storage, team, todos, scratchpad  # noqa: F401


_load_modules()


class ReadOutputArgs(BaseModel):
    id: str
    find: str = Field(default="", description="Jump to this literal text")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=4000, ge=1, le=12000)


@tool("read_output", "More of a board result by id from this turn. Offset and limit in characters.", ReadOutputArgs)
async def read_output(ctx: ToolContext, args: ReadOutputArgs) -> str:
    return ctx.run.outputs.read(args.id, args.offset, args.limit, args.find, lambda name: bool(_TOOLS[name].roles & roles_of(ctx.agent)))
