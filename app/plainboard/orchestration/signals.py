"""Tells managers of new signals in their project's inbox (services/signals.py), without a model.

New signals come as one short note per bundle in the manager's updates: at most one note per project every
``NOTE_EVERY``, so a burst becomes one note. Only a bundle with an error wakes the manager with a turn of its own,
and at most once every ``WAKE_EVERY`` (one held back comes then, if the note is still unread); the rest arrives with his next turn. While the project, its limits or
everything is paused, nothing is told: the signals wait in the inbox and come afterwards. Signals that lie longer
than a day are mentioned again once a day (no turn), and the retention deletes what nobody handled.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..models import Agent, Project, SignalSeverity, utcnow
from ..services import flow_log, issues, pipelines
from ..services import signals as signal_service
from . import inbox
from .run_manager import RunManager

log = logging.getLogger(__name__)

NOTE_EVERY = timedelta(minutes=5)
WAKE_EVERY = timedelta(minutes=15)
REMIND_EVERY = timedelta(hours=24)
PURGE_EVERY = timedelta(hours=1)


class SignalWatcher:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], runs: RunManager, interval: float = 30.0):
        self._sm = sessionmaker
        self._runs = runs
        self._interval = interval
        self._task: asyncio.Task[None] | None = None
        # In memory, per project: when its manager got the last note, wake-up and reminder. After a restart he may
        # hear once more, never less: what was told is marked on the signals.
        self._noted: dict[int, datetime] = {}
        self._woken: dict[int, datetime] = {}
        self._reminded: dict[int, datetime] = {}
        self._purged: datetime | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="signal-watcher")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.tick()
            except Exception:
                log.exception("Signal watcher tick failed")

    async def tick(self, now: datetime | None = None) -> int:
        """Returns how many managers got a note."""
        now = now or utcnow()
        told = 0
        async with self._sm() as s:
            if self._purged is None or now - self._purged >= PURGE_EVERY:
                self._purged = now
                for project_id, n in (await signal_service.purge(s, now)).items():
                    if manager := await self._manager(s, project_id):
                        project = await s.get(Project, project_id)
                        await inbox.push(s, manager.id, f"Signals: {n} nobody handled for {project.signal_retention_days} days were deleted from the inbox, with their files.")
            if self._runs.runnerless or self._runs.paused:
                return 0
            for project_id in await inbox.wake_due(s, self._runs, now):  # held back by WAKE_EVERY, still unread
                self._woken[project_id] = now
            for project_id, signals in (await signal_service.undelivered(s)).items():
                project = await s.get(Project, project_id)
                if project is None or project.paused_at or project.limit_paused_at:
                    continue
                notifications = issues.settings(project)["manager_notifications"]
                # Apply the issue source policy only to workflows, even in a mixed bundle.
                if notifications == "off":
                    skipped = [x for x in signals if pipelines.is_pipeline(x)]
                    if skipped:
                        await signal_service.mark_delivered(s, skipped, now)
                        signals = [x for x in signals if not pipelines.is_pipeline(x)]
                        if not signals:
                            continue
                if (last := self._noted.get(project_id)) and now - last < NOTE_EVERY:
                    continue  # they gather into the next bundle
                manager = await self._manager(s, project_id)
                if manager is None:
                    continue
                total = sum((await signal_service.open_counts(s, project_id)).values())
                error = any(x.severity == SignalSeverity.ERROR and (notifications == "wake" or not pipelines.is_pipeline(x)) for x in signals)
                quiet = (woken := self._woken.get(project_id)) and now - woken < WAKE_EVERY
                wake = error and not quiet
                await inbox.push(s, manager.id, signal_service.note(signals, total), wake_at=woken + WAKE_EVERY if error and quiet else None)
                await signal_service.mark_delivered(s, signals, now)
                self._noted[project_id] = self._reminded[project_id] = now
                if wake:
                    self._woken[project_id] = now
                    await self._runs.request_wake(s, manager.id)
                    await inbox.woken(s, manager.id)
                await flow_log.record(s, project_id, "manager.told_of_signals", agent_id=manager.id, signals=len(signals), woken=wake)
                told += 1
            for project_id, (n, oldest) in (await signal_service.lying(s, now)).items():
                if (last := self._reminded.get(project_id)) and now - last < REMIND_EVERY:
                    continue
                project = await s.get(Project, project_id)
                manager = await self._manager(s, project_id)
                if project is None or manager is None or project.paused_at or project.limit_paused_at:
                    continue
                total = sum((await signal_service.open_counts(s, project_id)).values())
                await inbox.push(s, manager.id, signal_service.reminder(n, oldest, total, now, project.signal_retention_days))
                self._reminded[project_id] = now
        return told

    async def _manager(self, s: AsyncSession, project_id: int) -> Agent | None:
        return await s.scalar(select(Agent).where(Agent.project_id == project_id, Agent.is_manager, Agent.enabled))
