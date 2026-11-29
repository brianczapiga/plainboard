"""Messages for a running turn. Providers pick them up between the agent's steps."""

from __future__ import annotations

import time

_pending: dict[str, list[tuple[str, str]]] = {}  # run -> (text, key)
_urgent_since: dict[str, float] = {}
_read: dict[str, list[str]] = {}  # run -> keys of notices the agent got, not yet told to PlainBoard


def push(run_id: str, text: str, urgent: bool = False, key: str = "") -> None:
    """``key``: PlainBoard's name for the notice; the turn says when the agent got it (``read``)."""
    _pending.setdefault(run_id, []).append((text, key))
    if urgent:
        _urgent_since.setdefault(run_id, time.monotonic())


def take(run_id: str) -> list[tuple[str, str]]:
    """The waiting notices, not yet counted as read: ``mark_read`` once the agent has them, else ``push`` them back."""
    _urgent_since.pop(run_id, None)
    return _pending.pop(run_id, [])


def mark_read(run_id: str, items: list[tuple[str, str]]) -> None:
    if keys := [key for _, key in items if key]:
        _read.setdefault(run_id, []).extend(keys)


def drain(run_id: str) -> list[str]:
    """The waiting notices, handed to the agent now."""
    items = take(run_id)
    mark_read(run_id, items)
    return [text for text, _ in items]


def discard(run_id: str) -> None:
    """The turn is over: what it did not get stays unread (PlainBoard brings it with the next turn)."""
    _urgent_since.pop(run_id, None)
    _pending.pop(run_id, None)
    _read.pop(run_id, None)


def read(run_id: str) -> list[str]:
    """Keys of the notices the agent got since the last call."""
    return _read.pop(run_id, [])


def pending(run_id: str) -> bool:
    return bool(_pending.get(run_id))


def urgent_waiting(run_id: str) -> float:
    """Seconds an urgent message has been waiting to be picked up; 0 if there is none."""
    since = _urgent_since.get(run_id)
    return time.monotonic() - since if since is not None else 0.0
