# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import asyncio
import copy
import json
import time
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest
from strands import tool
from strands.hooks import AfterModelCallEvent
from strands.models import Model
from strands.types.exceptions import MaxTokensReachedException, ModelThrottledException

from agent_builder_sdk.custom_types.orchestrator_agent_types import (
    A2AContext,
    ConversationContext,
    ProcessMessageRequest,
)
from agent_builder_sdk.message_queue import (
    LocalRequestQueue,
    LocalResponseStore,
    QueueRequest,
    QueueResponse,
    RequestStatus,
)
from agent_builder_sdk.orchestrator_strands.base_orchestrator import AsyncBaseOrchestrator
from agent_builder_sdk.orchestrator_strands.conversation.constants import MessageSourceType
from agent_builder_sdk.orchestrator_strands.conversation.repository import (
    TurnErrorNote,
    conversation_source_type,
    turn_deadline,
    turn_error_note,
)
from agent_builder_sdk.orchestrator_strands.hooks import ConversationHookProvider
from agent_builder_sdk.orchestrator_strands.hooks.blank_reply_hook_provider import (
    BlankReplyHookProvider,
)
from agent_builder_sdk.orchestrator_strands.hooks.output_limit_recovery import (
    CUT_OFF_MARK,
    OUTPUT_LIMIT_NOTE,
    SMALLER_STEPS_NOTICE,
    OutputLimitRecoveryHookProvider,
)
from agent_builder_sdk.orchestrator_strands.hooks.transient_retry_strategy import (
    RESUME_SUGGESTION,
    TransientRetryStrategy,
)
from agent_builder_sdk.request_handler.queue_handler import QueueRequestHandler
from agent_builder_sdk.streaming import StreamState
from agent_builder_sdk.streaming.config import DEFAULT_STREAMING_CONFIG
from agent_builder_sdk.utils import (
    A2A_CHAT_SUGGESTIONS_EXT,
    extract_text_from_strands_agent_response,
)

_Events = list[dict[str, Any]]
_NOTES: list[str] = []


@tool
def record_note(note: str) -> str:
    """Record a note."""
    _NOTES.append(note)
    return "recorded"


def _delta(delta: dict[str, Any], start: Optional[dict[str, Any]] = None) -> _Events:
    return [
        {"contentBlockStart": {"start": start or {}}},
        {"contentBlockDelta": {"delta": delta}},
        {"contentBlockStop": {}},
    ]


def _say(text: str) -> _Events:
    return _delta({"text": text})


def _think(text: str) -> _Events:
    return _delta({"reasoningContent": {"text": text}})


def _call(tool_use_id: str, arguments: Optional[str] = None) -> _Events:
    return _delta(
        {"toolUse": {"input": arguments or json.dumps({"note": tool_use_id})}},
        {"toolUse": {"toolUseId": tool_use_id, "name": "record_note"}},
    )


def _reply(stop: str, *blocks: _Events) -> _Events:
    events = [event for block in blocks for event in block]
    return [{"messageStart": {"role": "assistant"}}, *events, {"messageStop": {"stopReason": stop}}]


_CUT_CALL = _reply("max_tokens", _call("cut", '{"note": "a long no'))
_CUT_TEXT = _reply("max_tokens", _say("Step 1: back up. Step 2: st"))
_DONE = _reply("end_turn", _say("Done."))


def _ask_again(event: AfterModelCallEvent) -> None:
    event.retry = event.stop_response.stop_reason == "max_tokens"


class _Agent:
    """An orchestrator with stored history whose model plays one script per call: a list of
    events, an exception to raise, or a callable that returns one of the two."""

    def __init__(
        self,
        folder: Path,
        *scripts: Any,
        hooks: Optional[list[Any]] = None,
        recovery_first: bool = False,
    ) -> None:
        self.folder = folder
        self.scripts = list(scripts)
        self.requests: list[list[dict[str, Any]]] = []
        all_hooks = [
            ConversationHookProvider(storage_dir=str(folder)),
            *(hooks or []),
            OutputLimitRecoveryHookProvider(),
        ]
        self.orchestrator = AsyncBaseOrchestrator(
            "",
            custom_tools=[record_note],
            hooks=all_hooks[::-1] if recovery_first else all_hooks,
            retry_strategy=TransientRetryStrategy(initial_delay=0, max_attempts=2),
        )
        self.orchestrator.callback_handler = lambda **kwargs: None
        self.orchestrator.model = create_autospec(Model, spec_set=True, instance=True)
        # A mock attribute is truthy, and Strands clears the history of a stateful model.
        self.orchestrator.model.stateful = False
        self.orchestrator.model.stream.side_effect = self._stream

    async def _stream(self, messages: Any, *args: Any, **kwargs: Any) -> AsyncGenerator[Any, None]:
        self.requests.append(copy.deepcopy(messages))
        script = self.scripts.pop(0)
        if callable(script):
            script = script()
        if isinstance(script, BaseException):
            raise script
        for event in script:
            yield event

    async def turn(self, message: str = "Go", **invocation_state: Any) -> str:
        result = await self.orchestrator.invoke_async(message, invocation_state=invocation_state)
        return extract_text_from_strands_agent_response(result)

    def stored(self) -> list[dict[str, Any]]:
        saved = json.loads((self.folder / "conversations.json").read_text())["conversations"]
        return [
            entry["message"]
            for sources in saved.values()
            for entries in sources.values()
            for entry in entries
        ]


@pytest.fixture(autouse=True)
def user_turn() -> Iterator[None]:
    _NOTES.clear()
    token = conversation_source_type.set(MessageSourceType.USER)
    yield
    conversation_source_type.reset(token)


@pytest.fixture
def note() -> Iterator[TurnErrorNote]:
    """The empty note a queue worker hands a user turn whose reply it delivers."""
    holder = TurnErrorNote()
    token = turn_error_note.set(holder)
    yield holder
    turn_error_note.reset(token)


def _stream_state() -> StreamState:
    return StreamState(thread_id="conv-1", context_id="ctx-1")


# ---- a tool call cut off at the limit ------------------------------------------------


async def test_a_cut_off_tool_call_is_asked_for_once_more_in_smaller_steps(
    tmp_path: Path, note: TurnErrorNote
) -> None:
    agent = _Agent(tmp_path, _CUT_CALL, _reply("tool_use", _call("small")), _DONE)

    assert await agent.turn("Write it") == "Done."

    assert _NOTES == ["small"]
    assert agent.requests[1][-1]["content"] == [
        {"text": "Write it"},
        {"text": SMALLER_STEPS_NOTICE},
    ]
    assert [message["role"] for message in agent.stored()] == ["user", "assistant"] * 2
    assert note.text is None


async def test_the_notice_stays_in_the_models_view_for_the_turn_and_never_reaches_the_store(
    tmp_path: Path,
) -> None:
    """The retried call's signed thinking was written with the notice in view, so the rest of the
    turn replays both."""
    agent = _Agent(tmp_path, _CUT_CALL, _reply("tool_use", _think("Smaller."), _call("small")))
    while_running: list[str] = []

    def last_call() -> _Events:
        while_running.append(str(agent.stored()))
        return _DONE

    agent.scripts += [last_call, _DONE]
    await agent.turn("Write it")

    assert SMALLER_STEPS_NOTICE in str(agent.requests[2][0])
    assert "Smaller." in str(agent.requests[2])
    assert SMALLER_STEPS_NOTICE not in while_running[0]
    assert SMALLER_STEPS_NOTICE not in str(agent.stored())
    assert SMALLER_STEPS_NOTICE not in str(agent.orchestrator.messages)

    await agent.turn("Thanks")
    assert SMALLER_STEPS_NOTICE not in str(agent.requests[3])


async def test_the_retried_call_still_reads_the_thinking_of_the_turns_earlier_calls(
    tmp_path: Path,
) -> None:
    first = _reply("tool_use", _think("Plan: A, then B."), _call("first"))
    agent = _Agent(tmp_path, first, _CUT_CALL, _DONE)

    await agent.turn()

    assert "Plan: A, then B." in str(agent.requests[2])


async def test_the_notice_goes_inside_the_tool_result_that_the_cut_off_call_follows(
    tmp_path: Path,
) -> None:
    """Some Bedrock models refuse a message that holds both a tool result and text."""
    agent = _Agent(tmp_path, _reply("tool_use", _call("first")), _CUT_CALL, _DONE)

    await agent.turn()

    (block,) = agent.requests[2][-1]["content"]
    assert block["toolResult"]["content"] == [{"text": "recorded"}, {"text": SMALLER_STEPS_NOTICE}]
    (stored,) = agent.stored()[2]["content"]
    assert stored["toolResult"]["content"] == [{"text": "recorded"}]


async def test_a_second_cut_off_tool_call_in_the_turn_ends_it(
    tmp_path: Path, note: TurnErrorNote
) -> None:
    agent = _Agent(tmp_path, _CUT_CALL, _CUT_CALL)

    with pytest.raises(MaxTokensReachedException) as raised:
        await agent.turn()

    assert len(agent.requests) == 2
    assert _NOTES == []
    assert (note.text, note.suggestions) == (OUTPUT_LIMIT_NOTE, [RESUME_SUGGESTION])
    assert note.explains(raised.value)
    assert SMALLER_STEPS_NOTICE not in str(agent.stored())
    # Strands replaces the cut-off call with a text that says so; a second mark adds nothing.
    assert "incomplete due to maximum token limits" in str(agent.stored()[-1])
    assert CUT_OFF_MARK not in str(agent.stored())


async def test_each_turn_has_its_own_retry(tmp_path: Path) -> None:
    agent = _Agent(tmp_path, _CUT_CALL, _DONE, _CUT_CALL, _DONE)

    await agent.turn()
    await agent.turn()

    assert len(agent.requests) == 4


async def test_the_retried_call_has_the_whole_throttling_budget(tmp_path: Path) -> None:
    """TransientRetryStrategy handles the cut-off call first and resets its attempt count, and its
    own retry of the retried call keeps the notice."""
    throttled = ModelThrottledException("slow down")
    agent = _Agent(tmp_path, throttled, _CUT_CALL, throttled, _DONE)

    assert await agent.turn() == "Done."

    assert [SMALLER_STEPS_NOTICE in str(request) for request in agent.requests] == [
        False,
        False,
        True,
        True,
    ]


async def test_a_model_error_on_the_retried_call_leaves_no_notice(tmp_path: Path) -> None:
    agent = _Agent(tmp_path, _CUT_CALL, RuntimeError("model down"))

    with pytest.raises(RuntimeError, match="model down"):
        await agent.turn()

    assert SMALLER_STEPS_NOTICE not in str(agent.orchestrator.messages)
    assert SMALLER_STEPS_NOTICE not in str(agent.stored())


async def test_a_turn_cancelled_during_the_retried_call_leaves_no_notice(tmp_path: Path) -> None:
    agent = _Agent(tmp_path, _CUT_CALL, asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await agent.turn()

    assert SMALLER_STEPS_NOTICE in str(agent.requests[1])
    assert SMALLER_STEPS_NOTICE not in str(agent.stored())


@pytest.mark.parametrize("recovery_first", [False, True])
@pytest.mark.parametrize("after_a_tool", [False, True])
async def test_a_guardrails_redaction_during_the_retried_call_reaches_the_store(
    tmp_path: Path, after_a_tool: bool, recovery_first: bool
) -> None:
    """Strands redacts the last user message of the agent, which is the copy with the notice."""
    first = [_reply("tool_use", _call("secret-1"))] if after_a_tool else []
    redacted = [
        {"messageStart": {"role": "assistant"}},
        {"redactContent": {"redactUserContentMessage": "[redacted]"}},
        {"messageStop": {"stopReason": "guardrail_intervened"}},
    ]
    agent = _Agent(tmp_path, *first, _CUT_CALL, redacted, recovery_first=recovery_first)

    await agent.turn("Save secret-0")

    last_user = [message for message in agent.stored() if message["role"] == "user"][-1]
    assert "[redacted]" in str(last_user)
    assert "recorded" not in str(last_user) and "secret-0" not in str(last_user)
    assert SMALLER_STEPS_NOTICE not in str(agent.stored())


async def test_a_retry_that_another_hook_asked_for_is_left_alone(tmp_path: Path) -> None:
    agent = _Agent(tmp_path, _CUT_CALL, _DONE)
    agent.orchestrator.hooks.add_callback(AfterModelCallEvent, _ask_again)

    assert await agent.turn() == "Done."
    assert SMALLER_STEPS_NOTICE not in str(agent.requests[1])


async def test_works_beside_the_blank_reply_continuation(tmp_path: Path) -> None:
    """The cut-off call answers the blank-reply ask; the ask is stored with its final answer."""
    agent = _Agent(
        tmp_path,
        _reply("tool_use", _call("first")),
        _reply("end_turn"),
        _CUT_CALL,
        _DONE,
        _DONE,
        hooks=[BlankReplyHookProvider()],
    )

    assert await agent.turn() == "Done."
    await agent.turn("Next")

    assert SMALLER_STEPS_NOTICE in str(agent.requests[3][-1])
    assert SMALLER_STEPS_NOTICE not in str(agent.stored())
    assert "Your last response was empty" in str(agent.requests[4])


# ---- when the retry is skipped -------------------------------------------------------


async def test_a_streamed_call_whose_text_reached_the_client_is_not_retried(
    tmp_path: Path, note: TurnErrorNote
) -> None:
    agent = _Agent(tmp_path, _reply("max_tokens", _say("Saving."), _call("cut", "{")))
    state = _stream_state()

    with pytest.raises(MaxTokensReachedException) as raised:
        await agent.turn(stream_state=state)

    assert len(agent.requests) == 1
    assert state.error_note.text == OUTPUT_LIMIT_NOTE
    assert state.error_note.explains(raised.value)
    assert note.text is None


@pytest.mark.parametrize(
    "first",
    [
        [_reply("tool_use", _say("I save it."), _call("first")), _CUT_CALL],
        [_reply("max_tokens", _say("\n"), _call("cut", "{"))],
    ],
    ids=["text of an earlier call", "blank text"],
)
async def test_a_streamed_call_without_text_of_its_own_is_retried(
    tmp_path: Path, first: list[_Events]
) -> None:
    agent = _Agent(tmp_path, *first, _DONE)

    assert await agent.turn(stream_state=_stream_state()) == "Done."


async def test_a_buffered_call_with_text_is_retried(tmp_path: Path) -> None:
    agent = _Agent(tmp_path, _reply("max_tokens", _say("Saving."), _call("cut", "{")), _DONE)

    assert await agent.turn() == "Done."
    assert "Saving." not in str(agent.stored())


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(("seconds_left", "calls"), [(104, 1), (106, 2)])
async def test_the_retry_must_fit_in_the_time_left_of_the_turn(
    tmp_path: Path, streamed: bool, seconds_left: float, calls: int
) -> None:
    """The cut-off call took 100 s, so the retry is taken to need 100 s and the 5 s margin."""
    clock = {"now": 1000.0}

    def slow_cut_off_call() -> _Events:
        clock["now"] += 100
        return _CUT_CALL

    agent = _Agent(tmp_path, slow_cut_off_call, _DONE)
    deadline = clock["now"] + 100 + seconds_left
    state = _stream_state()
    state.turn_deadline = deadline
    token = turn_deadline.set(None if streamed else deadline)
    try:
        with patch.object(time, "monotonic", lambda: clock["now"]):
            if calls == 1:
                with pytest.raises(MaxTokensReachedException):
                    await agent.turn(**({"stream_state": state} if streamed else {}))
            else:
                await agent.turn(**({"stream_state": state} if streamed else {}))
    finally:
        turn_deadline.reset(token)

    assert len(agent.requests) == calls


# ---- a reply cut off at the limit ----------------------------------------------------


@pytest.mark.parametrize("streamed", [False, True])
async def test_a_cut_off_reply_is_marked_in_the_history(tmp_path: Path, streamed: bool) -> None:
    agent = _Agent(tmp_path, _CUT_TEXT, _DONE)

    with pytest.raises(MaxTokensReachedException):
        await agent.turn(**({"stream_state": _stream_state()} if streamed else {}))
    await agent.turn("Continue")

    assert len(agent.requests) == 2
    assert agent.requests[1][-2]["content"] == [
        {"text": "Step 1: back up. Step 2: st"},
        {"text": CUT_OFF_MARK},
    ]


async def test_a_call_cut_off_while_thinking_is_marked_and_gets_the_note_alone(
    tmp_path: Path, note: TurnErrorNote
) -> None:
    agent = _Agent(tmp_path, _reply("max_tokens", _think("Hmm, let me")), _DONE)

    with pytest.raises(MaxTokensReachedException):
        await agent.turn()
    await agent.turn("Continue")

    assert note.text == OUTPUT_LIMIT_NOTE
    assert agent.requests[1][-2]["content"] == [{"text": CUT_OFF_MARK}]


@pytest.mark.parametrize("source", [MessageSourceType.NOTIFICATION, MessageSourceType.SUBAGENT])
async def test_only_user_turns_get_the_note(
    tmp_path: Path, note: TurnErrorNote, source: MessageSourceType
) -> None:
    agent = _Agent(tmp_path, _CUT_TEXT)
    conversation_source_type.set(source)

    with pytest.raises(MaxTokensReachedException):
        await agent.turn()

    assert note.text is None
    assert CUT_OFF_MARK in str(agent.stored())


def test_a_note_for_an_exception_type_explains_only_that_type() -> None:
    note = TurnErrorNote(exception=MaxTokensReachedException)

    assert note.explains(MaxTokensReachedException("cut off"))
    assert not note.explains(RuntimeError("other"))


# ---- what the user gets --------------------------------------------------------------


async def _queued(agent: _Agent) -> QueueResponse:
    queue = LocalRequestQueue(str(agent.folder / "queue"))
    store = LocalResponseStore(str(agent.folder / "responses"))
    request = QueueRequest(
        message="Go", context=dict(context_id="ctx-1", user_id="user-1", sender="ATX_CHAT")
    )
    await queue.enqueue(request)
    worker = asyncio.create_task(
        QueueRequestHandler(queue, store).start_processing(
            AsyncMock(return_value=agent.orchestrator)
        )
    )
    try:
        async with asyncio.timeout(5):
            while (response := await store.get_response(request.request_id)) is None:
                await asyncio.sleep(0.01)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    return response


@pytest.mark.parametrize(
    ("blocks", "delivered"),
    [
        (["Step 1: st"], "Step 1: st"),
        (["Step 1.", "Step 2: st"], "Step 1.\nStep 2: st"),
        (["Run:\n```\nls -"], "Run:\n```\nls -\n```"),
        (["```\nls\n```\nThen"], "```\nls\n```\nThen"),
        (["1. Run:\n   ~~~sh\n   ls -"], "1. Run:\n   ~~~sh\n   ls -\n   ~~~"),
        (["1. ```\n   ls\n   ```\n2. Th"], "1. ```\n   ls\n   ```\n2. Th"),
        (["````\n```\nls\n```\nTh"], "````\n```\nls\n```\nTh\n````"),
    ],
    ids=[
        "text",
        "two blocks",
        "open code",
        "closed code",
        "open code in a list",
        "closed code in a list",
        "open code that holds a fence",
    ],
)
async def test_a_queued_user_gets_the_cut_off_reply_with_the_note_and_a_continue_chip(
    tmp_path: Path, blocks: list[str], delivered: str
) -> None:
    response = await _queued(_Agent(tmp_path, _reply("max_tokens", *map(_say, blocks))))

    assert response.status is RequestStatus.COMPLETED
    assert response.message == f"{delivered}\n\n{OUTPUT_LIMIT_NOTE}"
    assert response.metadata == {A2A_CHAT_SUGGESTIONS_EXT: [RESUME_SUGGESTION]}


async def _streamed(agent: _Agent) -> tuple[list[dict[str, Any]], list[Any]]:
    """The AG-UI events a streaming client gets, and the messages the chat stores."""
    for hook in agent.orchestrator.get_streaming_hook_providers(DEFAULT_STREAMING_CONFIG):
        agent.orchestrator.hooks.add_hook(hook)
    context = ConversationContext(
        user_id="user-1", a2a_context=A2AContext(context_id="ctx-1", task_id=None)
    )
    module = "agent_builder_sdk.streaming.response_persist_hook"
    chat = MagicMock()
    events: list[dict[str, Any]] = []
    with patch(f"{module}.get_a2a_manager", return_value=chat), patch(
        f"{module}.get_agent_context_from_env",
        return_value=SimpleNamespace(agent_instance_id="agent-1"),
    ):
        async for frame in agent.orchestrator.process_message_stream(
            ProcessMessageRequest("Go", context), "conv-1"
        ):
            for part in frame["status"]["message"]["parts"]:
                events += part["data"].values()
    return events, [call.kwargs["message"] for call in chat.send_message.call_args_list]


async def test_a_streamed_cut_off_reply_is_stored_in_the_chat_ahead_of_the_note(
    tmp_path: Path,
) -> None:
    events, stored = await _streamed(_Agent(tmp_path, _CUT_TEXT))

    content = [event for event in events if event["type"] == "TEXT_MESSAGE_CONTENT"]
    assert events[-1]["type"] == "RUN_ERROR"
    assert events[-1]["message"] == OUTPUT_LIMIT_NOTE
    assert [message.parts[0]["text"] for message in stored] == [
        "Step 1: back up. Step 2: st",
        OUTPUT_LIMIT_NOTE,
    ]
    assert stored[0].messageId == content[0]["messageId"]
    assert stored[1].metadata[A2A_CHAT_SUGGESTIONS_EXT] == [RESUME_SUGGESTION]


async def test_a_streamed_retry_closes_the_cut_off_tool_call_before_the_next_block(
    tmp_path: Path,
) -> None:
    retried = _reply("tool_use", _think("Smaller steps."), _call("small"))
    events, stored = await _streamed(_Agent(tmp_path, _CUT_CALL, retried, _DONE))

    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "REASONING_MESSAGE_START",
        "REASONING_MESSAGE_CONTENT",
        "REASONING_MESSAGE_END",
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]
    assert "a long no" not in str(stored)
    assert stored[-1].parts[0]["text"] == "Done."


@pytest.mark.parametrize(
    ("kind", "first", "hook", "stored_texts"),
    [
        (
            "REASONING",
            _reply("max_tokens", _think("Plan."), _call("cut", "{")[::2]),
            None,
            ["Smaller plan.", "Done."],
        ),
        ("TEXT", _CUT_TEXT, _ask_again, ["Step 1: back up. Step 2: st", "Smaller plan.", "Done."]),
    ],
    ids=["thinking, then a tool call without input", "a reply that another hook retries"],
)
async def test_a_streamed_retry_does_not_continue_a_block_of_the_cut_off_call(
    tmp_path: Path, kind: str, first: _Events, hook: Any, stored_texts: list[str]
) -> None:
    agent = _Agent(tmp_path, first, _reply("end_turn", _think("Smaller plan."), _say("Done.")))
    if hook:
        agent.orchestrator.hooks.add_callback(AfterModelCallEvent, hook)

    events, stored = await _streamed(agent)

    starts = [event["messageId"] for event in events if event["type"] == f"{kind}_MESSAGE_START"]
    assert len(set(starts)) == 2
    assert [message.parts[0]["text"] for message in stored] == stored_texts
    assert len({message.messageId for message in stored}) == len(stored)
