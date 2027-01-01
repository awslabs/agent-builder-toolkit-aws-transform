# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

logger = logging.getLogger(__name__)


class _Holder:
    """Mutable suggestion state (pending list + one-time-consumed flag)."""

    __slots__ = ("pending", "consumed", "closed")

    def __init__(self) -> None:
        self.pending: Optional[list[str]] = None
        self.consumed: bool = False
        self.closed: bool = False


class SuggestionsManager:
    """Manages pending suggestions for the current message.

    Each turn has its own holder, bound in a ContextVar: a streamed turn opens it with
    ``begin_turn_scope()``, a queued turn runs in ``turn_scope()``. Add/get/clear then operate on
    that holder, also from a tool on a worker thread (``asyncio.to_thread`` copies the context), so
    turns that run at the same time cannot take or overwrite each other's suggestions.

    Outside a turn they operate on one shared holder, which the next message/send reply without
    suggestions of its own takes. That covers work that a queued turn left running, and an agent
    that runs its turn on a thread without the caller's context.
    """

    def __init__(self) -> None:
        self._shared = _Holder()
        self._scope: ContextVar[Optional[_Holder]] = ContextVar("suggestions_scope", default=None)

    def _holder(self) -> _Holder:
        scoped = self._scope.get()
        return scoped if scoped is not None and not scoped.closed else self._shared

    def begin_turn_scope(self) -> None:
        """Isolate suggestions to the current turn (concurrent streaming path).

        Sets a fresh per-turn holder in a ContextVar. Because each streaming turn runs in
        its own asyncio task, this holder is visible only within that turn.
        """
        self._scope.set(_Holder())

    @contextmanager
    def turn_scope(self) -> Iterator[None]:
        """``begin_turn_scope`` for a task that runs other turns afterwards: ends with the block."""
        holder = _Holder()
        token = self._scope.set(holder)
        try:
            yield
        finally:
            holder.closed = True
            self._scope.reset(token)

    def add_suggestions(self, suggestions: list[str]) -> None:
        """Add suggestions to be included in the next message."""
        holder = self._holder()
        holder.pending = suggestions
        holder.consumed = False
        logger.info(f"New pending suggestions: {suggestions}")

    def get_and_consume_suggestions(self) -> Optional[list[str]]:
        """Get suggestions and mark them as consumed (one-time use)."""
        holder = self._holder()
        if holder.pending and not holder.consumed:
            holder.consumed = True
            return holder.pending

        logger.info("No suggestions to return (either None or already consumed)")
        return None

    def clear_suggestions(self) -> None:
        """Clear all pending suggestions."""
        holder = self._holder()
        holder.pending = None
        holder.consumed = False
        logger.info("Suggestions cleared")


# Global instance.
_suggestions_manager = SuggestionsManager()


def begin_turn_scope() -> None:
    """Open a per-turn suggestion scope (concurrent streaming)."""
    _suggestions_manager.begin_turn_scope()


@contextmanager
def turn_scope() -> Iterator[None]:
    """Isolate the suggestions that are set and consumed inside the block."""
    with _suggestions_manager.turn_scope():
        yield


def add_suggestions(suggestions: list[str]) -> None:
    """Add suggestions to the reply of the current turn."""
    _suggestions_manager.add_suggestions(suggestions)


def get_and_consume_suggestions() -> Optional[list[str]]:
    """Get and consume pending suggestions."""
    result = _suggestions_manager.get_and_consume_suggestions()
    return result


def clear_suggestions() -> None:
    """Clear pending suggestions."""
    _suggestions_manager.clear_suggestions()
