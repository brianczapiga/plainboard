"""Runs of actions (#213): a job in the runner, no model, no turn.

The run starts in the workspace of the agent that made the action (the manager's when that agent is
gone). Its end is noticed by the job watcher like any job's: then the actions chained to it start when
it succeeded, and the manager gets a note without a turn when it failed.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from plainboard_protocol import JobState
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Action, ActionRun, Agent, Job, JobStatus, Project
from ..services import actions as action_service
from ..services import agents as agent_service
from ..services import jobs as job_service
from ..services import permissions
from ..services import secrets as secret_service
from ..services.errors import ServiceError
from . import inbox

if TYPE_CHECKING:
    from .run_manager import RunManager

log = logging.getLogger(__name__)

MAX_CHAIN = 20  # runs in a row of one chain; cycles are refused when saved, this only bounds the unexpected
OUTPUT_CHARS = 1000


async def _agent(s: AsyncSession, action: Action) -> Agent:
    agent = await s.get(Agent, action.agent_id) if action.agent_id else None
    if agent is None or agent.project_id != action.project_id:
        agent = await agent_service.get_manager(s, action.project_id)
    return agent


async def start(s: AsyncSession, runs: RunManager, project: Project, action: Action, given: dict, started_by: str, after: ActionRun | None = None) -> ActionRun:
    """Start a run. Raises ServiceError for wrong values or a runner that cannot take it (the run is kept as failed)."""
    runs.require_runner()
    env = action_service.values(action, given)
    agent = await _agent(s, action)
    run = await action_service.add_run(s, action, env, started_by, after.id if after else None)
    try:
        await runs.start_job(s, project, agent, action.command, env=env, folder=action.repository, action_run_id=run.id)
    except ServiceError as exc:
        await action_service.end_run(s, run, JobStatus.FAILED, None, str(exc))
        await _tell_failed(s, action, run, str(exc))
        raise
    return run


async def ended(s: AsyncSession, runs: RunManager, job: Job, state: JobState | None) -> bool:
    """The end of a job that is an action's run: recorded here and not told to its agent. False: not one."""
    if not job.action_run_id:
        return False
    if state is None:
        await job_service.finish(s, job, JobStatus.LOST)
    else:
        await job_service.finish(s, job, JobStatus.SUCCEEDED if state.exit_code == 0 else JobStatus.FAILED, state.exit_code)
    run = await s.get(ActionRun, job.action_run_id)
    action = await s.get(Action, run.action_id) if run else None
    project = await s.get(Project, job.project_id)
    if run is None or action is None or project is None:
        return True  # deleted meanwhile
    redact = secret_service.redactor(secret_service.env(await permissions.secrets(s, project)))
    tail = redact(state.tail[-OUTPUT_CHARS:]) if state else "Lost: the runner restarted while it ran."
    await action_service.end_run(s, run, run.status, run.exit_code, tail)
    if run.status == JobStatus.SUCCEEDED:
        await _chain(s, runs, project, action, run)
    elif run.status in (JobStatus.FAILED, JobStatus.LOST):
        await _tell_failed(s, action, run, tail)
    return True


async def _chain(s: AsyncSession, runs: RunManager, project: Project, action: Action, run: ActionRun) -> None:
    depth, current = 1, run
    while current.after_run_id and depth < MAX_CHAIN:
        parent = await s.get(ActionRun, current.after_run_id)
        if parent is None:
            break
        current, depth = parent, depth + 1
    if depth >= MAX_CHAIN:
        await _tell_failed(s, action, run, f"Its chain stopped after {MAX_CHAIN} runs.")
        return
    for next_id in (await action_service.next_map(s, project.id)).get(action.id, []):
        following = await s.get(Action, next_id)
        if following is None:
            continue
        # The values of options with the same name go along; the others take their defaults.
        keys = {o["key"] for o in following.options or []}
        given = {k: v for k, v in (run.values or {}).items() if k in keys}
        try:
            await start(s, runs, project, following, given, run.started_by, after=run)
        except ServiceError as exc:
            log.info("Chained action %s did not start: %s", following.id, exc)


async def _tell_failed(s: AsyncSession, action: Action, run: ActionRun, detail: str) -> None:
    """A note for the manager's next turn; it starts none (#213)."""
    try:
        manager = await agent_service.get_manager(s, action.project_id)
    except ServiceError:
        return
    code = f" with exit code {run.exit_code}" if run.exit_code is not None else ""
    await inbox.push(s, manager.id, f'Action "{action.name}" (id {action.id}, run #{run.id}, started by {run.started_by or "?"}) failed{code}. Last output:\n{detail[-500:]}')


async def _job(s: AsyncSession, run: ActionRun) -> Job | None:
    return await s.scalar(select(Job).where(Job.action_run_id == run.id).order_by(Job.id.desc()).limit(1))


async def output(s: AsyncSession, runs: RunManager, project: Project, run: ActionRun) -> tuple[str, bool]:
    """What a run has written so far (its end, secrets taken out) and whether it still runs."""
    job = await _job(s, run)
    text = None
    if job is not None:
        await s.commit()  # nothing waits on the database while the runner answers
        try:
            text = await runs.runners.of(project.id).job_output(job.runner_id)
        except Exception as exc:  # noqa: BLE001 - an older or absent runner: what was kept is shown
            log.info("No live output of action run %s: %s", run.id, exc)
    if text is None:
        text = run.output
    else:
        text = secret_service.redactor(secret_service.env(await permissions.secrets(s, project)))(text)
    return text, run.status == JobStatus.RUNNING


async def stop(s: AsyncSession, runs: RunManager, run: ActionRun) -> bool:
    job = await _job(s, run)
    if job is None or job.status != JobStatus.RUNNING:
        return False
    return await runs.stop_job(s, job, settle=False)
