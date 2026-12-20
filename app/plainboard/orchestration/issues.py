"""Keeps issue sources (#252, services/issues.py) in step, without a model.

Every tick: GitHub and Gitea sources that are due are read (every ``issues.POLL_EVERY``, at once after their webhook; a
failure waits longer each time and stays visible on the source), and every ``issues.GONE_EVERY`` checked for issues
deleted on GitHub (#260); the outbox goes to GitHub (replies, assignees, the issue's status: #269);
linked tickets' status changes go to their sources; and managers hear of new issues and comments (and pull requests and
their changes, #258; open issues whose ticket is done, #266) in one note per project at most every ``NOTE_EVERY``. Only new issues
(and finished tickets' open issues) wake a manager, at most once every ``WAKE_EVERY`` (a wake-up held back comes then, if the note is
still unread); comments come with his next turn. Every step stands alone: a source that is down never stops the others or any other work.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..models import Agent, Issue, IssueEvent, IssueSource, Project, Task, utcnow
from ..services import flow_log
from ..services import issues as issue_service
from . import inbox
from .run_manager import RunManager

log = logging.getLogger(__name__)

NOTE_EVERY = timedelta(minutes=10)
WAKE_EVERY = timedelta(minutes=30)
TIDY_EVERY = timedelta(hours=6)


class IssueWatcher:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], runs: RunManager, interval: float = 30.0, transport: httpx.AsyncBaseTransport | None = None):
        self._sm = sessionmaker
        self._runs = runs
        self._interval = interval
        self.transport = transport  # tests: GitHub mocked
        self._task: asyncio.Task[None] | None = None
        self._noted: dict[int, datetime] = {}
        self._woken: dict[int, datetime] = {}
        self._tidied: datetime | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="issue-watcher")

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
                log.exception("Issue watcher tick failed")

    async def tick(self, now: datetime | None = None) -> int:
        """Returns how many managers got a note."""
        now = now or utcnow()
        for step in (self._read, self._push, self._follow):
            try:
                await step(now)
            except Exception:
                log.exception("Issue watcher: %s failed", step.__name__)
        told = 0
        try:
            told = await self._tell(now)
        except Exception:
            log.exception("Issue watcher: telling managers failed")
        if self._tidied is None or now - self._tidied >= TIDY_EVERY:
            self._tidied = now
            async with self._sm() as s:
                await issue_service.tidy(s, now)
        return told

    async def _read(self, now: datetime) -> None:
        async with self._sm() as s:
            ids = [source.id for source in await issue_service.due_sources(s, now)]
        for source_id in ids:  # each in its own session: a failure rolls back only its own read
            async with self._sm() as s:
                source = await s.get(IssueSource, source_id)
                if source is None:
                    continue
                try:
                    async with issue_service.client(source, await issue_service.token(s, source), self.transport) as gh:
                        await issue_service.sync(s, source, gh, now)
                        await issue_service.check_gone(s, source, gh, now)
                except Exception as exc:  # GitHubError, or anything else: recorded, retried later
                    log.info("Issue source %s could not be read: %s", source_id, exc)
                    await issue_service.failed(s, source_id, exc, now)

    async def _push(self, now: datetime) -> None:
        async with self._sm() as s:
            pending = [(event.id, source.id, event.kind) for event, _, source in await issue_service.pending_pushes(s, now)]
        given_up: set[int] = set()
        for event_id, source_id, kind in pending:
            if source_id in given_up:
                continue  # one failure per source and tick: the rest waits for the next one
            async with self._sm() as s:
                event = await s.get(IssueEvent, event_id)
                issue = await s.get(Issue, event.issue_id) if event else None
                source = await s.get(IssueSource, source_id)
                if event is None or issue is None or source is None:
                    continue
                try:
                    async with issue_service.client(source, await issue_service.token(s, source), self.transport) as gh:
                        await issue_service.push(s, event, issue, source, gh, now)
                except Exception as exc:
                    log.info("Issue event %s could not be sent: %s", event_id, exc)
                    await issue_service.push_failed(s, event_id, exc)
                    if kind != "status":  # a status GitHub refuses (rights, no statuses there) holds up no reply
                        given_up.add(source_id)

    async def _follow(self, now: datetime) -> None:
        async with self._sm() as s:
            await issue_service.follow_tickets(s)

    async def _tell(self, now: datetime) -> int:
        if self._runs.paused:
            return 0
        told = 0
        async with self._sm() as s:
            for project_id in await inbox.wake_due(s, self._runs, now):  # held back by WAKE_EVERY, still unread
                self._woken[project_id] = now
            for project_id, (issues, comments) in (await issue_service.undelivered(s)).items():
                project = await s.get(Project, project_id)
                if project is None or project.paused_at or project.limit_paused_at:
                    continue
                notifications = issue_service.settings(project)["manager_notifications"]
                if notifications == "off":
                    await issue_service.mark_delivered(s, issues, comments, now)
                    continue
                if (last := self._noted.get(project_id)) and now - last < NOTE_EVERY:
                    continue  # they gather into the next bundle
                manager = await s.scalar(select(Agent).where(Agent.project_id == project_id, Agent.is_manager, Agent.enabled))
                if manager is None:
                    continue
                task_ids = {i.task_id for _, i in comments if i.task_id} | {i.task_id for i in issues if i.task_id}
                tickets = {t.id: t.number for t in await s.scalars(select(Task).where(Task.id.in_(task_ids)))} if task_ids else {}
                sources = {sid: src.name for sid, src in (await issue_service.source_names(s, project_id)).items()}
                # new issues and open ones whose ticket is done (#266) wake him; changes of pull requests only come with his next turn
                fresh = notifications == "wake" and any((not i.task_id and not (i.pull or {}).get("news")) or (issue_service.done_notice(i) and i.state == "open") for i in issues)
                quiet = (woken := self._woken.get(project_id)) and now - woken < WAKE_EVERY
                wake = fresh and not quiet
                await inbox.push(s, manager.id, issue_service.note(issues, comments, tickets, sources), wake_at=woken + WAKE_EVERY if fresh and quiet else None)
                await issue_service.mark_delivered(s, issues, comments, now)
                self._noted[project_id] = now
                if wake:
                    self._woken[project_id] = now
                    await self._runs.request_wake(s, manager.id)
                    await inbox.woken(s, manager.id)
                await flow_log.record(s, project_id, "manager.told_of_issues", agent_id=manager.id, issues=len(issues), comments=len(comments), woken=wake)
                told += 1
        return told
