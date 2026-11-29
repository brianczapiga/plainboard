"""Per-agent inbox: updates are collected and prepended to the agent's next turn."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import InboxItem, utcnow


async def push(session: AsyncSession, agent_id: int, text: str) -> int:
    item = InboxItem(agent_id=agent_id, text=text)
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
