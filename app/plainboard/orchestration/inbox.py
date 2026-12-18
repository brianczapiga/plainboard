"""Per-agent inbox: updates are collected and prepended to the agent's next turn."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Agent, InboxItem, Project, utcnow
from ..services import flow_log


async def push(session: AsyncSession, agent_id: int, text: str, wake_at: datetime | None = None) -> int:
    """``wake_at``: the update should wake the agent, but only then (a quiet time); see ``due_wakes``."""
    item = InboxItem(agent_id=agent_id, text=text, wake_at=wake_at)
    session.add(item)
    await session.commit()
    return item.id


async def unread_since(session: AsyncSession, agent_id: int, first_id: int) -> list[tuple[int, str]]:
    rows = await session.execute(
        select(InboxItem.id, InboxItem.text).where(InboxItem.agent_id == agent_id, InboxItem.consumed_at.is_(None), InboxItem.id >= first_id).order_by(InboxItem.id)
    )
    return [(row.id, row.text) for row in rows]


async def consume(session: AsyncSession, agent_id: int, ids: set[int] | None = None, exclude: set[int] | None = None) -> list[str]:
    """Take the unread updates (only ``ids`` if given, none of ``exclude``): the agent has them now."""
    query = select(InboxItem).where(InboxItem.agent_id == agent_id, InboxItem.consumed_at.is_(None))
    if ids is not None:
        query = query.where(InboxItem.id.in_(ids))
    if exclude:
        query = query.where(InboxItem.id.not_in(exclude))
    items = (await session.scalars(query.order_by(InboxItem.id))).all()
    now = utcnow()
    for item in items:
        item.consumed_at = now
    await session.commit()
    return [item.text for item in items]


async def pending_count(session: AsyncSession, agent_id: int) -> int:
    items = await session.scalars(select(InboxItem.id).where(InboxItem.agent_id == agent_id, InboxItem.consumed_at.is_(None)))
    return len(items.all())


async def wake_due(session: AsyncSession, runs: Any, now: datetime) -> list[int]:
    """Wake agents with an unread update whose held wake-up is due (``runs``: the RunManager). Not while their
    project or its limits are paused or the agent is off: it stays held until then. Returns their projects."""
    rows = await session.scalars(select(InboxItem.agent_id).where(InboxItem.consumed_at.is_(None), InboxItem.wake_at <= now).distinct())
    projects = []
    for agent_id in rows.all():
        agent = await session.get(Agent, agent_id)
        project = await session.get(Project, agent.project_id) if agent else None
        if project is None or not agent.enabled or project.paused_at or project.limit_paused_at:
            continue
        await runs.request_wake(session, agent_id)
        await woken(session, agent_id)
        await flow_log.record(session, project.id, "agent.woken_late", agent_id=agent_id)
        projects.append(project.id)
    return projects


async def woken(session: AsyncSession, agent_id: int) -> None:
    """The agent gets a turn for its updates: no held wake-up is left over."""
    await session.execute(update(InboxItem).where(InboxItem.agent_id == agent_id, InboxItem.consumed_at.is_(None), InboxItem.wake_at.is_not(None)).values(wake_at=None))
    await session.commit()
