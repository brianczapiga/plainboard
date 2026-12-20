from __future__ import annotations

from collections.abc import Callable

from plainboard_protocol import ProviderInfo
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import ACTIVE_RUN_STATUSES, Agent, Attachment, Conversation, Job, JobStatus, McpServer, Message, Project, Repository, Run, RunStatus
from ..schemas import AgentCreate, AgentOut, AgentUpdate, MessageOut
from . import accounts as account_service
from . import settings as settings_service
from . import own_notes as own_note_service
from . import todos as todo_service
from .errors import NotFound, ServiceError
from .util import slugify

NULLABLE_FIELDS = {"effort", "summary_effort", "max_turns", "account_id"}
PALETTE = ["#6366f1", "#0ea5e9", "#10b981", "#f59e0b", "#ef4444", "#8b5cf6", "#ec4899", "#14b8a6", "#84cc16", "#f97316"]


def equivalent_model(catalog: list[ProviderInfo], model: str, target: str) -> str | None:
    """The target provider's model of the same size (tier) as ``model``, which may belong to any provider."""
    providers = {p.name: p for p in catalog}
    if target not in providers or not providers[target].models:
        return None
    models = providers[target].models
    if any(m.id == model for m in models):
        return model
    tier = next((m.tier for p in catalog for m in p.models if m.id == model), None)
    return next((m.id for m in models if m.tier == tier), models[0].id)


async def _unique_slug(session: AsyncSession, project_id: int, name: str, exclude_id: int | None = None) -> str:
    base = slugify(name, "agent")
    slug, n = base, 2
    while True:
        q = select(Agent.id).where(Agent.project_id == project_id, Agent.slug == slug)
        if exclude_id:
            q = q.where(Agent.id != exclude_id)
        if (await session.scalar(q)) is None:
            return slug
        slug, n = f"{base}-{n}", n + 1


async def _set_mcp_servers(session: AsyncSession, agent: Agent, ids: list[int]) -> None:
    servers = (await session.scalars(select(McpServer).where(McpServer.id.in_(ids)))).all() if ids else []
    for server in servers:
        if server.project_id not in (None, agent.project_id):
            raise ServiceError(f"MCP server {server.name} belongs to another project")
    agent.mcp_servers = list(servers)


async def _set_repositories(session: AsyncSession, agent: Agent, ids: list[int]) -> None:
    repos = (await session.scalars(select(Repository).where(Repository.id.in_(ids)))).all() if ids else []
    if any(r.project_id != agent.project_id for r in repos):
        raise ServiceError("Repository belongs to another project")
    agent.repositories = list(repos)


async def members(session: AsyncSession, project_id: int) -> int:
    """The team members the project's agent limit counts: neither its manager nor the agents of its doc sites."""
    q = select(func.count(Agent.id)).where(Agent.project_id == project_id, ~Agent.is_manager, Agent.doc_site_id.is_(None))
    return await session.scalar(q) or 0


async def create(
    session: AsyncSession, project_id: int, data: AgentCreate, *, is_manager: bool = False, catalog: list[ProviderInfo] | None = None,
    doc_site_id: int | None = None,
) -> Agent:
    """``catalog`` (the runner's providers) lets an agent on another provider than the default get that provider's models."""
    s = await settings_service.get_all(session)
    provider = data.provider or s["default_provider"]
    model = data.model or (s["default_manager_model"] if is_manager else s["default_worker_model"])
    summary_model = data.summary_model or s["default_summary_model"]
    if catalog and provider != s["default_provider"]:
        model = data.model or equivalent_model(catalog, model, provider) or model
        summary_model = data.summary_model or equivalent_model(catalog, summary_model, provider) or summary_model
    await account_service.check_pin(session, data.account_id, provider, project_id)
    if not is_manager and doc_site_id is None:
        limit = await session.scalar(select(Project.agent_limit).where(Project.id == project_id))
        if limit is not None and await members(session, project_id) >= limit:
            raise ServiceError(
                f"Limit of {limit} agents reached: this project allows at most {limit} agents (manager and doc agents don't count). "
                "Remove an agent or raise the limit in the project settings.",
                409,
            )
    count = await session.scalar(select(func.count(Agent.id)).where(Agent.project_id == project_id)) or 0
    agent = Agent(
        project_id=project_id,
        name=data.name,
        slug=await _unique_slug(session, project_id, data.name),
        role=data.role,
        is_manager=is_manager,
        description=data.description,
        instructions=data.instructions,
        provider=provider,
        model=model,
        effort=data.effort if data.effort is not None else s["default_manager_effort" if is_manager else "default_worker_effort"],
        toolset=data.toolset,
        context_limit_tokens=data.context_limit_tokens or int(s["default_context_limit"]),
        keep_recent_messages=data.keep_recent_messages if data.keep_recent_messages is not None else int(s["default_keep_recent"]),
        summary_model=summary_model,
        summary_effort=data.summary_effort or None,
        max_turns=data.max_turns,
        color=data.color or PALETTE[count % len(PALETTE)],
        all_repos=data.all_repos,
        account_id=data.account_id,
        doc_site_id=doc_site_id,
    )
    agent.mcp_servers = []
    agent.repositories = []
    if data.mcp_server_ids:
        await _set_mcp_servers(session, agent, data.mcp_server_ids)
    if data.repository_ids:
        await _set_repositories(session, agent, data.repository_ids)
    session.add(agent)
    await session.flush()
    session.add(Conversation(agent_id=agent.id))
    await session.commit()
    await publish(session, agent)
    return agent


async def pause_team(session: AsyncSession, project_id: int) -> list[Agent]:
    """Pause every member that is working or could: one step instead of one per member. The
    members it paused are remembered, so ``resume_team`` leaves alone whoever was off before."""
    members = list(await session.scalars(select(Agent).where(Agent.project_id == project_id, ~Agent.is_manager, Agent.enabled).order_by(Agent.id)))
    for agent in members:
        agent.enabled, agent.team_pause = False, True
    await session.commit()
    return members


async def resume_team(session: AsyncSession, project_id: int) -> list[Agent]:
    """Enable the members that were paused together again. Returns them."""
    members = list(await session.scalars(select(Agent).where(Agent.project_id == project_id, Agent.team_pause).order_by(Agent.id)))
    for agent in members:
        agent.enabled, agent.team_pause = True, False
    await session.commit()
    return members


async def update(session: AsyncSession, agent: Agent, data: AgentUpdate, catalog: list[ProviderInfo] | None = None) -> Agent:
    fields = data.model_dump(exclude_unset=True)
    if "enabled" in fields:
        agent.team_pause = False  # switched by hand: the team's pause no longer speaks for this member
    if fields.get("provider") and fields["provider"] != agent.provider:
        if catalog:  # keep the models' size on the new provider
            for key in ("model", "summary_model"):
                if not fields.get(key):
                    fields[key] = equivalent_model(catalog, getattr(agent, key), fields["provider"]) or getattr(agent, key)
        # The old provider's session means nothing to the new one: start fresh from summary + recent messages.
        conv = await conversation_for(session, agent.id)
        conv.provider_session_id, conv.context_tokens, conv.session_cost_usd = None, 0, 0.0
        if "account_id" not in fields and agent.account_id:
            fields["account_id"] = None  # the pinned account belongs to the old provider
    if fields.get("account_id") is not None:
        await account_service.check_pin(session, fields["account_id"], fields.get("provider") or agent.provider, agent.project_id)
    mcp_ids = fields.pop("mcp_server_ids", None)
    repo_ids = fields.pop("repository_ids", None)
    if "name" in fields and fields["name"] != agent.name:
        agent.slug = await _unique_slug(session, agent.project_id, fields["name"], exclude_id=agent.id)
    if agent.is_manager and fields.get("enabled") is False:
        raise ServiceError("The manager cannot be disabled")
    for key, value in fields.items():
        if key in ("effort", "summary_effort") and value == "":
            value = None
        if value is None and key not in NULLABLE_FIELDS:
            continue  # "not provided" for required columns
        setattr(agent, key, value)
    if mcp_ids is not None:
        await _set_mcp_servers(session, agent, mcp_ids)
    if repo_ids is not None:
        await _set_repositories(session, agent, repo_ids)
    await session.commit()
    await publish(session, agent)
    return agent


async def delete(session: AsyncSession, agent: Agent) -> None:
    if agent.is_manager:
        raise ServiceError("The manager agent cannot be deleted")
    project_id, agent_id = agent.project_id, agent.id
    await session.delete(agent)
    await session.commit()
    bus.publish(project_id, "agent.deleted", {"id": agent_id})


async def get(session: AsyncSession, agent_id: int) -> Agent:
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise NotFound("Agent not found")
    return agent


async def list_for_project(session: AsyncSession, project_id: int, *, doc_agents: bool = True) -> list[Agent]:
    """``doc_agents=False``: the team as it is shown, without the hidden agents of the doc sites."""
    q = select(Agent).where(Agent.project_id == project_id).order_by(Agent.is_manager.desc(), Agent.id)
    if not doc_agents:
        q = q.where(Agent.doc_site_id.is_(None))
    return list((await session.scalars(q)).all())


async def get_manager(session: AsyncSession, project_id: int) -> Agent:
    agent = await session.scalar(select(Agent).where(Agent.project_id == project_id, Agent.is_manager.is_(True)))
    if agent is None:
        raise NotFound("Project has no manager")
    return agent


async def resolve(session: AsyncSession, project_id: int, ref: str | int) -> Agent:
    """Find an agent by id, slug or (case-insensitive) name - convenient for LLM tool calls."""
    agents = await list_for_project(session, project_id)
    text = str(ref).strip().lstrip("@").lower()
    for agent in agents:
        if str(agent.id) == text or agent.slug == text or agent.name.lower() == text:
            return agent
    names = ", ".join(a.slug for a in agents)
    raise NotFound(f"No agent '{ref}'. Available: {names}")


async def conversation_for(session: AsyncSession, agent_id: int) -> Conversation:
    conv = await session.scalar(select(Conversation).where(Conversation.agent_id == agent_id))
    if conv is None:
        conv = Conversation(agent_id=agent_id)
        session.add(conv)
        await session.commit()
    return conv


async def messages(session: AsyncSession, conv: Conversation, *, before_id: int | None = None, limit: int = 60, kinds: tuple[str, ...] | None = None) -> list[Message]:
    """The latest messages of a conversation, newest first."""
    q = select(Message).where(Message.conversation_id == conv.id)
    if before_id:
        q = q.where(Message.id < before_id)
    if kinds:
        q = q.where(Message.kind.in_(kinds))
    return list((await session.scalars(q.order_by(Message.id.desc()).limit(limit))).all())


async def send_files(session: AsyncSession, agent: Agent, files: list[Attachment], *, run_id: int | None = None) -> Message:
    """Show files in the agent's chat as a message of their own (images inline). Not part of the
    agent's context: it knows what it sent from its tool call."""
    conv = await conversation_for(session, agent.id)
    meta = {"attachments": [{"id": f.id, "filename": f.filename, "content_type": f.content_type, "size": f.size} for f in files]}
    message = Message(conversation_id=conv.id, role="assistant", kind="files", content="", meta=meta, run_id=run_id)
    session.add(message)
    await session.commit()
    bus.publish(agent.project_id, "message.created", MessageOut.model_validate(message))
    return message


async def files_shown(session: AsyncSession, assignment_id: int) -> list[tuple[int, str]]:
    """What an agent showed in its own chat while it worked on an assignment (send_files): attachment id and name."""
    turns = select(Run.id).where(Run.assignment_id == assignment_id)
    shown: dict[int, str] = {}
    for meta in await session.scalars(select(Message.meta).where(Message.kind == "files", Message.run_id.in_(turns)).order_by(Message.id)):
        for item in meta.get("attachments", []):
            shown[item["id"]] = item["filename"]
    return list(shown.items())


# Why an agent's queued turn has not started, as far as the app knows it (RunManager.waits_for).
waits_for: Callable[[Agent], str | None] = lambda agent: None


async def to_out(session: AsyncSession, agents: list[Agent]) -> list[AgentOut]:
    if not agents:
        return []
    ids = [a.id for a in agents]
    rows = (
        await session.execute(
            select(Run.agent_id, Run.status).where(Run.agent_id.in_(ids), Run.status.in_(ACTIVE_RUN_STATUSES)).distinct()
        )
    ).all()
    status: dict[int, str] = {}
    for agent_id, run_status in rows:
        if run_status == RunStatus.RUNNING or agent_id not in status:
            status[agent_id] = "running" if run_status == RunStatus.RUNNING else "queued"
    jobs: dict[int, list[str]] = {}  # an action's run (#213) is not the agent's work
    for agent_id, command in (await session.execute(select(Job.agent_id, Job.command).where(Job.agent_id.in_(ids), Job.status == JobStatus.RUNNING, Job.action_run_id.is_(None)).order_by(Job.id))).all():
        jobs.setdefault(agent_id, []).append(" ".join(command.split())[:120])
    todos = await todo_service.open_counts(session, ids)
    own_notes = await own_note_service.counts(session, ids)
    convs = {c.agent_id: c for c in (await session.scalars(select(Conversation).where(Conversation.agent_id.in_(ids)))).all()}
    waiting = {a.project_id for a in agents if status.get(a.id) == "queued"}
    resting = set(await session.scalars(select(Project.id).where(Project.id.in_(waiting), Project.paused_at.is_not(None)))) if waiting else set()
    out = []
    for agent in agents:
        conv = convs.get(agent.id)
        item = AgentOut.model_validate(agent)
        item.mcp_server_ids = [s.id for s in agent.mcp_servers]
        item.repository_ids = [r.id for r in agent.repositories]
        # Only background jobs left (a build, a preview server): not idle, but free for new work.
        item.job_commands = jobs.get(agent.id, [])[:10]
        item.running_jobs = len(jobs.get(agent.id, []))
        item.status = status.get(agent.id, "background" if item.running_jobs else "idle")  # type: ignore[assignment]
        if item.status == "queued":
            item.waits_for = waits_for(agent) or ("paused" if agent.project_id in resting else None)  # type: ignore[assignment]
        item.open_todos = todos.get(agent.id, 0)
        item.own_notes = own_notes.get(agent.id, 0)
        if conv:
            item.context_tokens = conv.context_tokens
            item.base_context_tokens = conv.session_base_tokens
            item.total_cost_usd = conv.total_cost_usd
            item.total_input_tokens = conv.total_input_tokens
            item.total_output_tokens = conv.total_output_tokens
        out.append(item)
    return out


async def publish(session: AsyncSession, agent: Agent) -> None:
    (out,) = await to_out(session, [agent])
    bus.publish(agent.project_id, "agent.upserted", out)


async def publish_by_id(session: AsyncSession, agent_id: int) -> None:
    agent = await session.get(Agent, agent_id)
    if agent is not None:
        await session.refresh(agent)
        await publish(session, agent)
