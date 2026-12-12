"""Renaming a project's folder or a repository: on the runner and in PlainBoard, without losing anything.

Folders are renamed in place on the project's runner (``/files/move``), never deleted and cloned again, so
uncommitted work, stashes, local branches and snapshots stay. It happens only while nothing of the project
runs, and only when the runner answers: a runner that is away refuses the rename instead of catching up
later, so the database and the folders never disagree. Afterwards the manager reads what changed, with
the places that still name the old path (found without a model)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from plainboard_protocol import FolderMove, FolderMoves
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..events import bus
from ..models import Action, Agent, AgentNote, Conversation, Dashboard, InboxItem, Note, Project, Repository, Schedule, utcnow
from ..schemas import RenameChange, RenameOut, RepositoryUpdate
from . import projects as project_service
from . import repositories as repo_service
from .errors import ServiceError

FOLDER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,59}$")

_renaming: set[int] = set()  # projects whose folders are being renamed right now


@dataclass
class Renamed:
    changes: list[tuple[str, str, str]] = field(default_factory=list)  # (what, old, new)
    moved: int = 0  # folders renamed on the runner
    mentions: list[str] = field(default_factory=list)  # where the old path or address is still named
    workspaces_moved: bool = False  # the agents' own folders are elsewhere now


def folder_name(value: str) -> str:
    folder = value.strip().lower()
    if not FOLDER_PATTERN.match(folder):
        raise ServiceError("Folder name: lower-case letters, digits and '-', at most 60, starting with a letter or digit.")
    return folder


async def _move(session: AsyncSession, hub, project: Project, moves: list[FolderMove], own_run: int | None) -> int:
    """Rename the folders on the project's runner: all or none, while the project rests."""
    from .runners import busy

    if project.id in _renaming:
        raise ServiceError("A rename of this project is under way already.", 409)
    if not hub.connected(project.runner_id):
        raise ServiceError("Nothing was renamed: the project's runner is not connected. Try again once it is.", 409)
    if reason := await busy(session, project.id, own_run):
        raise ServiceError(f"Nothing was renamed. {reason}", 409)
    _renaming.add(project.id)
    rested = project.paused_at is not None
    try:
        if not rested:  # nothing starts in folders that are being renamed
            project.paused_at = utcnow()
            await session.commit()
        if reason := await busy(session, project.id, own_run):  # started meanwhile
            raise ServiceError(f"Nothing was renamed. {reason}", 409)
        runner = hub.client(project.runner_id)
        try:
            result = await runner.move_files(FolderMoves(moves=moves))
        except Exception as exc:  # no answer: perhaps moved, perhaps not. Back to the old names, as far as they moved
            try:
                await runner.move_files(FolderMoves(moves=[FolderMove(source=m.target, target=m.source) for m in reversed(moves)]))
            except Exception:
                pass
            raise ServiceError(f"Nothing was renamed: {str(exc)[:300]}", 502) from exc
        if not result.ok:
            raise ServiceError(f"Nothing was renamed: {result.detail}", 409)
        return int(found[1]) if (found := re.match(r"(\d+)", result.detail or "")) else 0
    finally:
        _renaming.discard(project.id)
        if not rested:
            project.paused_at = None
            await session.commit()


async def _undo(hub, project: Project, moves: list[FolderMove]) -> None:
    """The database refused the new names: the folders go back to the old ones."""
    try:
        await hub.client(project.runner_id).move_files(FolderMoves(moves=[FolderMove(source=m.target, target=m.source) for m in reversed(moves)]))
    except Exception:
        pass


async def rename_project(session: AsyncSession, hub, project: Project, name: str | None = None, folder: str | None = None, *, own_run: int | None = None) -> Renamed:
    """A new name and, if asked, a new folder (the project's short name, ``slug``). ``own_run``: the
    manager's turn that asks for it (it is not in the way)."""
    out = Renamed()
    name = (name or "").strip()
    old_name, old_slug = project.name, project.slug
    new_slug = folder_name(folder) if folder is not None and folder.strip() and folder.strip().lower() != project.slug else None
    root = get_config().workspaces_root.rstrip("/")
    if new_slug:
        if await session.scalar(select(Project.id).where(Project.slug == new_slug, Project.id != project.id)) is not None:
            raise ServiceError(f"Another project has the folder '{new_slug}' already.", 409)
        moves = [FolderMove(source=f"{root}/{old_slug}", target=f"{root}/{new_slug}")]
        out.moved = await _move(session, hub, project, moves, own_run)
        try:
            project.slug = new_slug
            if not project.workspace_path:  # the agents work somewhere else now: their provider sessions are kept per folder
                agents = select(Agent.id).where(Agent.project_id == project.id)
                await session.execute(update(Conversation).where(Conversation.agent_id.in_(agents)).values(provider_session_id=None))
            await session.commit()
        except Exception:
            await session.rollback()
            await _undo(hub, project, moves)
            raise
        out.changes.append(("folder", f"{root}/{old_slug}", f"{root}/{new_slug}"))
        out.workspaces_moved = not project.workspace_path
        out.mentions = await mentions(session, project, [_path_pattern(f"{root}/{old_slug}")])
    if name and name != old_name:
        project.name = name
        await session.commit()
        out.changes.insert(0, ("name", old_name, name))
    if out.changes:
        bus.publish(project.id, "project.updated", project_service.to_out(project))
        if own_run is None:  # the manager asked itself: its tool result says it
            await _tell_manager(session, project, out, "project")
    return out


async def rename_repository(session: AsyncSession, hub, repo: Repository, data: RepositoryUpdate, *, keep_access: bool = True, own_run: int | None = None) -> Renamed:
    """Change a repository; a new name renames its folder in every workspace first, a new address only
    changes origin (with each agent's next turn: the clones stay)."""
    from ..orchestration.context import workspace_path
    from ..orchestration.questions import read_folder

    out = Renamed()
    project = await project_service.get(session, repo.project_id)
    old_name, old_url = repo.name, repo.url
    new_name = data.name.strip() if data.name and data.name.strip() != repo.name else None
    moves: list[FolderMove] = []
    if new_name:
        repo_service.validate_name(new_name)
        await repo_service.check_unique(session, repo.project_id, new_name, exclude_id=repo.id)
        agents = list(await session.scalars(select(Agent).where(Agent.project_id == project.id).order_by(Agent.id)))
        folders = list(dict.fromkeys([*(workspace_path(project, a) for a in agents), read_folder(project)[0]]))
        moves = [FolderMove(source=f"{f}/{old_name}", target=f"{f}/{new_name}") for f in folders]
        out.moved = await _move(session, hub, project, moves, own_run)
    try:
        await repo_service.update(session, repo, data, keep_access=keep_access)
        if new_name:
            await session.execute(update(Action).where(Action.project_id == project.id, Action.repository == old_name).values(repository=new_name))
            await session.commit()
    except Exception:
        await session.rollback()
        if moves:
            await _undo(hub, project, moves)
        raise
    patterns = []
    if new_name:
        out.changes.append(("repository", old_name, new_name))
        patterns.append(re.compile(rf"/{re.escape(old_name)}(?![A-Za-z0-9._-])"))
    if repo.url != old_url:
        out.changes.append(("url", old_url, repo.url))
        if where := _url_path(old_url):
            patterns.append(re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(where)}(?![A-Za-z0-9_-])"))
    if out.changes:
        out.mentions = await mentions(session, project, patterns)
        if own_run is None:
            await _tell_manager(session, project, out, f"repository {repo.name}")
    return out


def _path_pattern(path: str) -> re.Pattern[str]:
    return re.compile(rf"{re.escape(path)}(?![A-Za-z0-9._-])")


def _url_path(url: str) -> str:
    """owner/name of a clone address, in its HTTPS and its SSH form alike."""
    found = re.match(r"^(?:[a-z+]+://[^/]+/|[^@/:]+@[^:/]+:)(.+?)(?:\.git)?/?$", url.strip())
    return found[1] if found else ""


async def mentions(session: AsyncSession, project: Project, patterns: list[re.Pattern[str]]) -> list[str]:
    """What still names the old path or address: notes, the setup script, actions, dashboards, schedules
    and the agents' instructions and own notes."""
    if not patterns:
        return []

    def hit(*texts: str | None) -> bool:
        return any(p.search(t) for t in texts if t for p in patterns)

    found: list[str] = []
    if hit(project.setup_script):
        found.append("setup script")
    if hit(project.description):
        found.append("project description")
    for n in await session.scalars(select(Note).where(Note.project_id == project.id).order_by(Note.id)):
        if hit(n.title, n.content):
            found.append(f'note {n.id} "{n.title}"')
    agents = {a.id: a for a in await session.scalars(select(Agent).where(Agent.project_id == project.id).order_by(Agent.id))}
    for a in agents.values():
        if hit(a.instructions, a.description):
            found.append(f"instructions of {a.slug}")
    for n in await session.scalars(select(AgentNote).where(AgentNote.project_id == project.id).order_by(AgentNote.id)):
        if hit(n.text) and n.agent_id in agents:
            found.append(f"own note {n.id} of {agents[n.agent_id].slug}")
    for a in await session.scalars(select(Action).where(Action.project_id == project.id).order_by(Action.id)):
        if hit(a.command, a.description):
            found.append(f'action {a.id} "{a.name}"')
    for d in await session.scalars(select(Dashboard).where(Dashboard.project_id == project.id).order_by(Dashboard.id)):
        if hit(json.dumps(d.spec or {}), json.dumps(d.draft) if d.draft else None):
            found.append(f'dashboard {d.id} "{d.name}"')
    for s in await session.scalars(select(Schedule).where(Schedule.project_id == project.id).order_by(Schedule.id)):
        if hit(s.prompt):
            found.append(f'schedule {s.id} "{s.name}"')
    return found


LABELS = {"name": "Project name", "folder": "Folder", "repository": "Repository name (its folder)", "url": "Repository URL"}


async def _tell_manager(session: AsyncSession, project: Project, out: Renamed, what: str) -> None:
    """Read with the manager's next turn; none is spent on it."""
    manager = await session.scalar(select(Agent.id).where(Agent.project_id == project.id, Agent.is_manager.is_(True)).limit(1))
    if manager is None:
        return
    lines = [f"- {LABELS[k]}: {old} -> {new}" for k, old, new in out.changes]
    moved = f" {out.moved} folder(s) were renamed in place on the runner: work, branches and snapshots in them stay." if out.moved else ""
    kinds = {k for k, _, _ in out.changes}
    text = f"The {what} was renamed.{moved}\n" + "\n".join(lines)
    if kinds & {"folder", "repository", "url"}:
        if out.workspaces_moved:
            text += "\nThe agents' workspaces moved with it: their prompts show the new path, their next turns start a fresh session."
        if "url" in kinds:
            text += "\nThe clones keep their work; their origin follows the new address with each agent's next turn."
        found = "; ".join(out.mentions[:30]) if out.mentions else "nothing found"
        text += (
            "\nCheck notes, the setup script, actions, dashboards, schedules and instructions for the old path or address and update them. "
            f"Where PlainBoard found it: {found}."
        )
    session.add(InboxItem(agent_id=manager, text=text))
    await session.commit()


def to_out(out: Renamed) -> RenameOut:
    return RenameOut(changes=[RenameChange(what=w, old=o, new=n) for w, o, n in out.changes], moved=out.moved, mentions=out.mentions)


def summary(out: Renamed) -> str:
    """For the manager's tool result."""
    if not out.changes:
        return ""
    text = " " + "; ".join(f"{LABELS[k]}: {old} -> {new}" for k, old, new in out.changes) + "."
    if out.moved:
        text += f" {out.moved} folder(s) renamed in place."
    if out.workspaces_moved:
        text += " Your own workspace moved too: end this turn, the next one starts there."
    if out.mentions:
        text += f" Old path or address still named in: {'; '.join(out.mentions[:30])}."
    return text
