# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The keepalive of a silent stream: when it is sent, and that a turn ends as it does without it."""

import asyncio
from contextvars import ContextVar

import pytest
from strands import tool

from agent_builder_sdk.streaming.config import StreamingConfig
from agent_builder_sdk.streaming.keepalive import with_keepalive
from tests.streaming.scripted_turn import (
    event_of,
    fake_chat,
    frames_of,
    model_call,
    run_turn,
    stored,
    streaming_agent,
)

KEEPALIVE = "keepalive"
CFG = StreamingConfig(keepalive_seconds=0.05)
INTERRUPTED = "The response was interrupted before it finished."
TIMED_OUT = "The request took too long to process and was stopped."
tenant: ContextVar[str] = ContextVar("tenant")


def _with_keepalive(frames, interval=0.02):
    return with_keepalive(frames, interval, lambda: [KEEPALIVE])


async def _consume(stream):
    async for _ in stream:
        pass


# ---- with_keepalive ----


async def test_a_silence_gets_keepalives_and_a_fast_stream_gets_none():
    async def frames(silence):
        yield "a"
        await asyncio.sleep(silence)
        yield "b"

    first, *between, last = [f async for f in _with_keepalive(frames(0.1))]
    assert (first, last) == ("a", "b")
    assert len(between) >= 2 and set(between) == {KEEPALIVE}
    assert [f async for f in _with_keepalive(frames(0), interval=10)] == ["a", "b"]


async def test_an_error_of_the_frames_reaches_the_caller():
    error = LookupError("boom")

    async def frames():
        yield "a"
        raise error

    with pytest.raises(LookupError) as raised:
        await _consume(_with_keepalive(frames()))
    assert raised.value is error


async def test_the_frames_are_never_ahead_of_a_slow_caller():
    made = 0

    async def frames():
        nonlocal made
        for made in range(1, 5):
            yield made

    async for frame in _with_keepalive(frames(), interval=10):
        await asyncio.sleep(0.01)
        assert made == frame


async def test_a_cancel_reaches_the_frames_and_waits_for_their_cleanup():
    log = []

    async def frames():
        try:
            yield "a"
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)
            log.append("cleaned up")
            raise

    task = asyncio.create_task(_consume(_with_keepalive(frames())))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert log == ["cleaned up"]


async def test_a_second_cancel_ends_a_slow_cleanup():
    log = []

    async def frames():
        try:
            yield "a"
            await asyncio.sleep(60)
        finally:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                await asyncio.sleep(0.02)
                log.append("cleanup cancelled")
                raise

    task = asyncio.create_task(_consume(_with_keepalive(frames())))
    for _ in range(2):
        await asyncio.sleep(0.05)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert log == ["cleanup cancelled"]


async def test_a_cancel_during_a_close_reaches_the_caller():
    async def frames():
        try:
            yield "a"
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(60)

    async def close_early():
        stream = _with_keepalive(frames())
        while await anext(stream) != KEEPALIVE:
            pass
        await stream.aclose()

    task = asyncio.create_task(close_early())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("silent", [True, False])
async def test_a_close_ends_the_frames_before_it_returns(silent):
    log = []

    async def frames():
        try:
            yield "a"
            await asyncio.sleep(60)
        finally:
            log.append("closed")

    stream = _with_keepalive(frames())
    while await anext(stream) != (KEEPALIVE if silent else "a"):
        pass
    await stream.aclose()
    assert log == ["closed"]


async def test_a_close_returns_when_the_frames_catch_the_cancel_and_go_on():
    async def frames():
        yield "a"
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            pass
        yield "b"
        await asyncio.sleep(60)

    stream = _with_keepalive(frames())
    while await anext(stream) != KEEPALIVE:
        pass
    await asyncio.wait_for(stream.aclose(), 5)


# ---- a streamed turn ----


@tool
async def slow_tool() -> str:
    """Runs longer than several keepalive intervals."""
    await asyncio.sleep(0.3)
    return "done"


@tool
def read_tenant() -> str:
    """Reads what the caller of the turn set."""
    return tenant.get()


@tool
async def endless_tool() -> str:
    """Never returns."""
    await asyncio.sleep(60)
    return "never"


def _kinds(events):
    return [e["name"] if e["type"] == "CUSTOM" else e["type"] for e in events]


async def test_a_slow_tool_gets_keepalives_on_the_stream_and_none_in_the_chat():
    events, chat = await run_turn(
        CFG, model_call(("slow_tool", {})), model_call("The answer."), tools=[slow_tool]
    )

    kinds = _kinds(events)
    during_tool = kinds[kinds.index("TOOL_CALL_END") + 1 : kinds.index("TEXT_MESSAGE_START")]
    assert len(during_tool) >= 2 and set(during_tool) == {KEEPALIVE}
    assert {"type": "CUSTOM", "name": "keepalive", "value": {}} in events
    assert kinds[-1] == "RUN_FINISHED"
    assert [text for _, _, text, _ in chat] == [
        "Using tool `slow_tool`\n```json\n{}\n```",
        "The answer.",
    ]


async def test_the_default_sends_no_keepalive():
    events, _ = await run_turn(
        StreamingConfig(), model_call(("slow_tool", {})), model_call("Hi."), tools=[slow_tool]
    )
    assert KEEPALIVE not in _kinds(events)


async def test_a_keepalive_before_the_first_event_opens_the_run_once():
    slow_start = [lambda: asyncio.sleep(0.2), *model_call("The answer.")]

    events, _ = await run_turn(CFG, slow_start)

    kinds = _kinds(events)
    assert kinds[:2] == ["RUN_STARTED", KEEPALIVE]
    assert kinds.count("RUN_STARTED") == 1


async def test_a_keepalive_in_the_middle_of_a_text_does_not_split_it():
    start, first, *rest = model_call("The answer ")
    pause = [lambda: asyncio.sleep(0.2), {"contentBlockDelta": {"delta": {"text": "is 3."}}}]

    events, _ = await run_turn(CFG, [start, first, *pause, *rest])

    text = [kind for kind in _kinds(events) if kind.startswith("TEXT_MESSAGE")]
    content = "TEXT_MESSAGE_CONTENT"
    assert text == ["TEXT_MESSAGE_START", content, content, "TEXT_MESSAGE_END"]
    assert KEEPALIVE in _kinds(events)


async def test_the_turn_keeps_its_ids_and_the_context_of_its_caller():
    agent = streaming_agent(
        CFG, model_call(("read_tenant", {})), model_call("Hi."), tools=[read_tenant]
    )
    tenant.set("tenant-1")
    with fake_chat():
        frames = [frame async for frame in frames_of(agent, CFG)]

    assert {frame["contextId"] for frame in frames} == {"ctx-1"}
    assert event_of(frames[0])["threadId"] == "conv-1"
    assert "tenant-1" in str(agent.model.requests[1][-1])


async def test_no_keepalive_follows_the_terminal_frame():
    class SlowToEnd:
        async def stream_async(self, *args, **kwargs):
            yield {"data": "The answer."}
            yield {"result": object()}
            await asyncio.sleep(0.3)

    agent = streaming_agent(CFG)
    agent.stream_async = SlowToEnd().stream_async
    with fake_chat():
        kinds = _kinds([event_of(frame) async for frame in frames_of(agent, CFG)])
    assert kinds[-1] == "RUN_FINISHED"


async def test_a_turn_over_its_budget_ends_with_the_timeout_error():
    cfg = StreamingConfig(keepalive_seconds=0.05, turn_timeout_seconds=0.3)

    events, chat = await run_turn(cfg, model_call(("endless_tool", {})), tools=[endless_tool])

    assert KEEPALIVE in _kinds(events)
    assert events[-1] == {"type": "RUN_ERROR", "message": TIMED_OUT}
    assert [text for _, _, text, _ in chat][1:] == [TIMED_OUT]


async def test_an_error_in_the_turn_ends_with_the_generic_error():
    events, chat = await run_turn(CFG, [RuntimeError("secret detail")])

    message = "An internal error occurred while processing the streaming turn."
    assert events[-1] == {"type": "RUN_ERROR", "message": message}
    assert [text for _, _, text, _ in chat] == [message]


@pytest.mark.parametrize("how", ["cancel", "close"])
async def test_a_client_that_leaves_ends_the_turn_and_frees_the_agent(how):
    agent = streaming_agent(
        CFG, model_call(("endless_tool", {})), model_call("Hello again."), tools=[endless_tool]
    )
    with fake_chat() as chat:
        stream = frames_of(agent, CFG)
        while event_of(await anext(stream))["type"] != "CUSTOM":
            pass
        if how == "cancel":
            reader = asyncio.create_task(_consume(stream))
            await asyncio.sleep(0.02)
            reader.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reader
        else:
            await stream.aclose()
        next_turn = [event_of(frame) async for frame in frames_of(agent, CFG)]

    assert next_turn[-1]["type"] == "RUN_FINISHED"
    assert [text for _, _, text, _ in stored(chat)][1:] == [INTERRUPTED, "Hello again."]


async def test_a_turn_without_a_context_id_is_rejected():
    with pytest.raises(ValueError, match="contextId is required"):
        await anext(frames_of(streaming_agent(CFG), CFG, context_id=None))
