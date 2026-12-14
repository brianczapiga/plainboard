"""Project statistics per day (UTC) and per agent, from what the board and the runs record anyway."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import median

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ..models import Account, Agent, Assignment, Landing, TrainStatus, AssignmentStatus, Comment, Conversation, FlowEvent, InboxItem, Message, Project, Run, RunStatus, RunTrigger, Task, TaskStatus, TaskTransition, Train, utcnow
from ..schemas import StatsAgent, StatsDay, StatsOut, StatsPeriod, StatsVersion, TokenProject, TokenUsageOut
from . import version as version_service
from . import limits, permissions, timing


async def overview(session: AsyncSession, project_id: int, days: int = 30, now: datetime | None = None) -> StatsOut:
    today = (now or utcnow()).date()
    since = datetime.combine(today - timedelta(days=days - 1), datetime.min.time())
    by_day = {d.date: d for d in (StatsDay(date=(today - timedelta(days=n)).isoformat()) for n in range(days - 1, -1, -1))}
    before = since - timedelta(days=days)  # the period right before, for comparison
    current, previous = StatsPeriod(), StatsPeriod()

    def period(at: datetime | None) -> StatsPeriod | None:
        return None if at is None or at < before else current if at >= since else previous

    transitions = await session.scalars(select(TaskTransition).where(TaskTransition.project_id == project_id).order_by(TaskTransition.at, TaskTransition.id))
    started: dict[int, datetime] = {}
    created: dict[int, datetime] = {}
    done_on: set[tuple[str, int]] = set()  # moved back and forth on one day: still one ticket
    cycles: list[float] = []
    for t in transitions:
        if t.from_status is None:
            created.setdefault(t.task_number, t.at)
        if t.status == TaskStatus.IN_PROGRESS:
            started.setdefault(t.task_number, t.at)
        day = by_day.get(t.at.date().isoformat())
        if day is None:
            key = (t.at.date().isoformat(), t.task_number)
            if t.status == TaskStatus.DONE and t.at >= before and key not in done_on:
                done_on.add(key)
                previous.tickets_done += 1
            continue
        if t.from_status is None:
            day.tickets_created += 1
        if t.status == TaskStatus.DONE and (day.date, t.task_number) not in done_on:
            done_on.add((day.date, t.task_number))
            day.tickets_done += 1
            current.tickets_done += 1
            cycles.append((t.at - started.get(t.task_number, created.get(t.task_number, t.at))).total_seconds())

    agents: dict[int, StatsAgent] = {}
    runs = await session.execute(
        select(Run.agent_id, Run.status, Run.created_at, Run.started_at, Run.finished_at, Run.input_tokens, Run.output_tokens, Run.cost_usd).where(
            Run.project_id == project_id, Run.created_at >= since
        )
    )
    for agent_id, status, created_at, started_at, finished_at, input_tokens, output_tokens, cost in runs:
        day = by_day.get(created_at.date().isoformat())
        agent = agents.setdefault(agent_id, StatsAgent(agent_id=agent_id))
        for item in (day, agent):
            if item is not None:
                item.runs += 1
                item.failed_runs += status == RunStatus.FAILED
                item.tokens += input_tokens + output_tokens
                item.cost_usd += cost
        if started_at and finished_at:
            agent.busy_seconds += int((finished_at - started_at).total_seconds())

    finished = await session.execute(
        select(Assignment.agent_id, func.count())
        .where(Assignment.project_id == project_id, Assignment.status == AssignmentStatus.DONE, Assignment.finished_at >= since)
        .group_by(Assignment.agent_id)
    )
    for agent_id, count in finished:
        agents.setdefault(agent_id, StatsAgent(agent_id=agent_id)).assignments_done = count

    # How fast work reaches the base branch, per day and for this period against the one before.
    took: dict[str, list[float]] = defaultdict(list)
    for created_at, merged_at in await session.execute(select(Landing.created_at, Landing.merged_at).where(Landing.project_id == project_id, Landing.merged_at >= before)):
        seconds = max((merged_at - created_at).total_seconds(), 0.0)
        for key in (merged_at.date().isoformat(), "current" if merged_at >= since else "previous"):
            took[key].append(seconds)
        period(merged_at).branches_landed += 1  # type: ignore[union-attr]
        if day := by_day.get(merged_at.date().isoformat()):
            day.branches_landed += 1
    for key, values in took.items():
        target = current if key == "current" else previous if key == "previous" else by_day.get(key)
        if target is not None:
            target.landing_seconds = int(median(values))
    checked = select(Train.status, Train.finished_at).where(Train.project_id == project_id, Train.size > 0, Train.finished_at >= before, Train.status.in_((TrainStatus.LANDED, TrainStatus.FAILED)))
    for status, finished_at in await session.execute(checked):
        for item in (period(finished_at), by_day.get(finished_at.date().isoformat())):
            if item is not None:
                item.check_runs += 1
                item.check_runs_failed += status == TrainStatus.FAILED
    done = select(Assignment.finished_at, Assignment.landing_id, Assignment.train_id).where(Assignment.project_id == project_id, Assignment.status == AssignmentStatus.DONE, Assignment.finished_at >= before)
    for finished_at, landing_id, train_id in await session.execute(done):
        for item in (period(finished_at), by_day.get(finished_at.date().isoformat())):
            if item is not None:
                item.assignments_done += 1
                item.repairs += landing_id is not None or train_id is not None
    current.cost_usd = round(sum(d.cost_usd for d in by_day.values()), 4)
    previous.cost_usd = round(await session.scalar(select(func.sum(Run.cost_usd)).where(Run.project_id == project_id, Run.created_at >= before, Run.created_at < since)) or 0.0, 4)
    versions = [StatsVersion(at=v["at"], commit=v["commit"]) for v in await version_service.history(session) if v["at"] >= since]
    for v in versions:
        if day := by_day.get(v.at.date().isoformat()):
            day.updates += 1

    open_tickets = await session.scalar(select(func.count()).select_from(Task).where(Task.project_id == project_id, Task.status != TaskStatus.DONE, Task.archived_at.is_(None)))
    return StatsOut(
        days=list(by_day.values()),
        agents=sorted(agents.values(), key=lambda a: a.runs, reverse=True),
        open_tickets=open_tickets or 0,
        median_cycle_seconds=int(median(cycles)) if cycles else None,
        current=current,
        previous=previous,
        versions=versions,
    )


SHELL_COMMAND = re.compile(r'"command": "((?:cd \S+ && )?)([\w./-]+)')
REPORT_TICKETS = 300


def _seconds(start: datetime | None, end: datetime | None) -> int:
    return int((end - start).total_seconds()) if start and end else 0


def _ratio(value: float, count: int) -> float | None:
    return round(value / count, 6) if count else None


def _metrics(item: dict) -> dict:
    context = item["input_tokens"] + item["cache_creation_tokens"] + item["cache_read_tokens"]
    return {
        **item,
        "cost_usd": round(item["cost_usd"], 6),
        "context_tokens": context,
        "estimated_context_per_turn": _ratio(item["context_with_turns"], item["turns"]),
        "mean_last_context": _ratio(item["last_context_sum"], item["runs_with_last_context"]),
        "mean_sampled_context": _ratio(item["context_sum"], item["samples"]),
        "cache_read_fraction": _ratio(item["cache_read_tokens"], context),
        "mean_fresh_start_context": _ratio(item["fresh_start_context"], item["fresh_starts_sampled"]),
    }


def _totals() -> dict:
    return dict.fromkeys((
        "runs", "failed", "turns", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
        "cost_usd", "busy_seconds", "wait_seconds", "job_wait_seconds", "runs_with_cost", "runs_without_tokens",
        "runs_with_last_context", "last_context_sum", "runs_without_turns", "context_with_turns", "samples", "context_sum", "peak_context", "fresh_starts_sampled",
        "fresh_start_context", "automatic_runs", "tool_calls", "tool_results", "preview_chars", "measured_results", "output_chars",
    ), 0)


def _add(item: dict, run: Run, outputs: Counter) -> None:
    details = run.usage_details or {}
    item["runs"] += 1
    item["failed"] += run.status == RunStatus.FAILED
    item["automatic_runs"] += run.started_at is not None and run.trigger in (RunTrigger.WAKE, RunTrigger.SCHEDULE, RunTrigger.CLEANUP)
    item["turns"] += run.num_turns
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cost_usd", "job_wait_seconds"):
        item[key] += getattr(run, key)
    item["runs_with_cost"] += run.cost_usd > 0
    context = run.input_tokens + run.cache_read_tokens + run.cache_creation_tokens
    item["runs_without_tokens"] += not (context or run.output_tokens)
    item["runs_without_turns"] += not run.num_turns
    if run.context_tokens:
        item["runs_with_last_context"] += 1
        item["last_context_sum"] += run.context_tokens
    if run.num_turns:
        item["context_with_turns"] += context
    item["samples"] += details.get("samples", 0)
    item["context_sum"] += details.get("context_sum", 0)
    item["peak_context"] = max(item["peak_context"], details.get("peak_context", 0))
    if details.get("first_context") and not details["resumed"]:
        item["fresh_starts_sampled"] += 1
        item["fresh_start_context"] += details["first_context"]
    item["busy_seconds"] += _seconds(run.started_at, run.finished_at)
    item["wait_seconds"] += _seconds(run.created_at, run.started_at)
    for key, value in outputs.items():
        item[key] += value


async def work_report(session: AsyncSession, project_id: int, days: int = 14) -> dict:
    """Two adjacent rolling windows. Attribute a run and all its tools to the start of the same run."""
    now = utcnow()
    since = now - timedelta(days=days)
    before = since - timedelta(days=days)
    agents = list(await session.scalars(select(Agent).where(Agent.project_id == project_id).order_by(Agent.id)))
    is_manager = {a.id: a.is_manager for a in agents}
    tools: dict[int, Counter] = defaultdict(Counter)
    shell: dict[int, Counter] = defaultdict(Counter)
    refused: dict[int, Counter] = defaultdict(Counter)
    by_tool: dict[str, Counter] = defaultdict(Counter)
    by_run: dict[int, Counter] = defaultdict(Counter)
    calls = await session.stream(
        select(Run.id, Run.created_at, Run.agent_id, Message.content, Message.meta)
        .join(Message, Message.run_id == Run.id)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Run.project_id == project_id, Run.created_at >= before, Run.created_at < now, Conversation.agent_id == Run.agent_id, Message.kind == "tool")
        .execution_options(yield_per=500)
    )
    async for run_id, at, agent_id, name, meta in calls:
        meta = meta or {}
        counts = Counter(tool_calls=1)
        if isinstance(meta.get("result"), str):
            counts.update(tool_results=1, preview_chars=len(meta["result"]))
        if isinstance(meta.get("output_chars"), int):
            counts.update(measured_results=1, output_chars=meta["output_chars"])
        by_run[run_id].update(counts)
        if at >= since:
            by_tool[name].update(counts)
            tools[agent_id][name] += 1
            if meta.get("is_error"):
                refused[agent_id][name] += 1
            if name == "Bash" and (found := SHELL_COMMAND.search(str(meta.get("input", "")))):
                shell[agent_id][found.group(2).rsplit("/", 1)[-1]] += 1

    periods = [_totals(), _totals()]
    by_agent = defaultdict(_totals)
    by_model = defaultdict(_totals)
    by_assignment = defaultdict(_totals)
    assignment_refs = {}
    by_trigger = defaultdict(_totals)
    by_ticket = defaultdict(lambda: {"manager": _totals(), "members": _totals()})
    by_day = {(since.date() + timedelta(days=n)).isoformat(): {**_totals(), "by_trigger": Counter(), "tickets_created": 0} for n in range(days + 1)}
    by_account = defaultdict(_totals)
    no_ticket = {"manager": _totals(), "members": _totals()}
    runs = select(Run).options(load_only(
        Run.agent_id, Run.trigger, Run.status, Run.task_id, Run.assignment_id, Run.account_key, Run.created_at, Run.started_at,
        Run.finished_at, Run.num_turns, Run.input_tokens, Run.output_tokens, Run.cache_read_tokens, Run.cache_creation_tokens,
        Run.cost_usd, Run.job_wait_seconds, Run.usage_details, Run.context_tokens,
    )).where(Run.project_id == project_id, Run.created_at >= before, Run.created_at < now)
    for run in await session.scalars(runs):
        outputs = by_run.get(run.id, Counter())
        _add(periods[run.created_at >= since], run, outputs)
        if run.created_at < since:
            continue
        details = run.usage_details or {}
        if run.assignment_id:
            assignment_refs[run.assignment_id] = (run.agent_id, run.task_id)
        day = by_day[run.created_at.date().isoformat()]
        day["by_trigger"][run.trigger] += 1
        side = "manager" if is_manager.get(run.agent_id) else "members"
        for item in (
            by_agent[run.agent_id], by_trigger[run.agent_id, run.trigger], by_account[run.account_key],
            by_model[details.get("provider"), details.get("model")], by_assignment[run.assignment_id],
            day, (by_ticket[run.task_id] if run.task_id else no_ticket)[side],
        ):
            _add(item, run, outputs)

    numbers = {t.id: t for t in await session.execute(select(Task.id, Task.number, Task.status).where(Task.project_id == project_id, Task.id.in_(list(by_ticket))))}
    assignment_rows = []
    for key, item in by_assignment.items():
        agent_id, task_id = assignment_refs.get(key, (None, None))
        task = numbers.get(task_id)
        assignment_rows.append({"assignment_id": key, "agent_id": agent_id, "ticket": task.number if task else None, **_metrics(item)})
    assignments: dict[int, list[Assignment]] = defaultdict(list)
    lengths = {"count": 0, "instruction_chars": 0, "result_chars": 0}
    statuses: Counter = Counter()
    for a in await session.scalars(select(Assignment).where(Assignment.project_id == project_id, Assignment.created_at >= since)):
        statuses[a.status] += 1
        lengths["count"] += 1
        lengths["instruction_chars"] += len(a.instructions)
        lengths["result_chars"] += len(a.result or "")
        if a.task_id:
            assignments[a.task_id].append(a)
    moves: dict[int, list[str]] = defaultdict(list)
    done_by_day = defaultdict(set)
    last_status = [{}, {}]
    transitions = select(TaskTransition).where(
        TaskTransition.project_id == project_id, TaskTransition.at >= before, TaskTransition.at < now
    ).order_by(TaskTransition.at, TaskTransition.id)
    for t in await session.scalars(transitions):
        last_status[t.at >= since][t.task_number] = t.status
        if t.at >= since:
            moves[t.task_number].append(t.status)
            date = t.at.date().isoformat()
            if t.from_status is None:
                by_day[date]["tickets_created"] += 1
            if t.status == TaskStatus.DONE:
                done_by_day[date].add(t.task_number)

    summaries = [defaultdict(Counter), defaultdict(Counter)]

    def summary(at: datetime, agent_id: int | None, kind: str, data: dict) -> None:
        counts = summaries[at >= since][agent_id, kind, data.get("model")]
        counts["count"] += 1
        if kind in ("conversation", "ticket"):
            counts["with_usage"] += "input_tokens" in data
            counts["with_cost"] += bool(data.get("cost_usd"))
            counts["calls"] += data.get("calls", int(kind == "ticket"))
            for key in ("input_tokens", "output_tokens", "cost_usd"):
                counts[key] += data.get(key, 0)

    markers = select(Conversation.agent_id, Message.created_at, Message.meta).join(
        Conversation, Conversation.id == Message.conversation_id
    ).where(Conversation.agent_id.in_(list(is_manager)), Message.kind == "summary", Message.created_at >= before, Message.created_at < now)
    for agent_id, at, meta in await session.execute(markers):
        kind = "fresh" if meta.get("fresh") else "provider" if meta.get("provider") else "conversation"
        summary(at, agent_id, kind, meta)
    states = select(FlowEvent.agent_id, FlowEvent.at, FlowEvent.data).where(
        FlowEvent.project_id == project_id, FlowEvent.kind == "ticket.state_written", FlowEvent.at >= before, FlowEvent.at < now
    )
    for agent_id, at, data in await session.execute(states):
        summary(at, agent_id, "ticket", data)

    def period(index: int, start: datetime, end: datetime) -> dict:
        item = _metrics(periods[index])
        done = sum(status == TaskStatus.DONE for status in last_status[index].values())
        cost = item["cost_usd"] + sum(row["cost_usd"] for row in summaries[index].values())
        return {
            "from": start.isoformat() + "Z", "until": end.isoformat() + "Z", **item,
            "tickets_completed": done,
            "reported_usd_including_summaries": round(cost, 6),
            "reported_usd_per_completed_ticket": _ratio(cost, done) if cost else None,
            "context_per_completed_ticket": _ratio(item["context_tokens"], done) if item["context_tokens"] else None,
            "turns_per_completed_ticket": _ratio(item["turns"], done) if item["turns"] else None,
            "summaries": [{"agent_id": agent, "kind": kind, "model": model, **counts} for (agent, kind, model), counts in summaries[index].items()],
        }

    # Comments by who wrote them (reports are no comments: many of them on a ticket are noise).
    comments: dict[int, dict[str, int]] = defaultdict(dict)
    written = select(Comment.task_id, Comment.author_kind, func.count()).join(Task, Task.id == Comment.task_id).where(Task.project_id == project_id, Comment.created_at >= since)
    for task_id, kind, count in await session.execute(written.group_by(Comment.task_id, Comment.author_kind)):
        comments[task_id][kind] = count
    # Updates: how many agents got, and how long one lay there before a turn read it.
    read_after = [
        _seconds(created, consumed)
        for created, consumed in await session.execute(select(InboxItem.created_at, InboxItem.consumed_at).where(InboxItem.agent_id.in_(list(is_manager)), InboxItem.created_at >= since))
        if consumed
    ]
    events = dict((await session.execute(select(FlowEvent.kind, func.count()).where(FlowEvent.project_id == project_id, FlowEvent.at >= since).group_by(FlowEvent.kind))).all())
    trains = list(await session.scalars(select(Train).where(Train.project_id == project_id, Train.created_at >= since).order_by(Train.id.desc()).limit(REPORT_TICKETS)))

    tickets = []
    for task_id, sides in by_ticket.items():
        task = numbers.get(task_id)
        work = assignments.get(task_id, [])
        tickets.append(
            {
                "ticket": task.number if task else None,
                "status": task.status if task else "deleted",
                "moves": moves.get(task.number, []) if task else [],
                "assignments": len(work),
                "assigned_agents": len({a.agent_id for a in work}),
                "comments": comments.get(task_id, {}),
                "manager": _metrics(sides["manager"]),
                "members": _metrics(sides["members"]),
            }
        )
    tickets.sort(key=lambda t: t["manager"]["cost_usd"] + t["members"]["cost_usd"], reverse=True)

    project = await session.get(Project, project_id)
    allowed = await permissions.account_ids(session, project) if project else set()
    accounts = {a.key: a for a in await session.scalars(select(Account).where(Account.id.in_(allowed or set())))}
    quotas = await limits.reported_usage(session, since.date().isoformat())
    time = await timing.overview(session, project_id, days * 24, now)
    return {
        "generated_at": now.isoformat() + "Z",
        "project_id": project_id,
        "measurement": {
            "runs": "Grouped by creation time. Each breakdown is a separate view of the same runs. Null model means unknown or mixed.",
            "turns": "Reported model steps or one per completion. Context estimates divide all input including reads and writes by steps for runs with steps.",
            "samples": "Provider context events. Fresh starts are first samples without session resume. Cache writes include ordinary growth too.",
            "automatic_runs": "Started wake, schedule and cleanup runs.",
            "tools": "Preview characters may be clipped. Output characters count only measured runner text before preview clipping. Neither is additional token usage.",
            "summaries": "Applied conversation and saved ticket summaries are separate from runs. Fresh resets and provider markers add no usage.",
            "cost_usd": "Reported USD values, possibly partial. Zero can mean unreported. Neither invoices nor subscription consumption.",
            "tickets_completed": "Unique tickets moved to done and still done at window end. Ratios use all project work in the window, not lifetime ticket costs.",
            "quota": "Last reported account-wide fractions and available daily growth of weekly limits. Windows overlap. Missing days are unknown.",
        },
        "current": period(1, since, now),
        "previous": period(0, before, since),
        "models": [{"provider": provider, "model": model, **_metrics(item)} for (provider, model), item in by_model.items()],
        "tool_outputs": by_tool,
        "by_assignment": assignment_rows,
        "days": days,
        "agents": [
            {
                "id": a.id,
                "name": a.name,
                "role": a.role,
                "manager": a.is_manager,
                "enabled": a.enabled,
                "provider": a.provider,
                "model": a.model,
                "effort": a.effort,
                "toolset": a.toolset,
                "instruction_chars": len(a.instructions),
                "usage": _metrics(by_agent[a.id]),
                "by_trigger": {trigger: _metrics(item) for (agent_id, trigger), item in by_trigger.items() if agent_id == a.id},
                "tool_calls": dict(tools[a.id].most_common()),
                "tool_errors": dict(refused[a.id].most_common()),
                "shell_programs": dict(shell[a.id].most_common(40)),
            }
            for a in agents
        ],
        "tickets": tickets[:REPORT_TICKETS],
        "tickets_left_out": max(len(tickets) - REPORT_TICKETS, 0),
        "without_ticket": {side: _metrics(item) for side, item in no_ticket.items()},
        "assignments": {"by_status": dict(statuses), **lengths},
        "updates": {"count": len(read_after), "median_seconds_until_read": int(median(read_after)) if read_after else 0},
        # What PlainBoard did by itself (services/flow_log.py), and every check run for landing, newest first.
        "flow_events": events,
        "trains": [
            {"id": t.id, "status": t.status, "mode": t.mode, "branches": t.size, "repaired_group": t.group_no is not None, "check_seconds": t.check_seconds, "started_at": t.created_at.isoformat() + "Z"}
            for t in trains
        ],
        # Work against waiting. Never include command arguments.
        "time": {
            "work_seconds": time.work,
            "waiting_seconds": time.waiting,
            "queued_seconds": time.queued,
            "assignments_finished": time.finished,
            "assignment_median_seconds": time.median_total,
            "assignment_median_work_seconds": time.median_work,
            "slow_commands": [{"command": c.command.split()[0].rsplit("/", 1)[-1] if re.match(r"^[\w./-]+(?: |$)", c.command) else "other", "runs": c.runs, "median_seconds": c.median, "total_seconds": c.total} for c in time.commands[:15]],
            "repeated_slow_runs": len(time.loops),
            # Landing: finished branches are checked together, so check runs should be far fewer than branches.
            "landing_check_runs": time.check_rounds,
            "landing_check_runs_failed": time.check_failed,
            "landing_check_run_seconds": time.check_median,
            "branches_landed": time.branches_landed,
        },
        "per_day": [{"date": date, "tickets_done": len(done_by_day[date]), **_metrics(item)} for date, item in by_day.items()],
        "accounts": [
            {
                "label": accounts[key].label if key in accounts else "unknown",
                "provider": accounts[key].provider if key in accounts else None,
                "sign_in": accounts[key].auth_mode if key in accounts else None,
                "quota": quotas.get(key) if key in accounts and accounts[key].enabled and accounts[key].auth_mode != "api_key" else None,
                **_metrics(item),
            }
            for key, item in by_account.items()
        ],
    }


async def tokens(session: AsyncSession, project_ids: set[int] | None, days: int = 30, now: datetime | None = None) -> TokenUsageOut:
    """Tokens and cost of these projects (None: all) per day and in total, to compare them (Settings, Usage)."""
    today = (now or utcnow()).date()
    since = datetime.combine(today - timedelta(days=days - 1), datetime.min.time())
    dates = [(today - timedelta(days=n)).isoformat() for n in range(days - 1, -1, -1)]
    index = {d: i for i, d in enumerate(dates)}
    query = select(Project.id, Project.name)
    if project_ids is not None:
        query = query.where(Project.id.in_(project_ids or {-1}))
    out = {pid: TokenProject(id=pid, name=name, tokens=[0] * days, costs=[0.0] * days) for pid, name in await session.execute(query)}
    if not out:
        return TokenUsageOut(days=dates, projects=[])
    rows = await session.execute(
        select(Run.project_id, Run.created_at, Run.input_tokens, Run.output_tokens, Run.cache_read_tokens, Run.cache_creation_tokens, Run.cost_usd).where(
            Run.created_at >= since, Run.project_id.in_(list(out))
        )
    )
    for pid, created_at, inp, outp, cache_read, cache_creation, cost in rows:
        item, day = out[pid], index.get(created_at.date().isoformat())
        if day is None:
            continue
        item.runs += 1
        item.input_tokens += inp or 0
        item.output_tokens += outp or 0
        item.cache_read_tokens += cache_read or 0
        item.cache_creation_tokens += cache_creation or 0
        item.cost_usd += cost or 0.0
        item.tokens[day] += (inp or 0) + (outp or 0)
        item.costs[day] += cost or 0.0
    projects = [p for p in out.values() if p.runs]
    for p in projects:
        p.cost_usd = round(p.cost_usd, 4)
        p.costs = [round(c, 4) for c in p.costs]
    projects.sort(key=lambda p: (-p.cost_usd, -(p.input_tokens + p.output_tokens), p.name.lower()))
    return TokenUsageOut(days=dates, projects=projects)
