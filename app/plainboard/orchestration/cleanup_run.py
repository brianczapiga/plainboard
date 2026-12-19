"""A project's disk-space cleanup in a run of its own (#180), not in its manager's turn.

When the storage watcher (orchestration/cleanup.py) would tell a manager to clean up, this decides instead: one
completion of the project's cleanup model (``Project.cleanup_*``; default: the small model of the manager's
provider, never another one) gets the disk state and the project's candidates (only its own, as list_cleanup
shows them) and answers which to delete (only safe and busy ones, none a turn or job uses now). The app deletes them by the same rules as delete_cleanup (only the
project's data, never what is kept, and after a last look nothing a turn or job uses now) and the manager hears in its updates what went, what stayed and why,
without a turn. The manager never cleans up himself: a turn only when the disk is above the target, the run could
not free enough and the rest is work only a person can push or drop (unsure or kept items from ``storage.UNSURE_FROM``):
then the note says whom to ask about what, once per item. Nothing runs while one runs for the project, nor when nothing
new can go: candidates a run left alone are not offered again until the disk is fine again. If the run fails (the runner
or the model), it is tried again after ``RETRY`` and the manager hears it once, without a turn; only when the cleanup
model can't be used at all (not signed in, shut out) he gets one turn to ask the user. Stored as a ``Run`` without text
(trigger ``cleanup``, on the manager's account) for the statistics.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from plainboard_protocol import CompletionResult, CompletionSpec, MachineUsage, ProviderInfo
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Agent, Project, Run, RunStatus, RunTrigger, utcnow
from ..services import accounts as account_service
from ..services import agents as agent_service
from ..services import cleanup as cleanup_service
from ..services import settings as settings_service
from ..services import storage
from ..services.ideas import parse_json
from ..services.util import format_bytes, truncate
from . import inbox, prompts, questions

if TYPE_CHECKING:
    from .run_manager import RunManager

log = logging.getLogger(__name__)

OFFERED = ("safe", "busy")  # unsure ones are never the model's to delete: the manager hears them
MOST = 30  # candidates offered to one run, the biggest first
RETRY = timedelta(minutes=15)  # a failed run is tried again after this while the disk is still short


@dataclass
class Order:
    """What the watcher hands over: the disk state and the project's candidates."""

    project_id: int
    items: list[storage.Item]
    head: str  # the disk state, one line
    need: int  # bytes to free to get (or stay, while it grows) a little below the target
    busy: set[int]
    unsure: list[storage.Item] = field(default_factory=list)  # named to the manager, not offered
    high: bool = False  # at or above the target: work only a person can free is asked about (a turn)
    context: str = ""  # why this project: who grows or uses most
    growing: str = ""  # the project's folders growing fastest
    asks: list[storage.Item] = field(default_factory=list)  # unsure and kept ones from UNSURE_FROM: only a person can free them
    machine: MachineUsage | None = None  # the watcher's look: deleting needs no second one
    listing: storage.Listing | None = None  # the watcher's candidates: deleting lists none again (the runner looks at each it deletes)


class CleanupRuns:
    def __init__(self, runs: RunManager) -> None:
        self.runs = runs
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._left: dict[int, set[str]] = {}  # project -> paths a run left alone: not offered again in this episode
        self._asked: dict[int, set[str]] = {}  # project -> paths its manager was told to ask about: once per episode
        self._failed: dict[int, datetime] = {}  # project -> when its last run failed: tried again after RETRY
        self._user_asked: set[int] = set()  # projects whose manager was told to ask the user about the cleanup model

    def running(self, project_id: int) -> bool:
        task = self._tasks.get(project_id)
        return task is not None and not task.done()

    def forget(self) -> None:
        """The disk is fine again: the next notice is decided anew."""
        self._left.clear()
        self._asked.clear()
        self._failed.clear()
        self._user_asked.clear()

    def retry_due(self, now: datetime) -> list[int]:
        """Projects whose last run failed at least RETRY ago, and none runs now."""
        return [pid for pid, at in self._failed.items() if now - at >= RETRY and not self.running(pid)]

    def new_asks(self, project_id: int, items: list[storage.Item]) -> list[storage.Item]:
        """Of these, the ones the manager was not told to ask about yet in this episode (and now is)."""
        asked = self._asked.setdefault(project_id, set())
        found = [i for i in items if i.candidate.path not in asked]
        asked.update(i.candidate.path for i in found)
        return found

    def offer(self, listing: storage.Listing, project_id: int) -> list[storage.Item]:
        """The project's candidates a run may decide on: its own, not kept, not in use (a turn or job runs there, #246), big
        enough, not left alone before."""
        left = self._left.get(project_id, set())
        found = [
            i for i in listing.visible(project_id) if i.candidate.safety in OFFERED and not i.locked and i.candidate.bytes >= storage.SMALL and i.candidate.path not in left
        ]
        return found[:MOST]

    def start(self, order: Order) -> None:
        self._tasks[order.project_id] = asyncio.create_task(self._run(order), name=f"cleanup-run-{order.project_id}")

    async def wait(self) -> None:
        """Until the runs started are over (tests)."""
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def stop(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await self.wait()

    # --- the model ---------------------------------------------------------------------------------

    async def choice(self, s: AsyncSession, project: Project, manager: Agent) -> tuple[str, str, str | None]:
        """Provider, model and effort: the project's own, else the small model of the manager's provider."""
        provider = project.cleanup_provider or manager.provider or questions.DEFAULT_PROVIDER
        model = project.cleanup_model or questions.default_model(provider, await self._catalog(s))
        return provider, model, project.cleanup_effort or None

    async def _catalog(self, s: AsyncSession) -> list[ProviderInfo]:
        try:
            return await account_service.catalog(s, await self.runs.runner.providers())
        except Exception:
            return []

    async def _run(self, order: Order) -> None:
        try:
            await self._decide(order)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("Cleanup run of project %s failed", order.project_id)
            async with self.runs._sm() as s:
                await self._fallback(s, order, f"it failed ({truncate(str(exc) or type(exc).__name__, 200)})", user=False)

    async def _decide(self, order: Order) -> None:
        async with self.runs._sm() as s:
            project = await s.get(Project, order.project_id)
            if project is None:
                return
            manager = await agent_service.get_manager(s, project.id)
            provider, model, effort = await self.choice(s, project, manager)
            where = self.runs.runners.where(project.id)
            account = await account_service.pick(s, provider, manager, None, model=model, fresh=True, where=where)
            why = ""
            if account is None:  # never another model or provider than the one set: the manager hears why
                why = await account_service.shut_out(s, provider, manager) or await account_service.not_signed_in(s, provider, manager, where)
            values = await settings_service.get_all(s)
            credentials = settings_service.credentials(values, account=account_service.fields(account))
            account_key = account.key if account else None
            manager_id = manager.id
            await s.commit()  # nothing is held while the model answers
        label = f"{model} ({account_service.LABELS.get(provider, provider)})"
        result: CompletionResult | None = None
        data: dict | None = None
        error = why
        if not error:
            spec = CompletionSpec(provider=provider, model=model, system_prompt=prompts.CLEANUP_SYSTEM, prompt=self.prompt(order), credentials=credentials, effort=effort)
            try:
                result = await self.runs.runners.of(order.project_id).complete(spec)
                data = parse_json(result.text)
            except ValueError:
                error = "its answer held no JSON"
            except Exception as exc:
                error = str(exc) or type(exc).__name__
        async with self.runs._sm() as s:
            await self._record(s, order.project_id, manager_id, account_key, result, error, provider, model)
            if error or data is None:
                await self._fallback(s, order, f"the cleanup model {label} could not be used: {truncate(error, 300)}", user=bool(why))
                return
            await self._apply(s, order, data, label)

    def prompt(self, order: Order) -> str:
        lines = [order.head]
        if order.need:
            lines.append(f"To get or stay a little below the target (for the next {storage.EARLY_HOURS:g} h at this growth): free {format_bytes(order.need)}.")
        if order.growing:
            lines.append(order.growing)
        lines += storage.grouped(order.items, order.project_id, order.busy, OFFERED)
        return "\n".join(lines)

    async def _apply(self, s: AsyncSession, order: Order, data: dict, label: str) -> None:
        offered = {i.candidate.path: i for i in order.items}
        chosen = [p for p in dict.fromkeys(_paths(data.get("delete"))) if p in offered]
        plain = [p for p in chosen if offered[p].candidate.safety == "safe"]
        forced = [p for p in chosen if offered[p].candidate.safety != "safe"]
        project = await s.get(Project, order.project_id)
        manager = await agent_service.get_manager(s, order.project_id)
        runner = self.runs.runners.of(order.project_id)
        by = f"Cleanup run ({label})"
        freed, went, skipped = 0, [], []
        for paths, force in ((plain, False), (forced, True)):
            if paths:
                result, refused = await storage.delete(s, runner, project, manager, paths, force, by=by, machine=order.machine, found=order.listing, gate=self.runs.gate)
                freed += result.freed
                went += result.items
                skipped += result.skipped + refused
        why = {}
        for k in data.get("keep") or []:
            if isinstance(k, dict) and isinstance(k.get("path"), str) and k["path"] in offered:
                why[k["path"]] = truncate(str(k.get("why") or ""), 120)
        gone = {i.path for i in went}
        left = [p for p in offered if p not in gone]
        self._left.setdefault(order.project_id, set()).update(left)
        self._failed.pop(order.project_id, None)
        lines = [f"{order.head} A cleanup run ({label}) decided for you; nothing to do unless you see a reason."]
        lines += [x for x in (order.context, order.growing) if x]
        if went:
            lines.append(f"Deleted {format_bytes(freed)}: " + ", ".join(f"{i.path} {format_bytes(i.bytes)}" for i in sorted(went, key=lambda i: -i.bytes)[:10]) + ".")
        else:
            lines.append("Deleted nothing.")
        if left:
            lines.append("Left: " + "; ".join(f"{p} {format_bytes(offered[p].candidate.bytes)} ({why.get(p) or offered[p].candidate.safety})" for p in left[:10]) + ".")
        if skipped:
            lines.append("Not deleted: " + "; ".join(skipped[:10]) + ".")
        if order.unsure:
            lines.append("Unsure, not deleted (may hold someone's work):")
            lines += [storage.item_line(i, order.project_id, order.busy) for i in order.unsure[:10]]
        if order.need > freed:
            lines.append(f"Still about {format_bytes(order.need - freed)} to free; the next cleanup run looks again.")
        asks = self.new_asks(order.project_id, order.asks) if order.high and order.need > freed else []
        if asks:
            lines.append("The disk is above the target and only a person can free the rest. Ask, nothing else to do (no cleanup by you):")
            lines += storage.ask_lines(asks, order.project_id, order.busy)
        await inbox.push(s, manager.id, "\n".join(lines))
        if asks:
            await self.runs.request_wake(s, manager.id)

    async def _fallback(self, s: AsyncSession, order: Order, why: str, user: bool) -> None:
        """The run could not decide. Failed (runner, model): tried again after RETRY, the manager hears it once without a turn.
        The model can't be used at all: one turn for the manager, to ask the user."""
        manager = await agent_service.get_manager(s, order.project_id)
        lines = [order.head, *(x for x in (order.context, order.growing) if x)]
        if user:
            if order.project_id in self._user_asked:
                return
            self._user_asked.add(order.project_id)
            lines.append(
                f"No cleanup run: {why}. Ask the user to sign in that account or to choose another cleanup model in the project settings; "
                "nothing else to do (no cleanup by you)."
            )
            await inbox.push(s, manager.id, "\n".join(lines))
            await self.runs.request_wake(s, manager.id)
            return
        first = order.project_id not in self._failed
        self._failed[order.project_id] = utcnow()
        if first:
            lines.append(f"No cleanup run: {why}. PlainBoard tries again in about {RETRY.seconds // 60} min; nothing to do.")
            await inbox.push(s, manager.id, "\n".join(lines))

    async def _record(self, s: AsyncSession, project_id: int, manager_id: int, account_key: str | None, result: CompletionResult | None, error: str, provider: str, model: str) -> None:
        if result is None and not error:
            return
        now = utcnow()
        s.add(
            Run(
                project_id=project_id,
                agent_id=manager_id,
                trigger=RunTrigger.CLEANUP,
                status=RunStatus.FAILED if error else RunStatus.SUCCEEDED,
                input_text="",
                error=truncate(error, 500) if error else None,
                input_tokens=result.input_tokens if result else 0,
                output_tokens=result.output_tokens if result else 0,
                cost_usd=result.cost_usd if result else 0.0,
                usage_details={"provider": provider, "model": model},
                num_turns=1 if result else 0,
                account_key=account_key,
                created_at=now,
                started_at=now,
                finished_at=now,
            )
        )
        await s.commit()


def _paths(value) -> list[str]:
    return [p.rstrip("/") or p for p in value if isinstance(p, str)] if isinstance(value, list) else []


def need(f: storage.Forecast, settings: dict) -> int:
    """To get a little below the target, or, while it grows, to stay there for EARLY_HOURS."""
    below = storage.limit(settings, "storage_notify_percent") - storage.CLOSE_BELOW
    out = cleanup_service.need(f.total, f.total - f.used, below)
    if f.rate and f.rate > 0:
        out = max(out, int(f.rate * storage.EARLY_HOURS - (f.total * below / 100 - f.used)))
    return out
