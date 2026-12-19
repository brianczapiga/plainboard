"""Support agents (#253, services/support.py, orchestration/support.py).

From outside, with a support agent's key (``Authorization: Bearer pbsa_...``), asynchronous:
- ``POST /api/v1/support/requests`` ``{question, conversation?, wait?}``: 202 with the request (``SupportRequestOut``);
  ``wait`` (0-60 s) holds the answer back that long at most. The same ``conversation`` goes on in the same session.
- ``POST /api/v1/support/messages`` ``{conversation, messages: [{id, author, at, text}], answer?, wait?}`` (#256): a
  chat's messages, up to 100 at once. ``answer: false`` only reads them along (no turn); otherwise those close together
  make one turn (``request``, whose ``reply_to`` names the message answered). 202 ``SupportMessagesOut``.
- ``GET /api/v1/support/requests/{id}?wait=``: where it stands (long polling up to ``wait`` seconds).
- ``POST /api/v1/support/requests/{id}/cancel``.
401 without a valid key, 403 switched off, 429 over its limits (Retry-After).

For people of the project (members; services/access.py): the agents, their permissions, limits, webhook and key.
"""

from __future__ import annotations

from fastapi import APIRouter, Header, Query
from fastapi.responses import JSONResponse

from ..schemas import (
    SupportAgentCreate,
    SupportAgentOut,
    SupportAgentUpdate,
    SupportKeyOut,
    SupportMessagesIn,
    SupportMessagesOut,
    SupportRequestIn,
    SupportRequestOut,
    SupportRequestRow,
)
from ..services import projects as project_service
from ..services import support as support_service
from .deps import Runs, Session

router = APIRouter(prefix="/api", tags=["support"])


# --- from outside -------------------------------------------------------------------------------------------------


def _answer(request, status: int = 200) -> JSONResponse:
    return JSONResponse(support_service.out(request).model_dump(mode="json"), status_code=status, headers={"Cache-Control": "no-store"})


@router.post("/v1/support/requests", response_model=SupportRequestOut, status_code=202)
async def ask(body: SupportRequestIn, session: Session, runs: Runs, authorization: str | None = Header(default=None)) -> JSONResponse:
    agent = await support_service.caller(session, authorization)
    request = await runs.support.ask(session, agent, body.question, body.conversation)
    if body.wait:
        request = await runs.support.wait(session, request, body.wait)
    return _answer(request, 202)


@router.post("/v1/support/messages", response_model=SupportMessagesOut, status_code=202)
async def messages(body: SupportMessagesIn, session: Session, runs: Runs, authorization: str | None = Header(default=None)) -> JSONResponse:
    agent = await support_service.caller(session, authorization)
    stored, request, limited = await runs.support.messages(session, agent, body.conversation.strip(), body.messages, answer=body.answer)
    if request is not None and body.wait:
        request = await runs.support.wait(session, request, body.wait)
    out = SupportMessagesOut(
        stored=len(stored), request=support_service.out(request) if request is not None else None, limited=str(limited) if limited else "",
        retry_after=int((limited.headers or {}).get("Retry-After", 0)) if limited else 0,
    )  # fmt: skip
    return JSONResponse(out.model_dump(mode="json"), status_code=202, headers={"Cache-Control": "no-store"})


@router.get("/v1/support/requests/{request_id}", response_model=SupportRequestOut)
async def status(request_id: str, session: Session, runs: Runs, wait: int = Query(default=0, ge=0, le=60), authorization: str | None = Header(default=None)) -> JSONResponse:
    agent = await support_service.caller(session, authorization)
    request = await support_service.request(session, agent, request_id)
    return _answer(await runs.support.wait(session, request, wait))


@router.post("/v1/support/requests/{request_id}/cancel", response_model=SupportRequestOut)
async def cancel(request_id: str, session: Session, runs: Runs, authorization: str | None = Header(default=None)) -> JSONResponse:
    agent = await support_service.caller(session, authorization)
    request = await support_service.request(session, agent, request_id)
    return _answer(await runs.support.cancel(session, request))


# --- for people of the project ------------------------------------------------------------------------------------


@router.get("/projects/{project_id}/support-agents", response_model=list[SupportAgentOut])
async def list_agents(project_id: int, session: Session) -> list[SupportAgentOut]:
    return [SupportAgentOut.model_validate(a) for a in await support_service.list_for_project(session, project_id)]


@router.post("/projects/{project_id}/support-agents", response_model=SupportAgentOut, status_code=201)
async def create_agent(project_id: int, body: SupportAgentCreate, session: Session) -> SupportAgentOut:
    project = await project_service.get(session, project_id)
    agent, key = await support_service.create(session, project.id, body)
    return SupportAgentOut.model_validate(agent).model_copy(update={"key": key})


@router.get("/projects/{project_id}/support-agents/{agent_id}", response_model=SupportAgentOut)
async def get_agent(project_id: int, agent_id: int, session: Session) -> SupportAgentOut:
    return SupportAgentOut.model_validate(await support_service.get(session, project_id, agent_id))


@router.patch("/projects/{project_id}/support-agents/{agent_id}", response_model=SupportAgentOut)
async def update_agent(project_id: int, agent_id: int, body: SupportAgentUpdate, session: Session) -> SupportAgentOut:
    agent = await support_service.get(session, project_id, agent_id)
    return SupportAgentOut.model_validate(await support_service.update(session, agent, body))


@router.delete("/projects/{project_id}/support-agents/{agent_id}", status_code=204)
async def delete_agent(project_id: int, agent_id: int, session: Session) -> None:
    await support_service.delete(session, await support_service.get(session, project_id, agent_id))


@router.post("/projects/{project_id}/support-agents/{agent_id}/key", response_model=SupportKeyOut)
async def new_key(project_id: int, agent_id: int, session: Session) -> SupportKeyOut:
    agent = await support_service.get(session, project_id, agent_id)
    return SupportKeyOut(key=await support_service.new_key(session, agent))


@router.delete("/projects/{project_id}/support-agents/{agent_id}/key", status_code=204)
async def revoke_key(project_id: int, agent_id: int, session: Session) -> None:
    await support_service.revoke_key(session, await support_service.get(session, project_id, agent_id))


@router.get("/projects/{project_id}/support-agents/{agent_id}/requests", response_model=list[SupportRequestRow])
async def list_requests(project_id: int, agent_id: int, session: Session, runs: Runs, limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0)) -> list[SupportRequestRow]:
    agent = await support_service.get(session, project_id, agent_id)
    return [support_service.row_out(await runs.support.current(session, r)) for r in await support_service.requests(session, agent, limit, offset)]
