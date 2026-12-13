"""Dashboards (#217): the AI builds them, sources without a model fill them."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from ..schemas import DashboardSource
from ..services import dashboard_sources as sources
from ..services import dashboards as dash_service
from ..services.util import truncate
from .registry import ToolContext, ToolError, tool

SHOWN = 4000


def _json(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


class DashboardRef(BaseModel):
    id: int


class SaveDashboardArgs(BaseModel):
    id: int = Field(default=0, description="Change this dashboard; 0 = new")
    name: str = ""
    spec: dict[str, Any] | None = Field(default=None, description="The whole spec")
    patch: list[dict[str, Any]] | None = Field(default=None, description="Or changes to the current spec (the draft's, if one waits)")
    summary: str = Field(default="", description="What changed, for its history")


class TestSourceArgs(BaseModel):
    source: DashboardSource | None = Field(default=None, description="A source to try, or name one of a dashboard")
    dashboard_id: int = 0
    source_id: str = ""
    filters: dict[str, Any] = Field(default_factory=dict, description="Filter key -> value")


class GetValuesArgs(BaseModel):
    dashboard_id: int
    block: str = Field(default="", description="Only this block's source")
    filters: dict[str, Any] = Field(default_factory=dict)


@tool("list_dashboards", "The project's dashboards.")
async def list_dashboards(ctx: ToolContext, _args) -> str:
    lines = []
    for d in await dash_service.list_for_project(ctx.session, ctx.project.id):
        spec = dash_service.model(d.spec)
        lines.append(f"{d.id}: {d.name} (v{d.version}, {len(spec.blocks())} blocks, {len(spec.sources)} sources{', draft waiting' if d.draft else ''})")
    return "\n".join(lines) or "No dashboards."


@tool("get_dashboard", "A dashboard's spec (its waiting draft's, if any) and how its sources are doing.", DashboardRef)
async def get_dashboard(ctx: ToolContext, args: DashboardRef) -> str:
    d = await dash_service.get(ctx.session, ctx.project.id, args.id)
    head = f"Dashboard {d.id} {d.name!r} v{d.version}"
    spec = d.spec
    if d.draft:
        head += f"\nA draft waits for the user (by {d.draft.get('by')}: {d.draft.get('summary') or '-'}). The spec below is the draft's."
        spec = d.draft["spec"]
    values = await dash_service.values(ctx.session, d, {}, draft=bool(d.draft))
    state = []
    for sid, v in values.sources.items():
        if v.error:
            state.append(f"{sid}: error {truncate(v.error, 200)}" + (" (shows its last values)" if v.at else ""))
        elif v.at:
            state.append(f"{sid}: ok")
        else:
            state.append(f"{sid}: no value yet")
    return f"{head}\nSpec: {_json(spec)}" + (f"\nSources: {'; '.join(state)}" if state else "")


@tool(
    "save_dashboard",
    "Create (id 0) or change a dashboard. spec={filters:[{key,type:select|multiselect|range|search|switch,label,options:[{value,label}],default}],"
    " tabs:[{title,blocks:[block]}], sources:{id:source}, history:bool}; or patch=[{op:upsert_block,block,tab?,parent?,after?}|{op:remove_block,id}"
    "|{op:upsert_source,id,source}|{op:remove_source,id}|{op:set,key,value}]. block={id,type,title,w:1-12,h,source,path(dot path into the source's JSON),options}."
    " Types (data at path; options): kpi (number|{value,hint,status}; unit,format:number|percent|bytes|duration|money,decimals,warn,down,direction:above|below,spark),"
    " line|area|bar (rows; x,y:[keys],stacked,horizontal,history), pie (rows; label,value), heatmap ({x,y,values:[[n]]}),"
    " table (rows; columns:[{key,label,type:text|number|status|date|link|code,format}],page_size,search; times as ISO 8601 in a"
    " type:date column, which sorts by time and shows format:relative (default)|datetime|date|time), list ([{text,at,status,url}]),"
    " status ([{name,status:ok|warn|down|unknown,text}]), progress (number|{value,max}; max,warn,unit), markdown (text, or options.text),"
    " action (action_id,label,values), link (url,label,embed,height), tickets (rows of query tickets), log (text|[lines]; lines),"
    " tabs (tabs:[{title,blocks}]), section|group|row (blocks)."
    " source={kind:script,command,interval,timeout≤30} (bash on the runner, prints JSON on stdout ≤256KB; filters as env FILTER_<KEY>, secrets as env)"
    "|{kind:http,url,headers:{name:'secret:NAME'},jsonpath}|{kind:plainboard,query:tickets|ticket_counts|durations|landings|costs|agents|action_runs,params:{status,label,days,limit}}"
    "|{kind:static,data}; interval in s, ≥60, default 300. history:true keeps chart sources and their history fresh while nobody looks."
    " A new or changed script waits as a draft for the user; everything else applies at once. Try sources with test_source first.",
    SaveDashboardArgs,
)
async def save_dashboard(ctx: ToolContext, args: SaveDashboardArgs) -> str:
    by = ctx.agent.name
    if args.spec is not None and args.patch is not None:
        raise ToolError("Give spec or patch, not both")
    if not args.id:
        spec = args.spec if args.spec is not None else dash_service.patch({}, args.patch or [])
        d = await dash_service.create(ctx.session, ctx.project.id, args.name or "Dashboard", spec, by, agent=True, text=args.summary or "created")
        if d.draft:
            return f"Dashboard {d.id} created; its scripts wait as a draft until the user applies it."
        return f"Dashboard {d.id} created."
    d = await dash_service.get(ctx.session, ctx.project.id, args.id)
    if args.name and args.name != d.name:
        await dash_service.rename(ctx.session, d, args.name)
    if args.spec is None and args.patch is None:
        return f"Dashboard {d.id} saved."
    base = d.draft["spec"] if d.draft else d.spec
    spec = args.spec if args.spec is not None else dash_service.patch(base, args.patch or [])
    if await dash_service.save(ctx.session, d, spec, by, args.summary, agent=True):
        return f"Dashboard {d.id} saved as version {d.version}."
    return f"Dashboard {d.id}: saved as a draft, since a script is new or changed; the user applies or discards it."


@tool("test_source", "Fetch a source once (a script runs on the runner) and see its JSON or error.", TestSourceArgs)
async def test_source(ctx: ToolContext, args: TestSourceArgs) -> str:
    filters: dict[str, Any] = dict(args.filters)
    if args.source is not None:
        src = args.source
        values = {k: v for k, v in filters.items()}
    else:
        if not args.dashboard_id or not args.source_id:
            raise ToolError("Give a source, or dashboard_id and source_id")
        d = await dash_service.get(ctx.session, ctx.project.id, args.dashboard_id)
        spec = dash_service.model(d.draft["spec"] if d.draft else d.spec)
        if args.source_id not in spec.sources:
            raise ToolError(f"Dashboard {d.id} has no source {args.source_id}")
        src = spec.sources[args.source_id]
        values = dash_service.filter_values(spec, filters)
    try:
        data = await sources.fetch(ctx.session, ctx.runs, ctx.project, src, dash_service.script_env(values))
    except sources.SourceError as exc:
        raise ToolError(f"The source failed: {exc}") from exc
    return truncate(_json(data), SHOWN)


@tool("get_values", "The current values of a dashboard's sources (or of one block's), as the page shows them.", GetValuesArgs)
async def get_values(ctx: ToolContext, args: GetValuesArgs) -> str:
    d = await dash_service.get(ctx.session, ctx.project.id, args.dashboard_id)
    values = await dash_service.values(ctx.session, d, args.filters)
    wanted = None
    if args.block:
        block = next((b for b in dash_service.model(d.spec).blocks() if b.id == args.block), None)
        if block is None:
            raise ToolError(f"Dashboard {d.id} has no block {args.block}")
        if not block.source:
            return f"Block {args.block} has no source."
        wanted = block.source
    lines = []
    for sid, v in values.sources.items():
        if wanted and sid != wanted:
            continue
        at = f" at {v.at.isoformat(timespec='seconds')}Z" if v.at else ""
        error = f" error at {v.error_at.isoformat(timespec='seconds')}Z: {truncate(v.error, 300)}" if v.error and v.error_at else (f" {v.error}" if v.error else "")
        data = truncate(_json(v.data), SHOWN // max(1, len(values.sources) if not wanted else 1)) if v.at or v.data is not None else "no value yet"
        lines.append(f"{sid}{at}{error}: {data}")
    return "\n".join(lines) or "No sources."
