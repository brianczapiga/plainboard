"""Actions (#213): saved scripts that people start with one click, without a model.

A run is a job in the runner (``orchestration/actions.py`` starts it and handles its end). Options are
set before a run and reach the script as environment variables, never inside the command, so a value
cannot inject shell code. An action can start others when it succeeded (a chain, never a cycle).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import Action, ActionNext, ActionRun, JobStatus, Repository, utcnow
from ..schemas import ActionOption, ActionOut
from .errors import NotFound, ServiceError

RECENT_RUNS = 50
MAX_CHANGES = 30
MAX_VALUE = 10_000
# What an option may not set: the shell's own variables and PlainBoard's.
RESERVED = {"PATH", "HOME", "USER", "SHELL", "PWD", "OLDPWD", "IFS", "ENV", "BASH_ENV", "CDPATH", "PS4", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "LANG", "TERM", "TMPDIR"}
RESERVED_PREFIXES = ("PLAINBOARD_", "LD_", "BASH_", "GIT_", "SSH_")


def publish(project_id: int) -> None:
    bus.publish(project_id, "actions.changed")


async def list_for_project(session: AsyncSession, project_id: int) -> list[Action]:
    return list((await session.scalars(select(Action).where(Action.project_id == project_id).order_by(Action.name, Action.id))).all())


async def next_map(session: AsyncSession, project_id: int) -> dict[int, list[int]]:
    """Action id -> the actions its success starts."""
    q = select(ActionNext.action_id, ActionNext.next_id).join(Action, Action.id == ActionNext.action_id).where(Action.project_id == project_id)
    found: dict[int, list[int]] = {}
    for action_id, next_id in (await session.execute(q)).all():
        found.setdefault(action_id, []).append(next_id)
    return {k: sorted(v) for k, v in found.items()}


def out(action: Action, nexts: dict[int, list[int]]) -> ActionOut:
    return ActionOut.model_validate(action).model_copy(update={"next_ids": nexts.get(action.id, [])})


async def get(session: AsyncSession, project_id: int, action_id: int) -> Action:
    action = await session.get(Action, action_id)
    if action is None or action.project_id != project_id:
        raise NotFound(f"No action {action_id} in this project")
    return action


def _options(options: list[ActionOption]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    for option in options:
        if option.key in RESERVED or option.key.startswith(RESERVED_PREFIXES):
            raise ServiceError(f"Option {option.key}: that environment variable is reserved, choose another name")
        if option.key in seen:
            raise ServiceError(f"Option {option.key} is there twice")
        seen.add(option.key)
        if option.type == "choice" and not option.choices:
            raise ServiceError(f"Option {option.key}: a choice needs its choices")
        if option.type == "choice" and option.default and option.default not in option.choices:
            raise ServiceError(f"Option {option.key}: the default is not one of the choices")
        if option.type == "switch" and option.default not in ("", "true", "false"):
            raise ServiceError(f"Option {option.key}: a switch's default is true or false")
    return [o.model_dump() for o in options]


async def _check_repository(session: AsyncSession, project_id: int, name: str) -> str:
    name = name.strip().strip("/")
    if not name:
        return ""
    if await session.scalar(select(Repository.id).where(Repository.project_id == project_id, Repository.name == name)) is None:
        names = ", ".join(r for r in (await session.scalars(select(Repository.name).where(Repository.project_id == project_id))).all())
        raise ServiceError(f"No repository '{name}' in this project" + (f". There are: {names}" if names else ""))
    return name


async def _check_next(session: AsyncSession, project_id: int, action_id: int | None, next_ids: list[int]) -> list[int]:
    ids = sorted(set(next_ids))
    for next_id in ids:
        await get(session, project_id, next_id)
    if action_id is None:
        return ids  # a new action: nothing leads to it yet, so no cycle
    graph = await next_map(session, project_id)
    graph[action_id] = ids
    stack, seen = list(ids), set()
    while stack:
        current = stack.pop()
        if current == action_id:
            raise ServiceError("That chain would be a cycle: the action would start itself again")
        if current not in seen:
            seen.add(current)
            stack += graph.get(current, [])
    return ids


async def _set_next(session: AsyncSession, action_id: int, ids: list[int]) -> None:
    await session.execute(delete(ActionNext).where(ActionNext.action_id == action_id))
    session.add_all(ActionNext(action_id=action_id, next_id=i) for i in ids)


def _note(action: Action, by: str, what: str, **extra: Any) -> None:
    entry = {"at": utcnow().isoformat() + "Z", "by": by, "what": what, **extra}
    action.changes = ([*(action.changes or []), entry])[-MAX_CHANGES:]


async def create(
    session: AsyncSession,
    project_id: int,
    *,
    name: str,
    command: str,
    description: str = "",
    repository: str = "",
    options: list[ActionOption] | None = None,
    next_ids: list[int] | None = None,
    agent_id: int | None = None,
    by: str = "",
) -> Action:
    if not name.strip() or not command.strip():
        raise ServiceError("An action needs a name and a command")
    action = Action(
        project_id=project_id,
        agent_id=agent_id,
        created_by_agent_id=agent_id,
        name=name.strip()[:200],
        description=description.strip(),
        command=command,
        repository=await _check_repository(session, project_id, repository),
        options=_options(options or []),
        changes=[],
    )
    ids = await _check_next(session, project_id, None, next_ids or [])
    _note(action, by, "created")
    session.add(action)
    await session.flush()
    await _set_next(session, action.id, ids)
    await session.commit()
    publish(project_id)
    return action


async def update(session: AsyncSession, action: Action, fields: dict[str, Any], by: str = "") -> Action:
    """``fields``: name, description, command, repository, options (ActionOption), next_ids."""
    changed: list[str] = []
    if "next_ids" in fields and fields["next_ids"] is not None:
        ids = await _check_next(session, action.project_id, action.id, fields["next_ids"])
        if ids != (await next_map(session, action.project_id)).get(action.id, []):
            await _set_next(session, action.id, ids)
            changed.append("chain")
    if "repository" in fields and fields["repository"] is not None:
        fields["repository"] = await _check_repository(session, action.project_id, fields["repository"])
    if "options" in fields and fields["options"] is not None:
        fields["options"] = _options(fields["options"])
    before = action.command
    for key in ("name", "description", "repository", "options"):
        value = fields.get(key)
        if value is not None and value != getattr(action, key):
            if key == "name" and not str(value).strip():
                raise ServiceError("An action needs a name")
            setattr(action, key, value.strip() if isinstance(value, str) else value)
            changed.append(key)
    command = fields.get("command")
    if command is not None and command != before:
        if not command.strip():
            raise ServiceError("An action needs a command")
        action.command = command
        _note(action, by, "command", before=before)  # visible in its history: what ran until now
    if changed:
        _note(action, by, "changed", fields=changed)
    action.updated_at = utcnow()
    await session.commit()
    publish(action.project_id)
    return action


async def remove(session: AsyncSession, action: Action) -> None:
    project_id = action.project_id
    await session.delete(action)
    await session.commit()
    publish(project_id)


def values(action: Action, given: dict[str, Any]) -> dict[str, str]:
    """The environment of a run: each option's value, checked, else its default."""
    options = {o["key"]: o for o in action.options or []}
    unknown = sorted(set(given) - set(options))
    if unknown:
        raise ServiceError(f"{action.name} has no option {', '.join(unknown)}" + (f". Its options: {', '.join(options)}" if options else ""))
    env: dict[str, str] = {}
    for key, option in options.items():
        value = given.get(key, option.get("default", ""))
        if option.get("type") == "switch":
            value = "true" if value in (True, "true", "1", "yes", "on") else "false"
        else:
            value = "" if value is None else str(value)
            if option.get("type") == "choice" and value not in option.get("choices", []):
                raise ServiceError(f"{option.get('label') or key}: choose one of {', '.join(option.get('choices', []))}")
            if len(value) > MAX_VALUE or "\x00" in value:
                raise ServiceError(f"{option.get('label') or key}: the value is too long or has a null character")
        env[key] = value
    return env


async def add_run(session: AsyncSession, action: Action, env: dict[str, str], started_by: str, after_run_id: int | None = None) -> ActionRun:
    run = ActionRun(project_id=action.project_id, action_id=action.id, values=env, started_by=started_by[:200], after_run_id=after_run_id, output="")
    session.add(run)
    await session.commit()
    publish(action.project_id)
    return run


async def end_run(session: AsyncSession, run: ActionRun, status: str, exit_code: int | None, output: str) -> None:
    if run.status == JobStatus.RUNNING or run.finished_at is None:
        run.status, run.exit_code, run.finished_at = status, exit_code, run.finished_at or utcnow()
    run.output = output
    await session.commit()
    publish(run.project_id)


async def recent_runs(session: AsyncSession, project_id: int, limit: int = RECENT_RUNS) -> list[ActionRun]:
    q = select(ActionRun).where(ActionRun.project_id == project_id).order_by(ActionRun.id.desc()).limit(limit)
    return list((await session.scalars(q)).all())


async def get_run(session: AsyncSession, project_id: int, run_id: int) -> ActionRun:
    run = await session.get(ActionRun, run_id)
    if run is None or run.project_id != project_id:
        raise NotFound(f"No action run {run_id} in this project")
    return run
