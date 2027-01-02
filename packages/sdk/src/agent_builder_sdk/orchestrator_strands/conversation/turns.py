# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One turn at a time per conversation, for the queue worker and the streams of one server."""

import asyncio
from typing import Callable, Dict, Set

from strands.types.exceptions import ConcurrencyException

# A waiting stream sends nothing, and many proxies close a connection after 60 silent seconds.
STREAM_WAIT_SECONDS = 50.0


class ConversationTurns:
    """The conversations that have a turn running, by the source id of ``classify_source``.

    Two turns that run at the same time mix their messages in the one stored history, and a tool
    result that no longer follows its tool call makes the model refuse every later turn.

    Only a stream ever waits, for the queued turn of its conversation and for at most
    ``STREAM_WAIT_SECONDS``. The queue worker sets a request of a busy conversation aside, and a
    second stream is refused, so no two turns can wait for each other. Use it on one event loop.

    Args:
        on_stream_end: Called with the conversation when its stream ends, before any other stream
            can start. The queue worker then takes it for the request that it set aside.
    """

    def __init__(self, on_stream_end: Callable[[str], None]) -> None:
        self._on_stream_end = on_stream_end
        self._streams: Set[str] = set()  # a stream runs, or waits for the queued turn
        self._queued: Dict[str, asyncio.Event] = {}  # set when the running queued turn ends

    def begin_queued(self, conversation: str) -> bool:
        """Start a queued turn, unless the conversation is busy (False)."""
        if conversation in self._streams or conversation in self._queued:
            return False
        self._queued[conversation] = asyncio.Event()
        return True

    def end_queued(self, conversation: str) -> None:
        """End the queued turn. A stream that waits for it goes on."""
        self._queued.pop(conversation).set()

    async def begin_stream(self, conversation: str) -> None:
        """Start a streamed turn, after the queued turn of the conversation if one runs.

        Raises:
            ConcurrencyException: Another stream of the conversation runs or waits, or the queued
                turn did not end in time.
        """
        if conversation in self._streams:
            raise ConcurrencyException("The conversation already has a stream.")
        self._streams.add(conversation)
        queued_turn_ended = self._queued.get(conversation)
        if queued_turn_ended is None:
            return
        try:
            async with asyncio.timeout(STREAM_WAIT_SECONDS):
                await queued_turn_ended.wait()
        except TimeoutError:
            self.end_stream(conversation)
            raise ConcurrencyException("The queued turn of the conversation still runs.") from None
        except asyncio.CancelledError:
            self.end_stream(conversation)
            raise

    def end_stream(self, conversation: str) -> None:
        """End the streamed turn."""
        self._streams.discard(conversation)
        self._on_stream_end(conversation)
