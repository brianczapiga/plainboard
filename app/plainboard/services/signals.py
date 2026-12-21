"""Signals (#227): scripts and services report to a project's manager, through its inbox.

A script on a server, in a CI or a cron job sends a signal (``POST /api/v1/signals``, api/signals.py) with a key of
the project (``SignalKey``: made by the manager's ``signal_keys`` or by the project's owners, shown once, only the
sha256 stored, revoked by deleting it): a title, Markdown text, a severity (info, warn, error), optionally a
category, a source and a ``dedupe_key``, and files. A signal with the ``dedupe_key`` of one still in the inbox counts
that one up (``count``, ``last_at``) instead of adding one; a higher severity raises it and tells the manager again.
Per key at most ``RATE`` a minute and ``DAILY`` a day (UTC), so a broken script cannot flood the inbox; the first
refusal of a day leaves one signal that says so. The manager's rules (``SignalRule``) drop matching signals, give
them a category or keep them quiet, without a model.

The manager hears of new signals in one short note per bundle (orchestration/signals.py); only an error wakes him.
He lists them grouped and filtered (numbers first, never texts), reads one in full on request, and handles them in
bulk: makes a ticket of them (text and files go to the ticket) or dismisses them. Either way a handled signal is
deleted: the inbox holds only what is open. What lies longer than a day is mentioned again (no turn), and what nobody
handled goes after the project's ``signal_retention_days`` (30; 0: never). Files are attachments of the project:
they count to its storage.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import BinaryIO

from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import Attachment, Project, Signal, SignalKey, SignalRule, SignalSeverity, SignalStatus, Task, User, utcnow
from ..schemas import TaskCreate
from . import board as board_service
from .docs_public import RateLimit
from .errors import NotFound, ServiceError
from .util import format_bytes, truncate

log = logging.getLogger(__name__)

PREFIX = "pbs_"  # PlainBoard, signals
RATE = 60  # signals per key a minute
DAILY = 1000  # signals per key a day (UTC), repeats included
MAX_KEYS = 50  # per project
MAX_RULES = 50  # per project
MAX_FILES = 10  # per request
MAX_FILES_PER_SIGNAL = 20  # repeats add theirs until then
MAX_TEXT = 4000  # characters of text kept with a signal; a longer text goes whole into a file of it
MAX_BODY = 1_000_000  # characters of text accepted at all
MAX_TICKET_TEXTS = 20  # signals whose text goes into one ticket; the others are listed by their title
MAX_TICKET_SIGNALS = 500
REMIND_AFTER = timedelta(hours=24)  # open this long: mentioned again
SEVERITIES = tuple(SignalSeverity)
RANK = {s: i for i, s in enumerate(SEVERITIES)}
ACTIONS = ("dismiss", "category", "quiet")
GROUPS = {"category": Signal.category, "source": Signal.source, "severity": Signal.severity, "status": Signal.status, "dedupe": Signal.dedupe_key, "title": Signal.title}
USED_EVERY = timedelta(minutes=1)

LIMITS = RateLimit(RATE)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _naive(at: datetime | None) -> datetime | None:
    return at.astimezone(UTC).replace(tzinfo=None) if at is not None and at.tzinfo else at


def publish(project_id: int) -> None:
    """The inbox changed: the UI asks again (its list and its count)."""
    bus.publish(project_id, "signals.changed", {})


# --- keys -----------------------------------------------------------------------------------------------------


async def keys(session: AsyncSession, project_id: int) -> list[SignalKey]:
    return list(await session.scalars(select(SignalKey).where(SignalKey.project_id == project_id).order_by(SignalKey.id)))


async def create_key(session: AsyncSession, project_id: int, name: str, expires_at: datetime | None = None, created_by: str = "") -> tuple[SignalKey, str]:
    """The stored key and its secret, which can't be read again later."""
    expires_at = _naive(expires_at)
    if expires_at is not None and expires_at <= utcnow():
        raise ServiceError("The expiry date has passed already.")
    if len(await keys(session, project_id)) >= MAX_KEYS:
        raise ServiceError(f"At most {MAX_KEYS} signal keys per project: revoke one first.")
    secret = PREFIX + secrets.token_urlsafe(32)
    key = SignalKey(project_id=project_id, name=name.strip()[:200], key_hash=_hash(secret), hint=secret[-4:], created_by=created_by[:100], expires_at=expires_at)
    session.add(key)
    await session.commit()
    return key, secret


async def find_key(session: AsyncSession, project_id: int, ref: str) -> SignalKey:
    """By id or name."""
    found = [k for k in await keys(session, project_id) if str(k.id) == ref.strip() or k.name.lower() == ref.strip().lower()]
    if not found:
        raise NotFound("Signal key not found")
    return found[0]


async def revoke_key(session: AsyncSession, project_id: int, key_id: int) -> SignalKey:
    key = await session.get(SignalKey, key_id)
    if key is None or key.project_id != project_id:
        raise NotFound("Signal key not found")
    await session.delete(key)
    await session.commit()
    return key


async def sender(session: AsyncSession, authorization: str | None) -> SignalKey:
    """The key a request is sent with: 401 without a valid one, 429 over its budget."""
    scheme, _, secret = (authorization or "").partition(" ")
    secret = secret.strip()
    if scheme.lower() != "bearer" or not secret:
        raise ServiceError("A signal key is needed: Authorization: Bearer <key>.", 401)
    key = await session.scalar(select(SignalKey).where(SignalKey.key_hash == _hash(secret)))
    now = utcnow()
    if key is None or (key.expires_at is not None and key.expires_at <= now):
        raise ServiceError("This signal key is not valid (revoked or expired).", 401)
    who = f"k{key.key_hash[:16]}"
    if not LIMITS.allow(who):
        raise ServiceError(f"Too many signals for this key (at most {RATE} a minute). Try again in a minute.", 429, {"Retry-After": str(LIMITS.retry_after(who))})
    day = now.date().isoformat()
    if key.usage_day != day:
        key.usage_day, key.signals_today = day, 0
    if key.signals_today >= DAILY:
        if key.signals_today == DAILY:  # the first refusal of the day: the manager hears of it once
            key.signals_today += 1
            await add(session, key.project_id, SignalIn(
                title=f"Signal key {key.name or key.id} reached its daily limit", severity=SignalSeverity.WARN, dedupe_key=f"signal-limit:{key.id}",
                text=f"The key sent {DAILY} signals today (UTC); the next ones are refused until tomorrow. A script that sends this many may be broken or loop.",
            ), source="PlainBoard")  # fmt: skip
        tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
        raise ServiceError(f"This key's {DAILY} signals of today are used up.", 429, {"Retry-After": str(int((tomorrow - now).total_seconds()) + 1)})
    key.signals_today += 1
    key.last_used_at = now
    return key


# --- receiving --------------------------------------------------------------------------------------------------


@dataclass
class SignalIn:
    title: str
    text: str = ""
    severity: str = SignalSeverity.INFO
    category: str = ""
    source: str = ""
    dedupe_key: str = ""


@dataclass
class Upload:
    filename: str
    content_type: str
    data: bytes | BinaryIO


@dataclass
class Received:
    signal: Signal | None  # None: a rule dropped it
    deduplicated: bool = False
    files_skipped: int = 0


def clean(data: SignalIn) -> SignalIn:
    """Checked and trimmed: a script's input."""
    title = " ".join(data.title.split())[:300]
    if not title:
        raise ServiceError("A signal needs a title.", 422)
    severity = (data.severity or SignalSeverity.INFO).strip().lower()
    if severity not in SEVERITIES:
        raise ServiceError(f"severity: one of {', '.join(SEVERITIES)}.", 422)
    text = (data.text or "")[:MAX_BODY]
    return SignalIn(title, text, severity, data.category.strip()[:80], data.source.strip()[:200], data.dedupe_key.strip()[:200])


async def add(session: AsyncSession, project_id: int, data: SignalIn, *, pipeline: bool = False, source: str = "", key_id: int | None = None, files: Sequence[Upload] = ()) -> Received:
    """A signal into the project's inbox, or a repeat of the one with its dedupe key. Commits."""
    data = clean(data)
    if len(files) > MAX_FILES:
        raise ServiceError(f"At most {MAX_FILES} files per signal.", 413)
    if len(data.text) > MAX_TEXT:  # the signal keeps the beginning; the whole text is a file of it
        files = [Upload("signal-text.md", "text/markdown", data.text.encode()), *files]
        data.text = data.text[:MAX_TEXT].rstrip() + f"\n\n[… cut after {MAX_TEXT} of {len(data.text)} characters: the whole text is the file signal-text.md]"
    now = utcnow()
    found = None
    if data.dedupe_key:
        match = select(Signal).where(Signal.project_id == project_id, Signal.pipeline == pipeline, Signal.dedupe_key == data.dedupe_key)
        found = await session.scalar(match.order_by(Signal.id.desc()).limit(1))
    if found is not None:
        found.count += 1
        found.last_at = now
        found.title, found.body = data.title, data.text or found.body
        if data.category:
            found.category = data.category
        if RANK[data.severity] > RANK[found.severity]:  # worse than before: news for the manager
            found.severity, found.delivered_at, found.status = data.severity, None, SignalStatus.NEW
        signal, deduplicated = found, True
    else:
        signal = Signal(
            project_id=project_id, pipeline=pipeline, key_id=key_id, source=(data.source or source)[:200], category=data.category, title=data.title, body=data.text,
            severity=data.severity, dedupe_key=data.dedupe_key or None, count=1, last_at=now, status=SignalStatus.NEW,
        )  # fmt: skip
        if not await _apply_rules(session, project_id, signal, now):
            await session.commit()
            return Received(None)
        session.add(signal)
        deduplicated = False
    await session.commit()
    skipped = 0
    if files:
        have = await session.scalar(select(func.count(Attachment.id)).where(Attachment.signal_id == signal.id)) or 0
        room = max(0, MAX_FILES_PER_SIGNAL - have)
        skipped = max(0, len(files) - room)
        for upload in files[:room]:
            await board_service.store_attachment(session, project_id, upload.filename, upload.content_type, upload.data, signal_id=signal.id)
    publish(project_id)
    return Received(signal, deduplicated, skipped)


async def _apply_rules(session: AsyncSession, project_id: int, signal: Signal, now: datetime) -> bool:
    """The project's rules, in their order, on a new signal. False: dropped."""
    for rule in await rules(session, project_id):
        if not _matches(rule, signal):
            continue
        rule.hits += 1
        rule.last_hit_at = now
        if rule.action == "dismiss":
            return False
        if rule.action == "category":
            signal.category = rule.value
        elif rule.action == "quiet":
            signal.delivered_at = now  # never in a note; it waits in the inbox
    return True


def _matches(rule: SignalRule, signal: Signal) -> bool:
    return (
        (not rule.source or rule.source.lower() == signal.source.lower())
        and (not rule.category or rule.category.lower() == signal.category.lower())
        and (not rule.severity or rule.severity == signal.severity)
        and (not rule.title_contains or rule.title_contains.lower() in signal.title.lower())
    )


# --- rules ------------------------------------------------------------------------------------------------------


async def rules(session: AsyncSession, project_id: int) -> list[SignalRule]:
    return list(await session.scalars(select(SignalRule).where(SignalRule.project_id == project_id).order_by(SignalRule.id)))


async def add_rule(
    session: AsyncSession, project_id: int, action: str, *, value: str = "", source: str = "", category: str = "", severity: str = "", title_contains: str = "", created_by: str = ""
) -> SignalRule:  # fmt: skip
    if action not in ACTIONS:
        raise ServiceError(f"action: one of {', '.join(ACTIONS)}.")
    if action == "category" and not value.strip():
        raise ServiceError("A category rule needs the category (value).")
    if severity and severity not in SEVERITIES:
        raise ServiceError(f"severity: one of {', '.join(SEVERITIES)}.")
    if not (source.strip() or category.strip() or severity or title_contains.strip()):
        raise ServiceError("A rule needs at least one of source, category, severity, title_contains.")
    if len(await rules(session, project_id)) >= MAX_RULES:
        raise ServiceError(f"At most {MAX_RULES} rules per project: delete one first.")
    rule = SignalRule(
        project_id=project_id, action=action, value=value.strip()[:80], source=source.strip()[:200], category=category.strip()[:80], severity=severity,
        title_contains=title_contains.strip()[:200], created_by=created_by[:100],
    )  # fmt: skip
    session.add(rule)
    await session.commit()
    return rule


async def delete_rule(session: AsyncSession, project_id: int, rule_id: int) -> None:
    rule = await session.get(SignalRule, rule_id)
    if rule is None or rule.project_id != project_id:
        raise NotFound("Rule not found")
    await session.delete(rule)
    await session.commit()


def rule_line(rule: SignalRule) -> str:
    when = ", ".join(f"{n}={v!r}" for n, v in (("source", rule.source), ("category", rule.category), ("severity", rule.severity), ("title has", rule.title_contains)) if v)
    then = f"category {rule.value!r}" if rule.action == "category" else rule.action
    return f"- rule {rule.id}: {when} → {then} ({rule.hits} hits)"


# --- reading ----------------------------------------------------------------------------------------------------


@dataclass
class Filter:
    ids: list[int] | None = None
    status: str = ""  # new | read | "": both
    category: str | None = None  # "": the ones without one
    source: str | None = None
    severity: str = ""  # this one and worse with a "+" (warn+)
    query: str = ""  # in title and text
    since: datetime | None = None  # came last since then
    until: datetime | None = None


def _where(project_id: int, f: Filter) -> list[ColumnElement[bool]]:
    where: list[ColumnElement[bool]] = [Signal.project_id == project_id]
    if f.ids is not None:
        where.append(Signal.id.in_(f.ids))
    if f.status:
        where.append(Signal.status == f.status)
    if f.category is not None:
        where.append(func.lower(Signal.category) == f.category.strip().lower())
    if f.source is not None:
        where.append(func.lower(Signal.source) == f.source.strip().lower())
    if f.severity:
        name = f.severity.rstrip("+")
        if name not in SEVERITIES:
            raise ServiceError(f"severity: one of {', '.join(SEVERITIES)} (with + for that and worse).")
        where.append(Signal.severity.in_(SEVERITIES[RANK[name] :]) if f.severity.endswith("+") else Signal.severity == name)
    if q := f.query.strip().lower():
        where.append(or_(func.lower(Signal.title).contains(q, autoescape=True), func.lower(Signal.body).contains(q, autoescape=True)))
    if f.since is not None:
        where.append(Signal.last_at >= _naive(f.since))
    if f.until is not None:
        where.append(Signal.last_at < _naive(f.until))
    return where


async def listing(session: AsyncSession, project_id: int, f: Filter, offset: int = 0, limit: int = 50) -> tuple[list[Signal], int]:
    """Newest first, a page of them, and how many match."""
    where = _where(project_id, f)
    total = await session.scalar(select(func.count(Signal.id)).where(*where)) or 0
    found = await session.scalars(select(Signal).where(*where).order_by(Signal.last_at.desc(), Signal.id.desc()).offset(offset).limit(limit))
    return list(found), total


async def grouped(session: AsyncSession, project_id: int, f: Filter, by: str, limit: int = 30, *, notifying: bool = False) -> tuple[list[tuple[str, int, int, datetime]], int]:
    """Counts per value of ``by`` (GROUPS), the biggest first: (value, signals, times they came, came last), and how
    many values there are."""
    column = GROUPS.get(by)
    if column is None:
        raise ServiceError(f"group_by: one of {', '.join(GROUPS)}.")
    where = _where(project_id, f)
    if notifying:
        where.append(_notifiable())
    q = select(column, func.count(Signal.id), func.sum(Signal.count), func.max(Signal.last_at)).where(*where).group_by(column)
    rows = (await session.execute(q.order_by(func.count(Signal.id).desc(), func.max(Signal.last_at).desc()).limit(limit))).all()
    values = await session.scalar(select(func.count()).select_from(select(column).where(*where).group_by(column).subquery())) or 0
    return [(v or "", n, int(times or 0), at) for v, n, times, at in rows], values


def _notifiable() -> ColumnElement[bool]:
    """Keep the manager's automatic counts and reminders consistent with the source setting."""
    muted = select(Project.id).where(Project.issue_settings["manager_notifications"].as_string() == "off")
    return or_(Signal.pipeline.is_(False), Signal.project_id.not_in(muted))


async def open_counts(session: AsyncSession, project_id: int, *, notifying: bool = False) -> dict[str, int]:
    """How many signals are in the inbox per severity."""
    query = select(Signal.severity, func.count(Signal.id)).where(Signal.project_id == project_id)
    if notifying:
        query = query.where(_notifiable())
    rows = await session.execute(query.group_by(Signal.severity))
    return {severity: n for severity, n in rows.all()}


async def turn_counts(session: AsyncSession, project_id: int) -> tuple[dict[str, int], list[tuple[str, int]]]:
    """For the manager's turn: open signals per severity, and the biggest categories."""
    counts = await open_counts(session, project_id, notifying=True)
    if not counts:
        return counts, []
    rows, _ = await grouped(session, project_id, Filter(), "category", 6, notifying=True)
    return counts, [(v, n) for v, n, _, _ in rows if v]


async def get(session: AsyncSession, project_id: int, signal_id: int) -> Signal:
    signal = await session.get(Signal, signal_id)
    if signal is None or signal.project_id != project_id:
        raise NotFound(f"Signal {signal_id} not found (handled signals are deleted)")
    return signal


async def files(session: AsyncSession, signal_ids: Sequence[int]) -> list[Attachment]:
    if not signal_ids:
        return []
    return list(await session.scalars(select(Attachment).where(Attachment.signal_id.in_(list(signal_ids))).order_by(Attachment.id)))


async def file_counts(session: AsyncSession, signal_ids: Sequence[int]) -> dict[int, int]:
    if not signal_ids:
        return {}
    rows = await session.execute(select(Attachment.signal_id, func.count(Attachment.id)).where(Attachment.signal_id.in_(list(signal_ids))).group_by(Attachment.signal_id))
    return {sid: n for sid, n in rows.all()}


async def mark_read(session: AsyncSession, signal: Signal) -> None:
    if signal.status == SignalStatus.NEW:
        signal.status = SignalStatus.READ
        await session.commit()
        publish(signal.project_id)


# --- handling ---------------------------------------------------------------------------------------------------


async def _ids(session: AsyncSession, project_id: int, f: Filter) -> list[int]:
    return list(await session.scalars(select(Signal.id).where(*_where(project_id, f)).order_by(Signal.id)))


async def set_read(session: AsyncSession, project_id: int, f: Filter) -> int:
    result = await session.execute(update(Signal).where(*_where(project_id, f), Signal.status == SignalStatus.NEW).values(status=SignalStatus.READ).execution_options(synchronize_session=False))
    await session.commit()
    publish(project_id)
    return result.rowcount or 0


async def set_category(session: AsyncSession, project_id: int, f: Filter, category: str) -> int:
    result = await session.execute(update(Signal).where(*_where(project_id, f)).values(category=category.strip()[:80]).execution_options(synchronize_session=False))
    await session.commit()
    publish(project_id)
    return result.rowcount or 0


async def dismiss(session: AsyncSession, project_id: int, f: Filter) -> int:
    """Deleted, with their files."""
    ids = await _ids(session, project_id, f)
    await _delete(session, ids)
    if ids:
        publish(project_id)
    return len(ids)


async def _delete(session: AsyncSession, ids: list[int]) -> None:
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        for attachment in await files(session, part):
            board_service._remove_file(attachment)
        await session.execute(delete(Attachment).where(Attachment.signal_id.in_(part)))
        await session.execute(delete(Signal).where(Signal.id.in_(part)))
    await session.commit()


def _when(at: datetime) -> str:
    return f"{at:%Y-%m-%d %H:%M} UTC"


def ticket_text(signals: list[Signal]) -> str:
    """What a ticket takes over from its signals: the texts of the first ones, the titles of the rest."""
    parts = []
    for s in signals[:MAX_TICKET_TEXTS]:
        repeats = f", {s.count}× until {_when(s.last_at)}" if s.count > 1 else ""
        head = f"**Signal: {s.title}** ({s.severity}{', ' + s.category if s.category else ''}, from {s.source or 'unknown'}, {_when(s.created_at)}{repeats})"
        parts.append(f"{head}\n\n{truncate(s.body.strip(), 4000)}" if s.body.strip() else head)
    rest = signals[MAX_TICKET_TEXTS:]
    if rest:
        lines = [f"- {s.title} ({s.severity}, {s.count}×, {_when(s.last_at)})" for s in rest[:200]]
        more = f"\n- … and {len(rest) - 200} more" if len(rest) > 200 else ""
        parts.append(f"{len(rest)} more signals:\n" + "\n".join(lines) + more)
    return "\n\n---\n\n".join(parts)


async def to_ticket(
    session: AsyncSession, project_id: int, f: Filter, *, title: str = "", description: str = "", priority: str = "medium", labels: list[str] | None = None,
    status: str = "backlog", ticket_number: int | None = None, by_agent_id: int | None = None, by: User | None = None,
) -> tuple[Task, int, int]:  # fmt: skip
    """A new ticket (or ``ticket_number``'s, as a comment) with the signals' text and files; the signals are deleted.
    Returns the ticket, how many signals and how many files it took over."""
    ids = await _ids(session, project_id, f)
    if not ids:
        raise NotFound("No signal matches (handled signals are deleted).")
    if len(ids) > MAX_TICKET_SIGNALS:
        raise ServiceError(f"{len(ids)} signals match: at most {MAX_TICKET_SIGNALS} go into one ticket. Narrow the filter.")
    signals = list(await session.scalars(select(Signal).where(Signal.id.in_(ids))))
    signals.sort(key=lambda s: (-RANK.get(s.severity, 0), -s.last_at.timestamp()))
    text = ticket_text(signals)
    if ticket_number is not None:
        task = await board_service.get_task_by_number(session, project_id, ticket_number)
        comment = (description.strip() + "\n\n" if description.strip() else "") + text
        await board_service.add_comment(session, task, comment, author_kind="agent" if by_agent_id else "user", agent_id=by_agent_id, by=by)
    else:
        name = title.strip() or (signals[0].title if len(signals) == 1 else f"{signals[0].title} (+{len(signals) - 1} signals)")
        body = (description.strip() + "\n\n---\n\n" if description.strip() else "") + text
        task = await board_service.create_task(
            session, project_id, TaskCreate(title=name[:300], description=body, priority=priority, labels=labels or [], status=status), by_agent_id=by_agent_id
        )  # fmt: skip
    moved = list(await session.scalars(select(Attachment).where(Attachment.signal_id.in_(ids))))
    for attachment in moved:
        attachment.task_id, attachment.signal_id = task.id, None
    await session.commit()
    await _delete(session, ids)
    if moved:
        await board_service.publish_task(session, task)
    publish(project_id)
    return task, len(ids), len(moved)


# --- delivery and upkeep (orchestration/signals.py) --------------------------------------------------------------


async def undelivered(session: AsyncSession) -> dict[int, list[Signal]]:
    """Signals no manager was told of yet, per project."""
    found: dict[int, list[Signal]] = {}
    for s in await session.scalars(select(Signal).where(Signal.delivered_at.is_(None)).order_by(Signal.id)):
        found.setdefault(s.project_id, []).append(s)
    return found


def note(signals: list[Signal], open_total: int) -> str:
    """The manager's note of a bundle: lines for a few, counts for many; never a text."""
    worst = max((RANK[s.severity] for s in signals), default=0)
    head = f"Signals: {len(signals)} new in the inbox ({open_total} open)"
    if len(signals) <= 8:
        lines = [f"- {s.id} [{s.severity}] {truncate(s.title, 100)} ({s.source or '?'}{', ' + s.category if s.category else ''}{f', {s.count}×' if s.count > 1 else ''})" for s in signals]
        body = "\n".join(lines)
    else:
        by_severity = {sev: sum(1 for s in signals if s.severity == sev) for sev in reversed(SEVERITIES)}
        by_source: dict[str, int] = {}
        for s in signals:
            by_source[s.source or "?"] = by_source.get(s.source or "?", 0) + 1
        top = sorted(by_source.items(), key=lambda x: -x[1])[:6]
        body = "By severity: " + ", ".join(f"{n} {sev}" for sev, n in by_severity.items() if n) + ". By source: " + ", ".join(f"{name} {n}" for name, n in top) + "."
    action = "An error is among them: look at it now." if worst == RANK[SignalSeverity.ERROR] else "Handle them in this turn or the next."
    return f"{head}:\n{body}\n{action} {HOW}"


HOW = "Work through the open ones: list_signals (group_by for counts), get_signal for a text, then signal_to_ticket or dismiss_signals."


async def mark_delivered(session: AsyncSession, signals: list[Signal], now: datetime) -> None:
    for s in signals:
        s.delivered_at = now
    await session.commit()


async def lying(session: AsyncSession, now: datetime) -> dict[int, tuple[int, datetime]]:
    """Per project: how many signals lie in the inbox for longer than REMIND_AFTER, and since when the oldest."""
    rows = await session.execute(select(Signal.project_id, func.count(Signal.id), func.min(Signal.created_at)).where(_notifiable(), Signal.created_at <= now - REMIND_AFTER).group_by(Signal.project_id))
    return {pid: (n, oldest) for pid, n, oldest in rows.all()}


def reminder(count: int, oldest: datetime, total: int, now: datetime, retention_days: int) -> str:
    days = max(1, int((now - oldest).total_seconds() // 86400))
    gone = f" Unhandled ones are deleted {retention_days} days after they came last." if retention_days else ""
    return f"Signals: {count} of {total} open in the inbox lie there for over a day (the oldest {days} d).{gone} {HOW}"


async def purge(session: AsyncSession, now: datetime) -> dict[int, int]:
    """Signals nobody handled within their project's retention go, with their files. Per project: how many to mention."""
    gone: dict[int, int] = {}
    for project in await session.scalars(select(Project).where(Project.signal_retention_days > 0)):
        expired = (await session.execute(select(Signal.id, _notifiable()).where(
            Signal.project_id == project.id, Signal.last_at < now - timedelta(days=project.signal_retention_days),
        ))).all()
        ids = [sid for sid, _ in expired]
        if ids:
            await _delete(session, ids)
            if count := sum(1 for _, notify in expired if notify):
                gone[project.id] = count
            publish(project.id)
    return gone


def size_text(attachments: list[Attachment]) -> str:
    return format_bytes(sum(a.size for a in attachments))
