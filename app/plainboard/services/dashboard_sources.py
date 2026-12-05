"""Where the values of a dashboard come from (#217), fetched without a model.

- script: a bash script as a job on the project's runner, in the project's own dashboard folder. It prints
  JSON on stdout; filter values come as FILTER_<KEY>, the project's secrets as with every job, and the
  output has them taken out. At most 30 s and 256 KB.
- http: a GET for JSON, read with a JSONPath; private addresses only where an admin allows them.
- plainboard: the project's own numbers (tickets, durations, landings, costs, agents, action runs).
- static: the data written into the spec.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import secrets as token
import socket
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from plainboard_protocol import JobSpec
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..models import Action, ActionRun, Agent, Project, Task
from ..schemas import DashboardSource
from . import agents as agent_service
from . import permissions
from . import secrets as secret_service
from . import settings as settings_service
from . import stats as stats_service

if TYPE_CHECKING:
    from ..orchestration.run_manager import RunManager

MAX_OUTPUT = 256 * 1024
HTTP_TIMEOUT = 10.0
POLL_SECONDS = 1.0
FOLDER = "_dashboards"  # the project's own folder for dashboard scripts, next to its agents' workspaces
SEPARATOR = "\x1e"  # never raw in JSON
# Runs the script with its time limit and keeps stdout apart from stderr: stdout (if not too big), then the
# size of stdout and the end of stderr after a separator.
WRAPPER = r"""o=$(mktemp) && e=$(mktemp) || exit 1
timeout -k 2 "$PLAINBOARD_DASHBOARD_TIMEOUT" bash -c "$PLAINBOARD_DASHBOARD_SCRIPT" >"$o" 2>"$e"
c=$?
n=$(wc -c <"$o")
if [ "$n" -le 262144 ]; then cat "$o"; fi
printf '\036%s\036' "$n"
tail -c 2000 "$e"
rm -f "$o" "$e"
exit $c"""


class SourceError(Exception):
    pass


def workspace(project: Project) -> str:
    root = get_config().workspaces_root
    if project.workspace_path:
        return f"{root}/{project.workspace_path}/.plainboard-dashboards"
    return f"{root}/{project.slug}/{FOLDER}"


async def fetch(s: AsyncSession, runs: RunManager, project: Project, src: DashboardSource, env: dict[str, str]) -> Any:
    """One fetch of a source. Raises SourceError with what went wrong. Commits ``s`` before it waits."""
    if src.kind == "static":
        return src.data
    if src.kind == "plainboard":
        return await plainboard(s, project, src.query or "", src.params)
    redact = secret_service.redactor(secret_service.env(await permissions.secrets(s, project)))
    if src.kind == "http":
        values = secret_service.env(await permissions.secrets(s, project))
        allow = bool(await settings_service.get(s, "dashboards_private_http"))
        await s.commit()
        return await http(src, values, allow, redact)
    return await script(s, runs, project, src, env, redact)


# --- script


async def script(s: AsyncSession, runs: RunManager, project: Project, src: DashboardSource, env: dict[str, str], redact) -> Any:
    hub = runs.runners
    if not hub.accepts(project.id):
        await s.commit()
        raise SourceError("The runner of this project is not connected or updating itself")
    spec = JobSpec(
        id=token.token_hex(8),
        command=WRAPPER,
        workspace=workspace(project),
        credentials=await permissions.credentials(s, project),
        env={**env, "PLAINBOARD_DASHBOARD_SCRIPT": src.command, "PLAINBOARD_DASHBOARD_TIMEOUT": str(src.timeout)},
    )
    await s.commit()  # nothing waits on the database while the runner works
    client = hub.of(project.id)
    try:
        await client.start_job(spec)
        state = None
        for _ in range(int((src.timeout + 15) / POLL_SECONDS)):
            state = (await client.job_status([spec.id])).get(spec.id)
            if state is None:
                raise SourceError("The runner lost the script (it restarted)")
            if not state.running:
                break
            await asyncio.sleep(POLL_SECONDS)
        else:
            await client.stop_job(spec.id)
            raise SourceError(f"The script did not end within {src.timeout} s")
        text = await client.job_output(spec.id, limit=MAX_OUTPUT + 4096)
    except SourceError:
        raise
    except Exception as exc:  # noqa: BLE001 - the runner's errors, whatever they are, become the source's
        raise SourceError(f"Runner: {exc}") from exc
    finally:
        try:
            await client.forget_job(spec.id)
        except Exception:  # noqa: BLE001 - an older runner keeps the log until its retention
            pass
    if text is None:
        text = state.tail if state else ""
    return parse(redact(text), state.exit_code if state else None, src.timeout)


def parse(text: str, exit_code: int | None, timeout: int) -> Any:
    out, size, err = text, "", ""
    if text.count(SEPARATOR) >= 2:
        out, size, err = text.rsplit(SEPARATOR, 2)
    err = err.strip()[-500:]
    if exit_code == 124:
        raise SourceError(f"The script did not end within {timeout} s" + (f": {err}" if err else ""))
    if exit_code:
        raise SourceError(f"The script failed with exit code {exit_code}" + (f": {err}" if err else ""))
    if size.isdigit() and int(size) > MAX_OUTPUT:
        raise SourceError(f"The script printed {int(size) // 1024} KB, more than 256 KB")
    try:
        return json.loads(out)
    except ValueError:
        shown = out.strip()[:200] or "nothing"
        raise SourceError(f"The script printed no JSON on stdout: {shown}" + (f" (stderr: {err})" if err else "")) from None


# --- http


_PATH = re.compile(r"\.([A-Za-z_$][\w$-]*)|\.\*|\[(\*|-?\d+|'[^']*'|\"[^\"]*\")\]")


def jsonpath(data: Any, path: str) -> Any:
    """A JSONPath subset: $, .key, ['key'], [n], [*] and .*. A wildcard makes the result a list."""
    path = (path or "").strip()
    if not path or path == "$":
        return data
    rest = path[1:] if path.startswith("$") else "." + path
    current, many, pos = [data], False, 0
    while pos < len(rest):
        m = _PATH.match(rest, pos)
        if m is None:
            raise SourceError(f"JSONPath: cannot read {rest[pos:]!r} (supported: .key ['key'] [n] [*])")
        pos = m.end()
        part = m.group(1) if m.group(1) is not None else m.group(2) if m.group(2) is not None else "*"
        nxt = []
        for value in current:
            if part == "*":
                many = True
                nxt += list(value.values()) if isinstance(value, dict) else value if isinstance(value, list) else []
            elif re.fullmatch(r"-?\d+", part):
                if isinstance(value, list) and -len(value) <= int(part) < len(value):
                    nxt.append(value[int(part)])
            else:
                key = part[1:-1] if part[:1] in "'\"" else part
                if isinstance(value, dict) and key in value:
                    nxt.append(value[key])
        current = nxt
    return current if many else (current[0] if current else None)


def _private(ip: str) -> bool:
    address = ipaddress.ip_address(ip)
    return address.is_private or address.is_loopback or address.is_link_local or address.is_reserved or address.is_multicast or address.is_unspecified


async def check_host(url: str, allow_private: bool) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SourceError("Only http and https addresses")
    if allow_private:
        return
    try:
        found = await asyncio.get_running_loop().getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SourceError(f"{parts.hostname}: {exc}") from exc
    if any(_private(info[4][0]) for info in found):
        raise SourceError(f"{parts.hostname} is a private address: an admin can allow those in the settings")


async def http(src: DashboardSource, values: dict[str, str], allow_private: bool, redact) -> Any:
    await check_host(src.url, allow_private)
    headers = {}
    for name, value in src.headers.items():
        if value.startswith("secret:"):
            if value[7:] not in values:
                raise SourceError(f"Header {name}: no secret {value[7:]}")
            value = values[value[7:]]
        headers[name] = value
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=False) as client:
            async with client.stream("GET", src.url, headers=headers) as resp:
                if resp.is_redirect:
                    raise SourceError(f"HTTP {resp.status_code}: redirected to {resp.headers.get('location', '?')}; use that address")
                if resp.status_code >= 400:
                    raise SourceError(f"HTTP {resp.status_code}")
                body = b""
                async for chunk in resp.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_OUTPUT:
                        raise SourceError("The answer is over 256 KB")
    except httpx.HTTPError as exc:
        raise SourceError(redact(f"HTTP: {exc}")) from exc
    try:
        data = json.loads(redact(body.decode(errors="replace")))
    except ValueError:
        raise SourceError("The answer is no JSON") from None
    return jsonpath(data, src.jsonpath)


# --- PlainBoard's own data


async def plainboard(s: AsyncSession, project: Project, query: str, params: dict[str, Any]) -> Any:
    days = max(1, min(int(params.get("days") or 30), 90))
    limit = max(1, min(int(params.get("limit") or 50), 200))
    if query == "tickets":
        q = select(Task).where(Task.project_id == project.id, Task.archived_at.is_(None))
        status = params.get("status")
        if status:
            q = q.where(Task.status.in_(status if isinstance(status, list) else [status]))
        rows = (await s.scalars(q.order_by(Task.updated_at.desc()).limit(500))).all()
        label = params.get("label")
        rows = [t for t in rows if not label or label in (t.labels or [])][:limit]
        return [{"number": t.number, "title": t.title, "status": t.status, "priority": t.priority, "labels": t.labels or [], "updated_at": t.updated_at.isoformat() + "Z"} for t in rows]
    if query == "ticket_counts":
        counts: dict[str, int] = {"backlog": 0, "todo": 0, "in_progress": 0, "review": 0, "done": 0}
        for status in (await s.scalars(select(Task.status).where(Task.project_id == project.id, Task.archived_at.is_(None)))).all():
            counts[status] = counts.get(status, 0) + 1
        return counts
    if query == "agents":
        agents = (await s.scalars(select(Agent).where(Agent.project_id == project.id, Agent.doc_site_id.is_(None)).order_by(Agent.is_manager.desc(), Agent.name))).all()
        return [{"name": a.name, "role": a.role, "status": a.status, "model": a.model, "running_jobs": a.running_jobs, "enabled": a.enabled} for a in await agent_service.to_out(s, list(agents))]
    if query == "action_runs":
        q = select(ActionRun, Action.name).join(Action, Action.id == ActionRun.action_id).where(ActionRun.project_id == project.id).order_by(ActionRun.id.desc()).limit(limit)
        return [
            {"id": r.id, "action": name, "status": r.status, "exit_code": r.exit_code, "started_by": r.started_by, "at": r.created_at.isoformat() + "Z", "finished_at": r.finished_at.isoformat() + "Z" if r.finished_at else None}
            for r, name in (await s.execute(q)).all()
        ]
    stats = await stats_service.overview(s, project.id, days)
    if query == "costs":
        return {"total_usd": stats.current.cost_usd, "previous_usd": stats.previous.cost_usd, "days": [{"date": d.date, "cost_usd": round(d.cost_usd, 4), "tokens": d.tokens, "runs": d.runs} for d in stats.days]}
    if query == "landings":
        c = stats.current
        return {
            "landed": c.branches_landed,
            "median_seconds": c.landing_seconds,
            "check_runs": c.check_runs,
            "check_runs_failed": c.check_runs_failed,
            "days": [{"date": d.date, "landed": d.branches_landed, "median_seconds": d.landing_seconds, "check_runs": d.check_runs, "check_runs_failed": d.check_runs_failed} for d in stats.days],
        }
    if query == "durations":
        names = dict((await s.execute(select(Agent.id, Agent.name).where(Agent.project_id == project.id))).all())
        return {
            "median_cycle_seconds": stats.median_cycle_seconds,
            "tickets_done": stats.current.tickets_done,
            "open_tickets": stats.open_tickets,
            "agents": [{"name": names.get(a.agent_id, "?"), "runs": a.runs, "busy_seconds": a.busy_seconds, "assignments_done": a.assignments_done} for a in stats.agents],
            "days": [{"date": d.date, "tickets_created": d.tickets_created, "tickets_done": d.tickets_done, "assignments_done": d.assignments_done} for d in stats.days],
        }
    raise SourceError(f"Unknown query {query}")
