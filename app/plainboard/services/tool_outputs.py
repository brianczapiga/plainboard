"""Read-only board results kept in memory for one turn, after checking access and hiding secrets."""

from __future__ import annotations

import secrets
from collections.abc import Callable

from .errors import ServiceError

LISTS = {"search_history", "doc_search", "list_tasks", "get_board_summary", "list_notes", "list_assignments", "list_signals", "list_runs"}
# Keep full details and paginated doc listings with their next offset intact on first read.
DETAILS = {"get_task", "get_comments", "get_note", "get_idea", "read_doc_page", "list_docs"}
READS = LISTS | DETAILS
PREVIEW = 2400
BUDGET = 1_000_000


class ToolOutputs:
    def __init__(self) -> None:
        self.results: dict[str, tuple[str, str]] = {}
        self.size = 0

    def compact(self, name: str, text: str, redact: Callable[[str], str]) -> str:
        if len(text) < 800 or name not in READS:
            return text
        text = redact(text)
        for key, result in self.results.items():
            if result == (name, text):
                return f"Same {name} result ({len(text)} chars). Reload this turn: read_output(id={key!r})."
        if self.size + len(text) > BUDGET:
            return text  # never evict a page already promised to the agent
        key = secrets.token_hex(6)
        self.results[key] = (name, text)
        self.size += len(text)
        if name in DETAILS or len(text) <= PREVIEW:
            return text
        end = text.rfind("\n", PREVIEW // 2, PREVIEW) + 1 or PREVIEW
        return text[:end] + f"\n… {end}/{len(text)} chars. More this turn: read_output(id={key!r}, offset={end})."

    def read(self, key: str, offset: int, limit: int, find: str, allowed: Callable[[str], bool]) -> str:
        result = self.results.get(key)
        if result is None or not allowed(result[0]):
            raise ServiceError("No such output in this turn. Repeat the original query.")
        text = result[1]
        if offset >= len(text):
            raise ServiceError(f"Only {len(text)} characters in this output.")
        if find:
            at = text.find(find, offset)
            if at < 0:
                raise ServiceError("No matching text from this offset.")
            offset = max(offset, at - min(200, limit // 4))
        end = offset + limit
        more = f"\n… {end}/{len(text)} chars. More: read_output(id={key!r}, offset={end})." if end < len(text) else ""
        return text[offset:end] + more
