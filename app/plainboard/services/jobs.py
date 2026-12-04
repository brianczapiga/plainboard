"""Background jobs: shell commands that run in the runner independently of an agent's turn."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import ActionRun, Assignment, Job, JobStatus, utcnow
from . import agents as agent_service
from .errors import NotFound
from .util import truncate

RECENT_JOBS = 10


async def add(
    session: AsyncSession, project_id: int, agent_id: int, runner_id: str, command: str, log_path: str, assignment_id: int | None = None, action_run_id: int | None = None
) -> Job:
    job = Job(project_id=project_id, agent_id=agent_id, runner_id=runner_id, command=command, log_path=log_path, assignment_id=assignment_id, action_run_id=action_run_id)
    session.add(job)
    await session.commit()
    await agent_service.publish_by_id(session, agent_id)
    return job


async def running(session: AsyncSession) -> list[Job]:
    return list((await session.scalars(select(Job).where(Job.status == JobStatus.RUNNING).order_by(Job.id))).all())


async def running_for_assignment(session: AsyncSession, assignment_id: int) -> list[Job]:
    """The jobs an assignment still waits for."""
    q = select(Job).where(Job.assignment_id == assignment_id, Job.status == JobStatus.RUNNING).order_by(Job.id)
    return list((await session.scalars(q)).all())


async def recent_for_agent(session: AsyncSession, agent_id: int) -> list[Job]:
    q = select(Job).where(Job.agent_id == agent_id, Job.action_run_id.is_(None)).order_by(Job.id.desc()).limit(RECENT_JOBS)  # actions' runs are not its own
    return list((await session.scalars(q)).all())


async def get_for_agent(session: AsyncSession, agent_id: int, job_id: int) -> Job:
    job = await session.get(Job, job_id)
    if job is None or job.agent_id != agent_id:
        raise NotFound(f"You have no job #{job_id}")
    return job


async def running_for_project(session: AsyncSession, project_id: int) -> list[Job]:
    q = select(Job).where(Job.project_id == project_id, Job.status == JobStatus.RUNNING).order_by(Job.id)
    return list((await session.scalars(q)).all())


async def get_for_project(session: AsyncSession, project_id: int, job_id: int) -> Job:
    job = await session.get(Job, job_id)
    if job is None or job.project_id != project_id:
        raise NotFound(f"No job #{job_id} in this project")
    return job


async def finish(session: AsyncSession, job: Job, status: JobStatus, exit_code: int | None = None) -> None:
    job.status, job.exit_code, job.finished_at = status, exit_code, utcnow()
    if job.action_run_id:  # however it ended (stopped, a pause, the watcher): its action's run ends with it
        run = await session.get(ActionRun, job.action_run_id)
        if run is not None and run.status == JobStatus.RUNNING:
            run.status, run.exit_code, run.finished_at = status, exit_code, job.finished_at
    await session.commit()
    if job.action_run_id:
        bus.publish(job.project_id, "actions.changed")
    await agent_service.publish_by_id(session, job.agent_id)
    if job.assignment_id:  # its ticket's card no longer waits for it, even before the next turn starts
        from . import board as board_service

        await board_service.publish_task_id(session, await session.scalar(select(Assignment.task_id).where(Assignment.id == job.assignment_id)))


def label(job: Job) -> str:
    return f"Job #{job.id} ({truncate(job.command, 200)})"
