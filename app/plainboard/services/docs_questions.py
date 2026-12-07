"""What visitors ask a doc site's assistant (#225; the turn itself: orchestration/docs_assistant.py).

Every question is stored with its answer (cut to ``ANSWER_CHARS``), how it ended (``STATUSES``), how long it took,
its tokens, cost and model, the version, language and page the visitor read. No address is kept: the visitor and
the conversation are keyed hashes (``keyed``, with the installation's secret key), enough to count them. A question
refused by a limit is stored too, at most ``LIMIT_ROWS`` a day per site. Kept ``DocSite.assistant_keep_days`` (90),
then deleted by the cleanup watcher (``purge``); the bytes count to the project's storage (``storage``).

The statistics (``stats``) are for people who write the site and, through ``doc_assistant_stats``, its manager:
questions, conversations and visitors per day, cost per day against the site's cap, the share declined or failed,
the most frequent topics and the latest questions. Topics group questions about the same thing without a model
call: by their vector where semantic search runs (embedded locally when stored), else by shared words.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

import numpy as np
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import security
from ..models import DocQuestion, DocSite, Project, utcnow
from ..schemas import DocAssistantDayOut, DocAssistantStatsOut, DocAssistantTopicOut, DocQuestionOut
from .errors import NotFound
from .idea_neighbours import Words

log = logging.getLogger(__name__)

ANSWER_CHARS = 4000
STATUSES = ("answered", "declined", "blocked", "error", "limit", "cancelled")  # blocked: by its check (#226, services/docs_check.py)
LIMIT_ROWS = 500  # questions refused by a limit stored per site and day: an abuser does not fill the database
NO_ANSWER = "[[no-answer]]"  # the assistant ends an answer with it when the documentation does not answer (not shown)
TOPIC_POOL = 400  # the latest questions of the period grouped into topics
TOPICS = 10
WORD_SIMILARITY = 0.5  # cosine of shared words from which two questions are about the same thing
_MARKER = re.compile(r"\s*\[\[no-answer\]\]\s*")


def keyed(value: str, purpose: str) -> str:
    """A visitor's address or a conversation's id as a keyed hash: counted, never read back."""
    key = (security._key or "plainboard").encode()
    return hmac.new(key, f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()[:24]


def strip_marker(text: str) -> tuple[str, bool]:
    """The visitor's text without the no-answer marker, and whether it was there."""
    if NO_ANSWER not in text:
        return text, False
    return _MARKER.sub(" ", text).strip(), True


@dataclass
class Asked:
    """One question as the assistant met it: everything the row needs."""

    site_id: int
    project_id: int
    question: str
    visitor: str = ""  # already keyed
    conversation: str = ""  # already keyed
    release_id: int | None = None
    release: str = ""
    lang: str = ""
    page: str = ""
    at: datetime = field(default_factory=utcnow)


async def _vector(session: AsyncSession, project_id: int, text: str) -> tuple[bytes | None, str]:
    """The question's meaning where semantic search runs for the project and its model is loaded; never loads it."""
    from . import search as search_service

    try:
        project = await session.get(Project, project_id)
        if project is None or not await search_service.enabled(session, project):
            return None, ""
        model = await search_service.embedder(session)
        if model.state != "ready":
            return None, ""
        vector = await model.query(text)
        return np.asarray(vector, dtype=np.float16).tobytes(), model.name
    except Exception as exc:  # the question is stored anyway
        log.warning("Doc question not embedded: %s", exc)
        return None, ""


async def record(
    session: AsyncSession, asked: Asked, *, status: str, answer: str = "", seconds: float = 0.0, input_tokens: int = 0, output_tokens: int = 0,
    cost_usd: float = 0.0, model: str = "", category: str = "", check_error: str = "",
) -> DocQuestion | None:  # fmt: skip
    """Stores a question (not committed). A limit's refusal only up to ``LIMIT_ROWS`` a day per site."""
    if status == "limit":
        since = datetime.combine(utcnow().date(), time())
        count = await session.scalar(select(func.count()).where(DocQuestion.site_id == asked.site_id, DocQuestion.status == "limit", DocQuestion.at >= since))
        if (count or 0) >= LIMIT_ROWS:
            return None
    answer = answer[:ANSWER_CHARS]
    vector, vector_model = (None, "") if status == "limit" else await _vector(session, asked.project_id, asked.question)
    row = DocQuestion(
        project_id=asked.project_id, site_id=asked.site_id, release_id=asked.release_id, release=asked.release[:80], lang=asked.lang[:20],
        page=asked.page[:500], at=asked.at, conversation=asked.conversation, visitor=asked.visitor, question=asked.question, answer=answer,
        status=status, seconds=round(seconds, 2), input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost_usd, model=model[:100],
        vector=vector, vector_model=vector_model, category=category[:40], check_error=check_error[:300],
        size=len(asked.question.encode()) + len(answer.encode()) + len(asked.page) + len(vector or b"") + 200,
    )  # fmt: skip
    session.add(row)
    return row


async def purge(session: AsyncSession, now: datetime | None = None) -> int:
    """Questions past their site's retention go. Returns how many."""
    now = now or utcnow()
    gone = 0
    for site_id, days in (await session.execute(select(DocSite.id, DocSite.assistant_keep_days))).all():
        result = await session.execute(delete(DocQuestion).where(DocQuestion.site_id == site_id, DocQuestion.at < now - timedelta(days=max(1, days or 90))))
        gone += result.rowcount or 0
    await session.commit()
    return gone


async def storage(session: AsyncSession) -> dict[int, int]:
    """Bytes the stored questions of each project take in the database."""
    rows = await session.execute(select(DocQuestion.project_id, func.sum(DocQuestion.size)).group_by(DocQuestion.project_id))
    return {pid: int(size or 0) for pid, size in rows.all()}


# --- statistics ----------------------------------------------------------------------------------------------------


def _out(q: DocQuestion, answer: bool = False) -> DocQuestionOut:
    return DocQuestionOut(
        id=q.id, at=q.at, status=q.status, question=q.question, answer=q.answer if answer else "", lang=q.lang, release=q.release, page=q.page,
        conversation=q.conversation, seconds=q.seconds, tokens=q.input_tokens + q.output_tokens, cost_usd=q.cost_usd, model=q.model,
        category=q.category, check_error=q.check_error,
    )  # fmt: skip


def _unit(raw: bytes) -> np.ndarray:
    v = np.frombuffer(raw, dtype=np.float16).astype(np.float32)
    return v / max(float(np.linalg.norm(v)), 1e-12)


def _threshold(model_name: str) -> float | None:
    from .search import embedding

    card = embedding.CARDS.get(model_name)
    return card.hint_similarity if card is not None else None


def topics(rows: list[tuple[int, str, str, datetime, bytes | None, str]], limit: int = TOPICS) -> list[DocAssistantTopicOut]:
    """Questions about the same thing grouped, the biggest groups first. ``rows``: (id, question, status, at, vector,
    vector_model), newest first. The same wording counts once; each wording joins the first group holding one close
    enough to it: by meaning where both have a vector of the same model, else by shared words."""
    if not rows:
        return []
    wordings: dict[str, list[tuple[int, str, str, datetime, bytes | None, str]]] = {}
    for r in rows:
        wordings.setdefault(" ".join(r[1].lower().split()), []).append(r)
    firsts = {key: found[0] for key, found in wordings.items()}
    words = Words({r[0]: r[1] for r in firsts.values()})
    thresholds: dict[str, float | None] = {}
    units: dict[int, np.ndarray] = {}
    for r in firsts.values():
        if r[4] and r[5]:
            if r[5] not in thresholds:
                thresholds[r[5]] = _threshold(r[5])
            if thresholds[r[5]] is not None:
                units[r[0]] = _unit(r[4])
    model_of = {r[0]: r[5] for r in firsts.values()}

    def close(a: int, b: int) -> bool:
        if a in units and b in units and model_of[a] == model_of[b] and len(units[a]) == len(units[b]):
            return float(units[a] @ units[b]) >= (thresholds[model_of[a]] or 1.0)
        va, vb = words.vectors.get(a) or {}, words.vectors.get(b) or {}
        return sum(x * vb[t] for t, x in va.items() if t in vb) >= WORD_SIMILARITY

    groups: list[list[str]] = []  # wordings
    for key, first in firsts.items():
        for group in groups:
            if any(close(first[0], firsts[other][0]) for other in group):
                group.append(key)
                break
        else:
            groups.append([key])
    found = [[r for key in g for r in wordings[key]] for g in groups]
    found.sort(key=lambda g: (-len(g), -max(r[3] for r in g).timestamp()))
    out = []
    for g in found[:limit]:
        shown = Counter(r[1].strip() for r in g).most_common(1)[0][0]
        others = list(dict.fromkeys(r[1].strip() for r in g if r[1].strip() != shown))[:3]
        out.append(
            DocAssistantTopicOut(
                question=shown, count=len(g), declined=sum(r[2] == "declined" for r in g), failed=sum(r[2] in ("error", "limit") for r in g),
                last_at=max(r[3] for r in g), examples=others,
            )  # fmt: skip
        )
    return out


def _since(days: int, today: date) -> datetime:
    return datetime.combine(today - timedelta(days=days - 1), time())


async def stats(session: AsyncSession, site: DocSite, days: int = 30, *, with_topics: bool = True) -> DocAssistantStatsOut:
    """The site's numbers of the last ``days`` days (UTC, today included), per day and in total, its topics and caps."""
    days = max(1, min(days, 366))
    today = utcnow().date()
    since = _since(days, today)
    q = select(
        DocQuestion.at, DocQuestion.status, DocQuestion.conversation, DocQuestion.visitor, DocQuestion.cost_usd, DocQuestion.seconds, DocQuestion.category
    ).where(
        DocQuestion.site_id == site.id, DocQuestion.at >= since
    )
    per_day: dict[date, DocAssistantDayOut] = {}
    for i in range(days):
        d = today - timedelta(days=days - 1 - i)
        per_day[d] = DocAssistantDayOut(date=d.isoformat())
    convs: dict[date, set[str]] = defaultdict(set)
    visitors: dict[date, set[str]] = defaultdict(set)
    statuses: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    seconds: list[float] = []
    for at, status, conversation, visitor, cost, secs, category in (await session.execute(q)).all():
        day = per_day.get(at.date())
        if day is None:
            continue
        day.questions += 1
        day.cost_usd += cost or 0.0
        day.declined += status == "declined"
        day.blocked += status == "blocked"
        if category:
            categories[category] += 1
        day.failed += status in ("error", "limit")
        statuses[status] += 1
        if conversation:
            convs[at.date()].add(conversation)
        if visitor:
            visitors[at.date()].add(visitor)
        if status in ("answered", "declined") and secs:
            seconds.append(secs)
    for d, day in per_day.items():
        day.conversations, day.visitors = len(convs[d]), len(visitors[d])
        day.cost_usd = round(day.cost_usd, 4)
    found: list[DocAssistantTopicOut] = []
    if with_topics:
        rows = (
            await session.execute(
                select(DocQuestion.id, DocQuestion.question, DocQuestion.status, DocQuestion.at, DocQuestion.vector, DocQuestion.vector_model)
                .where(DocQuestion.site_id == site.id, DocQuestion.at >= since)
                .order_by(DocQuestion.at.desc(), DocQuestion.id.desc())
                .limit(TOPIC_POOL)
            )
        ).all()
        found = topics([tuple(r) for r in rows])
    total = sum(statuses.values())
    seconds.sort()
    return DocAssistantStatsOut(
        days=list(per_day.values()), questions=total, conversations=len(set().union(*convs.values())) if convs else 0,
        visitors=len(set().union(*visitors.values())) if visitors else 0, cost_usd=round(sum(d.cost_usd for d in per_day.values()), 4),
        statuses={s: statuses.get(s, 0) for s in STATUSES}, categories=dict(categories.most_common()), median_seconds=seconds[len(seconds) // 2] if seconds else None,
        daily_messages=site.assistant_daily_messages, daily_cost=site.assistant_daily_cost, keep_days=site.assistant_keep_days, topics=found,
    )  # fmt: skip


async def recent(session: AsyncSession, site: DocSite, *, days: int = 30, query: str = "", status: str = "", offset: int = 0, limit: int = 50) -> tuple[list[DocQuestionOut], int]:
    """The latest questions of the period, newest first, filtered by words in question or answer and by status."""
    where = [DocQuestion.site_id == site.id, DocQuestion.at >= _since(max(1, min(days, 366)), utcnow().date())]
    for word in query.split()[:8]:
        like = f"%{word.lower()}%"
        where.append(or_(func.lower(DocQuestion.question).like(like), func.lower(DocQuestion.answer).like(like), func.lower(DocQuestion.page).like(like)))
    if status:
        where.append(DocQuestion.status == status)
    count = await session.scalar(select(func.count()).select_from(DocQuestion).where(*where)) or 0
    rows = await session.scalars(select(DocQuestion).where(*where).order_by(DocQuestion.at.desc(), DocQuestion.id.desc()).offset(offset).limit(limit))
    return [_out(q) for q in rows], int(count)


async def get(session: AsyncSession, site: DocSite, question_id: int) -> DocQuestionOut:
    q = await session.get(DocQuestion, question_id)
    if q is None or q.site_id != site.id:
        raise NotFound("Question not found")
    return _out(q, answer=True)


def summary_text(site: DocSite, s: DocAssistantStatsOut, latest: list[DocQuestionOut]) -> str:
    """For the manager: the numbers, the topics and the latest questions the documentation did not answer."""
    n = s.questions
    if not n:
        return f"No questions to the assistant of {site.name} in the last {len(s.days)} days (kept {site.assistant_keep_days} days)."

    def share(k: str) -> str:
        return f"{s.statuses.get(k, 0)} ({round(100 * s.statuses.get(k, 0) / n)}%)"

    busiest = max(s.days, key=lambda d: d.cost_usd)
    cap = f", cap ${s.daily_cost:.2f}/day" if s.daily_cost > 0 else ""
    lines = [
        f"{site.name}, last {len(s.days)} days: {n} questions, {s.conversations} conversations, {s.visitors} visitors; "
        f"answered {share('answered')}, not answered by the docs {share('declined')}, blocked by the check {share('blocked')}, errors {share('error')}, "
        f"limits {share('limit')}.",
        f"Cost ${s.cost_usd:.2f}; most on {busiest.date}: ${busiest.cost_usd:.2f}{cap}; at most {s.daily_messages} questions/day.",
    ]
    if s.categories:
        lines.append("Checked: " + ", ".join(f"{k} {v}" for k, v in s.categories.items()) + ".")
    if s.topics:
        lines.append("Topics (count, not answered):")
        lines += [f"- {t.count}× ({t.declined}) {short(t.question)}" for t in s.topics]
    if latest:
        lines.append("Latest not answered:")
        lines += [f"- {q.at:%m-%d} {short(q.question)}" for q in latest]
    return "\n".join(lines)


def short(text: str, n: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"

