"""Disk space under the manager's control: trend and forecast, when the manager hears it, what may go.

The watcher (``orchestration/cleanup.py``) reads how full the agents' volume is (statvfs through the
runner, cheap): every few minutes when it is high or grows fast, else hourly. From the recent samples,
kept in memory, it forecasts when the target (``storage_notify_percent``) is crossed. The project that
causes it gets a cleanup run (orchestration/cleanup_run.py) at the target, or earlier when the forecast
crosses it within ``EARLY_HOURS``; again only when it gets clearly worse, or as a reminder while above.
Its manager only hears the result, without a turn; a turn only for what needs a person: work only a
member can push or drop, or the user (``ask_lines``). The manager may delete by hand too
(``tools/storage.py``). Near full (``storage_emergency_percent``) what can be made again goes by itself,
and he hears exactly what. Shared tool caches (sccache, cargo, npm, pip, ...) are nobody's:
above the target PlainBoard trims the big ones itself, oldest entries first, and the managers of the
projects that use them hear what went.

A folder of the shared home (or of ``~/.cache``) is a project's when its name names the project or one
of its repositories, when the project's commands, setup script, the files in its clones, its members'
tool calls and jobs (``home_refs``) name its path or their processes work in it, or when its clones are
all of the project's repositories; and of no other project. Else shared. A folder at the top of the home
that holds the work of several (``~/scratch``) is offered folder by folder, each with its own owner.
"""

from __future__ import annotations

import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from plainboard_protocol import CandidatesSpec, CleanedItem, CleanupCandidate, CleanupResult, DeleteSpec, MachineUsage, VolumeUsage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..models import Agent, Project, Repository, utcnow
from ..schemas import StorageNoticeOut, StorageOut
from . import cleanup as cleanup_service
from . import flow_log, home_refs
from . import settings as settings_service
from .timing import duration
from .util import format_bytes

WINDOW = timedelta(hours=3)  # samples the growth rate is taken from
MIN_SPAN = timedelta(minutes=10)
FAST_SECONDS = 300  # how often it looks when high or growing fast
WATCH_BELOW = 10.0  # points below the target from which it looks that often ...
WATCH_HOURS = 6.0  # ... or when the target is forecast within this
SOON_HOURS = 2.0  # full this soon: a notice again at once
EARLY_HOURS = 4.0  # the cleanup run starts this long before the target is crossed (fast growth)
WORSE_POINTS = 5.0  # clearly worse: again at once
REMIND_GROWING = timedelta(hours=1)  # above the target and still growing: a reminder
REMIND_STILL = timedelta(hours=6)  # above the target, not growing
CLOSE_BELOW = 3.0  # points below the target at which it is over, and the next time is a new notice
EMERGENCY_AGAIN = timedelta(hours=1)
KEPT = 10
LIST_WAIT = 40  # seconds the runner waits for new sizes for a tool call, which must answer in time; earlier sizes count meanwhile
SMALL = 100 * 2**20  # candidates below this are left out of lists
TINY = 2**20  # extra work folders below this are not worth deleting after an assignment (an empty scratch folder)
SHOWN = 8
OTHERS_FROM = 5 * 2**30  # another project's manager hears it if that much of theirs could go
TRIM_LARGE = 4 * 2**30  # shared tool caches from this size are trimmed above the target ...
TRIM_KEEP = 2 * 2**30  # ... never below this, nor below half their size
TRIM_AGAIN = timedelta(hours=3)
# The regular cleanup (orchestration/cleanup.py) keeps the disk small all the time, not only from the target: daily, what is
# made again when needed and nobody works with; after an assignment, the agent's extra work folders without own work.
ROUTINE_EVERY = timedelta(days=1)
ROUTINE_IDLE = timedelta(hours=12)  # build outputs, and a project's home folders and caches, go once untouched this long
TMP_DAYS = 3  # leftovers in the temp folder go once nothing in them changed for this many days
ROUTINE_TRIM = 2**50  # shared tool caches are trimmed daily down to TRIM_LARGE..TRIM_KEEP, whatever the disk
UNSURE_FROM = 2**30  # unsure items from this size are named to the manager, never deleted by PlainBoard
BUILD_EVERY = timedelta(hours=1)  # build outputs no process uses are swept this often, whatever the disk and the agents do ...
BUILD_IDLE = timedelta(hours=3)  # ... those untouched this long (compile results; installed dependencies only above the target)
BUILD_HIGH_AGAIN = timedelta(minutes=20)  # above the target: swept again this often, also younger ones ...
BUILD_HOT = timedelta(minutes=30)  # ... untouched this long, the biggest first ...
BUILD_BELOW = 10.0  # ... until this many points below the target: the target is a ceiling, not a level to stay at
INSTALLED = frozenset({"node_modules", ".venv", "venv"})  # installed dependencies: below the target they stay (reinstalling costs a step)


@dataclass
class Forecast:
    total: int
    used: int  # what is not free for the agents
    rate: float | None = None  # bytes per hour; None: not enough samples yet

    @property
    def percent(self) -> float:
        return self.used * 100 / self.total if self.total else 0.0

    def hours_to(self, percent: float) -> float | None:
        """Until that share is used: 0 if it is already, None if it does not grow."""
        target = self.total * percent / 100
        if self.used >= target:
            return 0.0
        if not self.rate or self.rate <= 0:
            return None
        return (target - self.used) / self.rate


@dataclass
class Trend:
    """Recent samples of the volume, in memory: nothing is written for them."""

    samples: list[tuple[datetime, int, int]] = field(default_factory=list)  # at, used, total

    def add(self, at: datetime, total: int, free: int) -> Forecast:
        used = total - free
        if self.samples and (self.samples[-1][2] != total or used < self.samples[-1][1] - total // 100):
            self.samples = []  # cleaned up (or another volume): a new series
        self.samples = [s for s in self.samples if at - s[0] <= WINDOW] + [(at, used, total)]
        return self.forecast()  # type: ignore[return-value]

    def forecast(self) -> Forecast | None:
        if not self.samples:
            return None
        _, used, total = self.samples[-1]
        return Forecast(total, used, self._rate())

    def _rate(self) -> float | None:
        if len(self.samples) < 2 or self.samples[-1][0] - self.samples[0][0] < MIN_SPAN:
            return None
        t0 = self.samples[0][0]
        xs = [(at - t0).total_seconds() / 3600 for at, _, _ in self.samples]
        ys = [used for _, used, _ in self.samples]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sum((x - mx) ** 2 for x in xs)


TREND = Trend()  # the built-in runner's
_TRENDS: dict[int, Trend] = {}  # each external runner's


def trend(runner_id: int | None) -> Trend:
    return TREND if runner_id is None else _TRENDS.setdefault(runner_id, Trend())


def last_notice(notices: list[dict[str, Any]] | None, runner_id: int | None) -> dict[str, Any] | None:
    """The newest notice about that runner's disk (notices without a runner are the built-in one's)."""
    return next((n for n in notices or [] if n.get("runner") == runner_id), None)


def limit(settings: dict[str, Any], key: str) -> float:
    try:
        return min(max(float(settings[key]), 1.0), 100.0)
    except (TypeError, ValueError, KeyError):
        return float(settings_service.SETTINGS[key].default)


def next_check(f: Forecast | None, settings: dict[str, Any], slow: float) -> float:
    """Seconds to the next look: often when high or when the target comes near, else ``slow``."""
    if f is None:
        return slow
    target = limit(settings, "storage_notify_percent")
    soon = f.hours_to(target)
    if f.percent >= target - WATCH_BELOW or (soon is not None and soon <= WATCH_HOURS):
        return min(FAST_SECONDS, slow)
    return slow


def notice_due(f: Forecast, settings: dict[str, Any], last: dict[str, Any] | None, now: datetime) -> str | None:
    """"over" (at the target or above) or "soon" (the forecast crosses it within EARLY_HOURS) when a
    cleanup run is due now; None if not, or if he heard it already and it is not clearly worse."""
    target = limit(settings, "storage_notify_percent")
    soon = f.hours_to(target)
    if f.percent >= target:
        reason = "over"
    elif soon is not None and soon <= EARLY_HOURS:
        reason = "soon"
    else:
        return None
    if not last:
        return reason
    age = now - datetime.fromisoformat(last["at"])
    if last.get("closed"):
        return reason if age >= REMIND_GROWING else None
    if reason == "over" and last.get("reason") == "soon":
        return reason
    if f.percent >= last["percent"] + WORSE_POINTS:
        return reason
    full = f.hours_to(100)
    if full is not None and full <= SOON_HOURS and not (last.get("hours_full") is not None and last["hours_full"] <= SOON_HOURS):
        return reason
    if reason == "over" and (age >= REMIND_STILL or (age >= REMIND_GROWING and f.percent > last["percent"])):
        return reason
    return None


def closes(f: Forecast, settings: dict[str, Any], last: dict[str, Any] | None) -> bool:
    """The last notice is over: well below the target again, and no crossing soon."""
    if not last or last.get("closed"):
        return False
    target = limit(settings, "storage_notify_percent")
    soon = f.hours_to(target)
    return f.percent < target - CLOSE_BELOW and (soon is None or soon > EARLY_HOURS)


def _hours(h: float | None) -> str:
    return duration(h * 3600) if h is not None else ""


def forecast_text(f: Forecast, settings: dict[str, Any]) -> str:
    target = limit(settings, "storage_notify_percent")
    out = f"{f.percent:.0f} % used of {format_bytes(f.total)} on the agents' volume (target: at most {target:g} %)"
    if f.rate is None:
        return out + ", growth not known yet"
    if f.rate < f.total / 1000:  # under 0.1 % an hour
        return out + ", not growing"
    etas = [f"{label} in about {_hours(h)}" for p, label in ((target, f"{target:g} %"), (95, "95 %"), (100, "full")) if (h := f.hours_to(p))]
    return out + f", growing {format_bytes(int(f.rate))}/h" + (": " + ", ".join(etas) if etas else "")


# --- candidates --------------------------------------------------------------------------------


@dataclass
class Item:
    candidate: CleanupCandidate
    project_id: int | None  # None: shared, nobody's (no manager may delete it)
    agent: Agent | None = None  # whose folder it is in
    reason: str = ""  # home and cache: why it is the project's, or why it is shared
    users: set[int] = field(default_factory=set)  # home: the agents that work with it (their commands name it, their processes are in it)
    locked: bool = False  # in use: a turn or job runs in its folder (or of an agent that works with it), a process uses it; never deleted


@dataclass
class Listing:
    items: list[Item]
    projects: list[Project]
    agents: list[Agent]
    busy: set[int]
    machine: MachineUsage
    folders: list  # the CleanupFolders sent to the runner
    locked: set[int] = field(default_factory=set)  # agents a turn or job runs for: nothing in their folders goes

    def visible(self, project_id: int) -> list[Item]:
        """What one project's manager may delete: only his project's (its agents' folders, home folders surely its own)."""
        return [i for i in self.items if i.project_id == project_id]

    def shared(self) -> list[Item]:
        """What belongs to no single project: shared tool caches (trimmed by PlainBoard itself) and folders of unclear owner (only shown)."""
        return [i for i in self.items if i.project_id is None]

    def attribution(self) -> dict[str, int]:
        """Folder (as the runner measures it) → project."""
        root = get_config().workspaces_root.rstrip("/")
        out = {f.path: p.id for f in self.machine.folders if (p := cleanup_service.project_of(f.path, root, self.projects))}
        from .usage import _train_project

        for f in self.machine.folders:
            if f.kind == "train" and (pid := _train_project(f.path, root)) is not None:
                out[f.path] = pid
        out.update({i.candidate.path: i.project_id for i in self.items if i.candidate.what in ("home", "cache") and i.project_id is not None})
        return out


def _repo_key(url: str) -> str:
    """The same repository whatever the address: host/owner/name."""
    url = re.sub(r"^[a-z+]+://", "", url.strip().lower())
    url = re.sub(r"^[^@/]+@", "", url).replace(":", "/", 1)
    return url.removesuffix("/").removesuffix(".git")


def mention_pattern(rel: str, home: str) -> str:
    """How a command or script names a folder of the home (as the runner's ``cleanup.mention_pattern``)."""
    prefix = "|".join(re.escape(p) for p in ("~", "$HOME", "${HOME}", home.rstrip("/")))
    return rf"(?:{prefix})/{re.escape(rel)}(?![\w.-])"


def _home_rel(path: str, parent: str = "") -> tuple[str, str]:
    """(home, path below it) of a home folder, a folder in one (``parent``, ``~/scratch/x``) or a part of ``~/.cache``."""
    path = path.rstrip("/")
    if parent:
        home = parent.rstrip("/").rpartition("/")[0]
        return home, path[len(home) + 1 :]
    up, _, name = path.rpartition("/")
    if up.endswith("/.cache"):
        return up.removesuffix("/.cache"), f".cache/{name}"
    return up, name


def _names(name: str, token: str) -> bool:
    """The folder's name holds the token as a whole word (``paperpaw-quick-check``, ``paperpaw_x``)."""
    token = token.lower()
    return len(token) >= 4 and re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", name.lower()) is not None


@dataclass
class Owners:
    """What tells whose a folder of the shared home is."""

    projects: list[Project]
    repos: list[Repository]
    keys: dict[str, int | None]  # repository → its project (None: in two projects)
    root: str
    agents: list[Agent] = field(default_factory=list)
    refs: home_refs.Refs | None = None


UNKNOWN = "whose is unknown (no name, script, file, job or command of a project names it)"


def users(c: CleanupCandidate, o: Owners) -> set[int]:
    """The agents (of the projects on this runner) that work with a home folder: their tool calls or jobs name it, or their processes are in it."""
    _, rel = _home_rel(c.path, c.parent)
    found = set(c.agents) | (o.refs.agents(rel) if o.refs else set())
    return found & {a.id for a in o.agents}


def owner(c: CleanupCandidate, o: Owners) -> tuple[int | None, str]:
    """Whose a home or cache folder is, and why: by its name, by commands, setup scripts or files that
    name its path, by its clones. Only one project may have a claim, else it is shared; clones alone
    count only if all of them are of that project's repositories."""
    if c.tool:
        return None, f"{c.tool}'s shared cache, PlainBoard trims it itself"
    strong: dict[int, list[str]] = defaultdict(list)
    weak: dict[int, list[str]] = defaultdict(list)
    name = c.path.rstrip("/").rpartition("/")[2]
    for p in o.projects:
        if any(_names(name, t) for t in (p.slug, *(r.name for r in o.repos if r.project_id == p.id))):
            strong[p.id].append("its name")
    home, rel = _home_rel(c.path, c.parent)
    named = re.compile(mention_pattern(rel, home))
    for r in o.repos:
        for label, text in (("check", r.check_command), ("quick check", r.quick_check_command)):
            if text and named.search(text):
                strong[r.project_id].append(f"used by the {label} of {r.name}")
    for p in o.projects:
        if p.setup_script and named.search(p.setup_script):
            strong[p.id].append("used by the setup script")
    for folder in c.mentioned:
        if (p := cleanup_service.project_of(folder, o.root, o.projects)) is not None:
            strong[p.id].append("named in files in your workspaces")
    by_project: dict[int, list[str]] = defaultdict(list)
    for a in o.agents:
        if a.id in users(c, o):
            by_project[a.project_id].append(a.name)
    for pid, names in by_project.items():
        strong[pid].append("used by " + ", ".join(sorted(names)[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else ""))
    remote = {o.keys.get(_repo_key(r)) for r in c.remotes}
    if len(remote) == 1 and None not in remote:
        strong[remote.pop()].append("its clones are of your repositories")  # type: ignore[index]
    else:
        for pid in remote - {None}:
            weak[pid].append("holds clones of your repositories")  # type: ignore[index]
    claims = set(strong) | set(weak)
    if len(claims) == 1 and strong:
        pid = claims.pop()
        return pid, ", ".join(dict.fromkeys(strong[pid] + weak[pid]))
    if len(claims) > 1:
        return None, "unclear whose: it matches " + " and ".join(p.name for p in o.projects if p.id in claims)
    if weak:
        return None, "unclear whose: it holds clones of other repositories too"
    return None, ""


async def listing(
    session: AsyncSession, runner, machine: MachineUsage | None = None, runner_id: int | None = None, wait: float | None = None, turn_of: int | None = None
) -> Listing:
    """Every candidate, with its project and agent. The runner measures sizes (kept for some minutes); ``wait``: seconds
    it waits for sizes measured again, else earlier ones count (None: until all are measured).
    Only the projects on that runner (``runner_id``; None: the built-in one) count: the others' files are elsewhere.
    ``turn_of``: the manager that looks, in its turn (``cleanup.working_agents``)."""
    root = get_config().workspaces_root.rstrip("/")
    on_runner = Project.runner_id.is_(None) if runner_id is None else Project.runner_id == runner_id
    projects = list(await session.scalars(select(Project).where(on_runner).order_by(Project.id)))
    ids = [p.id for p in projects]
    agents = list(await session.scalars(select(Agent).where(Agent.project_id.in_(ids))))
    all_repos = list(await session.scalars(select(Repository).where(Repository.project_id.in_(ids))))
    repos: dict[str, int | None] = {}
    for r in all_repos:
        key = _repo_key(r.url)
        repos[key] = r.project_id if repos.get(key, r.project_id) == r.project_id else None  # in two projects: nobody's
    refs = await home_refs.scan(session)
    owners = Owners(projects, all_repos, repos, root, agents, refs)
    busy = await cleanup_service.busy_agents(session)
    locked = await cleanup_service.working_agents(session, turn_of=turn_of)
    turns = await cleanup_service.last_turns(session)
    await session.commit()  # no transaction stays open while the runner works
    machine = machine or await runner.usage()
    clones: dict[int, list[str]] = {p.id: [] for p in projects}
    for r in all_repos:
        clones[r.project_id].append(r.name)
    folders = cleanup_service.folders(projects, agents, busy, turns, machine.folders, root, clones, locked)
    found = await runner.cleanup_candidates(CandidatesSpec(folders=folders, wait=wait))
    by_folder = {f"{root}/{p.slug}/{a.slug}": a for a in agents for p in projects if p.id == a.project_id and not p.workspace_path}
    items = []
    homes = home_owners([c for c in found if c.what in ("home", "cache")], owners)
    for c in found:
        if c.what == "build" and c.parent:  # in a folder of the shared home: whose that folder is
            holder = max((p for p in homes if c.path.startswith(p + "/")), key=len, default=None)
            pid, reason, used = homes.get(holder, (None, UNKNOWN, set())) if holder else (None, UNKNOWN, set())
            items.append(Item(c, pid, reason=f"in {holder}: {reason}" if holder and reason else reason, users=used))
        elif c.what in ("build", "folder", "workdir"):
            project = cleanup_service.project_of(c.path, root, projects)
            agent = next((a for path, a in by_folder.items() if c.path == path or c.path.startswith(path + "/")), None)
            items.append(Item(c, project.id if project else None, agent))
        elif c.path in homes:
            pid, reason, used = homes[c.path]
            items.append(Item(c, pid, reason=reason, users=used))
    for i in items:
        i.locked = i.candidate.locked or (i.agent is not None and i.agent.id in locked) or bool(i.users & locked)
    items.sort(key=lambda i: -i.candidate.bytes)
    return Listing(items, projects, agents, busy, machine, folders, locked)


def home_owners(found: list[CleanupCandidate], o: Owners) -> dict[str, tuple[int | None, str, set[int]]]:
    """Path → (project, why, its agents) of the home and cache folders that are offered. A folder at the top of the home
    and the folders in it (``parent``) are offered either as a whole, when all of it is one project's (or nobody's), or
    folder by folder, when the folders in it are of different ones; a folder in it nothing names is its parent's."""
    homes = {}
    for c in found:
        pid, reason = owner(c, o)
        homes[c.path] = (pid, reason or ("" if c.tool else UNKNOWN), users(c, o))
    kids: dict[str, list[str]] = defaultdict(list)
    for c in found:
        if c.parent and c.parent in homes:
            kids[c.parent].append(c.path)
    for parent, paths in kids.items():
        top, why, used = homes[parent]
        owners = {homes[p][0] for p in paths}
        if top is None and why == UNKNOWN and len(owners) == 1 and None not in owners:  # nothing names it, but each folder in it is one project's
            top, why = owners.pop(), "all folders in it are yours"
            homes[parent] = (top, why, used.union(*(homes[p][2] for p in paths)))
        for path in paths:
            pid, reason, used = homes[path]
            if pid is None and top is not None and not reason.startswith("unclear"):
                homes[path] = (top, f"in {parent.rpartition('/')[2]}: {why}", used)
        if any(homes[p][0] != top for p in paths):
            del homes[parent]
        else:
            for p in paths:
                del homes[p]
    return homes


def routine_items(listing: Listing, project_id: int, now: float) -> list[Item]:
    """What the daily cleanup deletes of a project by itself: only what is safe (made again when needed, nobody works
    there, no work that is nowhere else). Extra work folders and removed agents' folders at once; build outputs once their
    agent was idle ``ROUTINE_IDLE``; the project's home folders and own caches once unchanged that long. Shared tool caches
    are trimmed instead, unsure and busy ones stay."""
    idle = ROUTINE_IDLE.total_seconds()
    out = []
    for i in listing.visible(project_id):
        c = i.candidate
        if c.safety != "safe" or c.bytes < SMALL or c.tool or i.users & listing.busy or i.locked:
            continue
        if c.what in ("workdir", "folder"):
            out.append(i)
        elif c.what == "build" and not c.parent:
            since = next((f.idle_since for f in listing.folders if c.path.startswith(f.path.rstrip("/") + "/")), 0.0)
            if now - since >= idle:
                out.append(i)
        elif c.modified and now - c.modified >= idle:
            out.append(i)
    return out


def sweep_items(listing: Listing, now: float, need: int) -> list[Item]:
    """The build outputs the sweep deletes, of every project and also of members with an open assignment: never while a
    turn or job runs in their folder (#246), and only those no process uses right now (the runner looked: none works in it
    or in the folder it is in, runs a program from it or has a file in it open). Compile results untouched for ``BUILD_IDLE``; with ``need`` (above the target) also younger ones and installed
    dependencies untouched for ``BUILD_HOT``, the biggest first, until that much is free. The biggest first."""
    old, young = [], []
    for i in listing.items:
        c = i.candidate
        if c.what != "build" or not c.unused or i.locked or c.safety not in ("safe", "busy") or c.bytes < SMALL or not c.modified:
            continue
        age = now - c.modified
        if age >= BUILD_IDLE.total_seconds() and os.path.basename(c.path) not in INSTALLED:
            old.append(i)
        elif need and age >= BUILD_HOT.total_seconds():
            young.append(i)
    freed = sum(i.candidate.bytes for i in old)
    for i in sorted(young, key=lambda i: -i.candidate.bytes):
        if freed >= need:
            break
        old.append(i)
        freed += i.candidate.bytes
    return sorted(old, key=lambda i: -i.candidate.bytes)


def sweep_text(went: list[CleanedItem], percent: float | None, settings: dict[str, Any]) -> str:
    """The manager's note after a sweep deleted build outputs of his project (no turn)."""
    if percent is None:
        why = f"untouched for {BUILD_IDLE.total_seconds() / 3600:g} h"
    else:
        why = f"the disk was {percent:.0f} % used, target at most {limit(settings, 'storage_notify_percent'):g} %; the biggest first"
    return (
        f"PlainBoard deleted build outputs of your project that no process used ({why}), {format_bytes(sum(i.bytes for i in went))}: "
        + ", ".join(f"{i.path} {format_bytes(i.bytes)}" for i in sorted(went, key=lambda i: -i.bytes)[:10])
        + ". They are built again when needed (the next build takes longer). Nothing to do."
    )


def unsure_items(listing: Listing, project_id: int) -> list[Item]:
    return [i for i in listing.visible(project_id) if i.candidate.safety == "unsure" and i.candidate.bytes >= UNSURE_FROM]


def routine_text(went: list[CleanedItem], trimmed: list[CleanedItem], unsure: list[Item], project_id: int, busy: set[int]) -> str:
    """The manager's note after the daily cleanup: what of his project went, which shared caches it uses were trimmed, what
    is unsure (only named). Nothing to do unless he sees a reason."""
    lines = ["Regular cleanup (daily, keeps the disk small; the target is a ceiling, not a budget):"]
    if went:
        lines.append(f"Deleted of your project, all made again when needed: {format_bytes(sum(i.bytes for i in went))}: " + ", ".join(f"{i.path} {format_bytes(i.bytes)}" for i in sorted(went, key=lambda i: -i.bytes)[:10]) + ".")
    if trimmed:
        lines.append("Trimmed shared caches your project uses (oldest entries): " + ", ".join(f"{i.path} by {format_bytes(i.bytes)}" for i in trimmed) + ".")
    if unsure:
        lines.append("Not deleted, unsure (may hold someone's work; delete with delete_cleanup force=true if it is only made again, or have its member clean up):")
        lines += [item_line(i, project_id, busy) for i in unsure[:5]]
    return "\n".join(lines)


def gap_text(agent: str, went: list[CleanedItem], percent: float, settings: dict[str, Any]) -> str:
    return (
        f"The disk was {percent:.0f} % used (emergency level: {limit(settings, 'storage_emergency_percent'):g} %): PlainBoard deleted build outputs of {agent} "
        f"in the gap before its next turn or job, {format_bytes(sum(i.bytes for i in went))}: "
        + ", ".join(f"{i.path} {format_bytes(i.bytes)}" for i in went[:10])
        + ". No work stopped; its next build takes longer. Nothing to do."
    )


def after_text(agent: str, went: list[CleanedItem]) -> str:
    return (
        f"{agent}'s assignment ended: PlainBoard deleted its extra work folders without own work, {format_bytes(sum(i.bytes for i in went))}: "
        + ", ".join(f"{i.path} {format_bytes(i.bytes)}" for i in went[:10])
        + ". Nothing to do."
    )


def item_line(item: Item, project_id: int, busy: set[int]) -> str:
    c = item.candidate
    what = {"build": "build output", "folder": "folder of a removed agent", "workdir": "extra work folder", "cache": "cache", "home": "home folder"}[c.what]
    if item.agent is not None and c.what in ("build", "workdir"):
        what += f" of {item.agent.name}"
    details = []
    if c.what in ("home", "cache") or c.parent:
        whose = "yours" if item.project_id == project_id else "shared"
        what += f", {whose}: {item.reason}" if item.reason else f", {whose}"
        if c.modified:
            details.append(f"last changed {_hours(max(0.0, time.time() - c.modified) / 3600)} ago")
        if c.entries:
            details.append("holds " + ", ".join(f"{n} {format_bytes(b)}" for n, b in c.entries.items()))
    safety = c.safety
    if item.locked:
        safety = f"in use: {c.why or 'a turn, job or process uses it'}; not deleted while it is"
    elif safety == "busy" and item.agent is not None and item.agent.id in busy:
        safety = f"busy: {item.agent.name} works now"
    elif c.why:
        safety += f": {c.why}"
    return f"- {format_bytes(c.bytes)} {c.path}: {what}; {safety}" + (f" ({'; '.join(details)})" if details else "")


def busy_names(listing: Listing, project_id: int) -> list[str]:
    return [a.name for a in listing.agents if a.project_id == project_id and a.id in listing.busy]


GROUPS = {
    "safe": "Safe (made again when needed):",
    "busy": "Busy (a member works there: deleting with force=true makes its next build slower, never while a turn or job runs there; or ask the member to clean up):",
    "unsure": "Unsure (may hold someone's work: judge by what it holds and when it last changed; if it is only made again, delete with force=true):",
    "keep": "Kept (work that is nowhere else, or tools; delete_cleanup won't, not even with force; ask the member to push or drop it):",
}


def grouped(items: list[Item], project_id: int, busy: set[int], safeties: tuple[str, ...] = tuple(GROUPS)) -> list[str]:
    """Candidates from SMALL up under their safety, the biggest first (list_cleanup, and a cleanup run's prompt)."""
    lines = []
    for safety in safeties:
        found = [i for i in items if i.candidate.safety == safety and i.candidate.bytes >= SMALL]
        if found:
            lines.append(GROUPS[safety])
            lines += [item_line(i, project_id, busy) for i in found[:25]]
            if len(found) > 25:
                lines.append(f"- and {len(found) - 25} more, {format_bytes(sum(i.candidate.bytes for i in found[25:]))} together")
    return lines


def tool_listing(listing: Listing, project: Project, f: Forecast | None, settings: dict[str, Any]) -> str:
    """For list_cleanup: the forecast, then what may go by safety, the biggest first."""
    lines = [forecast_text(f, settings) + "." if f else "Disk use not known yet."]
    if measured := [i.candidate.measured for i in listing.items if i.candidate.measured]:
        lines.append(f"Sizes measured {duration(max(0.0, time.time() - min(measured)))} ago.")
    if unmeasured := sum(1 for i in listing.items if not i.candidate.measured):
        lines.append(f"{unmeasured} not measured yet (measuring goes on): list again in some minutes.")
    if names := busy_names(listing, project.id):
        lines.append("Busy now: " + ", ".join(names) + ".")
    items = listing.visible(project.id)
    lines += grouped(items, project.id, listing.busy)
    small = [i for i in items if i.candidate.bytes < SMALL]
    if small:
        lines.append(f"{len(small)} smaller ones, {format_bytes(sum(i.candidate.bytes for i in small))} together, not shown.")
    if not items:
        lines.append("Nothing of your project to delete.")
    lines += shared_lines(listing, project.id, 10)
    return "\n".join(lines)


def shared_lines(listing: Listing, project_id: int, count: int) -> list[str]:
    found = [i for i in listing.shared() if i.candidate.bytes >= SMALL]
    if not found:
        return []
    return [
        f"Shared, not yours ({format_bytes(sum(i.candidate.bytes for i in found))}; PlainBoard trims the shared tool caches itself above the target, the rest belongs to no single project and stays):",
        *[item_line(i, project_id, listing.busy) for i in found[:count]],
    ]


def project_sizes(listing: Listing, measures: list[tuple[float, dict[str, int]]]) -> tuple[dict[int | None, int], dict[int | None, int], float | None]:
    """Per project (None: shared, nobody's): bytes in the last measurement, growth since the one before, and its age in hours."""
    owner = listing.attribution()
    size: dict[int | None, int] = defaultdict(int)
    growth: dict[int | None, int] = defaultdict(int)
    if not measures:
        return size, growth, None
    _, now = measures[-1]
    for path, n in now.items():
        size[owner.get(path)] += n
    hours = None
    if len(measures) > 1:
        at, before = measures[-2]
        hours = (measures[-1][0] - at) / 3600
        for path, n in now.items():
            growth[owner.get(path)] += n - before.get(path, 0)
    return size, growth, hours


def cause(listing: Listing, measures: list[tuple[float, dict[str, int]]]) -> tuple[Project | None, str]:
    """Whose manager hears it: the project that grows most since the last measurement, else the one that
    uses the most room. If the shared home grows most, that manager hears it as shared, to tell the user."""
    size, growth, hours = project_sizes(listing, measures)
    own = [p for p in listing.projects if not p.workspace_path] or listing.projects
    user = max(own, key=lambda p: (size.get(p.id, 0) + sum(i.candidate.bytes for i in listing.items if i.project_id == p.id and i.candidate.what in ("home", "cache")), -p.id), default=None)
    if user is None:
        return None, ""
    grower = max(own, key=lambda p: (growth.get(p.id, 0), -p.id))
    if hours is not None and growth.get(None, 0) >= 2**30 and growth.get(None, 0) > growth.get(grower.id, 0):
        return user, (
            f"Most of the growth is shared, in no project's folders: +{format_bytes(growth[None])} in the {_hours(hours)} between the last two measurements "
            "PlainBoard trims the shared tool caches itself."
        )
    if hours is not None and growth.get(grower.id, 0) >= 2**30:
        return grower, f"{grower.name} grows most: +{format_bytes(growth[grower.id])} in the {_hours(hours)} between the last two measurements."
    return user, f"{user.name} uses the most room: {format_bytes(size.get(user.id, 0))} in its folders."


def growers(listing: Listing, measures: list[tuple[float, dict[str, int]]], project_id: int, count: int = SHOWN) -> str:
    """The project's folders that grew most between the last two measurements, one line ("" if none grew much)."""
    if len(measures) < 2:
        return ""
    (at, before), (now_at, now) = measures[-2], measures[-1]
    owner = listing.attribution()
    grown = sorted(((n - before.get(path, 0), path) for path, n in now.items() if owner.get(path) == project_id), reverse=True)
    grown = [(g, path) for g, path in grown if g >= SMALL][:count]
    if not grown:
        return ""
    return f"Growing fastest (in the {_hours((now_at - at) / 3600)} between the last two measurements): " + ", ".join(f"{path} +{format_bytes(g)}" for g, path in grown) + "."


def ask_lines(items: list[Item], project_id: int, busy: set[int]) -> list[str]:
    """What only a person can decide, as whom the manager is to ask what: work in a member's folder goes to that member,
    the rest (removed agents' folders, the project's home folders) to the user."""
    lines = []
    for item in items:
        c = item.candidate
        whose = item.agent.name if item.agent is not None else "the user"
        what = "push or drop the work in it" if c.safety == "keep" else "say whether it holds work (push it) or can go"
        lines.append(f"- Ask {whose} to {what}: {item_line(item, project_id, busy)[2:]}")
    return lines


def freeable(listing: Listing, project_id: int) -> int:
    return sum(i.candidate.bytes for i in listing.items if i.project_id == project_id and i.candidate.safety in ("safe", "busy") and not i.locked)


# --- what was told and cleaned, for the storage view ----------------------------------------------


def notice_record(reason: str, f: Forecast, now: datetime, projects: list[str], settings: dict[str, Any], runner_id: int | None = None) -> dict[str, Any]:
    return {
        "runner": runner_id,
        "at": now.isoformat(),
        "reason": reason,
        "percent": round(f.percent, 1),
        "rate": f.rate,
        "hours_target": f.hours_to(limit(settings, "storage_notify_percent")),
        "hours_full": f.hours_to(100),
        "projects": projects,
    }


async def remember(session: AsyncSession, key: str, record: dict[str, Any]) -> None:
    """Newest first, the last ``KEPT``: a write only when something was told or deleted."""
    kept = (await settings_service.get(session, key)) or []
    await settings_service.update(session, {key: [record, *kept][:KEPT]}, managed=True)


async def close_last(session: AsyncSession, runner_id: int | None = None) -> None:
    kept = (await settings_service.get(session, "storage_notices")) or []
    for i, n in enumerate(kept):
        if n.get("runner") == runner_id:
            kept[i] = {**n, "closed": True}
            await settings_service.update(session, {"storage_notices": kept}, managed=True)
            return


def overview(settings: dict[str, Any], volume: VolumeUsage | None) -> StorageOut:
    f = TREND.forecast()
    if f is None and volume is not None and volume.total:
        f = Forecast(volume.total, volume.total - volume.free)
    notices = []
    for n in settings.get("storage_notices") or []:
        try:
            notices.append(StorageNoticeOut.model_validate({**n, "at": datetime.fromisoformat(n["at"])}))
        except (KeyError, ValueError, TypeError):
            continue
    target = limit(settings, "storage_notify_percent")
    return StorageOut(
        notify_percent=target,
        emergency_percent=limit(settings, "storage_emergency_percent"),
        percent=f.percent if f else None,
        rate=f.rate if f else None,
        hours_target=f.hours_to(target) if f else None,
        hours_95=f.hours_to(95) if f else None,
        hours_full=f.hours_to(100) if f else None,
        notices=notices,
    )


async def delete(
    session: AsyncSession,
    runner,
    project: Project,
    agent: Agent,
    paths: list[str],
    force: bool,
    by: str = "",
    machine: MachineUsage | None = None,
    found: Listing | None = None,
    gate: cleanup_service.Gate | None = None,
    turn_of: int | None = None,
) -> tuple[CleanupResult, list[str]]:
    """Delete what one project's manager (or its cleanup run, ``by``, with the watcher's ``found`` listing: no second look
    at a busy machine, which can take longer than a listing for a tool call may) chose, through the runner, which looks
    at each again; never what a turn or job uses now, also not with force (``checked``); logged as a flow event. The second
    value: paths that are no candidate of this project."""
    found = found or await listing(session, runner, machine, runner_id=project.runner_id, wait=LIST_WAIT, turn_of=turn_of)
    allowed = {i.candidate.path for i in found.visible(project.id)}
    wanted = list(dict.fromkeys(os.path.normpath(p) for p in paths))
    root = get_config().workspaces_root.rstrip("/")
    # Paths in this project's folders that are no candidate now go to the runner too: it says why (gone already, not offered).
    own = [p for p in wanted if p not in allowed and cleanup_service.project_of(p, root, [project]) is not None]
    refused = [p for p in wanted if p not in allowed and p not in own]
    chosen = [p for p in wanted if p in allowed or p in own]
    users = {i.candidate.path: i.users for i in found.items if i.users}
    result = await checked(session, runner, gate, DeleteSpec(paths=chosen, folders=found.folders, force=force), users, turn_of) if chosen else CleanupResult()
    volume = cleanup_service.workspace_volume(found.machine, get_config().workspaces_root)
    if result.items:
        await flow_log.record(
            session,
            project.id,
            "storage.cleaned",
            agent_id=agent.id,
            level="manager",
            force=force,
            by=by or agent.name,
            freed=result.freed,
            items=[i.model_dump() for i in result.items[:40]],
            kept=result.skipped[:20],
        )
        await remember(session, "storage_cleanups", cleanup_service.record("manager", utcnow(), volume.total if volume else 0, volume.free if volume else 0, result, by=by or agent.name, project=project.name))
    return result, refused


async def checked(
    session: AsyncSession, runner, gate: cleanup_service.Gate | None, spec: DeleteSpec, users: dict[str, set[int]] | None = None, turn_of: int | None = None
) -> CleanupResult:
    """Delete through the runner after a last look right before (#246): no turn or job starts in those agent folders
    meanwhile (``gate``: they wait seconds), and what a turn or job uses now stays, whatever ``force`` says."""
    root = get_config().workspaces_root
    touched = {f for p in spec.paths if (f := cleanup_service.folder_of(p, root))}
    if gate is None:
        return await checked_now(session, runner, spec, users, turn_of=turn_of)
    async with gate.closed(touched):
        return await checked_now(session, runner, spec, users, turn_of=turn_of)


async def checked_now(
    session: AsyncSession, runner, spec: DeleteSpec, users: dict[str, set[int]] | None = None, servers: bool = True, turn_of: int | None = None
) -> CleanupResult:
    """``checked`` with the gate closed already. ``servers`` False: a server running there does not hold its folder (a drain
    in the gap: the runner keeps what a process uses)."""
    root = get_config().workspaces_root
    working = await cleanup_service.working_agents(session, servers=servers, turn_of=turn_of)
    folders = await cleanup_service.agent_folders(session, working, root)
    await session.commit()  # no transaction stays open while the runner works
    held = [p for p in spec.paths if cleanup_service.folder_of(p, root) in folders or (users or {}).get(p, set()) & working]
    paths = [p for p in spec.paths if p not in held]
    marked = [f.model_copy(update={"locked": f.path in folders, "busy": f.busy or f.path in folders}) for f in spec.folders]
    result = await runner.cleanup_delete(spec.model_copy(update={"paths": paths, "folders": marked})) if paths else CleanupResult()
    result.skipped += [f"{p}: in use (a turn or job runs there); never deleted while it does" for p in held]
    return result


def delete_text(result: CleanupResult, refused: list[str]) -> str:
    lines = []
    if result.items:
        lines.append(f"Deleted {format_bytes(result.freed)}: " + ", ".join(f"{i.path} {format_bytes(i.bytes)}" for i in result.items[:20]) + ".")
    if result.skipped:
        lines.append("Not deleted: " + "; ".join(result.skipped[:20]) + ".")
    if refused:
        lines.append("Refused, not in your project's folders (only its own data can be deleted; give the paths as list_cleanup shows them): " + ", ".join(refused[:20]) + ".")
    return "\n".join(lines) or "Nothing deleted."


def trim_text(items: list[CleanedItem], percent: float, settings: dict[str, Any]) -> str:
    what = ", ".join(f"{i.path} by {format_bytes(i.bytes)}" for i in items)
    return (
        f"PlainBoard trimmed shared caches your project uses, because the disk was {percent:.0f} % used "
        f"(target: at most {limit(settings, 'storage_notify_percent'):g} %): {what}. Only the entries used longest ago went; "
        "the next builds may take a little longer. Nothing to do."
    )


def emergency_text(result: CleanupResult, percent: float, settings: dict[str, Any], after: float) -> str:
    items = ", ".join(f"{i.path} ({i.what}) {format_bytes(i.bytes)}" for i in sorted(result.items, key=lambda i: -i.bytes)[:12])
    return (
        f"PlainBoard deleted by itself, because the disk was {percent:.0f} % used (emergency level: {limit(settings, 'storage_emergency_percent'):g} %): "
        f"{items or 'nothing could go'}; {format_bytes(result.freed)} together. Now about {after:.0f} % used. Only what is made again "
        "when needed went: old job logs, cache files unused for a month, folders of removed agents without unpushed work, build outputs of members idle for a day."
    )
