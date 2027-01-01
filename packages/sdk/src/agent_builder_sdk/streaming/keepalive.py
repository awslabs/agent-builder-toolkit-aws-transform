# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Send something on a stream while its next frame is slow to come."""

import asyncio
from contextlib import aclosing
from typing import Any, AsyncGenerator, Callable, Iterable, Optional, TypeVar

T = TypeVar("T")

_END: Any = object()


async def with_keepalive(
    frames: AsyncGenerator[T, None], interval: float, keepalive: Callable[[], Iterable[T]]
) -> AsyncGenerator[T, None]:
    """Yield ``frames``, and ``keepalive()`` each time ``interval`` seconds pass without a frame.

    A generator cannot yield while it waits, so ``frames`` runs in a task of its own, with a copy of
    the caller's context. It makes a frame only when the caller asks for one. An error of ``frames``
    is raised here. When the caller stops early, by a cancel or a close, ``frames`` is cancelled and
    has ended before this generator returns.
    """
    asked: asyncio.Queue[asyncio.Future[T]] = asyncio.Queue()
    stopping = False

    async def run() -> None:
        async with aclosing(frames):
            # stopping: frames can catch the cancel below and still give a frame.
            while not stopping:
                slot = await asked.get()
                frame = await anext(frames, _END)
                if frame is _END:
                    return
                slot.set_result(frame)

    task = asyncio.create_task(run())
    try:
        while True:
            slot: asyncio.Future[T] = asyncio.get_running_loop().create_future()
            asked.put_nowait(slot)
            while True:
                done, _ = await asyncio.wait(
                    {slot, task}, timeout=interval, return_when=asyncio.FIRST_COMPLETED
                )
                if done:
                    break
                for frame in keepalive():
                    yield frame
            if not slot.done():
                task.result()
                return
            yield slot.result()
    finally:
        stopping = True
        task.cancel()
        # A server may cancel many times. Without this task each cancel would reach frames, so pass
        # it on, and then raise it for the caller.
        cancelled: Optional[asyncio.CancelledError] = None
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError as error:
                cancelled = error
                task.cancel()
        if cancelled is not None:
            raise cancelled
