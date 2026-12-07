"""Sources of a project's searchable history: one indexer per kind.

An indexer reads what changed in its source since its cursor (a stamp and an id, so nothing is read
twice and nothing is skipped), in order, and turns each item into a ``Doc``. It also names the items
that still exist, so deleted ones leave the index. Add a source: subclass ``Indexer`` (or, for a
source outside the database, do as ``commit_docs`` does) and list it in ``INDEXERS``.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from plainboard_protocol import GitCommit
from sqlalchemy import Select, String, and_, cast, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ...config import get_config
from ...models import (
    Agent, Assignment, Attachment, Comment, Decision, DocPage, DocSite, Idea, IdeaStatus, Landing, LandingStatus, Note, Repository, SearchDocument, Task, TicketState, utcnow,
)  # fmt: skip
from .documents import Doc, clean


class Indexer(ABC):
    kind: str
    batch: int | None = None  # items a transaction, where fewer than the watcher's BATCH (a file can have many chunks)

    @abstractmethod
    def query(self, project_id: int) -> tuple[Select, Any, Any]:
        """The source's rows of a project, its stamp (when a row last changed) and its id column."""

    @abstractmethod
    def doc(self, row: Any) -> Doc | None:
        """The row as a document; None: nothing to find in it (it leaves the index)."""

    @abstractmethod
    def existing(self, project_id: int) -> Select:
        """The source ids (as text) of the items that are still there."""

    async def changed(self, s: AsyncSession, project_id: int, cursor: str, limit: int) -> list[tuple[str, str, Doc | None]]:
        """(cursor after it, source id, document) of the rows changed after ``cursor``, oldest first."""
        query, stamp, id_ = self.query(project_id)
        if cursor:
            when, _, last = cursor.partition("|")
            query = query.where(tuple_(stamp, id_) > tuple_(datetime.fromisoformat(when), int(last or 0)))
        rows = (await s.execute(query.add_columns(stamp.label("stamp"), id_.label("row_id")).order_by(stamp, id_).limit(limit))).all()
        out = []
        for row in rows:
            doc = self.doc(row)
            if doc is not None:
                doc.changed = row.stamp  # when it last changed, as the age of a hit says
            out.append((f"{row.stamp.isoformat()}|{row.row_id}", str(row.row_id), doc))
        return out


def _facts(*facts: str | None) -> list[str]:
    return [f for f in facts if f]


class Tickets(Indexer):
    kind = "ticket"

    def query(self, project_id: int):
        stamp = func.greatest(Task.updated_at, func.coalesce(TicketState.updated_at, Task.updated_at))
        query = select(Task, TicketState.text.label("state")).outerjoin(TicketState, TicketState.task_id == Task.id).where(Task.project_id == project_id)
        return query, stamp, Task.id

    def doc(self, row: Any) -> Doc | None:
        task: Task = row.Task
        body = task.description or ""
        if (row.state or "").strip():
            body += f"\n\nWhere it stands:\n{row.state.strip()}"
        labels = ", ".join(task.labels or [])
        return Doc(
            kind=self.kind, source_id=str(task.id), ref=f"#{task.number}", title=task.title, body=body, at=task.created_at,
            facts=_facts(task.status, f"{task.priority} priority", f"labels: {labels}" if labels else None, "archived" if task.archived_at else None),
            ticket_number=task.number, links={"task_id": task.id},
        )  # fmt: skip

    def existing(self, project_id: int) -> Select:
        return select(cast(Task.id, String)).where(Task.project_id == project_id)


class Reports(Indexer):
    kind = "report"
    _done = and_(Assignment.result.is_not(None), Assignment.finished_at.is_not(None))

    def query(self, project_id: int):
        query = (
            select(Assignment, Agent.name.label("agent"), Task.number.label("number"))
            .join(Agent, Agent.id == Assignment.agent_id)
            .outerjoin(Task, Task.id == Assignment.task_id)
            .where(Assignment.project_id == project_id, self._done)
        )
        return query, Assignment.updated_at, Assignment.id

    def doc(self, row: Any) -> Doc | None:
        a: Assignment = row.Assignment
        return Doc(
            kind=self.kind, source_id=str(a.id), ref=f"assignment #{a.id}", title=a.title, body=a.result or "", at=a.finished_at or a.created_at,
            facts=_facts(f"ticket #{row.number}" if row.number else None, f"by {row.agent}", a.status), ticket_number=row.number,
            links={"assignment_id": a.id, "task_id": a.task_id},
        )  # fmt: skip

    def existing(self, project_id: int) -> Select:
        return select(cast(Assignment.id, String)).where(Assignment.project_id == project_id, self._done)


class Decisions(Indexer):
    kind = "decision"

    def query(self, project_id: int):
        query = select(Decision, Task.number.label("number")).join(Task, Task.id == Decision.task_id).where(Decision.project_id == project_id)
        return query, Decision.updated_at, Decision.id

    def doc(self, row: Any) -> Doc | None:
        d: Decision = row.Decision
        parts = [d.details or ""]
        options = [f"{i + 1}) {o.get('label', '')}" + (f": {o['description']}" if o.get("description") else "") for i, o in enumerate(d.options or [])]
        if options:
            parts.append("Options:\n" + "\n".join(options))
        if d.answer_option is not None and 0 <= d.answer_option < len(d.options or []):
            parts.append(f"Answer: {d.options[d.answer_option].get('label', '')}")
        if d.answer_text:
            parts.append(f"Answer: {d.answer_text}" if d.answer_option is None else d.answer_text)
        return Doc(
            kind=self.kind, source_id=str(d.id), ref=f"decision on #{row.number}", title=d.question, body="\n\n".join(p for p in parts if p),
            at=d.created_at, facts=_facts(d.status), ticket_number=row.number, links={"decision_id": d.id, "task_id": d.task_id},
        )  # fmt: skip

    def existing(self, project_id: int) -> Select:
        return select(cast(Decision.id, String)).where(Decision.project_id == project_id)


class Comments(Indexer):
    kind = "comment"

    def query(self, project_id: int):
        author = aliased(Agent)
        query = (
            select(Comment, Task.number.label("number"), Task.title.label("ticket_title"), author.name.label("agent"))
            .join(Task, Task.id == Comment.task_id)
            .outerjoin(author, author.id == Comment.author_agent_id)
            .where(Task.project_id == project_id)
        )
        return query, Comment.created_at, Comment.id

    def doc(self, row: Any) -> Doc | None:
        c: Comment = row.Comment
        who = row.agent or c.author_name or c.author_kind
        return Doc(
            kind=self.kind, source_id=str(c.id), ref=f"comment on #{row.number}", title=row.ticket_title, body=c.body, at=c.created_at,
            facts=_facts(f"by {who}"), ticket_number=row.number, links={"comment_id": c.id, "task_id": c.task_id},
        )  # fmt: skip

    def existing(self, project_id: int) -> Select:
        return select(cast(Comment.id, String)).join(Task, Task.id == Comment.task_id).where(Task.project_id == project_id)


class Notes(Indexer):
    kind = "note"

    def query(self, project_id: int):
        return select(Note).where(Note.project_id == project_id), Note.updated_at, Note.id

    def doc(self, row: Any) -> Doc | None:
        n: Note = row.Note
        return Doc(kind=self.kind, source_id=str(n.id), ref=f"note {n.id}", title=n.title, body=n.content, at=n.created_at, facts=_facts("pinned" if n.pinned else None), links={"note_id": n.id})

    def existing(self, project_id: int) -> Select:
        return select(cast(Note.id, String)).where(Note.project_id == project_id)


IDEA = "idea"


def idea_doc(idea: Idea) -> Doc | None:
    """An open idea (services/ideas.py); a closed one leaves the index. Its topic is left out: rearranging the
    topics changes no vector."""
    if idea.status != IdeaStatus.OPEN:
        return None
    return Doc(kind=IDEA, source_id=str(idea.id), ref=f"idea i{idea.id}", title=idea.title, body=idea.text, at=idea.created_at, changed=idea.updated_at)


class Ideas(Indexer):
    """The open ideas: found in the search and by services/idea_neighbours.py, which finds their neighbours."""

    kind = IDEA

    def query(self, project_id: int):
        return select(Idea).where(Idea.project_id == project_id), Idea.updated_at, Idea.id

    def doc(self, row: Any) -> Doc | None:
        return idea_doc(row.Idea)

    def existing(self, project_id: int) -> Select:
        return select(cast(Idea.id, String)).where(Idea.project_id == project_id, Idea.status == IdeaStatus.OPEN)


DOC = "doc"


class DocPages(Indexer):
    """The pages of the project's doc sites (services/docs.py): found by agents and people, and the neighbours of
    a landed change that may make one outdated (orchestration/docs_watcher.py)."""

    kind = DOC

    def query(self, project_id: int):
        query = select(DocPage, DocSite.name.label("site"), DocSite.slug.label("site_slug")).join(DocSite, DocSite.id == DocPage.site_id).where(DocPage.project_id == project_id)
        return query, DocPage.updated_at, DocPage.id

    def doc(self, row: Any) -> Doc | None:
        page: DocPage = row.DocPage
        return Doc(
            kind=DOC, source_id=str(page.id), ref=f"doc page {page.page_key or page.id}", title=page.title, body=page.body, at=page.created_at,
            facts=_facts(f"site {row.site} ({row.site_slug})", f"edited by {page.edited_by}" if page.edited_by else None, None if page.until_seq is None else "an earlier version"),
            links={"doc_page_id": page.page_key or page.id}, sections=True,  # a chunk per section: the docs watcher names it (#190)
        )  # fmt: skip

    def existing(self, project_id: int) -> Select:
        return select(cast(DocPage.id, String)).where(DocPage.project_id == project_id)


FILE = "file"
FILE_SUFFIXES = (".md", ".markdown", ".mdx", ".txt", ".text", ".rst", ".adoc", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".xml", ".log", ".diff", ".patch")
FILE_TYPES = ("text/", "application/json", "application/x-ndjson", "application/xml", "application/yaml", "application/x-yaml", "application/toml")
MARKDOWN = (".md", ".markdown", ".mdx")
FILE_READ_BYTES = 256 * 1024  # of a longer file its start: about 250 chunks of text, of which FILE_MAX_CHUNKS are kept
FILE_MAX_CHUNKS = 200  # ~200 000 characters: a research result or a design fits whole, of a dump or log the start
FILE_BATCH = 20  # files a transaction: at most FILE_BATCH * FILE_MAX_CHUNKS chunks


def _texty() -> Any:
    """Attachments that may be text, by their name or type (the content decides: binary is left out)."""
    name = func.lower(Attachment.filename)
    return or_(*[name.like(f"%{suffix}") for suffix in FILE_SUFFIXES], *[func.lower(Attachment.content_type).like(f"{t}%") for t in FILE_TYPES])


def read_text(path: Path) -> str | None:
    """The start of a text file; None: not there, or binary (a NUL byte, or not mostly UTF-8)."""
    try:
        with path.open("rb") as fh:
            data = fh.read(FILE_READ_BYTES)
    except OSError:
        return None
    if b"\x00" in data[:8192]:
        return None
    text = data.decode("utf-8", errors="replace")
    if text.count("\ufffd") > max(8, len(text) // 100):  # an encoding that is not UTF-8, or binary: more noise than words
        return None
    return text.replace("\ufffd", "")


class Files(Indexer):
    """Text files attached to tickets and ideas (research results, designs, logs; chat files are not):
    found with their ticket. Files never change: a file is read once when it comes, and once more when its
    retention deletes it (``purged_at``: it leaves the index). Read in a thread, a few at a time."""

    kind = FILE
    batch = FILE_BATCH

    def query(self, project_id: int):
        query = (
            select(Attachment, Task.number.label("number"), Task.title.label("ticket_title"), Idea.title.label("idea_title"))
            .outerjoin(Task, Task.id == Attachment.task_id)
            .outerjoin(Idea, Idea.id == Attachment.idea_id)
            .where(Attachment.project_id == project_id, or_(Attachment.task_id.is_not(None), Attachment.idea_id.is_not(None)), _texty())
        )
        return query, func.coalesce(Attachment.purged_at, Attachment.created_at), Attachment.id

    def doc(self, row: Any) -> Doc | None:
        a: Attachment = row.Attachment
        if a.purged_at is not None:
            return None
        where = f"on ticket #{row.number}" if row.number is not None else f"of idea i{a.idea_id}"
        return Doc(
            kind=FILE, source_id=str(a.id), ref=a.filename[:120], title=row.ticket_title or row.idea_title or a.filename, body="", at=a.created_at,
            facts=_facts(where, f"attachment {a.id}"), ticket_number=row.number, paths=[f"{get_config().runner_uploads_dir}/{a.storage_name}"],
            links={"task_id": a.task_id, "attachment_id": a.id}, max_chunks=FILE_MAX_CHUNKS, sections=a.filename.lower().endswith(MARKDOWN),
        )  # fmt: skip

    async def changed(self, s: AsyncSession, project_id: int, cursor: str, limit: int) -> list[tuple[str, str, Doc | None]]:
        items = await super().changed(s, project_id, cursor, limit)
        uploads = get_config().uploads_dir
        files = [(i, uploads / Path(doc.paths[0]).name) for i, (_, _, doc) in enumerate(items) if doc is not None and doc.paths]
        texts = await asyncio.to_thread(lambda: [read_text(path) for _, path in files])
        for (i, _), text in zip(files, texts, strict=True):
            after, source_id, doc = items[i]
            if text is None:
                items[i] = (after, source_id, None)
            else:
                doc.body = text
        return items

    def existing(self, project_id: int) -> Select:
        return select(cast(Attachment.id, String)).where(
            Attachment.project_id == project_id, or_(Attachment.task_id.is_not(None), Attachment.idea_id.is_not(None)), Attachment.purged_at.is_(None), _texty()
        )


INDEXERS: tuple[Indexer, ...] = (Tickets(), Reports(), Decisions(), Comments(), Notes(), Ideas(), DocPages(), Files())
COMMIT = "commit"
KINDS = tuple(i.kind for i in INDEXERS) + (COMMIT,)


def commit_docs(repo: Repository, branch: str, commits: list[GitCommit], contexts: dict[str, CommitContext] | None = None) -> list[Doc]:
    """Commits of a repository's base branch: the message, the paths it changed and how much; with the
    ticket and work they came from (``commit_contexts``), which their messages leave out."""
    docs = []
    for c in commits:
        subject, _, rest = c.message.partition("\n")
        files = ", ".join(c.files) + (f" and {c.file_count - len(c.files)} more" if c.file_count > len(c.files) else "")
        body = rest.strip()
        if files:
            body += f"\n\nChanged {c.file_count} file{'s' if c.file_count != 1 else ''} (+{c.insertions} -{c.deletions}): {files}"
        context = (contexts or {}).get(c.sha)
        if context is not None:
            body += f"\n\n{context.text}"
        docs.append(Doc(
            kind=COMMIT, source_id=f"{repo.id}:{c.sha}", ref=c.sha[:10], title=subject.strip(), body=body.strip(), at=_utc(c.date),
            facts=_facts(f"{repo.name} ({branch})", c.author), ticket_number=context.ticket_number if context else None, repo=repo.name,
            paths=c.files or None, links={"repository_id": repo.id},
        ))  # fmt: skip
    return docs


# --- what a commit came from ----------------------------------------------------------------------------
# Commit messages name no tickets, decisions or work orders (they say what changed in the code). PlainBoard
# knows them: a commit is found by them through this context, which goes into the search index only.

BRANCH_COMMITS = 50  # of one landed branch, from its head down
TICKET_CHARS, REPORT_CHARS, DECISION_CHARS = 300, 500, 250


@dataclass
class CommitContext:
    ticket_number: int | None
    text: str


async def commit_contexts(s: AsyncSession, project_id: int, repo_id: int, commits: list[GitCommit], agent_author: str = "") -> dict[str, CommitContext]:
    """The ticket and work order each commit belongs to, where PlainBoard knows it. A landed branch's head
    (``Landing.head_sha``) and the commits below it that were merged with it (not on the base branch's own
    line); else, for a commit by the agents' git author, the one work order that ran when it was made (a
    direct push)."""
    by_sha = {c.sha: c for c in commits}
    if not by_sha:
        return {}
    heads: dict[str, Landing] = {}
    landed = await s.scalars(select(Landing).where(Landing.project_id == project_id, Landing.repository_id == repo_id, Landing.head_sha.in_(list(by_sha))).order_by(Landing.id))
    for landing in landed:
        if landing.status == LandingStatus.MERGED or landing.head_sha not in heads:
            heads[landing.head_sha] = landing  # the newest one, a merged one first
    owner: dict[str, tuple[int | None, int | None]] = {}  # sha -> (task id, assignment id)
    for head, landing in heads.items():
        sha = head
        for _ in range(BRANCH_COMMITS):
            commit = by_sha.get(sha)
            if commit is None or sha in owner or (sha != head and (commit.mainline is not False or sha in heads)):
                break  # read on another page, the base branch's own line (or unknown: a runner from before it), another branch
            owner[sha] = (landing.task_id, landing.assignment_id)
            sha = commit.parents[0] if commit.parents else ""
    rest = [c for c in commits if c.sha not in owner and agent_author and c.author == agent_author]
    if rest:
        times = {c.sha: _utc(c.date) for c in rest}
        ran = list(await s.execute(
            select(Assignment.id, Assignment.task_id, Assignment.created_at, Assignment.finished_at).where(
                Assignment.project_id == project_id, Assignment.run_id.is_not(None), Assignment.created_at <= max(times.values()),
                or_(Assignment.finished_at.is_(None), Assignment.finished_at >= min(times.values())),
            )
        ))  # fmt: skip
        now = utcnow()
        for sha, at in times.items():
            during = [a for a in ran if a.created_at <= at <= (a.finished_at or now)]
            if len(during) == 1:
                owner[sha] = (during[0].task_id, during[0].id)
    if not owner:
        return {}
    task_ids = {t for t, _ in owner.values() if t}
    tasks = {t.id: t for t in await s.scalars(select(Task).where(Task.id.in_(task_ids)))} if task_ids else {}
    work_ids = {a for _, a in owner.values() if a}
    work = {a.id: a for a in await s.scalars(select(Assignment).where(Assignment.id.in_(work_ids), Assignment.project_id == project_id))} if work_ids else {}
    decided: dict[int, Decision] = {}
    if tasks:
        for d in await s.scalars(select(Decision).where(Decision.task_id.in_(list(tasks)), Decision.answered_at.is_not(None)).order_by(Decision.answered_at)):
            decided[d.task_id] = d  # the latest answer
    texts: dict[tuple[int | None, int | None], CommitContext] = {}
    out = {}
    for sha, key in owner.items():
        if key not in texts:
            task, assignment = tasks.get(key[0]) if key[0] else None, work.get(key[1]) if key[1] else None
            texts[key] = _context(task, assignment, decided.get(task.id) if task else None)
        if texts[key].text:
            out[sha] = texts[key]
    return out


def _short(text: str | None, size: int) -> str:
    flat = " ".join(clean(text or "").split())
    if len(flat) <= size:
        return flat
    cut = flat.rfind(" ", 0, size)
    return flat[: cut if cut > size // 2 else size] + " …"


def _context(task: Task | None, assignment: Assignment | None, decision: Decision | None) -> CommitContext:
    lines = []
    if task is not None:
        lines.append(f"Ticket #{task.number}: {task.title}")
        if task.description:
            lines.append(_short(task.description, TICKET_CHARS))
    if assignment is not None:
        lines.append(f"Work order: {assignment.title}")
        if assignment.result:
            lines.append("Report: " + _short(assignment.result, REPORT_CHARS))
    if decision is not None:
        answer = decision.answer_text
        if decision.answer_option is not None and 0 <= decision.answer_option < len(decision.options or []):
            answer = f"{decision.options[decision.answer_option].get('label', '')} {answer}".strip()
        lines.append("Decision: " + _short(f"{decision.question} {answer}", DECISION_CHARS))
    return CommitContext(task.number if task else None, "\n".join(lines))


def _utc(iso: str) -> datetime:
    try:
        at = datetime.fromisoformat(iso)
    except ValueError:
        return utcnow()
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def stale_commits(project_id: int) -> Any:
    """Commits of repositories the project no longer has."""
    names = select(Repository.name).where(Repository.project_id == project_id)
    return and_(SearchDocument.project_id == project_id, SearchDocument.kind == COMMIT, or_(SearchDocument.repo.is_(None), SearchDocument.repo.not_in(names)))
