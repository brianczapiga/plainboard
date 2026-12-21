"""A support agent's answer to a question from outside (#253, services/support.py), in the background.

The API only takes the question and gives its id back at once: a turn may take minutes, and no request waits for it
longer than its ``wait`` (long polling, at most a minute). The answer is read by polling, comes by the agent's
webhook, or both. Like a person's question (questions.py) the turn is outside the queue and the team's limits, on the
project's runner and subscriptions (the manager's account choice), on the agent's own model: nothing is switched
silently, a model or subscription that cannot run fails the request with the reason. Like the doc assistant
(docs_assistant.py) it has no built-in tool (toolset "none"), only the tools of its permissions, the project's
secrets stay home, and every text bound outside passes the secret filter. A follow-up in the same ``conversation``
goes on in the provider's session; nothing but the question goes into the turn's prompt.

A conversation's context stays bounded (#256): past the agent's ``context_tokens``, or after ``idle_minutes`` without
a turn, its next turn starts a fresh session with a short recap (services/support.recap, no model call). Messages
come in plenty (``/api/v1/support/messages``): read along they cost no turn; those for an answer wait
``batch_seconds`` for more (at most four times that), and while a turn of the conversation runs, what comes meanwhile
makes one turn after it. So a conversation has at most one turn running and one waiting; an agent runs at most
``AT_ONCE`` turns, more wait.

``ask_manager`` (tools/support.py) queues a question to the manager like ``ask_agent`` and waits for its answer;
the request says ``asking_manager`` meanwhile. When a turn ends, a ``Run`` without its text is stored on the
manager (trigger ``support``) for the statistics, the request holds the answer and its cost.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
from plainboard_protocol import ProviderInfo, RunSpec, ToolBridgeSpec, WorkspaceSpec
from sqlalchemy import select

from ..config import get_config
from ..models import Agent, Project, Run, RunStatus, RunTrigger, SupportAgent, SupportRequest, utcnow
from ..schemas import SupportMessageIn
from ..services import accounts as account_service
from ..services import agents as agent_service
from ..services import docs_assistant as assistant
from ..services import limits as limits_service
from ..services import permissions
from ..services import repositories as repo_service
from ..services import settings as settings_service
from ..services import support as support_service
from ..services.errors import ServiceError
from ..services.util import truncate
from ..tools import registry
from . import prompts, questions

if TYPE_CHECKING:
    from .run_manager import RunContext, RunManager

log = logging.getLogger(__name__)

MAX_TURNS = 30
FOLDER = ".support"  # the empty workspace of an agent that may not read the code
WEBHOOK_SECONDS = 10.0
RESTARTED = "Interrupted: PlainBoard restarted. Ask again."
BATCH_AT_MOST = 4  # times batch_seconds a turn waits for more messages at most, also in a steady stream


@dataclass
class Turn:
    """``RunContext.support`` of a support agent's turn."""

    request_id: int
    support_agent_id: int
    name: str


class Support:
    def __init__(self, runs: RunManager) -> None:
        self.runs = runs
        self._tasks: dict[int, asyncio.Task[None]] = {}  # request id -> its turn
        self._run_ids: dict[int, int] = {}  # request id -> the runner's id of its turn
        self._changed: dict[int, asyncio.Event] = {}  # request id -> set when it changes (long polling)
        self._waiting: dict[tuple[int, str], int] = {}  # (support agent, conversation) -> its request whose turn has not begun
        self._running: dict[tuple[int, str], int] = {}  # ... -> its request whose turn runs
        self._due: dict[int, tuple[float, float]] = {}  # request id -> (monotonic time its turn may begin, at the latest)
        self._sooner: dict[int, asyncio.Event] = {}  # request id -> set when its due time changed
        self._slots: dict[int, asyncio.Semaphore] = {}  # support agent -> its turns at once

    # --- the API's side ------------------------------------------------------------------------------------------

    async def ask(self, s, agent: SupportAgent, question: str, conversation: str) -> SupportRequest:
        """Takes the question and starts its turn in the background; in a conversation it is a message answered at
        once, together with what came before (or right after the turn of the conversation that runs)."""
        self.runs.require_runner()
        conversation = conversation.strip()
        if conversation:
            stored, request, limited = await self.messages(s, agent, conversation, [SupportMessageIn(text=question)], delay=0)
            if limited:
                raise limited
            return request
        await support_service.check_rate(s, agent)
        return await self._new(s, agent, "", question.strip(), "", 0)

    async def messages(self, s, agent: SupportAgent, conversation: str, messages: list[SupportMessageIn], *, answer: bool = True, delay: int | None = None):
        """Stores the messages; for an answer they join the conversation's waiting turn or make one. Returns the new
        ones, that turn (none when only read along) and, when its limits allow no turn now, why (a 429 error)."""
        if not conversation:
            raise ServiceError("Give the conversation the messages belong to.", 422)
        if answer:
            self.runs.require_runner()
        await support_service.check_messages(s, agent, len(messages))
        stored = await support_service.store(s, agent, conversation, messages)
        key = (agent.id, conversation)
        if not answer or not stored and key not in self._waiting:
            return stored, None, None
        delay = agent.batch_seconds if delay is None else delay
        to = next((m.external_id for m in reversed(stored) if m.external_id), "")
        if (waiting := self._waiting.get(key)) is not None:  # its turn has not begun: it will read these too
            due, latest = self._due[waiting]
            self._due[waiting] = (min(time.monotonic() + delay, latest), latest)
            self._sooner[waiting].set()
            request = await s.get(SupportRequest, waiting)
            if to and request.status == support_service.QUEUED:
                request.reply_to = to
                await s.commit()
            return stored, request, None
        try:
            await support_service.check_rate(s, agent)
        except ServiceError as exc:
            return stored, None, exc
        question = truncate("\n".join(support_service.line(m) for m in stored), 4000)
        return stored, await self._new(s, agent, conversation, question, to, delay), None

    async def _new(self, s, agent: SupportAgent, conversation: str, question: str, reply_to: str, delay: int) -> SupportRequest:
        request = SupportRequest(
            public_id=f"sr_{secrets.token_urlsafe(18)}", project_id=agent.project_id, support_agent_id=agent.id, conversation=conversation,
            question=question, reply_to=reply_to, status=support_service.QUEUED,
        )  # fmt: skip
        s.add(request)
        await s.commit()
        key = (agent.id, conversation) if conversation else None
        if key:
            now = time.monotonic()
            self._waiting[key] = request.id
            self._due[request.id] = (now + delay, now + max(delay, BATCH_AT_MOST * agent.batch_seconds))
            self._sooner[request.id] = asyncio.Event()
        self._tasks[request.id] = asyncio.create_task(self._work(request.id, agent.id, key), name=f"support-{request.id}")
        return request

    async def current(self, s, request: SupportRequest) -> SupportRequest:
        """The request as it stands; one still open that no turn answers any more was cut off by a restart."""
        if request.status in support_service.ACTIVE and request.id not in self._tasks:
            # Its turn may have ended after this was read: its task goes only once the end is stored.
            await s.commit()
            await s.refresh(request)
        if request.status in support_service.ACTIVE and request.id not in self._tasks:
            request.status, request.error, request.finished_at = support_service.FAILED, RESTARTED, utcnow()
            await s.commit()
        return request

    async def wait(self, s, request: SupportRequest, seconds: int) -> SupportRequest:
        """Long polling: back when it has ended, or after ``seconds``."""
        deadline = time.monotonic() + seconds
        while request.status in support_service.ACTIVE and request.id in self._tasks and (left := deadline - time.monotonic()) > 0:
            event = self._changed.setdefault(request.id, asyncio.Event())
            await s.commit()  # no transaction is held while waiting
            try:
                await asyncio.wait_for(event.wait(), left)
            except TimeoutError:
                pass
            await s.refresh(request)
        return await self.current(s, request)

    async def cancel(self, s, request: SupportRequest) -> SupportRequest:
        task = self._tasks.get(request.id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._tasks.pop(request.id, None)  # cancelled before it began: nothing of it ran
            await s.refresh(request)
        if request.status in support_service.ACTIVE:
            request.status, request.activity, request.finished_at = support_service.CANCELLED, "", utcnow()
            await s.commit()
            self._tell(request.id)
        return request

    def _tell(self, request_id: int) -> None:
        if event := self._changed.pop(request_id, None):
            event.set()

    async def _set(self, request_id: int, **values) -> None:
        """What an open request is doing; an ended one stays as it ended (a late tool call of a cancelled turn)."""
        async with self.runs._sm() as s:
            request = await s.get(SupportRequest, request_id)
            if request is not None and request.status in support_service.ACTIVE:
                for key, value in values.items():
                    setattr(request, key, value)
                await s.commit()
        self._tell(request_id)

    # --- the turn ------------------------------------------------------------------------------------------------

    async def _hold(self, request_id: int, key: tuple[int, str]) -> None:
        """Until the conversation's running turn has ended and no more messages came for ``batch_seconds``."""
        while True:
            if (running := self._running.get(key)) is not None and (task := self._tasks.get(running)) is not None:
                await asyncio.wait({task})
                continue
            left = self._due[request_id][0] - time.monotonic()
            if left <= 0:
                return
            sooner = self._sooner[request_id]
            sooner.clear()
            try:
                await asyncio.wait_for(sooner.wait(), left)
            except TimeoutError:
                pass

    async def _work(self, request_id: int, agent_id: int, key: tuple[int, str] | None) -> None:
        slot = self._slots.setdefault(agent_id, asyncio.Semaphore(support_service.AT_ONCE))
        try:
            try:
                if key:
                    await self._hold(request_id, key)
                await slot.acquire()
            except asyncio.CancelledError:
                await asyncio.shield(self._finish(request_id, None, None, error="", cancelled=True))
                raise
            try:
                if key:  # from now on new messages make the next turn
                    self._waiting.pop(key, None)
                    self._running[key] = request_id
                try:
                    spec, ctx = await self._prepare(request_id)
                except asyncio.CancelledError:
                    await asyncio.shield(self._finish(request_id, None, None, error="", cancelled=True))
                    raise
                except Exception as exc:
                    error = str(exc) if isinstance(exc, ServiceError) else "The answer could not start."
                    if not isinstance(exc, ServiceError):
                        log.exception("Support request %s could not start", request_id)
                    await self._finish(request_id, None, None, error=error)
                    return
                await self._answer(request_id, spec, ctx)
            finally:
                slot.release()
        finally:
            if key and self._waiting.get(key) == request_id:
                del self._waiting[key]
            if key and self._running.get(key) == request_id:
                del self._running[key]
            self._due.pop(request_id, None)
            self._sooner.pop(request_id, None)
            self._tasks.pop(request_id, None)
            self._run_ids.pop(request_id, None)
            self._tell(request_id)

    async def _prepare(self, request_id: int) -> tuple[RunSpec, RunContext]:
        from .run_manager import RunContext, _features

        async with self.runs._sm() as s:
            request = await s.get(SupportRequest, request_id)
            agent = await s.get(SupportAgent, request.support_agent_id) if request else None
            project = await s.get(Project, agent.project_id) if agent else None
            if request is None or agent is None or project is None:
                raise ServiceError("This support agent no longer exists.")
            if not agent.enabled:
                raise ServiceError("This support agent is switched off.")
            if agent.provider not in support_service.PROVIDERS:
                raise ServiceError("Support agents run on Claude only.")
            model = agent.model
            if not model:
                try:
                    catalog: list[ProviderInfo] = await account_service.catalog(s, await self.runs.runner.providers())
                except Exception:
                    catalog = []
                model = questions.default_model(agent.provider, catalog)
            manager = await agent_service.get_manager(s, project.id)
            session_id, session_cost = await support_service.last_session(s, agent, request.conversation, agent.provider, model)
            prompt = request.question
            if request.conversation:
                new, left_out = await support_service.take_new(s, agent, request.conversation, request.id)
                if new:
                    prompt = support_service.batch(new, left_out)
                    request.question = truncate(prompt, 4000)
                if session_id is None:
                    prompt = support_service.prompt(prompt, await support_service.recap(s, agent, request.conversation, request.id))
            where = self.runs.runners.where(project.id)
            account = await account_service.pick(s, agent.provider, manager, None, model=model, fresh=session_id is None, where=where)
            if account is None and (why := await account_service.shut_out(s, agent.provider, manager) or await account_service.not_signed_in(s, agent.provider, manager, where)):
                raise ServiceError(f"The model {model} cannot run: {why}")
            values = await settings_service.get_all(s)
            names = support_service.tool_names(agent, await _features(s, project))
            code = bool(names & set(support_service.TOOLS["code"]))
            if code:
                credentials = await permissions.credentials(s, project, values, account_service.fields(account))
                repos = await repo_service.list_for_project(s, project.id)
                path, shared = questions.read_folder(project)
                workspace = WorkspaceSpec(path=path, repos=repo_service.specs(repos), shared=shared)
            else:
                credentials = settings_service.credentials(values, account=account_service.fields(account))
                workspace = WorkspaceSpec(path=f"{get_config().workspaces_root}/{project.slug}/{FOLDER}")
            keys = ("claude_oauth_token", "anthropic_api_key", "openai_api_key", "gemini_api_key", "endpoint_key", "github_token", "git_ssh_key")
            shown = assistant.filter_for({**credentials.secrets, **{k: v for k in keys if (v := getattr(credentials, k, None))}})
            credentials = credentials.model_copy(update={"secrets": {}})  # nothing runs a command: the project's secrets stay home
            run_id = -1 - secrets.randbelow(2**31)
            turn = Turn(request_id=request.id, support_agent_id=agent.id, name=agent.name)
            ctx = RunContext(
                run_id=run_id, project_id=project.id, agent_id=manager.id, token=secrets.token_urlsafe(32), redact=shown,
                account_key=account.key if account else None, tools=names, support=turn,
            )  # fmt: skip
            spec = RunSpec(
                run_id=str(run_id),
                provider=agent.provider,
                model=model,
                effort=agent.effort,
                toolset="none",
                system_prompt=support_service.system_prompt(agent, project, names),
                prompt=prompt,
                resume_session_id=session_id,
                max_turns=MAX_TURNS,
                workspace=workspace,
                credentials=credentials,
                bridge=ToolBridgeSpec(
                    base_url=get_config().internal_url, run_id=str(run_id), run_token=ctx.token, tools=[t.definition() for t in registry.all_tools() if t.name in names]
                ),
            )
            request.status, request.provider, request.model = support_service.WORKING, agent.provider, model
            request.session_id, request.session_cost_usd = session_id, session_cost
            await s.commit()
        self._run_ids[request_id] = run_id
        self._tell(request_id)
        return spec, ctx

    async def _answer(self, request_id: int, spec: RunSpec, ctx: RunContext) -> None:
        from .run_manager import _session_lost

        started = utcnow()
        result = None
        error: str | None = None
        cancelled = False
        last_text = ""
        session_id = spec.resume_session_id
        self.runs._tokens[ctx.token] = ctx
        try:
            async for event in self.runs.runners.of(ctx.project_id).stream_run(spec):
                if event.type == "assistant_text":
                    last_text = event.text
                elif event.type == "tool_use":
                    await self._set(request_id, activity=truncate(event.name.removeprefix("mcp__plainboard__"), 100))
                elif event.type == "session":
                    session_id = event.session_id
                elif event.type == "limits" and ctx.account_key:
                    async with self.runs._sm() as s:
                        await limits_service.record(s, ctx.account_key, event.windows, complete=event.complete, covers=event.covers)
                elif event.type == "result":
                    result = event
                elif event.type == "error":
                    error, cancelled = event.message, event.cancelled
        except asyncio.CancelledError:
            cancelled = True
            await asyncio.shield(self.runs.runners.of(ctx.project_id).cancel(ctx.run_id))
            raise
        except Exception as exc:
            log.warning("Support request %s failed: %s", request_id, exc)
            error = str(exc) or type(exc).__name__
        finally:
            self.runs._tokens.pop(ctx.token, None)
            if result is not None and result.is_error and not error:
                error = result.error or "The answer failed"
            if result is None and not error and not cancelled:
                error = "The turn ended without an answer"
            if result is not None and result.session_id:
                session_id = result.session_id
            if error and _session_lost(error):
                session_id = None
            answer = ctx.redact((result.text if result is not None else "") or last_text) if not error and not cancelled else ""
            await asyncio.shield(self._finish(request_id, ctx, result, error=ctx.redact(error or ""), cancelled=cancelled, answer=answer, session_id=session_id, started=started))

    async def _finish(self, request_id: int, ctx: RunContext | None, result, *, error: str, cancelled: bool = False, answer: str = "", session_id: str | None = None, started=None) -> None:
        """Stores how it ended (and, after a turn, its run for the statistics), then calls the webhook."""
        try:
            async with self.runs._sm() as s:
                request = await s.get(SupportRequest, request_id)
                if request is None:
                    return
                cost = 0.0
                if result is not None:
                    request.context_tokens = result.context_tokens
                    cost = result.cost_usd
                    if result.session_cost_usd is not None:
                        cost = result.session_cost_usd - request.session_cost_usd if result.session_cost_usd >= request.session_cost_usd else result.session_cost_usd
                        request.session_cost_usd = result.session_cost_usd
                agent = await s.get(SupportAgent, request.support_agent_id)
                reply_to, answer = support_service.reply(answer)
                request.reply_to = reply_to or request.reply_to
                request.status = support_service.CANCELLED if cancelled else support_service.FAILED if error else support_service.ANSWERED
                if request.status == support_service.ANSWERED and support_service.skipped(agent, answer):
                    request.status, answer = support_service.NO_REPLY, ""
                request.answer, request.error, request.activity = answer, truncate(error, 500) if error and not cancelled else "", ""
                request.session_id = session_id if not error and not cancelled else None
                request.cost_usd, request.finished_at = cost, utcnow()
                if ctx is not None:
                    s.add(
                        Run(
                            project_id=ctx.project_id, agent_id=ctx.agent_id, trigger=RunTrigger.SUPPORT, status=RunStatus.CANCELLED if cancelled else RunStatus.FAILED if error else RunStatus.SUCCEEDED,
                            usage_details={"provider": request.provider, "model": request.model, "support_agent_id": request.support_agent_id}, input_text="",
                            error=truncate(error, 500) if error and not cancelled else None, input_tokens=result.input_tokens if result else 0,
                            output_tokens=result.output_tokens if result else 0, cache_read_tokens=result.cache_read_tokens if result else 0,
                            cache_creation_tokens=result.cache_creation_tokens if result else 0, cost_usd=cost, num_turns=result.num_turns if result else 0,
                            account_key=ctx.account_key, created_at=started or utcnow(), started_at=started or utcnow(), finished_at=utcnow(),
                        )
                    )  # fmt: skip
                await s.commit()
                url, secret = (agent.webhook_url, agent.webhook_secret) if agent else ("", "")
                body = support_service.out(request).model_dump_json().encode()
        except Exception:
            log.exception("Support request %s not stored", request_id)
            return
        self._tell(request_id)
        if url:
            await self._webhook(url, secret, body)

    async def _webhook(self, url: str, secret: str, body: bytes) -> None:
        headers = {"Content-Type": "application/json", "X-PlainBoard-Signature": support_service.signature(secret, body), "User-Agent": "PlainBoard"}
        try:
            async with httpx.AsyncClient(timeout=WEBHOOK_SECONDS, follow_redirects=False) as client:
                await client.post(url, content=body, headers=headers)
        except Exception as exc:
            log.warning("Support webhook failed: %s", truncate(str(exc) or type(exc).__name__, 200))

    # --- asking the manager --------------------------------------------------------------------------------------

    async def ask_manager(self, ctx: RunContext, question: str) -> str:
        """Like ``ask_agent``: the manager answers in a turn of its own; meanwhile the request says ``asking_manager``."""
        from .run_manager import ASK_BUSY_TIMEOUT_SECONDS, ASK_TIMEOUT_SECONDS

        turn: Turn = ctx.support
        asker = SimpleNamespace(name=f"Support agent {turn.name}", role="answers people outside the project; your answer goes to them, so nothing private")
        async with self.runs._sm() as s:
            manager = await s.get(Agent, ctx.agent_id)
            if manager is None or not manager.enabled:
                raise ServiceError("The manager cannot answer now. Answer with what you know.")
            busy_run = await s.scalar(select(Run.id).where(Run.agent_id == manager.id, Run.status == RunStatus.RUNNING).limit(1))
            run = await self.runs.enqueue(s, manager, RunTrigger.ASK, prompts.ask_prompt(asker, question))
        if busy_run:
            await self.runs.runners.of(ctx.project_id).notify_run(busy_run, prompts.ask_notice(asker, question))
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.runs._waiters[run.id] = future
        await self._set(turn.request_id, status=support_service.ASKING)
        try:
            return await asyncio.wait_for(future, ASK_BUSY_TIMEOUT_SECONDS if busy_run else ASK_TIMEOUT_SECONDS)
        except TimeoutError:
            return "The manager has not answered in time. Answer with what you know."
        finally:
            self.runs._waiters.pop(run.id, None)
            await self._set(turn.request_id, status=support_service.WORKING)

