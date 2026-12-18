"""Per-task streaming event sink shared by sudo approval and transfer progress."""

from __future__ import annotations

import contextvars
import inspect
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

EventCallback = Callable[[dict[str, Any]], Awaitable[None] | None]
_EVENT_SINK: contextvars.ContextVar[EventCallback | None] = contextvars.ContextVar(
    "ghosthand_event_sink", default=None
)


def get_event_sink() -> EventCallback | None:
    """Return the active per-task event callback, or None when unset."""
    return _EVENT_SINK.get()


@contextmanager
def event_sink(callback: EventCallback | None) -> Iterator[None]:
    """Bind a per-task event callback for progress and lifecycle notices."""
    token = _EVENT_SINK.set(callback)
    try:
        yield
    finally:
        _EVENT_SINK.reset(token)


async def emit_event(
    payload: dict[str, Any], *, callback: EventCallback | None = None
) -> None:
    """Invoke the explicit or active context event callback with payload."""
    target = _EVENT_SINK.get() if callback is None else callback
    if target is None:
        return
    result = target(payload)
    if inspect.isawaitable(result):
        await result
