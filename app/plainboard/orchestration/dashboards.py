"""Keeps the values of dashboards fresh (#217): a watcher without a model, so refreshing never costs tokens.

It fetches only what is looked at: a dashboard someone has open (its page asks for the values about every
minute, ``watch``) with the filters they chose, and the chart sources of a dashboard whose history is on.
Each source is fetched again after its interval, or at once on ``refresh``. The same source with the same
filter values is one fetch for everyone. New values reach the pages as ``dashboard_values.updated``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..events import bus
from ..models import Dashboard, DashboardValue, Project, utcnow
from ..schemas import DashboardSource
from ..services import dashboard_sources as sources
from ..services import dashboards as dash_service
from .run_manager import RunManager

log = logging.getLogger(__name__)

WATCH_SECONDS = 150  # a page that asked for values within this is still open
MAX_PER_PROJECT = 4  # fetches of one project at the same time
THIN_SECONDS = 3600


class DashboardWatcher:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], runs: RunManager, interval: float = 15.0):
        self._sm = sessionmaker
        self._runs = runs
        self._interval = interval
        self._task: asyncio.Task[None] | None = None
        self._fetches: set[asyncio.Task[None]] = set()
        self._watched: dict[tuple[int, str], tuple[dict[str, Any], float]] = {}  # (dashboard, filter hash) -> (filter values, last asked)
        self._forced: set[tuple[int, str, str | None]] = set()  # (dashboard, filter hash, source or None: all)
        self._running: set[str] = set()  # value keys being fetched
        self._limits: dict[int, asyncio.Semaphore] = {}
        self._wake = asyncio.Event()
        self._thinned = 0.0

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="dashboard-watcher")

    async def stop(self) -> None:
        tasks = [t for t in (self._task, *self._fetches) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @property
    def running(self) -> frozenset[str]:
        return frozenset(self._running)

    def watch(self, dashboard_id: int, values: dict[str, Any]) -> None:
        """A page shows this dashboard with these filter values (``dashboards.filter_values``)."""
        key = (dashboard_id, dash_service.params_hash(values))
        if key not in self._watched:
            self._wake.set()  # its first values now, not with the next tick
        self._watched[key] = (values, time.monotonic())

    def refresh(self, dashboard_id: int, values: dict[str, Any], source: str | None = None) -> None:
        self.watch(dashboard_id, values)
        self._forced.add((dashboard_id, dash_service.params_hash(values), source))
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("Dashboard watcher tick failed")
            try:
                await asyncio.wait_for(self._wake.wait(), self._interval)
            except TimeoutError:
                pass
            self._wake.clear()

    async def tick(self) -> None:
        now = time.monotonic()
        self._watched = {k: v for k, v in self._watched.items() if now - v[1] < WATCH_SECONDS}
        forced, self._forced = self._forced, set()
        watched: dict[int, list[dict[str, Any]]] = {}
        for (did, _), (values, _) in self._watched.items():
            watched.setdefault(did, []).append(values)
        async with self._sm() as s:
            dashboards = (await s.scalars(select(Dashboard))).all()  # few: their history switch is in the spec
            rows = {}
            ids = [d.id for d in dashboards if d.id in watched or (d.spec or {}).get("history")]
            if ids:
                q = select(DashboardValue.key, DashboardValue.tried_at).where(DashboardValue.dashboard_id.in_(ids))
                rows = dict((await s.execute(q)).all())
            for d in dashboards:
                if d.id in ids:
                    self._due(d, watched.get(d.id, []), forced, rows)
            if now - self._thinned > THIN_SECONDS:
                self._thinned = now
                await dash_service.thin(s)

    def _due(self, d: Dashboard, watched: list[dict[str, Any]], forced: set, rows: dict) -> None:
        try:
            spec = dash_service.model(d.spec)
        except ValueError:
            return
        charts = dash_service.chart_sources(spec)
        sets = [(values, True) for values in watched]
        if spec.history:
            default = dash_service.filter_values(spec, {})
            if all(dash_service.params_hash(v) != dash_service.params_hash(default) for v in watched):
                sets.append((default, False))
        now = utcnow()
        for values, looked_at in sets:
            phash = dash_service.params_hash(values)
            for sid, src in spec.sources.items():
                if src.kind == "static" or (not looked_at and sid not in charts):
                    continue
                raw = d.spec["sources"][sid]
                params = dash_service.source_params(raw, values)
                key = dash_service.value_key(raw, params)
                if key in self._running:
                    continue
                tried = rows.get(key)
                if (d.id, phash, sid) in forced or (d.id, phash, None) in forced or tried is None or (now - tried).total_seconds() >= src.interval:
                    self._start(d, sid, key, params, values, spec.history and sid in charts)

    def _start(self, d: Dashboard, sid: str, key: str, params: str, values: dict[str, Any], history: bool) -> None:
        self._running.add(key)
        bus.publish(d.project_id, "dashboard_values.updated", {"dashboard_id": d.id, "source": sid})
        task = asyncio.create_task(self._fetch(d.id, d.project_id, sid, key, params, values, history), name=f"dashboard-{d.id}-{sid}")
        self._fetches.add(task)
        task.add_done_callback(self._fetches.discard)

    async def _fetch(self, dashboard_id: int, project_id: int, sid: str, key: str, params: str, values: dict[str, Any], history: bool) -> None:
        try:
            async with self._limits.setdefault(project_id, asyncio.Semaphore(MAX_PER_PROJECT)):
                async with self._sm() as s:
                    d = await s.get(Dashboard, dashboard_id)
                    project = await s.get(Project, project_id)
                    raw = (d.spec or {}).get("sources", {}).get(sid) if d else None
                    if d is None or project is None or raw is None or dash_service.value_key(raw, params) != key:
                        return  # changed or deleted meanwhile
                    data, error = None, None
                    try:
                        data = await sources.fetch(s, self._runs, project, DashboardSource.model_validate(raw), dash_service.script_env(values))
                    except sources.SourceError as exc:
                        error = str(exc)
                    except Exception as exc:  # noqa: BLE001 - shown at the block, with its time
                        log.exception("Dashboard %s source %s failed", dashboard_id, sid)
                        error = f"Failed: {exc}"
                    await dash_service.store(s, d, sid, key, params, data, error, history=history)
        finally:
            self._running.discard(key)
