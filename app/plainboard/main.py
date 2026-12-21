from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .api import accounts, actions, auth, dashboards, browser, chat, docs, docs_api, docs_public, ideas, internal, issues, knowledge, mcp_consent, mcp_server, preview, projects, public, questions, repositories, runners, secrets, signals, support, system, tasks, todos, tokens, users, ws
from .api.deps import authorize
from .api.guard import Guard, browser_navigation
from .config import get_config
from .db import dispose_engine, init_engine, sessionmaker
from .migrate import upgrade
from .orchestration.run_manager import RunManager
from .orchestration.runner_client import RunnerClient
from .orchestration.job_watcher import JobWatcher
from .orchestration.dashboards import DashboardWatcher
from .orchestration.landing import LandingWatcher
from .orchestration.tidy import BranchTidy
from .orchestration.cleanup import CleanupWatcher
from .orchestration.docs_watcher import DocsWatcher
from .orchestration.limits_watcher import LimitsWatcher
from .orchestration.update_watcher import UpdateWatcher
from .orchestration.scheduler import Scheduler
from .orchestration.search_indexer import SearchIndexer
from .orchestration.limit_pause import LimitPauseWatcher
from .orchestration.issues import IssueWatcher
from .orchestration.signals import SignalWatcher
from .orchestration.standstill import StandstillWatcher
from .models import utcnow
from .security import init_security
from .services import mcp_oauth
from .services import preview as preview_service
from .services import version as version_service
from .services.errors import ServiceError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("plainboard")

# These URLs are opened directly by links or provider redirects, as well as by clients.
BROWSER_LINKS = {
    "/api/attachments/{attachment_id}",
    "/api/projects/{project_id}/work-report",
    "/api/projects/{project_id}/work-log",
    "/api/auth/oidc/start",
    "/api/auth/oidc/callback",
}
BROWSER_ERRORS = {403: "forbidden", 404: "not_found", 410: "gone"}

@asynccontextmanager
async def lifespan(app: FastAPI):
    config = get_config()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.uploads_dir.mkdir(parents=True, exist_ok=True)
    init_security(config.data_dir)
    await asyncio.to_thread(upgrade)
    init_engine(config.database_url)
    async with sessionmaker()() as session:
        await version_service.note_start(session, utcnow())
    runner = RunnerClient(config.runner_url)
    runs = RunManager(sessionmaker(), runner)
    scheduler = Scheduler(sessionmaker(), runs, config.scheduler_interval_seconds)
    job_watcher = JobWatcher(sessionmaker(), runs, config.job_watch_interval_seconds)
    landing = LandingWatcher(sessionmaker(), runs, config.landing_interval_seconds, config.landing_linger_seconds, config.landing_quick_seconds)
    runs.wake_landing = landing.wake
    app.state.runner, app.state.runs, app.state.scheduler, app.state.job_watcher = runner, runs, scheduler, job_watcher
    app.state.landing = landing
    tidy = app.state.tidy = BranchTidy(sessionmaker(), runs, config.tidy_interval_seconds)
    standstill = app.state.standstill = StandstillWatcher(sessionmaker(), runs, config.standstill_interval_seconds)
    signal_watcher = app.state.signals = SignalWatcher(sessionmaker(), runs, config.signal_interval_seconds)
    issue_watcher = app.state.issues = IssueWatcher(sessionmaker(), runs, config.issue_interval_seconds)
    runs.issue_transport = lambda: issue_watcher.transport
    limits_watcher = LimitsWatcher(runs, config.limits_interval_seconds)
    limit_pause = app.state.limit_pause = LimitPauseWatcher(sessionmaker(), runs, config.limit_pause_interval_seconds)
    updates = app.state.updates = UpdateWatcher(sessionmaker(), runner, config.update_interval_seconds)
    cleanup = app.state.cleanup = CleanupWatcher(sessionmaker(), runs, config.cleanup_interval_seconds)
    search_index = app.state.search = SearchIndexer(sessionmaker(), runs, config.search_interval_seconds)
    docs_watcher = app.state.docs_watcher = DocsWatcher(sessionmaker(), runs, config.docs_interval_seconds)
    dashboard_watcher = app.state.dashboards = DashboardWatcher(sessionmaker(), runs, config.dashboard_interval_seconds)
    app.state.preview_client = preview.new_client()
    await runs.start()
    scheduler.start()
    signal_watcher.start()
    issue_watcher.start()
    search_index.start()
    dashboard_watcher.start()
    cleanup.start()  # also the retention of files, support messages and doc questions
    if not config.runnerless:
        job_watcher.start()
        landing.start()
        tidy.start()
        standstill.start()
        limits_watcher.start()
        limit_pause.start()
        updates.start()
        docs_watcher.start()
    log.info("PlainBoard ready")
    try:
        async with app.state.mcp.run():
            yield
    finally:
        await dashboard_watcher.stop()
        await docs_watcher.stop()
        await search_index.stop()
        await cleanup.stop()
        await updates.stop()
        await limit_pause.stop()
        await limits_watcher.stop()
        await issue_watcher.stop()
        await signal_watcher.stop()
        await standstill.stop()
        await tidy.stop()
        await landing.stop()
        await job_watcher.stop()
        await scheduler.stop()
        await runs.stop()
        await runs.runners.aclose()
        await runner.aclose()
        await app.state.preview_client.aclose()
        await dispose_engine()


# Every route of these is checked against its rule in services/access.py before it runs.
API_MODULES = (auth, system, accounts, actions, dashboards, users, tokens, projects, public, docs_public, docs_api, repositories, runners, secrets, signals, support, issues, tasks, todos, chat, questions, ideas, docs, knowledge, internal)


def create_app() -> FastAPI:
    # No /docs, /redoc or /openapi.json: nothing uses them, and without a login they map the whole API for anyone.
    app = FastAPI(title="PlainBoard", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.preview_owners = preview_service.Owners()

    @app.middleware("http")
    async def preview_pages(request: Request, call_next):
        # First: a preview page's requests belong to the previewed server, whatever their path.
        if redirect := preview.redirect_from_preview_page(request):
            return redirect
        return await call_next(request)

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError) -> Response:
        route = getattr(request.scope.get("route"), "path", None)
        if route in BROWSER_LINKS and browser_navigation(request):
            destination = "/" if exc.status_code == 401 else "/?browser_error=" + BROWSER_ERRORS.get(exc.status_code, "unavailable")
            return RedirectResponse(destination, status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        return JSONResponse({"detail": str(exc)}, status_code=exc.status_code, headers=exc.headers)

    for module in API_MODULES:
        app.include_router(module.router, dependencies=[Depends(authorize)])
    app.include_router(dashboards.public, dependencies=[Depends(authorize)])  # the read-only link: its token
    app.include_router(runners.sockets)  # an external runner's tunnel: its token
    for module in (ws, browser, preview):  # sockets and the preview proxy check by themselves
        app.include_router(module.router)
    app.include_router(docs_public.pages)  # published doc sites as HTML: no login, they check by themselves

    # PlainBoard as an MCP server for a person's own AI client: a personal token, never the login cookie.
    app.state.mcp = mcp_server.Endpoint(app)
    app.add_route(mcp_server.PATH, app.state.mcp, methods=["GET", "POST", "DELETE"], include_in_schema=False)
    app.add_route(mcp_server.METADATA_PATH, mcp_server.oauth_metadata, methods=["GET"], include_in_schema=False)
    app.include_router(mcp_consent.router)
    _mount_spa(app, get_config().static_dir)
    app.add_middleware(docs_public.DocHost)  # a doc site's own domain: that site and nothing else
    app.add_middleware(Guard)  # outermost: before anything else sees the request
    return app


def _mount_spa(app: FastAPI, static_dir: Path) -> None:
    index = static_dir / "index.html"
    if not index.exists():
        log.warning("No frontend build found in %s", static_dir)
        return
    if (static_dir / "assets").exists():
        app.mount("/assets", StaticFiles(directory=static_dir / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str, request: Request) -> FileResponse:
        if path.startswith("api/"):
            raise ServiceError("Not found", 404)
        # Revalidate: an installed app must pick up a new build, and must notice when the server is gone.
        headers = {"Cache-Control": "no-cache"}
        if mcp_oauth.CONSENT_QUERY in request.query_params:  # the consent page, whichever file shows it
            headers.update({
                "Cache-Control": "no-store",
                "Content-Security-Policy": "frame-ancestors 'none'",
                "Referrer-Policy": "no-referrer",
            })
        candidate = (static_dir / path).resolve()
        if path and candidate.is_file() and static_dir.resolve() in candidate.parents:
            return FileResponse(candidate, headers=headers)
        return FileResponse(index, headers=headers)


app = create_app()
