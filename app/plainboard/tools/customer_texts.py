"""Customer texts of many tickets and ideas at once: a compact list of what lacks them, and setting them in
batches. Open to every member, so a cheaper one can write them; they change nothing else of a ticket."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from ..models import Idea
from ..schemas import CUSTOMER_DESCRIPTION_MAX, CUSTOMER_TITLE_MAX, CustomerTextIn, LanguageCode, Status
from ..services import customer_texts as texts
from ..services.util import truncate
from .board import CUSTOMER_TEXTS
from .registry import ALL, ToolContext, tool


class CustomerTextTodoArgs(BaseModel):
    kind: Literal["tickets", "ideas"] = Field(default="tickets", description="ideas = open ideas")
    status: Status | None = None
    label: str | None = None
    archived: bool = Field(default=False, description="true = also archived tickets")
    missing: Literal["any", "all", "none"] = Field(default="any", description="any = lacks a title in some customer language (or in lang), all = has no customer text, none = no filter")
    lang: LanguageCode | None = Field(default=None, description="With missing=any: only this language counts")
    after: int = Field(default=0, ge=0, description="Start after this number/id, as the last page says")
    limit: int = Field(default=50, ge=1, le=200)


class CustomerTextEntry(BaseModel):
    number: int | None = Field(default=None, description="Ticket number")
    idea: int | None = Field(default=None, description="Idea id (i12 -> 12)")
    customer_title: str | None = Field(default=None, max_length=CUSTOMER_TITLE_MAX, description="Empty = hidden from customers")
    customer_description: str | None = Field(default=None, max_length=CUSTOMER_DESCRIPTION_MAX)
    customer_texts: dict[LanguageCode, CustomerTextIn] | None = Field(default=None, description=CUSTOMER_TEXTS)

    @model_validator(mode="after")
    def one_target(self) -> CustomerTextEntry:
        if (self.number is None) == (self.idea is None):
            raise ValueError("give either number or idea")
        return self


class SetCustomerTextsArgs(BaseModel):
    entries: list[CustomerTextEntry] = Field(min_length=1, max_length=200, description="Only the fields given change")


@tool("customer_text_todo", "Tickets or open ideas lacking customer texts, compact (short description, existing texts), in pages.", CustomerTextTodoArgs, roles=ALL)
async def customer_text_todo(ctx: ToolContext, args: CustomerTextTodoArgs) -> str:
    project = ctx.project
    langs = texts.languages(project)
    items = await texts.todo(
        ctx.session, project, ideas=args.kind == "ideas", status=args.status, label=args.label, archived=args.archived, missing_filter=args.missing, lang=args.lang, after=args.after
    )
    lines = [f"Customer languages: {', '.join(langs)} (first = default)." + ("" if items else " Nothing found.")]
    for item in items[: args.limit]:
        if isinstance(item, Idea):
            ref, title, body = f"i{item.id}", item.title or truncate(item.text, 80), item.text
        else:
            ref, title, body = f"#{item.number} [{item.status}{', archived' if item.archived_at else ''}]", item.title, item.description
        gaps = texts.missing(item, project)
        short = truncate(" ".join(body.split()), 150)
        lines.append(f"{ref} {title}" + (f": {short}" if short and short != title else "") + (f" (missing: {', '.join(gaps)})" if gaps else ""))
        have = [(lang, *texts.texts(item, lang, project)) for lang in langs]
        if shown := " | ".join(f"{lang}: {t}" + (f" - {d}" if d else "") for lang, t, d in have if t or d):
            lines.append("  " + shown)
    if len(items) > args.limit:
        last = items[args.limit - 1]
        lines.append(f"({len(items) - args.limit} more: after={last.id if isinstance(last, Idea) else last.number})")
    return "\n".join(lines)


@tool(
    "set_customer_texts",
    "Set the customer texts of many tickets and ideas in one call, nothing else of them. Only the fields given change, e.g. one language.",
    SetCustomerTextsArgs,
    roles=ALL,
)
async def set_customer_texts(ctx: ToolContext, args: SetCustomerTextsArgs) -> str:
    entries = [e.model_dump(exclude_none=True) for e in args.entries]
    for entry, given in zip(entries, args.entries):
        if given.customer_texts is not None:
            entry["customer_texts"] = {lang: t.model_dump(exclude_unset=True) for lang, t in given.customer_texts.items()}
    count, errors = await texts.set_many(ctx.session, ctx.project, entries)
    return f"Set {count} of {len(entries)}." + (" Errors: " + "; ".join(errors) if errors else "")
