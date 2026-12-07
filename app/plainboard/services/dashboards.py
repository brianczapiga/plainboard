"""Dashboards (#217): a JSON spec of blocks and sources that the AI writes, and the values that fill it.

The spec is checked against ``schemas.DashboardSpec`` before it is saved; every saved spec is a version
that can be brought back. An agent's change applies at once, unless it brings a new or changed script:
then it waits as a draft until the user applies it, and no script of it runs before.

Values come from a watcher without a model (``orchestration/dashboards.py``). Each is kept per source
and set of filter values (``value_key``): who looks at the same thing shares one fetch.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import Dashboard, DashboardPoint, DashboardValue, DashboardVersion, utcnow
from ..schemas import (
    DASHBOARD_CHARTS,
    DashboardDraft,
    DashboardOut,
    DashboardPointOut,
    DashboardSourceValue,
    DashboardSpec,
    DashboardSummary,
    DashboardValues,
)
from .errors import NotFound, ServiceError

MAX_SPEC_BYTES = 256 * 1024
MAX_VERSIONS = 100
DRAFT_NOT_RUN = "A new or changed script of the draft: it runs once the draft is applied."


def publish(dashboard: Dashboard) -> None:
    bus.publish(dashboard.project_id, "dashboard.upserted", summary(dashboard))


def summary(d: Dashboard) -> DashboardSummary:
    return DashboardSummary.model_validate(d).model_copy(update={"has_draft": d.draft is not None})


def out(d: Dashboard) -> DashboardOut:
    return DashboardOut.model_validate({**DashboardSummary.model_validate(d).model_dump(), "has_draft": d.draft is not None, "spec": d.spec or {}, "draft": d.draft, "share_token": d.share_token})


# --- the spec


def check(spec: dict[str, Any] | None) -> dict[str, Any]:
    """The spec as it is saved, checked; a ServiceError says what is wrong in it."""
    try:
        model = DashboardSpec.model_validate(spec or {})
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'spec'}: {e['msg'].removeprefix('Value error, ')}" for e in exc.errors()[:8])
        raise ServiceError(f"The dashboard spec is not valid: {problems}") from None
    except ValueError as exc:
        raise ServiceError(f"The dashboard spec is not valid: {exc}") from None
    found = model.model_dump(mode="json", exclude_defaults=True)
    if len(json.dumps(found)) > MAX_SPEC_BYTES:
        raise ServiceError("The dashboard spec is over 256 KB")
    return found


def model(spec: dict[str, Any] | None) -> DashboardSpec:
    return DashboardSpec.model_validate(spec or {})


def new_scripts(before: dict[str, Any] | None, after: dict[str, Any]) -> list[str]:
    """The script sources of ``after`` that are new or run another command than in ``before``."""
    old = (before or {}).get("sources", {})
    found = []
    for sid, src in after.get("sources", {}).items():
        if src.get("kind") != "script":
            continue
        prev = old.get(sid) or {}
        if prev.get("kind") != "script" or prev.get("command") != src.get("command"):
            found.append(sid)
    return found


def chart_sources(spec: DashboardSpec) -> set[str]:
    """Sources a chart shows: only theirs keep a history."""
    return {b.source for b in spec.blocks() if b.source and (b.type in DASHBOARD_CHARTS or (b.type == "kpi" and b.options.get("spark")) or b.options.get("history"))}


def _blocks_of(container: dict[str, Any]) -> list[list[dict[str, Any]]]:
    """Every list of blocks in a spec or block, recursively."""
    lists = []
    for tab in container.get("tabs") or []:
        lists.append(tab.setdefault("blocks", []))
    if "blocks" in container and container["blocks"] is not None:
        lists.append(container["blocks"])
    for blocks in list(lists):
        for block in blocks:
            lists += _blocks_of(block)
    return lists


def patch(spec: dict[str, Any], ops: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply changes to a copy of ``spec``. Ops:
    {op: upsert_block, block, tab?, parent?, after?} | {op: remove_block, id} | {op: upsert_source, id, source}
    | {op: remove_source, id} | {op: set, key: filters|tabs|sources|history, value}."""
    spec = json.loads(json.dumps(spec or {}))
    for n, op in enumerate(ops, 1):
        kind = op.get("op")
        if kind == "upsert_block":
            block = op.get("block") or {}
            bid = block.get("id")
            if not bid:
                raise ServiceError(f"Change {n}: the block needs its id")
            replaced = False
            for blocks in _blocks_of(spec):
                for i, b in enumerate(blocks):
                    if b.get("id") == bid:
                        blocks[i], replaced = block, True
            if replaced:
                continue
            target = None
            if op.get("parent"):
                parent = next((b for blocks in _blocks_of(spec) for b in blocks if b.get("id") == op["parent"]), None)
                if parent is None:
                    raise ServiceError(f"Change {n}: no block {op['parent']}")
                if parent.get("tabs"):
                    target = parent["tabs"][int(op.get("tab") or 0)].setdefault("blocks", [])
                else:
                    target = parent.setdefault("blocks", [])
            else:
                tabs = spec.setdefault("tabs", [])
                if not tabs:
                    tabs.append({"title": "Overview", "blocks": []})
                index = int(op.get("tab") or 0)
                if not 0 <= index < len(tabs):
                    raise ServiceError(f"Change {n}: there is no tab {index} (0 to {len(tabs) - 1})")
                target = tabs[index].setdefault("blocks", [])
            after = op.get("after")
            at = next((i + 1 for i, b in enumerate(target) if b.get("id") == after), len(target)) if after else len(target)
            target.insert(at, block)
        elif kind == "remove_block":
            found = False
            for blocks in _blocks_of(spec):
                kept = [b for b in blocks if b.get("id") != op.get("id")]
                if len(kept) != len(blocks):
                    blocks[:], found = kept, True
            if not found:
                raise ServiceError(f"Change {n}: no block {op.get('id')}")
        elif kind == "upsert_source":
            if not op.get("id") or not isinstance(op.get("source"), dict):
                raise ServiceError(f"Change {n}: upsert_source needs id and source")
            spec.setdefault("sources", {})[op["id"]] = op["source"]
        elif kind == "remove_source":
            if spec.get("sources", {}).pop(op.get("id"), None) is None:
                raise ServiceError(f"Change {n}: no source {op.get('id')}")
        elif kind == "set":
            if op.get("key") not in ("filters", "tabs", "sources", "history"):
                raise ServiceError(f"Change {n}: set takes key filters, tabs, sources or history")
            spec[op["key"]] = op.get("value")
        else:
            raise ServiceError(f"Change {n}: unknown op {kind!r} (upsert_block, remove_block, upsert_source, remove_source, set)")
    return spec


# --- dashboards


async def list_for_project(session: AsyncSession, project_id: int) -> list[Dashboard]:
    return list((await session.scalars(select(Dashboard).where(Dashboard.project_id == project_id).order_by(Dashboard.name, Dashboard.id))).all())


async def get(session: AsyncSession, project_id: int, dashboard_id: int) -> Dashboard:
    d = await session.get(Dashboard, dashboard_id)
    if d is None or d.project_id != project_id:
        raise NotFound(f"No dashboard {dashboard_id} in this project")
    return d


def _version(session: AsyncSession, d: Dashboard, by: str, text: str) -> None:
    session.add(DashboardVersion(dashboard_id=d.id, version=d.version, spec=d.spec, by=by[:200], summary=text[:500]))


async def _prune(session: AsyncSession, d: Dashboard) -> None:
    await session.execute(delete(DashboardVersion).where(DashboardVersion.dashboard_id == d.id, DashboardVersion.version <= d.version - MAX_VERSIONS))


def _draft(spec: dict[str, Any], by: str, text: str) -> dict[str, Any]:
    return DashboardDraft(spec=spec, summary=text[:500], by=by[:200], at=utcnow().isoformat() + "Z").model_dump()


async def create(session: AsyncSession, project_id: int, name: str, spec: dict[str, Any] | None, by: str, *, agent: bool = False, text: str = "") -> Dashboard:
    """``agent``: made by an agent: a spec with scripts waits as a draft, the dashboard starts empty."""
    if not name.strip():
        raise ServiceError("A dashboard needs a name")
    checked = check(spec)
    d = Dashboard(project_id=project_id, name=name.strip()[:200], spec={}, version=1, created_by=by[:200])
    if agent and new_scripts({}, checked):
        d.draft = _draft(checked, by, text or "created")
    else:
        d.spec = checked
    session.add(d)
    await session.flush()
    _version(session, d, by, text or "created")
    await session.commit()
    publish(d)
    return d


async def save(session: AsyncSession, d: Dashboard, spec: dict[str, Any], by: str, text: str = "", *, agent: bool = False) -> bool:
    """Save a whole spec. ``agent``: a new or changed script makes it a draft (returns False); otherwise it
    applies at once as a new version (True), and an open draft is replaced by it."""
    checked = check(spec)
    if agent and new_scripts(d.spec, checked):
        d.draft = _draft(checked, by, text)
        d.updated_at = utcnow()
        await session.commit()
        publish(d)
        return False
    if agent:
        d.draft = None  # what the agent built on is in this spec
    if checked != d.spec:
        d.spec, d.version = checked, d.version + 1
        _version(session, d, by, text)
        await _prune(session, d)
    d.updated_at = utcnow()
    await session.commit()
    publish(d)
    return True


async def rename(session: AsyncSession, d: Dashboard, name: str) -> None:
    if not name.strip():
        raise ServiceError("A dashboard needs a name")
    d.name = name.strip()[:200]
    await session.commit()
    publish(d)


async def apply_draft(session: AsyncSession, d: Dashboard, by: str) -> None:
    if d.draft is None:
        raise ServiceError("This dashboard has no draft", 409)
    draft = d.draft
    d.draft = None
    await save(session, d, draft["spec"], f"{draft.get('by') or '?'}, applied by {by}", draft.get("summary") or "draft applied")


async def discard_draft(session: AsyncSession, d: Dashboard) -> None:
    d.draft = None
    await session.commit()
    publish(d)


async def versions(session: AsyncSession, d: Dashboard) -> list[DashboardVersion]:
    return list((await session.scalars(select(DashboardVersion).where(DashboardVersion.dashboard_id == d.id).order_by(DashboardVersion.version.desc()))).all())


async def version(session: AsyncSession, d: Dashboard, number: int) -> DashboardVersion:
    found = await session.scalar(select(DashboardVersion).where(DashboardVersion.dashboard_id == d.id, DashboardVersion.version == number))
    if found is None:
        raise NotFound(f"Dashboard {d.id} has no version {number}")
    return found


async def restore(session: AsyncSession, d: Dashboard, number: int, by: str) -> None:
    old = await version(session, d, number)
    await save(session, d, old.spec, by, f"version {number} brought back")


async def remove(session: AsyncSession, d: Dashboard) -> None:
    project_id, dashboard_id = d.project_id, d.id
    await session.delete(d)
    await session.commit()
    bus.publish(project_id, "dashboard.deleted", {"id": dashboard_id})


async def share(session: AsyncSession, d: Dashboard) -> str:
    if not d.share_token:
        d.share_token = secrets.token_urlsafe(24)
        await session.commit()
        publish(d)
    return d.share_token


async def unshare(session: AsyncSession, d: Dashboard) -> None:
    d.share_token = None
    await session.commit()
    publish(d)


async def by_token(session: AsyncSession, token: str) -> Dashboard:
    d = await session.scalar(select(Dashboard).where(Dashboard.share_token == token)) if token else None
    if d is None:
        raise NotFound("No such dashboard")
    return d


def public_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """The spec for the read-only link: no commands, addresses or headers, no action buttons."""
    spec = json.loads(json.dumps(spec or {}))
    spec["sources"] = {sid: {k: v for k, v in src.items() if k in ("kind", "interval", "query")} for sid, src in (spec.get("sources") or {}).items()}
    for blocks in _blocks_of(spec):
        blocks[:] = [b for b in blocks if b.get("type") != "action"]
    return spec


# --- filters and values


def filter_values(spec: DashboardSpec, given: dict[str, Any] | None) -> dict[str, Any]:
    """The value of every filter: the one given, else its default; unknown keys are left out."""
    given = given or {}
    found: dict[str, Any] = {}
    for f in spec.filters:
        value = given.get(f.key, f.default)
        if value is None or value == "" or value == []:
            continue
        if f.type == "multiselect":
            value = sorted(str(v)[:200] for v in (value if isinstance(value, list) else [value]))[:200]
        elif f.type == "switch":
            value = value in (True, "true", "1", "on", "yes")
        else:
            value = str(value)[:500]
        found[f.key] = value
    return found


def script_env(values: dict[str, Any]) -> dict[str, str]:
    env = {}
    for key, value in values.items():
        if isinstance(value, list):
            value = ",".join(value)
        elif isinstance(value, bool):
            value = "true" if value else "false"
        env[f"FILTER_{key.upper()}"] = str(value).replace("\x00", "")
    return env


def params_hash(values: dict[str, Any]) -> str:
    return hashlib.sha1(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16] if values else ""


def source_params(src: dict[str, Any], values: dict[str, Any]) -> str:
    """Only scripts get the filters: every other source has one value for all of them."""
    return params_hash(values) if src.get("kind") == "script" else ""


def value_key(src: dict[str, Any], params: str) -> str:
    return hashlib.sha1((json.dumps(src, sort_keys=True) + "|" + params).encode()).hexdigest()


async def values(session: AsyncSession, d: Dashboard, given: dict[str, Any] | None, *, draft: bool = False, running: set[str] | frozenset[str] = frozenset(), cached_only: bool = False) -> DashboardValues:
    """What every source has now. ``running``: value keys being fetched right now."""
    spec_dict = d.draft["spec"] if draft and d.draft else d.spec or {}
    spec = model(spec_dict)
    chosen = filter_values(spec, given)
    held = set(new_scripts(d.spec, spec_dict)) if draft and d.draft else set()
    keys = {}
    for sid, src in spec_dict.get("sources", {}).items():
        keys[sid] = value_key(src, source_params(src, chosen))
    rows = {r.key: r for r in (await session.scalars(select(DashboardValue).where(DashboardValue.dashboard_id == d.id, DashboardValue.key.in_(list(keys.values()))))).all()} if keys else {}
    found: dict[str, DashboardSourceValue] = {}
    for sid, src_model in spec.sources.items():
        if src_model.kind == "static":
            found[sid] = DashboardSourceValue(data=src_model.data, at=d.updated_at)
            continue
        if sid in held:
            found[sid] = DashboardSourceValue(error=DRAFT_NOT_RUN, interval=src_model.interval)
            continue
        row = rows.get(keys[sid])
        found[sid] = DashboardSourceValue(
            data=row.data if row else None,
            at=row.at if row else None,
            error=row.error if row else None,
            error_at=row.error_at if row else None,
            running=keys[sid] in running,
            interval=src_model.interval,
        )
    return DashboardValues(sources=found)


async def store(session: AsyncSession, d: Dashboard, source: str, key: str, params: str, data: Any, error: str | None, *, history: bool) -> None:
    """The result of one fetch: new data, or an error that keeps the last data."""
    row = await session.scalar(select(DashboardValue).where(DashboardValue.dashboard_id == d.id, DashboardValue.key == key))
    now = utcnow()
    if row is None:
        row = DashboardValue(dashboard_id=d.id, source=source, key=key, size=0)
        session.add(row)
    row.tried_at = now
    if error is None:
        text = json.dumps(data)
        row.data, row.at, row.error, row.error_at, row.size = data, now, None, None, len(text)
        if history:
            session.add(DashboardPoint(dashboard_id=d.id, source=source, params=params, at=now, grain=0, data=data, size=len(text)))
    else:
        row.error, row.error_at = error[:2000], now
    await session.commit()
    bus.publish(d.project_id, "dashboard_values.updated", {"dashboard_id": d.id, "source": source})


def at_path(data: Any, path: str) -> Any:
    """A dot path into data (``a.b.0.c``); None when it is not there."""
    for part in [p for p in (path or "").split(".") if p]:
        if isinstance(data, list):
            try:
                data = data[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(data, dict):
            data = data.get(part)
        else:
            return None
    return data


async def history(session: AsyncSession, d: Dashboard, source: str, given: dict[str, Any] | None, path: str, days: int) -> list[DashboardPointOut]:
    src = (d.spec or {}).get("sources", {}).get(source)
    if src is None:
        raise NotFound(f"Dashboard {d.id} has no source {source}")
    params = source_params(src, filter_values(model(d.spec), given))
    since = utcnow() - timedelta(days=days)
    q = select(DashboardPoint.at, DashboardPoint.data).where(DashboardPoint.dashboard_id == d.id, DashboardPoint.source == source, DashboardPoint.params == params, DashboardPoint.at >= since).order_by(DashboardPoint.at)
    points = []
    for at, data in (await session.execute(q)).all():
        value = at_path(data, path)
        if isinstance(value, dict):
            value = value.get("value")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            points.append(DashboardPointOut(at=at, value=float(value)))
    return points


def _bucket(at: datetime, grain: int) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0) if grain == 1 else at.replace(hour=0, minute=0, second=0, microsecond=0)


async def thin(session: AsyncSession, now: datetime | None = None) -> int:
    """History older than 7 days keeps one point per hour, older than 90 days one per day (the last of
    each); values nobody fetched for 7 days go. Returns the points deleted."""
    now = now or utcnow()
    deleted = 0
    for grain, age in ((1, timedelta(days=7)), (2, timedelta(days=90))):
        q = select(DashboardPoint.id, DashboardPoint.dashboard_id, DashboardPoint.source, DashboardPoint.params, DashboardPoint.at).where(DashboardPoint.grain < grain, DashboardPoint.at < now - age).order_by(DashboardPoint.at, DashboardPoint.id)
        last: dict[tuple, int] = {}
        drop: list[int] = []
        for pid, did, source, params, at in (await session.execute(q)).all():
            key = (did, source, params, _bucket(at, grain))
            if key in last:
                drop.append(last[key])
            last[key] = pid
        for i in range(0, len(drop), 500):
            await session.execute(delete(DashboardPoint).where(DashboardPoint.id.in_(drop[i : i + 500])))
        kept = list(last.values())
        for i in range(0, len(kept), 500):
            await session.execute(DashboardPoint.__table__.update().where(DashboardPoint.id.in_(kept[i : i + 500])).values(grain=grain))
        deleted += len(drop)
    await session.execute(delete(DashboardValue).where(DashboardValue.tried_at < now - timedelta(days=7)))
    await session.commit()
    return deleted


async def storage(session: AsyncSession) -> dict[int, int]:
    """Bytes the dashboards of each project keep in the database: values and history."""
    found: dict[int, int] = {}
    for table in (DashboardValue, DashboardPoint):
        q = select(Dashboard.project_id, func.sum(table.size)).join(Dashboard, Dashboard.id == table.dashboard_id).group_by(Dashboard.project_id)
        for pid, size in (await session.execute(q)).all():
            found[pid] = found.get(pid, 0) + int(size or 0)
    return found
