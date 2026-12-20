"""Context management: session reuse, compression with a cheap model, fresh-session bootstrapping.

Every turn re-reads its whole context, so the context is kept as small as the work allows. A member's
context belongs to a piece of work: an assignment for another ticket starts a new session without the
earlier conversation (``new_topic``). Within a piece of work, and for the manager, turns resume the
provider session (prompt caching, full tool history). At the configured limit, or earlier when
the savings justify rebuilding the cache, older messages are summarized with the agent's summary model; the provider session is dropped
and the next turn starts fresh with system prompt + summary + the last few messages verbatim.

The summary is made in the background after a turn (``RunManager._compress_later``): the agent stays
free, a turn that starts meanwhile goes on in the old session. Only the agent's next turn change takes
the summary over (``take_summary``), with everything said since its start verbatim, so nothing is lost
and nothing races with a running turn. Only past ``hard_limit`` does the next turn wait for it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from plainboard_protocol import CompletionSpec
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_config
from ..events import bus
from ..models import Agent, Assignment, AssignmentStatus, Conversation, Message, Project, Run
from ..schemas import MessageOut
from ..services import agents as agent_service
from ..services import mentions as mention_service
from ..services import notes as notes_service
from ..services import own_notes as own_note_service
from ..services import repositories as repo_service
from ..services import permissions
from ..services import accounts as account_service
from ..services import settings as settings_service
from ..services import todos as todo_service
from ..services import scratchpad as scratchpad_service
from ..services.util import truncate
from . import prompts

log = logging.getLogger(__name__)

CHUNK_CHARS = 200_000
# Compression only pays off once the conversation itself has grown; the fixed base context
# (system prompt, tool definitions, memory) cannot be compressed.
MIN_GROWTH_TOKENS = 4000
EARLY_FROM = 80_000
CONDENSE_PASSES = 2
# A memory this far past its budget (one from before it had one) is shortened before the next fresh session.
OVERSIZED_SUMMARY = 2 * prompts.SUMMARY_MAX_CHARS


def should_compress(context_tokens: int, base_tokens: int, limit: int) -> bool:
    return context_tokens >= limit and context_tokens - base_tokens >= MIN_GROWTH_TOKENS


def hard_limit(limit: int) -> int:
    """Up to here a turn goes on in the old session while its summary is still being made; beyond it the
    next turn waits for the summary. The provider compacts a session that outgrows its window itself."""
    return limit + limit // 2


@dataclass
class Summary:
    """A summary made in the background, taken over at the agent's next turn change. It extends the
    conversation's memory as it was when it began (``base_until``, ``base_summary``)."""

    text: str
    until_id: int
    base_until: int
    base_summary: str | None
    tokens_before: int
    model: str
    cost: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    calls: int = 0


@dataclass
class Turn:
    system_prompt: str
    prompt: str
    resume_session_id: str | None
    briefing_changes: list[str] = field(default_factory=list)  # sections sent as an update this turn


def workspace_path(project: Project, agent: Agent) -> str:
    root = get_config().workspaces_root
    if project.workspace_path:  # shared folder, e.g. a bind-mounted local project directory
        return f"{root}/{project.workspace_path}"
    return f"{root}/{project.slug}/{agent.slug}"


def estimate_tokens(text: str) -> int:
    return len(text) // 4


def render_message(message: Message) -> str:
    if message.kind == "tool":
        meta = message.meta or {}
        args = truncate(str(meta.get("input", "")), 300)
        result = truncate(str(meta.get("result", "")), 400)
        flag = " (error)" if meta.get("is_error") else ""
        return f"[tool] {meta.get('name', message.content)} {args} -> {result}{flag}"
    inbox = (message.meta or {}).get("inbox")
    prefix = ("[updates] " + " | ".join(inbox) + "\n") if inbox else ""
    return f"{prefix}[{message.role}] {prompts.with_attachments(message.content, (message.meta or {}).get('attachments'))}"


def worth_compressing(agent: Agent, conv: Conversation, run: Run, messages: list[Message], recent: list[Message], chunks: list[str]) -> bool:
    """Compare likely savings with the summary and cold start, in approximate uncached input tokens."""
    tools = [m for m in messages if m.kind == "tool"]
    tool_chars = sum(len(str((m.meta or {}).get("result", ""))) + len(str((m.meta or {}).get("input", ""))) for m in tools)
    text_chars = sum(len(m.content) for m in messages if m.kind == "text")
    tool_share = tool_chars / max(1, tool_chars + text_chars)
    size = conv.context_tokens
    growth = size - conv.session_base_tokens

    # Tool-heavy history and a small fixed prefix favour the lower end of each range.
    if agent.is_manager:
        low, high = EARLY_FROM, 120_000
    else:
        # Keep the working history during repeated failures. A long investigation is expensive to reconstruct.
        if sum(bool((m.meta or {}).get("is_error")) for m in tools[-12:]) >= 2:
            return False
        large = len(tools) >= 30 or text_chars >= 40_000 or len({m.run_id for m in messages}) >= 4
        low, high = (150_000, 250_000) if large else (EARLY_FROM, 150_000)
    if size < high - (high - low) * tool_share * growth / size:
        return False

    # A manager keeps its session across tickets. For an open assignment count only a fraction of
    # the last turn's calls: the next turn may just read a job result and finish.
    reads = min(8, 3 + run.num_turns) if agent.is_manager else min(4, 1 + run.num_turns // 4)
    inputs = run.input_tokens + run.cache_read_tokens + run.cache_creation_tokens
    cached = run.cache_read_tokens / inputs if inputs else 1.0
    read_weight = 1 - 0.9 * cached  # assume a warm read costs a tenth of a cold one
    memory = estimate_tokens(conv.summary or "")
    retained = sum(min(len(m.content), prompts.RECENT_MESSAGE_CHARS) for m in recent) // 4
    # Allow 2k extra tokens of memory per rewrite and charge output at five times input.
    rewrite = sum(estimate_tokens(chunk) for chunk in chunks) + len(chunks) * (memory + 5 * 2000)
    rebuilt = conv.session_base_tokens + retained + 2000
    return (size - rebuilt) * reads * read_weight > rewrite + rebuilt * cached


class ContextManager:
    def __init__(self, runners):
        self.runners = runners  # orchestration/runners.Runners: a summary is made on the project's runner
        self.summarizing: dict[int, asyncio.Task[None]] = {}  # agent -> its summary being made in the background
        self.holding: set[int] = set()  # agents past the hard limit: their next turn waits for that summary
        self.ready: dict[int, Summary] = {}  # agent -> its summary, taken over at its next turn change
        self.carry: set[int] = set()  # agents whose next fresh session gets all messages since their summary verbatim
        self.early_checks: dict[int, tuple[int, int]] = {}  # agent -> (summary boundary, size at last check)

    def consider_early(self, agent: Agent, conv: Conversation, run: Run) -> bool:
        size = conv.context_tokens
        if not get_config().adaptive_compression or not conv.provider_session_id or not (agent.is_manager or run.assignment_id):
            return False
        if size < EARLY_FROM or not 0 < conv.session_base_tokens <= size // 2:
            return False
        # Do not keep scanning the same history or retry a failed summary every turn.
        boundary, previous = self.early_checks.get(agent.id, (0, 0))
        if boundary == conv.summary_until_message_id and size < previous + 10_000:
            return False
        self.early_checks[agent.id] = (conv.summary_until_message_id, size)
        return True

    async def _uncovered(self, session: AsyncSession, conv: Conversation, *, before_id: int | None, text_only: bool) -> list[Message]:
        q = select(Message).where(Message.conversation_id == conv.id, Message.id > conv.summary_until_message_id)
        q = q.where(Message.kind == "text") if text_only else q.where(Message.kind.in_(("text", "tool")))
        if before_id is not None:
            q = q.where(Message.id < before_id)
        return list((await session.scalars(q.order_by(Message.id))).all())

    async def build_turn(
        self, session: AsyncSession, *, project: Project, agent: Agent, conv: Conversation, text: str, message_id: int, scratchpad: str | None = None
    ) -> Turn:
        """``scratchpad``: that of the agent's open assignment. A fresh session (after compression) gets
        it verbatim, so it survives every compression."""
        # The doc sites' agents are hidden: each sees only itself of them.
        team = [a for a in await agent_service.list_for_project(session, project.id) if a.doc_site_id is None or a.id == agent.id]
        pinned = await notes_service.pinned(session, project.id)
        own_notes = await own_note_service.for_agent(session, agent.id)
        workspace = workspace_path(project, agent)
        project_repos = await repo_service.list_for_project(session, project.id)
        repos_by_agent = {a.id: [r.name for r in repo_service.accessible(a, project_repos)] for a in team} if project_repos else None
        secrets = [(s.name, s.description) for s in await permissions.secrets(session, project)]
        people = [(u.username, u.name) for u in await mention_service.people(session, project.id)]
        # The task list is volatile, so it never enters the (cached) system prompt: it goes into the turn,
        # and within a session only when it changed since the agent last saw it.
        todo_items, todo_total = await todo_service.page(session, project.id, agent_id=agent.id, limit=prompts.TODO_PREVIEW)
        todos = prompts.todo_block(todo_items, todo_total)
        await self.take_summary(session, agent, conv)

        def sections() -> dict[str, str]:
            return prompts.system_prompt_sections(
                project,
                agent,
                team,
                pinned,
                workspace,
                memory=conv.summary,
                my_repos=repo_service.accessible(agent, project_repos),
                project_repos=project_repos,
                repos_by_agent=repos_by_agent,
                secrets=secrets,
                own_notes=own_notes,
                people=people,
            )

        if conv.provider_session_id and not conv.system_prompt:
            # Session from before prompts were frozen: adopt the current briefing and keep the session.
            current = sections()
            conv.system_prompt, conv.prompt_sections, conv.session_sections = prompts.join_sections(current), current, current
            await session.commit()
        if conv.provider_session_id and conv.system_prompt:
            # Keep the frozen system prompt (prompt cache stays valid); send only what changed.
            current = sections()
            update, changed = prompts.briefing_update(conv.prompt_sections or {}, current)
            todo_note = ""
            if todos != (conv.todos_shown or ""):
                todo_note, conv.todos_shown = todos or prompts.TODOS_CLEARED, todos
            if changed:
                conv.prompt_sections = current
            if changed or todo_note:
                await session.commit()
            prompt = "\n\n".join(part for part in (update, todo_note, text) if part)
            return Turn(conv.system_prompt, prompt, conv.provider_session_id, changed)

        uncovered = await self._uncovered(session, conv, before_id=message_id, text_only=True)
        # After a summary made in the background: what was said while it was made is not in it.
        carried = agent.id in self.carry
        self.carry.discard(agent.id)
        if carried:
            keep = len(uncovered)
        else:
            keep = agent.keep_recent_messages
            if len(uncovered) > keep:
                await self.compress(session, agent, conv, before_id=message_id)
                uncovered = await self._uncovered(session, conv, before_id=message_id, text_only=True)
            elif len(conv.summary or "") > OVERSIZED_SUMMARY:
                try:
                    await self.compress(session, agent, conv, before_id=message_id)
                except Exception as exc:  # the turn still goes on with the long memory
                    log.warning("Shortening the memory of agent %s failed: %s", agent.id, str(exc)[:200])
                uncovered = await self._uncovered(session, conv, before_id=message_id, text_only=True)
        recent = [(m.role, prompts.with_attachments(m.content, (m.meta or {}).get("attachments"))) for m in uncovered[-keep:]] if keep else []
        # New session (first turn or after compression): fresh briefing with the current state.
        current = sections()
        conv.system_prompt = prompts.join_sections(current)
        conv.prompt_sections = current
        conv.session_sections = current
        conv.todos_shown = todos
        await session.commit()
        head = "\n\n".join(part for part in (scratchpad_service.block(scratchpad), todos, text) if part)
        return Turn(conv.system_prompt, prompts.fresh_session_prompt(recent, head), None)

    @staticmethod
    async def new_topic(session: AsyncSession, conv: Conversation, topic: str, *, before_id: int) -> Message | None:
        """Start a member's next piece of work with a fresh context: nothing is summarized, the earlier
        conversation is simply not carried along. What must outlive it is in the member's own notes, the
        project notes, the ticket and the repository. Returns the marker for the chat, if there was a
        session to end."""
        marker = None
        if conv.provider_session_id or conv.summary:
            marker = Message(conversation_id=conv.id, role="system", kind="summary", content="", meta={"tokens_before": conv.context_tokens, "fresh": True})
            session.add(marker)
            conv.compressions += 1
        last = await session.scalar(select(func.max(Message.id)).where(Message.conversation_id == conv.id, Message.id < before_id))
        conv.provider_session_id, conv.summary, conv.context_tokens = None, None, 0
        conv.summary_until_message_id = max(conv.summary_until_message_id, last or 0)
        conv.session_topic = topic
        await session.commit()
        return marker

    @staticmethod
    def provider_compacted(conv: Conversation, tokens_before: int) -> Message:
        """Record a compaction done by the provider itself. The session continues, but briefing
        updates from it may be lost: the next turn re-sends what differs from the frozen prompt."""
        conv.prompt_sections = {k: v for k, v in (conv.session_sections or {}).items() if k != "_tools"}
        conv.todos_shown = None
        conv.compressions += 1
        return Message(conversation_id=conv.id, role="system", kind="summary", content="", meta={"tokens_before": tokens_before, "provider": True})

    async def compress(self, session: AsyncSession, agent: Agent, conv: Conversation, *, before_id: int | None = None) -> bool:
        """Summarize everything except the last ``keep_recent_messages`` text messages and drop the session."""
        summary = await self.summarize(session, agent, conv, before_id=before_id)
        if summary is None:
            conv.provider_session_id = None
            await session.commit()
            return False
        await self._apply(session, agent, conv, summary)
        return True

    async def summarize(self, session: AsyncSession, agent: Agent, conv: Conversation, *, before_id: int | None = None, early_run_id: int | None = None) -> Summary | None:
        """Make the summary; nothing of the conversation is changed. None: nothing to summarize."""
        early_run = None
        if early_run_id is not None:
            early_run = await session.get(Run, early_run_id)
            if not early_run:
                return None
            if not agent.is_manager:
                assignment = await session.get(Assignment, early_run.assignment_id) if early_run.assignment_id else None
                if not assignment or assignment.status != AssignmentStatus.RUNNING or assignment.landing_id or assignment.train_id:
                    return None
        messages = await self._uncovered(session, conv, before_id=before_id, text_only=False)
        texts = [m for m in messages if m.kind == "text"]
        keep = agent.keep_recent_messages
        cutoff = texts[-keep].id if keep and len(texts) > keep else None
        to_summarize = [m for m in messages if cutoff is None or m.id < cutoff]
        if not to_summarize and (early_run or len(conv.summary or "") <= OVERSIZED_SUMMARY):
            return None
        # Never pull a new turn into an early summary or consume the requested verbatim tail.
        if early_run and (messages[-1].run_id != early_run.id or len(texts) <= keep):
            return None
        chunks = self._chunks([render_message(m) for m in to_summarize])
        if early_run and not worth_compressing(agent, conv, early_run, messages, texts[-keep:] if keep else [], chunks):
            return None
        values = await settings_service.get_all(session)
        account = await account_service.pick(session, agent.provider, agent, conv, model=agent.summary_model, where=self.runners.where(agent.project_id))
        credentials = settings_service.credentials(values, account=account_service.fields(account))
        out = Summary(
            text=conv.summary or "",
            until_id=to_summarize[-1].id if to_summarize else conv.summary_until_message_id,
            base_until=conv.summary_until_message_id,
            base_summary=conv.summary,
            tokens_before=conv.context_tokens,
            model=agent.summary_model,
        )
        provider, project_id, effort = agent.provider, agent.project_id, agent.summary_effort or values["default_summary_effort"] or None
        await session.commit()  # no transaction stays open while the summary model works

        async def complete(system_prompt: str, prompt: str) -> str:
            result = await self.runners.of(project_id).complete(
                CompletionSpec(provider=provider, model=out.model, system_prompt=system_prompt, prompt=prompt, credentials=credentials, effort=effort)
            )
            out.calls += 1
            out.cost += result.cost_usd
            out.tokens_in += result.input_tokens
            out.tokens_out += result.output_tokens
            return result.text.strip()

        summary = conv.summary or ""
        for chunk in chunks:
            summary = prompts.keep_standing_instructions(summary, await complete(prompts.SUMMARY_SYSTEM, prompts.summary_prompt(summary, chunk)))
        # Past its budget the memory is shortened by itself, keeping the user's standing instructions.
        for _ in range(CONDENSE_PASSES):
            if len(summary) <= prompts.SUMMARY_MAX_CHARS:
                break
            shorter = prompts.keep_standing_instructions(summary, await complete(prompts.CONDENSE_SYSTEM, prompts.condense_prompt(summary)))
            if len(shorter) >= len(summary) or not shorter.strip():
                break
            summary = shorter
        out.text = summary
        return out

    async def take_summary(self, session: AsyncSession, agent: Agent, conv: Conversation) -> bool:
        """Take over the summary made in the background, if one is ready and still extends the memory as it
        is (a new piece of work or another compression since: it is dropped). Only while the agent is
        busy, so no turn of it runs. The next fresh session gets everything said since it began verbatim."""
        summary = self.ready.pop(agent.id, None)
        if summary is None or (summary.base_until, summary.base_summary) != (conv.summary_until_message_id, conv.summary):
            return False
        await self._apply(session, agent, conv, summary)
        self.carry.add(agent.id)
        return True

    async def _apply(self, session: AsyncSession, agent: Agent, conv: Conversation, summary: Summary) -> None:
        recent = [m for m in await self._uncovered(session, conv, before_id=None, text_only=True) if m.id > summary.until_id]
        recent_chars = sum(min(len(m.content), prompts.RECENT_MESSAGE_CHARS) for m in recent) if agent.keep_recent_messages or agent.id in self.carry else 0
        conv.summary = summary.text
        conv.summary_until_message_id = summary.until_id
        conv.provider_session_id = None
        conv.compressions += 1
        conv.context_tokens = estimate_tokens(summary.text) + recent_chars // 4
        conv.total_cost_usd += summary.cost
        conv.total_input_tokens += summary.tokens_in
        conv.total_output_tokens += summary.tokens_out
        marker = Message(
            conversation_id=conv.id,
            role="system",
            kind="summary",
            content=summary.text,
            meta={
                "tokens_before": summary.tokens_before, "covered_until": summary.until_id, "model": summary.model,
                "calls": summary.calls, "input_tokens": summary.tokens_in, "output_tokens": summary.tokens_out, "cost_usd": summary.cost,
            },
        )
        session.add(marker)
        await session.commit()
        bus.publish(agent.project_id, "message.created", MessageOut.model_validate(marker))
        await agent_service.publish(session, agent)
        log.info("Compressed conversation of agent %s (%s tokens before)", agent.id, summary.tokens_before)

    @staticmethod
    def _chunks(lines: list[str]) -> list[str]:
        chunks, current, size = [], [], 0
        for line in lines:
            if current and size + len(line) > CHUNK_CHARS:
                chunks.append("\n".join(current))
                current, size = [], 0
            current.append(line[:CHUNK_CHARS])
            size += len(line)
        if current:
            chunks.append("\n".join(current))
        return chunks
