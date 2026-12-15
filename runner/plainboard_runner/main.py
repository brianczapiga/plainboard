"""Runner HTTP service (internal network only).

POST /runs streams NDJSON events for one agent turn. The app is the only client.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import Response, StreamingResponse
from plainboard_protocol import ACCOUNT_KEY_PATTERN, DEFAULT_ACCOUNT, BranchRef, CandidatesSpec, CheckResult, CleanupCandidate, CleanupResult, CleanupSpec, CommitRef, CompletionResult, CompletionSpec, Credentials, DeleteSpec, ErrorEvent, FolderMoves, NoticesReadEvent, GitLogResult, GitLogSpec, GitPresentResult, GitPresentSpec, GitTagsResult, GitTagsSpec, PromotePlan, PromotePushSpec, PromoteResult, PromoteSpec, JobPort, JobTiming, JobSpec, JobState, LeftoverResult, LeftoverSpec, LimitsEvent, MachineUsage, ProjectFiles, ProviderAccount, ProviderInfo, SignInAck, SignInFiles, SignInRefresh, files_digest, PullRequestCheck, PullRequestRef, PullRequestState, RepoSpec, RerunRef, RunSpec, SkillFetch, TidyResult, TidySpec, TrainCheckSpec, TrainLandSpec, TrainResult, TrainSpec, TrimSpec, UnpushedSpec, UnpushedWork, UpstreamRef, UpstreamState
from pydantic import BaseModel, Field

from . import cleanup
from . import codex_cli, gemini_cli
from . import config
from . import connect
from . import errors
from . import github
from .browser import browsers
from . import jobs
from . import leftovers
from . import notices
from . import ports
from . import promote
from . import selfupdate
from . import signins
from . import skills
from . import snapshots
from . import trains
from . import translate
from . import usage
from .providers import get_provider, list_providers
from .runlog import Gone, RunLog
from .signins import SIGN_INS
from .tool_bridge import ToolBridge
from .workspace import WorkspaceError, config_args, git_env, move_folders, prepare_workspace, project_folder, remove_folder, run_cmd

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("plainboard.runner")

_background: set[asyncio.Task[None]] = set()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    signins.remove(signins.ROOT)  # private sign-in folders a former process left (killed mid-run): nothing uses them now
    _background.add(asyncio.create_task(usage.keep_measured()))
    _background.add(asyncio.create_task(usage.keep_sampling()))
    _background.add(asyncio.create_task(codex_cli.keep_current()))  # a newer Codex CLI, for new models
    _background.add(asyncio.create_task(gemini_cli.keep_current()))  # and Gemini CLI
    # An external runner connects out to PlainBoard (connect.py); the built-in one is called by the app.
    tasks = [asyncio.create_task(connect.serve(), name="connect"), asyncio.create_task(_tend_logs(), name="run-logs")] if connect.enabled() else []
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await browsers.close_all()


app = FastAPI(title="PlainBoard Runner", lifespan=lifespan)
app.include_router(translate.router)  # for the harness of a turn on a model server that speaks Chat Completions
_active: dict[str, asyncio.Task[None]] = {}


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.websocket("/browser/{key}")
async def browser(websocket: WebSocket, key: str) -> None:
    """A browser in this container, shown in PlainBoard (see browser.py). One per key."""
    await browsers.serve(websocket, key)


@app.get("/usage", response_model=MachineUsage)
async def machine_usage() -> MachineUsage:
    """Disk and memory of this machine; the folder sizes as last measured (see usage.py)."""
    return await usage.current()


@app.post("/usage/measure", response_model=MachineUsage)
async def measure_usage_now() -> MachineUsage:
    """Measure the folders again now, in the background."""
    usage.measure_soon(force=True)
    return await usage.current()


_cleaning = asyncio.Lock()


@app.post("/cleanup", response_model=CleanupResult)
async def clean_up(body: CleanupSpec) -> CleanupResult:
    """Free room with what can be made again (see cleanup.py); one cleanup at a time."""
    if _cleaning.locked():
        return CleanupResult(skipped=["a cleanup runs already"])
    async with _cleaning:
        result = await asyncio.to_thread(cleanup.run, body)
    if result.freed:
        usage.measure_soon(force=True)  # the sizes shown are out of date now
    return result


@app.post("/cleanup/candidates", response_model=list[CleanupCandidate])
async def cleanup_candidates(body: CandidatesSpec) -> list[CleanupCandidate]:
    """What the manager may delete, with sizes and how safe that is (see cleanup.py)."""
    return await asyncio.to_thread(cleanup.candidates, body)


@app.post("/workspaces/unpushed", response_model=list[UnpushedWork])
async def workspaces_unpushed(body: UnpushedSpec) -> list[UnpushedWork]:
    """Work in these folders' clones that is on no remote: asked before a project moves to another runner."""
    return await asyncio.to_thread(cleanup.unpushed_work, body)


@app.post("/cleanup/trim", response_model=CleanupResult)
async def cleanup_trim(body: TrimSpec) -> CleanupResult:
    """Shrink the big shared tool caches, oldest files first (see cleanup.py)."""
    if _cleaning.locked():
        return CleanupResult(skipped=["a cleanup runs already"])
    async with _cleaning:
        result = await asyncio.to_thread(cleanup.trim, body)
    if result.freed:
        usage.measure_soon(force=True)
    return result


@app.post("/cleanup/delete", response_model=CleanupResult)
async def cleanup_delete(body: DeleteSpec) -> CleanupResult:
    """Delete candidates the manager chose; each is looked at again first."""
    async with _cleaning:
        result = await asyncio.to_thread(cleanup.delete, body)
    if result.freed:
        usage.measure_soon(force=True)
    return result


@app.get("/providers", response_model=list[ProviderInfo])
async def providers() -> list[ProviderInfo]:
    return list(await asyncio.gather(*(p.catalog() for p in list_providers())))


def _signin_provider(name: str):
    try:
        return get_provider(name)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


AccountKey = Query(DEFAULT_ACCOUNT, pattern=ACCOUNT_KEY_PATTERN)


@app.get("/providers/{name}/account", response_model=ProviderAccount)
async def provider_account(name: str, key: str = AccountKey, own: bool = False) -> ProviderAccount:
    """``own``: a person's own sign-in, made in a private folder (signins.py); a finished one waits in ``/signins``."""
    try:
        account = await _signin_provider(name).account(key, own=own)
    except Exception as exc:
        raise HTTPException(502, str(exc)[:1000]) from exc
    if account is None:
        raise HTTPException(404, f"{name} has no sign-in")
    return account


@app.post("/providers/{name}/login", response_model=ProviderAccount)
async def provider_login(name: str, key: str = AccountKey, own: bool = False) -> ProviderAccount:
    try:
        return await _signin_provider(name).login(key, own=own)
    except NotImplementedError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)[:1000]) from exc


class LoginCode(BaseModel):
    code: str = Field(min_length=1, max_length=2000)


@app.post("/providers/{name}/login/code", response_model=ProviderAccount)
async def provider_login_code(name: str, body: LoginCode, key: str = AccountKey) -> ProviderAccount:
    try:
        return await _signin_provider(name).login_code(key, body.code)
    except NotImplementedError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)[:1000]) from exc


@app.post("/providers/{name}/logout", response_model=ProviderAccount)
async def provider_logout(name: str, key: str = AccountKey, own: bool = False) -> ProviderAccount:
    try:
        return await _signin_provider(name).logout(key, own=own)
    except NotImplementedError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)[:1000]) from exc


@app.post("/providers/{name}/takeover", response_model=SignInFiles)
async def provider_take_over(name: str, key: str = AccountKey) -> SignInFiles:
    """The installation's sign-in of account ``key`` from this runner's home, for the app to keep from now on
    (signins.py): copied, never moved; nothing here uses the home's copy again. 409 while it is in use."""
    try:
        files = await _signin_provider(name).take_over(key)
    except NotImplementedError as exc:
        raise HTTPException(404, str(exc)) from exc
    except signins.Busy as exc:
        raise HTTPException(409, str(exc)) from exc
    return SignInFiles(provider=name, account=key, files=files, digest=files_digest(files))


@app.post("/signins/refresh", status_code=204)
async def sign_in_refresh(body: SignInRefresh) -> None:
    """Refresh a kept sign-in ahead of time if it is due soon; what changed waits in ``/signins``."""
    try:
        await _signin_provider(body.provider).refresh_sign_in(body.credentials)
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300]) from exc


@app.post("/signins/update", status_code=204)
async def sign_ins_update(body: list[SignInFiles]) -> None:
    """Sign-ins another runner refreshed, into the folders of the accounts in use here."""
    await SIGN_INS.update(body)


@app.get("/signins", response_model=list[SignInFiles])
async def sign_ins() -> list[SignInFiles]:
    """People's own sign-ins that are new or were refreshed here, for the app to keep (signins.py)."""
    return SIGN_INS.waiting()


@app.post("/signins/ack", status_code=204)
async def sign_ins_ack(body: list[SignInAck]) -> None:
    SIGN_INS.ack(body)


async def _execute(spec: RunSpec, queue: asyncio.Queue[str | None]) -> None:
    bridge: ToolBridge | None = None
    spec = spec.model_copy(update={"env": {**spec.env, "PLAINBOARD_RUN": spec.run_id}})  # what it leaves running is found by it (leftovers.py)
    try:
        provider = get_provider(spec.provider)
        workspace, problems = await prepare_workspace(spec.workspace, spec.credentials)
        bridge = ToolBridge(spec.bridge, workspace)
        await _snapshot(spec, workspace)
        if (folder := provider.skills_folder(spec, workspace)) is not None:
            problems += await skills.sync(folder, spec.skills, bridge.skill_archive)
        if problems:  # tell the agent instead of failing the whole run
            notice = "\n".join(f"- {p}" for p in problems)
            spec = spec.model_copy(update={"prompt": f"[Workspace notice]\n{notice}\n\n{spec.prompt}"})
        async for event in provider.run(spec, bridge):
            await queue.put(event.model_dump_json())
            if keys := notices.read(spec.run_id):  # what the agent got after the step this event ended
                await queue.put(NoticesReadEvent(keys=keys).model_dump_json())
        if keys := notices.read(spec.run_id):
            await queue.put(NoticesReadEvent(keys=keys).model_dump_json())
    except asyncio.CancelledError:
        await queue.put(ErrorEvent(message="Run cancelled", cancelled=True).model_dump_json())
        raise
    except BaseException as exc:  # whatever it is: the app is told, a stream never just ends
        errors.record(f"Run {spec.run_id}", exc)
        await queue.put(ErrorEvent(message=errors.describe(exc)[:4000]).model_dump_json())
        if not isinstance(exc, Exception):
            raise
    finally:
        if bridge:
            await bridge.aclose()
            await _snapshot(spec, bridge.workspace)
        await queue.put(None)


SNAPSHOT_SECONDS = 120


async def _snapshot(spec: RunSpec, workspace: Path) -> None:
    """Keep the workspace's uncommitted work (snapshots.py); never in a folder also used by others, nor for a turn that only reads."""
    if spec.workspace.shared or spec.toolset == "read":
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(snapshots.snapshot_workspace, workspace), SNAPSHOT_SECONDS)
    except Exception as exc:
        errors.record(f"Snapshot of {workspace}", exc)


@app.post("/runs")
async def start_run(spec: RunSpec) -> StreamingResponse:
    if spec.run_id in _active:
        raise HTTPException(409, "Run already active")
    if connect.enabled():  # an external runner: tool calls go straight to PlainBoard's address
        spec.bridge.base_url = connect.APP_URL
    if connect.enabled():
        return _start_kept(spec)
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    task = asyncio.create_task(_execute(spec, queue))
    _active[spec.run_id] = task

    async def stream() -> AsyncIterator[str]:
        try:
            while (line := await queue.get()) is not None:
                yield line + "\n"
        except Exception as exc:  # the stream itself broke: still end it with the error
            errors.record(f"Stream of run {spec.run_id}", exc)
            yield ErrorEvent(message=errors.describe(exc)[:4000]).model_dump_json() + "\n"
        finally:
            _active.pop(spec.run_id, None)
            notices.discard(spec.run_id)
            if not task.done():  # client went away -> stop the agent
                task.cancel()

    return StreamingResponse(stream(), media_type="application/x-ndjson")


_logs: dict[str, RunLog] = {}  # an external runner's turns, kept through a broken line (runlog.py)


def _start_kept(spec: RunSpec) -> StreamingResponse:
    """An external runner: the turn does not end with its stream, which the app resumes after a broken line."""
    kept = _logs[spec.run_id] = RunLog()
    task = asyncio.create_task(_execute(spec, kept))  # type: ignore[arg-type]  # RunLog has the queue's put
    _active[spec.run_id] = task

    def ended(_task: asyncio.Task) -> None:
        if _active.get(spec.run_id) is task:
            del _active[spec.run_id]
        notices.discard(spec.run_id)

    task.add_done_callback(ended)
    return StreamingResponse(_lines(kept, 0), media_type="application/x-ndjson")


async def _lines(kept: RunLog, after: int) -> AsyncIterator[str]:
    try:
        async for line in kept.follow(after):
            yield line + "\n"
    except Gone:
        return  # the app reads too slowly for the buffer: its next resume is told 410


@app.get("/runs/{run_id}/events")
async def run_events(run_id: str, after: int = 0) -> StreamingResponse:
    """The rest of a turn's stream, from line ``after`` on (the lines the app has read): 404 if this
    runner does not know the turn (it was started anew), 410 if what was missed is no longer held."""
    kept = _logs.get(run_id)
    if kept is None:
        raise HTTPException(404, "No such turn here")
    if not kept.holds(after):
        raise HTTPException(410, "The missed part of the stream is no longer held")
    return StreamingResponse(_lines(kept, after), media_type="application/x-ndjson")


async def _tend_logs() -> None:
    """Cancel turns nobody followed for long (the app is not coming back for them), drop finished ones."""
    while True:
        await asyncio.sleep(30)
        now = time.monotonic()
        for run_id, kept in list(_logs.items()):
            if kept.orphaned(now) and (task := _active.get(run_id)) is not None:
                log.warning("Run %s: nobody followed it for %.0f s, it is cancelled", run_id, now - kept.since)
                task.cancel()
            elif kept.expired(now):
                del _logs[run_id]


_UPLOAD_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def _upload(name: str):
    if not _UPLOAD_NAME.fullmatch(name) or ".." in name:
        raise HTTPException(400, "Not an attachment's name")
    return config.UPLOADS_DIR / name


@app.post("/uploads/missing")
async def missing_uploads(names: list[str]) -> list[str]:
    """Which of the project's attachments an external runner lacks (the app sends them; they stay on its uploads volume)."""
    return [name for name in names if _UPLOAD_NAME.fullmatch(name) and ".." not in name and not _upload(name).is_file()]


@app.post("/uploads/delete")
async def delete_uploads(names: list[str]) -> int:
    """Attachment files whose retention ended in the app: this runner's copies go too. How many were here."""
    gone = 0
    for name in names:
        if _UPLOAD_NAME.fullmatch(name) and ".." not in name and (path := _upload(name)).is_file():
            try:
                path.unlink()
                gone += 1
            except OSError:
                pass  # read-only: the app's own volume, where the app deleted it
    return gone


@app.put("/uploads/{name}")
async def put_upload(name: str, request: Request) -> dict[str, bool]:
    path = _upload(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f".{name}.part")
    part.write_bytes(await request.body())
    part.replace(path)
    return {"ok": True}


@app.post("/update")
async def stage_update(request: Request) -> dict[str, bool]:
    """An external runner's self-update (selfupdate.py): the app's code, checked and unpacked; started with /update/restart.
    409: this runner can't take it (a new image is needed); 400: it did not arrive whole."""
    data = await request.body()
    try:
        await asyncio.to_thread(selfupdate.stage, data, request.headers.get("x-plainboard-sha256", ""), request.headers.get("x-plainboard-commit", ""))
    except selfupdate.Refused as exc:
        raise HTTPException(409, str(exc)) from exc
    except selfupdate.Broken as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"staged": True}


class UpdateRestart(BaseModel):
    commit: str


@app.post("/update/restart")
async def restart_for_update(body: UpdateRestart) -> dict[str, bool]:
    try:
        selfupdate.restart(body.commit)
    except selfupdate.Broken as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"restarting": True}


@app.get("/runs")
async def active_runs() -> list[str]:
    """The turns running here: one the app still waits for but that is not listed was lost."""
    return [run_id for run_id, task in _active.items() if not task.done()]


@app.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict[str, bool]:
    task = _active.get(run_id)
    if task and not task.done():
        task.cancel()
        return {"cancelled": True}
    return {"cancelled": False}


@app.post("/jobs", response_model=JobState)
async def start_job(spec: JobSpec) -> JobState:
    try:
        return await jobs.start(spec)
    except (ValueError, WorkspaceError, OSError) as exc:
        raise HTTPException(400, str(exc)[:500]) from exc


@app.post("/jobs/status", response_model=dict[str, JobState])
async def job_status(ids: list[str]) -> dict[str, JobState]:
    return jobs.status(ids)


@app.post("/jobs/ports", response_model=dict[str, list[JobPort]])
async def job_ports(ids: list[str]) -> dict[str, list[JobPort]]:
    """The web servers these jobs have started (a job without one is left out)."""
    return await ports.of_jobs(ids)


@app.post("/jobs/listening", response_model=dict[str, list[int]])
async def job_listening(ids: list[str]) -> dict[str, list[int]]:
    """Every port these jobs listen on, web server or not: the app opens a preview only on one of them."""
    return await ports.listening_of_jobs(ids)


@app.post("/leftovers", response_model=LeftoverResult)
async def find_leftovers(spec: LeftoverSpec) -> LeftoverResult:
    """What agents left running outside their jobs (processes, containers); stopped with ``stop``."""
    return await leftovers.leftovers(spec, set(_active))


@app.post("/jobs/{job_id}/output")
async def job_output(job_id: str, limit: int = 65536) -> dict[str, str | None]:
    """The end of a running or recent job's output, for watching it live (actions, #213)."""
    return {"text": jobs.output(job_id, max(1, min(limit, 1048576)))}


@app.post("/jobs/{job_id}/forget")
async def forget_job(job_id: str) -> dict[str, bool]:
    """An ended job and its log go now (a dashboard's script, #217): they would pile up until the retention."""
    return {"forgot": jobs.forget(job_id)}


@app.post("/jobs/{job_id}/stop")
async def stop_job(job_id: str) -> dict[str, bool]:
    return {"stopped": jobs.stop(job_id)}


class RunNotice(BaseModel):
    text: str
    urgent: bool = False
    key: str = ""  # set: the turn reports when the agent got it (NoticesReadEvent)


@app.post("/runs/{run_id}/notify")
async def notify_run(run_id: str, body: RunNotice) -> dict[str, bool]:
    if run_id not in _active:
        return {"delivered": False}
    notices.push(run_id, body.text, body.urgent, body.key)
    return {"delivered": True}


@app.post("/providers/{name}/limits", response_model=LimitsEvent)
async def limits(name: str, credentials: Credentials) -> LimitsEvent:
    """The plan limits of the account in ``credentials``; no windows if they can't be read."""
    provider = _signin_provider(name)
    try:
        windows, covers = await provider.limits_report(credentials)
    except Exception as exc:
        log.warning("No limits from %s: %s", provider.name, exc)
        return LimitsEvent()
    try:
        plan, size = await provider.plan(credentials)
    except Exception as exc:
        log.info("No plan from %s: %s", provider.name, str(exc)[:200])
        plan, size = None, None
    return LimitsEvent(windows=windows, complete=provider.limits_complete, covers=covers, plan=plan, plan_size=size, models=await provider.offered(credentials))


@app.post("/providers/{name}/models", response_model=list[str])
async def provider_models(name: str, credentials: Credentials) -> list[str]:
    """What the endpoint of the account in ``credentials`` offers."""
    try:
        return await get_provider(name).models(credentials)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)[:1000]) from exc


@app.post("/complete", response_model=CompletionResult)
async def complete(spec: CompletionSpec) -> CompletionResult:
    try:
        return await get_provider(spec.provider).complete(spec)
    except Exception as exc:
        raise HTTPException(502, str(exc)[:2000]) from exc


@app.post("/checks/provider", response_model=CheckResult)
async def check_provider(spec: CompletionSpec) -> CheckResult:
    try:
        provider = get_provider(spec.provider)
    except KeyError as exc:
        return CheckResult(ok=False, detail=str(exc))
    return await provider.check(spec)


class GitHubRepo(BaseModel):
    full_name: str
    name: str
    clone_url: str
    description: str | None = None
    default_branch: str | None = None
    private: bool = False


class GitHubReposResult(BaseModel):
    ok: bool
    detail: str = ""
    repos: list[GitHubRepo] = []


@app.post("/github/repos", response_model=GitHubReposResult)
async def github_repos(credentials: Credentials) -> GitHubReposResult:
    """All repositories the token can access (own, collaborator, organisation member)."""
    if not credentials.github_token:
        return GitHubReposResult(ok=False, detail="No GitHub token configured")
    jq = f".[] | {REPO_FIELDS}"
    path = "user/repos?per_page=100&sort=updated&affiliation=owner,collaborator,organization_member"
    try:
        out = await run_cmd(["gh", "api", "--paginate", path, "--jq", jq], cwd=None, env=git_env(credentials), timeout=90)
    except WorkspaceError as exc:
        return GitHubReposResult(ok=False, detail=str(exc)[:400])
    repos = [GitHubRepo.model_validate_json(line) for line in out.splitlines() if line.strip()]
    return GitHubReposResult(ok=True, repos=repos)


REPO_FIELDS = "{full_name, name, clone_url, description, default_branch, private}"


class NewGitHubRepo(BaseModel):
    credentials: Credentials
    name: str = Field(pattern=r"^[\w.-]{1,100}$")
    owner: str = Field(default="", pattern=r"^[\w.-]{0,100}$")  # an organisation. Empty: the token's own account
    private: bool = True
    description: str = ""


@app.post("/github/repos/create", response_model=GitHubReposResult)
async def github_create_repo(body: NewGitHubRepo) -> GitHubReposResult:
    """A new repository on GitHub, with a first commit so it has a branch agents can start from."""
    if not body.credentials.github_token:
        return GitHubReposResult(ok=False, detail="No GitHub token configured")
    args = ["gh", "api", "-X", "POST", f"orgs/{body.owner}/repos" if body.owner else "user/repos"]
    args += ["-f", f"name={body.name}", "-f", f"description={body.description}", "-F", f"private={str(body.private).lower()}", "-F", "auto_init=true"]
    try:
        out = await run_cmd([*args, "--jq", REPO_FIELDS], cwd=None, env=git_env(body.credentials), timeout=60)
    except WorkspaceError as exc:
        return GitHubReposResult(ok=False, detail=str(exc)[-400:])
    return GitHubReposResult(ok=True, repos=[GitHubRepo.model_validate_json(out.splitlines()[-1])])


@app.post("/github/pull-request", response_model=PullRequestState)
async def github_pull_request(ref: PullRequestRef) -> PullRequestState:
    """State and checks of a pull request, for the app's watcher."""
    try:
        return await github.pull_request(ref.credentials, ref.repo, ref.number)
    except (WorkspaceError, ValueError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/github/commit-checks")
async def github_commit_checks(ref: CommitRef) -> list[PullRequestCheck]:
    """The checks of a commit on a branch, for a base branch that is checked after branches landed on it."""
    try:
        return await github.commit_checks(ref.credentials, ref.repo, ref.sha)
    except (WorkspaceError, ValueError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/github/job-timings")
async def github_job_timings(ref: CommitRef) -> list[JobTiming]:
    """How long the jobs of Actions for a commit took, the slowest first: where a slow check run spends its time."""
    try:
        return await github.job_timings(ref.credentials, ref.repo, ref.sha)
    except (WorkspaceError, ValueError, KeyError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/github/rerun-failed")
async def github_rerun_failed(ref: RerunRef) -> dict:
    """Run the failed jobs of these workflow runs once more: is a red check on the base branch only flaky?"""
    return {"rerun": await github.rerun_failed(ref.credentials, ref.repo, ref.run_ids)}


class MergeRequest(PullRequestRef):
    methods: list[str] = []  # merge methods to try, in this order; empty: the default order
    # The branches a train's pull request brought along: removed once they are in the base branch.
    key: str | None = None
    remote: RepoSpec | None = None
    delete_branches: dict[str, str] = {}  # branch -> the commit that landed
    # The train's checked commit, its base and its branch: the base branch is moved to exactly that
    # commit if it can be (a fast-forward), before the pull request is merged in any other way.
    base: str = ""
    head_sha: str = ""
    branch: str = ""
    restack: list[str] = []  # branches that may build on the train: moved onto the base branch after a squash


@app.post("/github/pull-request/merge", response_model=CheckResult)
async def github_merge(ref: MergeRequest) -> CheckResult:
    """Land a train's pull request. First the checked commit itself, pushed to the base branch (a fast-forward,
    so every commit stays as it was: branches built on them go on as they are). Refused when the base branch
    moved or its protection forbids it: then the pull request is merged with a method the repository allows."""
    pushed = None
    if ref.key and ref.remote and ref.base and ref.head_sha:
        pushed = await trains.land(TrainLandSpec(credentials=ref.credentials, key=ref.key, remote=ref.remote, base=ref.base, head_sha=ref.head_sha, delete_branches=ref.delete_branches))
        if pushed.ok:
            if ref.branch and await github.merged_soon(ref.credentials, ref.repo, ref.number):
                await trains.delete_branches(ref.credentials, ref.remote, ref.key, {ref.branch: ref.head_sha})
            return CheckResult(ok=True, detail="fast-forward")
    subject = ""
    if ref.delete_branches and ref.key and ref.remote:  # a train: named by what its branches change, not by their names
        subject = trains.merge_message(await trains.subjects(ref.credentials, ref.remote, ref.key, list(ref.delete_branches.values())))
    result = await github.merge(ref.credentials, ref.repo, ref.number, ref.methods, subject=subject)
    if result.ok and ref.key and ref.remote and ref.delete_branches:
        await trains.delete_branches(ref.credentials, ref.remote, ref.key, ref.delete_branches)
    if result.ok and result.detail == "squash" and ref.key and ref.remote and ref.base and ref.head_sha and ref.restack:
        moved = await trains.restack(ref.credentials, ref.remote, ref.key, ref.base, ref.head_sha, ref.restack)
        if moved:
            result.detail += "; moved onto it: " + ", ".join(moved)
    if not result.ok and pushed is not None:
        result.detail = f"push of the checked commit: {pushed.detail[-250:]} | merge: {result.detail[-300:]}"
    return result


@app.post("/github/pull-request/close")
async def github_close(ref: PullRequestRef) -> dict[str, bool]:
    return {"closed": await github.close(ref.credentials, ref.repo, ref.number)}


@app.post("/trains", response_model=TrainResult)
async def assemble_train(spec: TrainSpec) -> TrainResult:
    """Merge finished branches into one, so one check run covers all of them. With ``github`` the
    train also gets a pull request, whose checks are that run."""
    try:
        result = await trains.assemble(spec)
        if spec.github and result.merged and not result.needs_quick_check:
            await _open_train(spec, result)
        return result
    except (WorkspaceError, ValueError, OSError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


async def _open_train(spec: TrainSpec, result: TrainResult) -> None:
    assert spec.github
    heads = await trains.subjects(spec.credentials, spec.remote, spec.key, list(result.merged.values()))
    title = spec.title or trains.merge_message(heads)
    body = spec.body or "\n".join(f"- {subject}" for subject in heads if subject)
    result.number, result.url = await github.open_pull_request(spec.credentials, spec.github, result.base, spec.branch, title, body)


@app.post("/trains/publish", response_model=TrainResult)
async def publish_train(spec: TrainSpec, result: TrainResult) -> TrainResult:
    """Publish exactly the locally checked commit, even if a member branch has moved since."""
    if not spec.github:
        raise HTTPException(400, "Missing GitHub repository")
    try:
        pushed = await trains.land(TrainLandSpec(credentials=spec.credentials, key=spec.key, remote=spec.remote, base=spec.branch, head_sha=result.head_sha))
        if not pushed.ok:
            raise WorkspaceError(pushed.detail)
        await _open_train(spec, result)
        return result
    except (WorkspaceError, ValueError, OSError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/git/tidy", response_model=TidyResult)
async def tidy_branches(spec: TidySpec) -> TidyResult:
    """Remove the branches that are fully merged into the base branch."""
    try:
        return await trains.tidy(spec)
    except (WorkspaceError, ValueError, OSError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/git/log", response_model=GitLogResult)
async def git_log(spec: GitLogSpec) -> GitLogResult:
    """The newest commits of a repository's base branch, for the project's searchable history."""
    try:
        return await trains.commit_log(spec)
    except (WorkspaceError, ValueError, OSError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/git/tags", response_model=GitTagsResult)
async def git_tags(spec: GitTagsSpec) -> GitTagsResult:
    """A repository's tags (releases), and what changed since the tag before each new one (the docs watcher)."""
    try:
        return await trains.tags(spec)
    except (WorkspaceError, ValueError, OSError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/git/present", response_model=GitPresentResult)
async def git_present(spec: GitPresentSpec) -> GitPresentResult:
    """Whether commits are still on the base branch and files still exist: what a search hit says now."""
    try:
        return await trains.present(spec)
    except (WorkspaceError, ValueError, OSError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/trains/check", response_model=JobState)
async def check_train(spec: TrainCheckSpec) -> JobState:
    try:
        return await trains.start_check(spec)
    except (WorkspaceError, ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)[:500]) from exc


@app.post("/trains/land", response_model=CheckResult)
async def land_train(spec: TrainLandSpec) -> CheckResult:
    return await trains.land(spec)


@app.post("/promotions/plan", response_model=PromotePlan)
async def promotion_plan(spec: PromoteSpec) -> PromotePlan:
    """What would go from the base branch to the release branch (#129); with checkout, prepared for its check."""
    try:
        return await promote.plan(spec)
    except (WorkspaceError, ValueError, OSError) as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/promotions/push", response_model=PromoteResult)
async def promotion_push(spec: PromotePushSpec) -> PromoteResult:
    try:
        return await promote.push(spec)
    except (WorkspaceError, ValueError, OSError) as exc:
        return PromoteResult(ok=False, detail=str(exc)[:600])


@app.post("/github/upstream")
async def github_upstream(ref: UpstreamRef) -> UpstreamState | None:
    try:
        return await github.upstream(ref.credentials, ref.repository, ref.branch, ref.commit, version=ref.version)
    except WorkspaceError as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/skills/fetch")
async def fetch_skill(spec: SkillFetch) -> Response:
    """A skill's folder from git, as a zip (the app checks it)."""
    try:
        return Response(await skills.fetch(spec), media_type="application/zip")
    except WorkspaceError as exc:
        raise HTTPException(400, str(exc)[:600]) from exc


@app.post("/git/branch")
async def git_branch(ref: BranchRef) -> dict[str, str | None]:
    try:
        return {"sha": await trains.branch_head(ref.credentials, ref.remote, ref.branch)}
    except WorkspaceError as exc:
        raise HTTPException(502, str(exc)[:600]) from exc


@app.post("/files/remove", response_model=CheckResult)
async def remove_files(body: ProjectFiles) -> CheckResult:
    """What a deleted project leaves on this machine: its agents' folders, and the clones its trains were built in."""
    folders = [trains.folder(key) for key in body.trains]
    try:
        if body.workspace:
            folders.append(project_folder(body.workspace))
        removed = await asyncio.to_thread(lambda: sum(remove_folder(folder) for folder in folders))
    except (WorkspaceError, OSError) as exc:
        return CheckResult(ok=False, detail=str(exc)[:400])
    return CheckResult(ok=True, detail=f"{removed} folder{'' if removed == 1 else 's'} removed")


@app.post("/files/move", response_model=CheckResult)
async def move_files(body: FolderMoves) -> CheckResult:
    """Folders of a renamed project or repository get their new names: all of them, or none."""
    try:
        moved = await asyncio.to_thread(move_folders, body.moves)
    except (WorkspaceError, OSError) as exc:
        return CheckResult(ok=False, detail=str(exc)[:400])
    return CheckResult(ok=True, detail=f"{moved} folder{'' if moved == 1 else 's'} moved")


class GitHubCheck(BaseModel):
    credentials: Credentials
    repo_urls: list[str] = []
    repos: list[RepoSpec] = []  # with their own access (token or SSH key), if they have one


@app.post("/checks/github", response_model=CheckResult)
async def check_github(body: GitHubCheck) -> CheckResult:
    """Verify the token (if any) and that every repository is reachable with the access it would get."""
    repos = body.repos or [RepoSpec(name=url, url=url) for url in body.repo_urls]
    env = git_env(body.credentials)
    parts: list[str] = []
    ok = True
    if body.credentials.github_token:
        try:
            answer = await run_cmd(["gh", "api", "-i", "user"], cwd=None, env=env, timeout=30)
        except WorkspaceError as exc:
            return CheckResult(ok=False, detail=f"Token rejected: {str(exc)[:300]}")
        try:
            login, scopes = github.token_summary(answer)
        except (ValueError, KeyError):
            parts.append("Token accepted")
        else:
            if scopes is None:
                parts.append(f"Authenticated as {login} (fine-grained token: it reaches the repositories chosen for it)")
            elif not {"repo", "public_repo"} & set(scopes):
                return CheckResult(ok=False, detail=f"Authenticated as {login}, but the token lacks the scope 'repo': it cannot push or open pull requests")
            else:
                parts.append(f"Authenticated as {login} (scopes: {', '.join(scopes)})")
    elif not repos:
        return CheckResult(ok=False, detail="No GitHub token configured")
    for repo in repos:
        try:
            await run_cmd(["git", *config_args(repo, body.credentials), "ls-remote", "--heads", repo.url], cwd=None, env=env, timeout=60)
        except WorkspaceError:
            ok = False
            parts.append(f"not reachable: {repo.url}")
    if repos and ok:
        parts.append(f"{len(repos)} repositor{'y' if len(repos) == 1 else 'ies'} reachable")
    return CheckResult(ok=ok, detail="; ".join(parts))
