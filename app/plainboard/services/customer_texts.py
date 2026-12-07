"""Customer texts in several languages (#79).

A project has a list of customer languages (``Project.customer_languages``, codes like "en"), the
first is its default. The texts of the default language are the ticket's ``customer_title`` and
``customer_description``; those of the others are in ``Task.customer_texts`` (code -> {title,
description}). Texts of a language that was removed from the list stay there and come back when the
language is added again. A ticket is public when it has a customer title in the default language.
Ideas have the same three fields and rules (#220).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..events import bus
from ..models import Idea, IdeaStatus, Project, Task
from .errors import ServiceError

DEFAULT_LANGUAGES = ["en"]

Texted = Task | Idea  # what has customer texts

# Codes offered in the settings, with their English names (prompts) and the names a project's language may be written in.
LANGUAGES: dict[str, str] = {
    "en": "English",
    "de": "German",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "nl": "Dutch",
    "pl": "Polish",
    "pt": "Portuguese",
    "sv": "Swedish",
    "da": "Danish",
    "no": "Norwegian",
    "fi": "Finnish",
    "cs": "Czech",
    "sk": "Slovak",
    "hu": "Hungarian",
    "ro": "Romanian",
    "el": "Greek",
    "tr": "Turkish",
    "ru": "Russian",
    "uk": "Ukrainian",
    "ar": "Arabic",
    "he": "Hebrew",
    "hi": "Hindi",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
}


def name(code: str) -> str:
    return LANGUAGES.get(code, code)


def languages(project: Project) -> list[str]:
    return list(project.customer_languages or DEFAULT_LANGUAGES)


def default(project: Project) -> str:
    return languages(project)[0]


def texts(task: Texted, lang: str, project: Project) -> tuple[str, str]:
    """Title and description of a ticket or idea in one language ("" where there is none)."""
    if lang == default(project):
        return task.customer_title, task.customer_description
    other = (task.customer_texts or {}).get(lang) or {}
    return other.get("title", ""), other.get("description", "")


def served(item: Texted, project: Project, lang: str | None) -> tuple[str, str, str]:
    """What customers get (public API): language, title and description in ``lang`` where the item has a
    title there, else in the default language."""
    first = default(project)
    if lang and lang != first and lang in languages(project):
        title, description = texts(item, lang, project)
        if title.strip():
            return lang, title.strip(), description.strip()
    return first, item.customer_title.strip(), item.customer_description.strip()


def missing(task: Texted, project: Project) -> list[str]:
    """The project's languages without a customer title on this ticket."""
    return [lang for lang in languages(project) if not texts(task, lang, project)[0].strip()]


def apply(task: Texted, project: Project, given: dict[str, dict]) -> None:
    """Sets texts per language: only the fields given; a language left without title and description goes."""
    known = languages(project)
    if unknown := [lang for lang in given if lang not in known]:
        raise ServiceError(f"Not a customer language of this project: {', '.join(unknown)} (it has: {', '.join(known)})")
    others = dict(task.customer_texts or {})
    for lang, fields in given.items():
        fields = {k: v for k, v in fields.items() if v is not None}
        if lang == known[0]:
            if "title" in fields:
                task.customer_title = fields["title"]
            if "description" in fields:
                task.customer_description = fields["description"]
            continue
        entry = {"title": "", "description": "", **others.get(lang, {}), **fields}
        if entry["title"] or entry["description"]:
            others[lang] = entry
        else:
            others.pop(lang, None)
    task.customer_texts = others


async def switch_default(session: AsyncSession, project: Project, new: str) -> list[Texted]:
    """Makes another language the default: on every ticket and idea its texts become customer_title/description,
    and those of the old default go to customer_texts. Returns the tickets and ideas that changed."""
    old = default(project)
    changed: list[Texted] = []
    rows = [*(await session.scalars(select(Task).where(Task.project_id == project.id))).all(), *(await session.scalars(select(Idea).where(Idea.project_id == project.id))).all()]
    for task in rows:
        others = dict(task.customer_texts or {})
        if not (task.customer_title or task.customer_description or new in others):
            continue
        if task.customer_title or task.customer_description:
            others[old] = {"title": task.customer_title, "description": task.customer_description}
        else:
            others.pop(old, None)
        moved = others.pop(new, {})
        task.customer_title = moved.get("title", "")
        task.customer_description = moved.get("description", "")
        task.customer_texts = others
        changed.append(task)
    return changed


async def counts(session: AsyncSession, project: Project) -> dict[str, int]:
    """How many tickets and ideas have texts per language, also in languages no longer in the list."""
    out: dict[str, int] = {}
    first = default(project)
    rows = [
        *(await session.execute(select(Task.customer_title, Task.customer_description, Task.customer_texts).where(Task.project_id == project.id))).all(),
        *(await session.execute(select(Idea.customer_title, Idea.customer_description, Idea.customer_texts).where(Idea.project_id == project.id))).all(),
    ]
    for title, description, others in rows:
        if title or description:
            out[first] = out.get(first, 0) + 1
        for lang in others or {}:
            out[lang] = out.get(lang, 0) + 1
    return out


async def todo(
    session: AsyncSession, project: Project, *, ideas: bool, status: str | None, label: str | None, archived: bool, missing_filter: str, lang: str | None, after: int
) -> list[Texted]:
    """Tickets (or open ideas) for writing customer texts, by number (id): missing_filter "any" = without a
    title in some language (or in ``lang``), "all" = without any customer text, "none" = all of them."""
    known = languages(project)
    if lang and lang not in known:
        raise ServiceError(f"Not a customer language of this project: {lang} (it has: {', '.join(known)})")
    if ideas:
        q = select(Idea).where(Idea.project_id == project.id, Idea.status == IdeaStatus.OPEN, Idea.id > after).order_by(Idea.id)
    else:
        q = select(Task).where(Task.project_id == project.id, Task.number > after).order_by(Task.number)
        if not archived:
            q = q.where(Task.archived_at.is_(None))
        if status:
            q = q.where(Task.status == status)
    items: list[Texted] = list((await session.scalars(q)).all())
    if label and not ideas:
        items = [t for t in items if label.lower() in (x.lower() for x in t.labels)]
    if missing_filter == "all":
        items = [i for i in items if not (i.customer_title.strip() or i.customer_description.strip() or i.customer_texts)]
    elif missing_filter == "any":
        wanted = {lang} if lang else set(known)
        items = [i for i in items if wanted & set(missing(i, project))]
    return items


async def set_many(session: AsyncSession, project: Project, entries: list[dict]) -> tuple[int, list[str]]:
    """Sets customer texts of many tickets ("number") and ideas ("idea"): only the fields given. An entry that
    fails changes nothing and the others still apply. Returns how many changed and the errors per entry."""
    from . import board as board_service  # both import this module
    from . import ideas as idea_service

    numbers = [e["number"] for e in entries if e.get("number") is not None]
    idea_ids = [e["idea"] for e in entries if e.get("idea") is not None]
    tasks = {t.number: t for t in await session.scalars(select(Task).where(Task.project_id == project.id, Task.number.in_(numbers)))} if numbers else {}
    ideas = {i.id: i for i in await session.scalars(select(Idea).where(Idea.project_id == project.id, Idea.id.in_(idea_ids)))} if idea_ids else {}
    changed: dict[tuple[str, int], Texted] = {}
    errors = []
    for entry in entries:
        is_task = entry.get("number") is not None
        ref = f"#{entry['number']}" if is_task else f"i{entry['idea']}"
        item = tasks.get(entry["number"]) if is_task else ideas.get(entry["idea"])
        fields = {k: entry[k] for k in ("customer_title", "customer_description", "customer_texts") if entry.get(k) is not None}
        if item is None or not fields:
            errors.append(f"{ref}: {'not found' if item is None else 'nothing to set'}")
            continue
        if given := fields.pop("customer_texts", None):
            try:
                apply(item, project, given)  # checks the languages before it changes anything
            except ServiceError as exc:
                errors.append(f"{ref}: {exc}")
                continue
        for key, value in fields.items():
            setattr(item, key, value)
        changed[("task" if is_task else "idea", item.id)] = item
    await session.commit()
    changed_tasks = [i for (kind, _), i in changed.items() if kind == "task"]
    changed_ideas = [i for (kind, _), i in changed.items() if kind == "idea"]
    for out in await board_service.task_outs(session, changed_tasks) if changed_tasks else []:
        bus.publish(project.id, "task.upserted", out)
    if changed_ideas:
        await idea_service.publish(session, project.id, changed_ideas)
    return len(changed), errors
