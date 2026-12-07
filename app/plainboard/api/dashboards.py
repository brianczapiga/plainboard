"""Dashboards (#217): the page that shows them, their versions and drafts, and the read-only link."""

from __future__ import annotations

import json
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, Query, Request

from ..schemas import (
    DashboardCreate,
    DashboardHistory,
    DashboardOut,
    DashboardRefresh,
    DashboardShare,
    DashboardSummary,
    DashboardUpdate,
    DashboardValues,
    DashboardVersionOut,
    DashboardVersionSpec,
    PublicDashboard,
)
from ..services import dashboards as dash_service
from ..services.errors import ServiceError
from .deps import Session, Who

router = APIRouter(prefix="/api/projects/{project_id}/dashboards", tags=["dashboards"])
public = APIRouter(prefix="/api/public/dashboards", tags=["dashboards"])

PUBLIC_CALLS = 60  # per minute and link
_calls: dict[str, deque[float]] = {}


def _filters(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        found = json.loads(raw)
    except ValueError:
        raise ServiceError("filters: not JSON") from None
    if not isinstance(found, dict):
        raise ServiceError("filters: a JSON object of filter key -> value")
    return found


def _watcher(request: Request):
    return request.app.state.dashboards


@router.get("", response_model=list[DashboardSummary])
async def list_dashboards(project_id: int, session: Session) -> list[DashboardSummary]:
    return [dash_service.summary(d) for d in await dash_service.list_for_project(session, project_id)]


@router.post("", response_model=DashboardOut, status_code=201)
async def create_dashboard(project_id: int, body: DashboardCreate, session: Session, who: Who) -> DashboardOut:
    return dash_service.out(await dash_service.create(session, project_id, body.name, body.spec, who.name or "?"))


@router.get("/{dashboard_id}", response_model=DashboardOut)
async def get_dashboard(project_id: int, dashboard_id: int, session: Session) -> DashboardOut:
    return dash_service.out(await dash_service.get(session, project_id, dashboard_id))


@router.patch("/{dashboard_id}", response_model=DashboardOut)
async def update_dashboard(project_id: int, dashboard_id: int, body: DashboardUpdate, session: Session, who: Who) -> DashboardOut:
    d = await dash_service.get(session, project_id, dashboard_id)
    if body.name is not None:
        await dash_service.rename(session, d, body.name)
    if body.spec is not None:
        await dash_service.save(session, d, body.spec, who.name or "?", "changed")
    return dash_service.out(d)


@router.delete("/{dashboard_id}", status_code=204)
async def delete_dashboard(project_id: int, dashboard_id: int, session: Session) -> None:
    await dash_service.remove(session, await dash_service.get(session, project_id, dashboard_id))


@router.post("/{dashboard_id}/draft/apply", response_model=DashboardOut)
async def apply_draft(project_id: int, dashboard_id: int, session: Session, who: Who) -> DashboardOut:
    d = await dash_service.get(session, project_id, dashboard_id)
    await dash_service.apply_draft(session, d, who.name or "?")
    return dash_service.out(d)


@router.post("/{dashboard_id}/draft/discard", response_model=DashboardOut)
async def discard_draft(project_id: int, dashboard_id: int, session: Session) -> DashboardOut:
    d = await dash_service.get(session, project_id, dashboard_id)
    await dash_service.discard_draft(session, d)
    return dash_service.out(d)


@router.get("/{dashboard_id}/versions", response_model=list[DashboardVersionOut])
async def list_versions(project_id: int, dashboard_id: int, session: Session) -> list[DashboardVersionOut]:
    d = await dash_service.get(session, project_id, dashboard_id)
    return [DashboardVersionOut.model_validate(v) for v in await dash_service.versions(session, d)]


@router.get("/{dashboard_id}/versions/{number}", response_model=DashboardVersionSpec)
async def get_version(project_id: int, dashboard_id: int, number: int, session: Session) -> DashboardVersionSpec:
    v = await dash_service.version(session, await dash_service.get(session, project_id, dashboard_id), number)
    return DashboardVersionSpec(version=v.version, spec=v.spec)


@router.post("/{dashboard_id}/versions/{number}/restore", response_model=DashboardOut)
async def restore_version(project_id: int, dashboard_id: int, number: int, session: Session, who: Who) -> DashboardOut:
    d = await dash_service.get(session, project_id, dashboard_id)
    await dash_service.restore(session, d, number, who.name or "?")
    return dash_service.out(d)


@router.get("/{dashboard_id}/values", response_model=DashboardValues)
async def get_values(project_id: int, dashboard_id: int, request: Request, session: Session, filters: str | None = None, draft: bool = False) -> DashboardValues:
    """The values of every source; asking counts as looking at it, so the watcher keeps them fresh (about every minute)."""
    d = await dash_service.get(session, project_id, dashboard_id)
    watcher = _watcher(request)
    given = _filters(filters)
    if not draft or d.draft is None:
        watcher.watch(d.id, dash_service.filter_values(dash_service.model(d.spec), given))
    return await dash_service.values(session, d, given, draft=draft, running=watcher.running)


@router.post("/{dashboard_id}/refresh", status_code=202)
async def refresh(project_id: int, dashboard_id: int, body: DashboardRefresh, request: Request, session: Session) -> dict[str, bool]:
    d = await dash_service.get(session, project_id, dashboard_id)
    spec = dash_service.model(d.spec)
    if body.source and body.source not in spec.sources:
        raise ServiceError(f"No source {body.source}", 404)
    _watcher(request).refresh(d.id, dash_service.filter_values(spec, body.filters), body.source)
    return {"started": True}


@router.get("/{dashboard_id}/history/{source}", response_model=DashboardHistory)
async def history(project_id: int, dashboard_id: int, source: str, session: Session, filters: str | None = None, path: str = "", days: int = Query(default=30, ge=1, le=366)) -> DashboardHistory:
    d = await dash_service.get(session, project_id, dashboard_id)
    return DashboardHistory(points=await dash_service.history(session, d, source, _filters(filters), path, days))


@router.post("/{dashboard_id}/share", response_model=DashboardShare)
async def share(project_id: int, dashboard_id: int, session: Session) -> DashboardShare:
    return DashboardShare(share_token=await dash_service.share(session, await dash_service.get(session, project_id, dashboard_id)))


@router.delete("/{dashboard_id}/share", status_code=204)
async def unshare(project_id: int, dashboard_id: int, session: Session) -> None:
    await dash_service.unshare(session, await dash_service.get(session, project_id, dashboard_id))


@public.get("/{token}", response_model=PublicDashboard)
async def public_dashboard(token: str, request: Request, session: Session, filters: str | None = None) -> PublicDashboard:
    """The read-only link: values as they are kept, no new script runs for other filters, calls limited."""
    now = time.monotonic()
    calls = _calls.setdefault(token[:64], deque())
    while calls and now - calls[0] > 60:
        calls.popleft()
    if len(calls) >= PUBLIC_CALLS:
        raise ServiceError("Too many requests: try again in a minute", 429)
    calls.append(now)
    if len(_calls) > 10_000:  # tokens guessed at random must not fill the memory
        _calls.clear()
    d = await dash_service.by_token(session, token)
    spec = dash_service.model(d.spec)
    given = _filters(filters)
    if dash_service.filter_values(spec, given) == dash_service.filter_values(spec, {}):
        _watcher(request).watch(d.id, dash_service.filter_values(spec, {}))  # the default view stays fresh while it is open
    values = await dash_service.values(session, d, given)
    return PublicDashboard(name=d.name, spec=dash_service.public_spec(d.spec), values=values)
