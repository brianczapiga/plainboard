"""Read-only API for customer-facing pages, e.g. a roadmap on a website. Authenticated by a project key."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Header, Query, Response
from fastapi.responses import JSONResponse

from ..models import Project
from ..schemas import PublicBoard, PublicIdeas
from ..services import board as board_service
from ..services import api_keys as api_key_service
from ..services import ideas as idea_service
from .deps import Session

router = APIRouter(prefix="/api/public", tags=["public"])

# Callable from any website: the key only ever gives access to what customers may see anyway.
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Authorization", "Access-Control-Allow-Methods": "GET"}


LANG = Query(default=None, max_length=20, description="Customer language, e.g. de; missing texts come in the default language")


@router.options("/tasks")
@router.options("/ideas")
async def preflight() -> Response:
    return Response(status_code=204, headers={**CORS, "Access-Control-Max-Age": "86400"})


async def _project(session: Session, authorization: str | None, response: Response) -> Project | None:
    key = (authorization or "").removeprefix("Bearer ").strip()
    project = await api_key_service.project_for(session, key) if key else None
    if project is not None:
        response.headers.update({**CORS, "Cache-Control": "public, max-age=60"})
    return project


DENIED = {"detail": "Invalid API key"}


@router.get("/tasks", response_model=PublicBoard)
async def public_tasks(
    session: Session,
    response: Response,
    authorization: str | None = Header(default=None),
    lang: str | None = LANG,
    archived: Literal["exclude", "include", "only"] = Query(default="exclude", description="Archived tickets: exclude (default), include (after the board's, newest first) or only"),
):
    if (project := await _project(session, authorization, response)) is None:
        return JSONResponse(DENIED, status_code=401, headers=CORS)
    return await board_service.public_board(session, project, lang, archived)


@router.get("/ideas", response_model=PublicIdeas)
async def public_ideas(session: Session, response: Response, authorization: str | None = Header(default=None), lang: str | None = LANG):
    """Open ideas with a customer title, most votes first (#220)."""
    if (project := await _project(session, authorization, response)) is None:
        return JSONResponse(DENIED, status_code=401, headers=CORS)
    return await idea_service.public_ideas(session, project, lang)
