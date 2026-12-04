"""Actions (#213): the page that lists them, runs them and shows their runs live."""

from __future__ import annotations

from fastapi import APIRouter

from ..orchestration import actions as action_flow
from ..schemas import ActionOutput, ActionRunIn, ActionRunOut, ActionsOut
from ..services import actions as action_service
from ..services import projects as project_service
from .deps import Runs, Session, Who

router = APIRouter(prefix="/api/projects/{project_id}/actions", tags=["actions"])


@router.get("", response_model=ActionsOut)
async def list_actions(project_id: int, session: Session) -> ActionsOut:
    actions = await action_service.list_for_project(session, project_id)
    nexts = await action_service.next_map(session, project_id)
    runs = await action_service.recent_runs(session, project_id)
    return ActionsOut(actions=[action_service.out(a, nexts) for a in actions], runs=[ActionRunOut.model_validate(r) for r in runs])


@router.post("/{action_id}/run", response_model=ActionRunOut, status_code=201)
async def run_action(project_id: int, action_id: int, body: ActionRunIn, session: Session, runs: Runs, who: Who) -> ActionRunOut:
    project = await project_service.get(session, project_id)
    action = await action_service.get(session, project_id, action_id)
    run = await action_flow.start(session, runs, project, action, body.values, who.name or "?")
    return ActionRunOut.model_validate(run)


@router.delete("/{action_id}", status_code=204)
async def delete_action(project_id: int, action_id: int, session: Session) -> None:
    await action_service.remove(session, await action_service.get(session, project_id, action_id))


@router.get("/runs/{run_id}/output", response_model=ActionOutput)
async def run_output(project_id: int, run_id: int, session: Session, runs: Runs) -> ActionOutput:
    project = await project_service.get(session, project_id)
    run = await action_service.get_run(session, project_id, run_id)
    text, running = await action_flow.output(session, runs, project, run)
    return ActionOutput(text=text, running=running)


@router.post("/runs/{run_id}/stop", status_code=204)
async def stop_run(project_id: int, run_id: int, session: Session, runs: Runs) -> None:
    await action_flow.stop(session, runs, await action_service.get_run(session, project_id, run_id))
