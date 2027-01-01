# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for HistorySummaryHookProvider, driven through real turns of a scripted model."""

import asyncio
import copy
import inspect
import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

import pytest
from strands import Agent, ModelRetryStrategy, tool
from strands.hooks import BeforeModelCallEvent, HookOrder
from strands.models import Model
from strands.types.content import Message
from strands.types.exceptions import ContextWindowOverflowException, ModelThrottledException

from agent_builder_sdk import agent_factory
from agent_builder_sdk.orchestrator_strands.base_orchestrator import AsyncBaseOrchestrator
from agent_builder_sdk.orchestrator_strands.conversation.constants import (
    DEFAULT_SOURCE_ID,
    MessageSourceType,
)
from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
    FileMultiSourceConversationRepository,
)
from agent_builder_sdk.orchestrator_strands.conversation.repository import (
    conversation_persist,
    conversation_source_id,
    conversation_source_type,
    turn_deadline,
)
from agent_builder_sdk.orchestrator_strands.hooks.conversation_hook_provider import (
    ConversationHookProvider,
)
from agent_builder_sdk.orchestrator_strands.hooks.history_summary_hook_provider import (
    DEFAULT_HISTORY_SUMMARY_PROMPT,
    HISTORY_SUMMARY_HEADING,
    HistorySummaryHookProvider,
)
from agent_builder_sdk.streaming.a2a_agui_adapter import StreamState

USER = MessageSourceType.USER
NOTIFICATION = MessageSourceType.NOTIFICATION
PROMPT = "SUMMARIZE"
SUMMARY = f"{HISTORY_SUMMARY_HEADING}\n\nthe gist"


def _words(messages: Any) -> int:
    """The test model's token count: one token a word."""
    return len(json.dumps([[m["role"], m["content"]] for m in messages]).split())


def _tool_ids(message: Message, kind: str) -> list[str]:
    return [b[kind]["toolUseId"] for b in message["content"] if kind in b]


def _check_request(messages: list[Message]) -> None:
    """What Bedrock checks: the roles alternate and each tool call has its result right after it."""
    roles = [m["role"] for m in messages]
    assert roles == [("user", "assistant")[i % 2] for i in range(len(roles))]
    for before, after in zip([None, *messages], [*messages, None]):
        calls = _tool_ids(before, "toolUse") if before else []
        assert calls == (_tool_ids(after, "toolResult") if after else [])


class WindowModel(Model):
    """Refuses a request longer than ``window`` and answers a summary request with "the gist".

    ``limit`` is the window it tells Strands, ``script`` what it does on its next agent calls: an
    exception to raise, or the name of a tool to call. Without a script it answers "ok".
    """

    def __init__(self, window: int, limit: Optional[int] = None, **config: Any) -> None:
        self.window = window
        self.config = {"context_window_limit": limit, **config} if limit else dict(config)
        self.script: list[Any] = []
        self.requests: list[list[Message]] = []
        self.summary_requests: list[list[Message]] = []
        self.refused = 0
        self.summary: list[dict[str, Any]] = self.reply("the gist")
        self.while_summarizing: Callable[[], None] = lambda: None
        self.summary_prompt = PROMPT
        self.summary_seconds = 0.0

    @staticmethod
    def reply(text: str, stop_reason: str = "end_turn") -> list[dict[str, Any]]:
        return [
            {"messageStart": {"role": "assistant"}},
            {"contentBlockDelta": {"delta": {"text": text}}},
            {"contentBlockStop": {}},
            {"messageStop": {"stopReason": stop_reason}},
        ]

    def update_config(self, **model_config: Any) -> None:
        self.config.update(model_config)

    def get_config(self) -> Any:
        return self.config

    async def structured_output(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError
        yield

    async def count_tokens(
        self, messages: Any, tool_specs: Any = None, system_prompt: Any = None, *_: Any, **__: Any
    ) -> int:
        rest = f"{system_prompt or ''} {json.dumps(tool_specs or [])}"
        return _words(messages) + len(rest.split())

    async def stream(
        self, messages: Any, tool_specs: Any = None, system_prompt: Any = None, **kwargs: Any
    ) -> Any:
        request = copy.deepcopy(messages)
        summarizing = system_prompt == self.summary_prompt
        _check_request(request)
        size = await self.count_tokens(request, tool_specs, system_prompt)
        if size > self.window:
            self.refused += 1
            raise ContextWindowOverflowException("Input is too long for requested model")
        if summarizing:
            self.summary_requests.append(request)
            self.while_summarizing()
            await asyncio.sleep(self.summary_seconds)
            for event in self.summary:
                yield event
            yield {"metadata": {"usage": {"inputTokens": 70, "outputTokens": 2, "totalTokens": 72}}}
            return
        step = self.script.pop(0) if self.script else None
        if isinstance(step, Exception):
            raise step
        self.requests.append(request)
        if step:
            call = {"toolUseId": f"t{len(self.requests)}", "name": step}
            events = [
                {"messageStart": {"role": "assistant"}},
                {"contentBlockStart": {"start": {"toolUse": call}}},
                {"contentBlockDelta": {"delta": {"toolUse": {"input": "{}"}}}},
                {"contentBlockStop": {}},
                {"messageStop": {"stopReason": "tool_use"}},
            ]
        else:
            events = self.reply("ok")
        for event in events:
            yield event
        usage = {"inputTokens": size, "outputTokens": 1, "totalTokens": size + 1}
        yield {"metadata": {"usage": usage, "metrics": {"latencyMs": 1}}}


@tool
def look() -> str:
    """Look at the workload."""
    return "found " * 20


@tool
def look_at_all() -> str:
    """Look at all workloads."""
    return "found " * 5000


@pytest.fixture(autouse=True)
def no_source() -> Iterator[None]:
    """Keep the source that a test sets out of the other tests."""
    yield
    conversation_source_type.set(NOTIFICATION)


@pytest.fixture
def repository(tmp_path: Path) -> FileMultiSourceConversationRepository:
    return FileMultiSourceConversationRepository(storage_dir=str(tmp_path))


def _agent(
    model: Model, repository: FileMultiSourceConversationRepository, **kwargs: Any
) -> AsyncBaseOrchestrator:
    return AsyncBaseOrchestrator(
        system_prompt="s",
        model=model,
        custom_tools=[look, look_at_all],
        hooks=[
            ConversationHookProvider(repository=repository),
            HistorySummaryHookProvider(repository, prompt=PROMPT),
        ],
        callback_handler=None,
        **kwargs,
    )


async def _ask(agent: AsyncBaseOrchestrator, text: str, source_id: str = "u1") -> Any:
    return await agent.invoke_with_source_async(text, source_id, USER)


def _stored(
    repository: FileMultiSourceConversationRepository,
    source: MessageSourceType = USER,
    source_id: str = "u1",
) -> list[Message]:
    return [entry.message for entry in repository.conversations[source.value][source_id]]


def _store(
    repository: FileMultiSourceConversationRepository,
    messages: list[Message],
    source: MessageSourceType = USER,
    source_id: str = "u1",
) -> None:
    conversation_source_type.set(source)
    conversation_source_id.set(source_id)
    for message in messages:
        repository.add_message_for_agent(message, None)


def _text(message: Message) -> str:
    return message["content"][0].get("text", "")


def _exchanges(count: int, words: int = 1, first: int = 0) -> list[Message]:
    """``count`` questions q<n> of about ``words`` words, each with its answer a<n>."""
    return [
        message
        for n in range(first, first + count)
        for message in (
            Message(role="user", content=[{"text": " ".join([f"q{n}", *["x"] * (words - 1)])}]),
            Message(role="assistant", content=[{"text": f"a{n}"}]),
        )
    ]


def _tool_round(n: int, words: int = 1) -> list[Message]:
    use: Any = {"toolUse": {"toolUseId": f"old{n}", "name": "look", "input": {}}}
    result: Any = {
        "toolResult": {
            "toolUseId": f"old{n}",
            "status": "success",
            "content": [{"text": "x " * words}],
        }
    }
    return [
        Message(role="assistant", content=[use]),
        Message(role="user", content=[result]),
    ]


async def test_a_long_conversation_never_reaches_the_window(
    repository: FileMultiSourceConversationRepository, tmp_path: Path
) -> None:
    model = WindowModel(window=1000, limit=1000)
    agent = _agent(model, repository)

    for n in range(60):
        await _ask(agent, f"q{n} " + "x " * 20)

    assert model.refused == 0
    assert 1 < len(model.summary_requests) < 10
    # Each later summary is written over the one before it, so nothing is forgotten on the way.
    assert all(_text(request[0]) == SUMMARY for request in model.summary_requests[1:])
    assert all(_words(request) < 1000 for request in model.requests)
    stored = _stored(repository)
    assert _text(stored[0]) == SUMMARY
    assert len(stored) < 60
    assert _text(stored[-2]).startswith("q59")
    # A restart reads the folded history from the file.
    again = FileMultiSourceConversationRepository(storage_dir=str(tmp_path))
    assert _stored(again) == stored


@pytest.mark.parametrize(("used", "summaries"), [(0.78, 0), (0.82, 1)])
@pytest.mark.parametrize("first_turn", [True, False])
async def test_the_history_is_folded_from_80_percent_of_the_window(
    repository: FileMultiSourceConversationRepository,
    used: float,
    summaries: int,
    first_turn: bool,
) -> None:
    """The first turn after a restart has no reply with a token count to start from."""
    model = WindowModel(window=10_000, limit=10_000)
    agent = _agent(model, repository)
    _store(repository, _exchanges(3, words=300))
    if not first_turn:
        await _ask(agent, "before")
    sizes: list[Optional[int]] = []

    def shrink(event: BeforeModelCallEvent) -> None:
        sizes.append(event.projected_input_tokens)
        model.update_config(context_window_limit=int((event.projected_input_tokens or 0) / used))

    agent.hooks.add_callback(BeforeModelCallEvent, shrink, order=HookOrder.SDK_FIRST - 1)

    await _ask(agent, "next")

    assert sizes[0] and sizes[0] > 900
    assert len(model.summary_requests) == summaries


async def test_an_unknown_window_is_not_guessed(
    repository: FileMultiSourceConversationRepository,
) -> None:
    _store(repository, _exchanges(4, words=60_000))
    model = WindowModel(window=1_000_000)

    await _ask(_agent(model, repository), "next")

    assert model.summary_requests == []


@pytest.mark.parametrize("full_of", ["notifications", "system prompt"])
async def test_a_small_conversation_is_not_folded_when_something_else_fills_the_window(
    repository: FileMultiSourceConversationRepository, full_of: str
) -> None:
    if full_of == "notifications":
        _store(repository, _exchanges(5, words=170), NOTIFICATION, DEFAULT_SOURCE_ID)
    agent = _agent(WindowModel(window=10_000, limit=1000), repository)
    if full_of == "system prompt":
        agent.system_prompt = "rule " * 850

    for n in range(20):
        await _ask(agent, f"q{n}")

    assert agent.model.summary_requests == []
    assert len(_stored(repository)) == 40


async def test_a_tool_result_over_the_window_does_not_cost_the_history(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """Strands shortens the result and sends the call again."""
    history = _exchanges(6)
    _store(repository, history)
    model = WindowModel(window=1000, limit=1000)
    model.script = ["look_at_all"]

    result = await _ask(_agent(model, repository), "next")

    assert result.message["content"] == [{"text": "ok"}]
    assert (model.refused, model.summary_requests) == (1, [])
    assert [_text(m) for m in _stored(repository)[:12]] == [_text(m) for m in history]


@pytest.mark.parametrize("questions", [0, 1])
async def test_a_fold_keeps_the_newest_half_and_whole_tool_calls(
    repository: FileMultiSourceConversationRepository, questions: int
) -> None:
    """With ``questions`` the middle of the history moves from a tool call to its result."""
    history = [
        *_exchanges(questions),
        Message(role="user", content=[{"text": "go"}]),
        *[message for n in range(12) for message in _tool_round(n, words=60)],
        Message(role="assistant", content=[{"text": "done"}]),
    ]
    _store(repository, history)
    model = WindowModel(window=1000, limit=1000)

    await _ask(_agent(model, repository), "next")

    [request] = model.requests  # WindowModel checks the tool pairs and the roles
    [folded] = model.summary_requests
    kept = request[1:]
    assert _text(request[0]) == SUMMARY
    assert _text(kept[-1]) == "next"
    assert _text(folded[0]) == _text(history[0])
    newest = history[1 - len(kept) :]
    assert [m["content"] for m in kept[:-1]] == [m["content"] for m in newest]
    assert 12 <= len(kept) <= 15


@pytest.mark.parametrize("limit", [None, 100_000])
async def test_a_refused_request_is_folded_and_sent_again(
    repository: FileMultiSourceConversationRepository, limit: Optional[int]
) -> None:
    """The window is unknown to Strands, or smaller than Strands thinks."""
    _store(repository, _exchanges(8, words=100))
    model = WindowModel(window=800, limit=limit)
    agent = _agent(model, repository)

    result = await _ask(agent, "next")

    assert result.message["content"] == [{"text": "ok"}]
    assert model.refused == 1
    assert len(model.summary_requests) == 1
    assert _text(_stored(repository)[0]) == SUMMARY
    await _ask(agent, "after")
    assert model.refused == 1


async def test_a_part_too_long_for_the_summary_call_is_halved(
    repository: FileMultiSourceConversationRepository,
) -> None:
    _store(repository, [*_exchanges(10, words=150), *_exchanges(10, first=10)])
    model = WindowModel(window=1400)

    await _ask(_agent(model, repository), "next")

    [folded] = model.summary_requests
    assert len(folded) - 1 == 10
    assert _text(_stored(repository)[0]) == SUMMARY
    assert _text(_stored(repository)[2]).startswith("q5 ")


async def test_a_part_that_would_not_get_shorter_is_not_summarized(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """Only the first two messages fit a summary call, and two messages would replace them."""
    history = [*_exchanges(1), *_exchanges(1, words=900, first=1), *_exchanges(6, first=2)]
    _store(repository, history)
    model = WindowModel(window=800)

    result = await _ask(_agent(model, repository), "next")

    assert result.message["content"] == [{"text": "ok"}]
    assert model.summary_requests == []
    assert [_text(m) for m in _stored(repository)[:-2]] == [_text(m) for m in history]


async def test_a_message_that_never_fits_costs_one_fold_of_the_stored_history(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """After one fold a request that is still refused is left to Strands' conversation manager,
    which trims the turn's own copy only."""
    _store(repository, _exchanges(14, words=180))
    model = WindowModel(window=1100)

    with pytest.raises(ContextWindowOverflowException):
        await _ask(_agent(model, repository), "paste " * 1200)

    assert len(model.summary_requests) == 1
    stored = [_text(m) for m in _stored(repository)]
    assert stored[0] == SUMMARY
    assert stored[2].startswith("q4 ") and "a13" in stored


async def test_other_hooks_see_the_folded_history(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """Also the retry strategy, which takes the start of the model call from this event."""
    _store(repository, _exchanges(12, words=80))
    first: list[str] = []
    agent = _agent(WindowModel(window=1000, limit=1000), repository)
    agent.hooks.add_callback(
        BeforeModelCallEvent,
        lambda event: first.append(_text(event.agent.messages[0])),
        order=HookOrder.SDK_FIRST + 1,
    )

    await _ask(agent, "next")

    assert first == [SUMMARY]


async def test_a_later_refusal_in_the_same_turn_is_folded_again(
    repository: FileMultiSourceConversationRepository,
) -> None:
    _store(repository, _exchanges(8, words=100))
    model = WindowModel(window=800)
    model.script = ["look"] * 30

    await _ask(_agent(model, repository), "next")

    assert model.refused == len(model.summary_requests) > 1


@pytest.mark.parametrize(
    "summary",
    [
        WindowModel.reply("half a summ", stop_reason="max_tokens"),
        WindowModel.reply(" "),
        [RuntimeError("no model access")],
    ],
    ids=["cut off", "empty", "error"],
)
@pytest.mark.parametrize("limit", [1000, None])
async def test_a_failed_summary_changes_nothing_and_the_turn_goes_on(
    repository: FileMultiSourceConversationRepository, summary: list[Any], limit: Optional[int]
) -> None:
    def fail() -> None:
        if isinstance(summary[0], Exception):
            raise summary[0]

    history = _exchanges(30, words=30)
    _store(repository, history)
    model = WindowModel(window=1000, limit=limit)
    model.summary, model.while_summarizing = summary, fail

    result = await _ask(_agent(model, repository), "next")

    assert result.message["content"] == [{"text": "ok"}]
    assert model.summary_requests
    assert [_text(m) for m in _stored(repository)[:-2]] == [_text(m) for m in history]


async def test_a_failed_summary_is_tried_once_in_a_turn_and_again_in_the_next(
    repository: FileMultiSourceConversationRepository,
) -> None:
    _store(repository, _exchanges(12, words=80))
    model = WindowModel(window=10_000, limit=1000)
    model.script = ["look"] * 5
    model.summary = model.reply("half a summ", stop_reason="max_tokens")
    agent = _agent(model, repository)

    await _ask(agent, "next")
    assert len(model.requests) == 6
    assert len(model.summary_requests) == 1

    model.summary = model.reply("the gist")
    await _ask(agent, "next")
    assert _text(_stored(repository)[0]) == SUMMARY


@pytest.mark.parametrize("streamed", [True, False])
async def test_a_slow_summary_leaves_half_of_the_time_to_the_answer(
    repository: FileMultiSourceConversationRepository, streamed: bool
) -> None:
    history = _exchanges(12, words=80)
    _store(repository, history)
    model = WindowModel(window=10_000, limit=1000)
    model.summary_seconds = 30
    agent = _agent(model, repository)
    start = time.monotonic()
    state = {"stream_state": StreamState(thread_id="c", turn_deadline=start + 1)} if streamed else {}
    token = turn_deadline.set(None if streamed else start + 1)
    try:
        result = await agent.invoke_with_source_async("next", "u1", USER, **state)
    finally:
        turn_deadline.reset(token)

    assert result.message["content"] == [{"text": "ok"}]
    assert 0.4 < time.monotonic() - start < 1
    assert len(model.summary_requests) == 1
    assert [_text(m) for m in _stored(repository)[:-2]] == [_text(m) for m in history]


async def test_a_fold_that_is_not_stored_still_serves_the_turn(
    repository: FileMultiSourceConversationRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any) -> bool:
        raise NotImplementedError

    _store(repository, _exchanges(1, first=99), NOTIFICATION, DEFAULT_SOURCE_ID)
    _store(repository, _exchanges(8, words=100))
    monkeypatch.setattr(repository, "fold_history_for_agent", refuse)
    model = WindowModel(window=800)
    model.script = ["look"] * 30

    await _ask(_agent(model, repository), "next")

    assert len(model.summary_requests) > 1
    assert _text(model.summary_requests[1][0]) == SUMMARY
    assert [_text(m) for m in model.requests[-1]].count(SUMMARY) == 1
    assert len(_stored(repository)) == 16 + 2 + 60


async def test_notifications_stay_out_of_the_summary(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """A user's view holds the notification history behind the user's own; the store shares it
    between the users and never folds it."""
    notice = Message(role="user", content=[{"text": "HITL task 1 is submitted"}])
    checked = Message(role="assistant", content=[{"text": "checked"}])
    _store(repository, [notice, *_tool_round(99), checked], NOTIFICATION, DEFAULT_SOURCE_ID)
    _store(repository, _exchanges(12, words=60))
    model = WindowModel(window=1000, limit=1000)
    model.script = ["look"] * 3

    await _ask(_agent(model, repository), "next")

    [folded] = model.summary_requests
    assert "HITL" not in str(folded) and "old99" not in str(folded)
    last = model.requests[-1]  # WindowModel checks the tool pairs and the roles
    assert _text(last[0]) == "HITL task 1 is submitted"
    assert [_text(m) for m in last].count(SUMMARY) == 1
    assert len(_stored(repository, NOTIFICATION, DEFAULT_SOURCE_ID)) == 4
    assert _text(_stored(repository)[0]) == SUMMARY


async def test_the_answer_of_the_history_repair_stays_with_its_notification(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """A tool call without a result gets one only in the view, and that message has no id."""
    call, answer = _tool_round(99)
    _store(repository, [call], NOTIFICATION, DEFAULT_SOURCE_ID)
    own_call, own_answer = _tool_round(1)
    question, reply = _exchanges(1)
    _store(repository, [question, own_call, reply])
    agent = _agent(WindowModel(window=1000), repository)
    agent.messages = [question, own_call, own_answer, call, answer, reply]

    own, notifications = HistorySummaryHookProvider(repository)._split(agent)

    assert own == [question, own_call, own_answer, reply]
    assert notifications == [call, answer]


async def test_a_notification_reply_does_not_hide_how_full_the_window_is(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """Strands projects the next request from the newest reply in the view. That can be a
    notification's reply, whose usage does not count the user's conversation."""
    model = WindowModel(window=10_000, limit=10_000)
    agent = _agent(model, repository)
    _store(repository, _exchanges(11, words=80))
    await _ask(agent, "first")
    await agent.invoke_with_source_async("HITL task 1 is submitted", "SYSTEM", NOTIFICATION)
    assert model.summary_requests == []
    model.update_config(context_window_limit=1000)

    await _ask(agent, "next")

    assert len(model.summary_requests) == 1


@pytest.mark.parametrize(("window", "limit"), [(10_000, 1000), (3000, None)])
async def test_turns_whose_history_is_not_stored_are_left_alone(
    repository: FileMultiSourceConversationRepository, window: int, limit: Optional[int]
) -> None:
    _store(repository, _exchanges(30, words=30), NOTIFICATION, DEFAULT_SOURCE_ID)
    model = WindowModel(window=window, limit=limit)
    agent = _agent(model, repository)
    await agent.invoke_with_source_async("HITL task 1 is submitted", "SYSTEM", NOTIFICATION)

    _store(repository, _exchanges(30, words=80))
    token = conversation_persist.set(False)
    try:
        await _ask(agent, "greet the user")
    finally:
        conversation_persist.reset(token)

    assert model.refused == (0 if limit else 1)
    assert model.summary_requests == []


async def test_a_concurrent_turn_of_the_user_loses_no_message(
    repository: FileMultiSourceConversationRepository,
) -> None:
    _store(repository, _exchanges(12, words=80))
    model = WindowModel(window=1000, limit=1000)
    model.while_summarizing = lambda: _store(repository, _exchanges(1, first=100))

    await _ask(_agent(model, repository), "next")

    stored = [_text(m) for m in _stored(repository)]
    assert stored[0] == SUMMARY
    assert stored[-4:] == ["next", "q100", "a100", "ok"]


async def test_a_concurrent_fold_of_the_same_history_is_not_replaced(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """The other turn's summary can cover messages that this turn never saw."""
    _store(repository, _exchanges(12, words=80))
    theirs = [
        Message(role="user", content=[{"text": "their summary"}]),
        Message(role="assistant", content=[{"text": "Understood."}]),
    ]
    model = WindowModel(window=1000, limit=1000)

    def fold_first() -> None:
        assert repository.fold_history_for_agent(_stored(repository)[:8], theirs, None)

    model.while_summarizing = fold_first
    await _ask(_agent(model, repository), "next")

    stored = [_text(m) for m in _stored(repository)]
    assert stored[0] == "their summary"
    assert stored[2].startswith("q4 ")
    assert _text(model.requests[0][0]) == SUMMARY


async def test_a_retry_after_a_fold_does_not_fold_again(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """The kept replies carry the usage of requests from before the fold."""
    model = WindowModel(window=10_000, limit=10_000)
    agent = _agent(model, repository, retry_strategy=ModelRetryStrategy(initial_delay=0))
    _store(repository, _exchanges(40, words=20))
    await _ask(agent, "first")
    model.update_config(context_window_limit=1000)
    model.script = [ModelThrottledException("slow down")]

    await _ask(agent, "next")

    assert model.script == []
    assert len(model.summary_requests) == 1


async def test_a_turn_after_a_fold_does_not_count_the_folded_messages(
    repository: FileMultiSourceConversationRepository,
) -> None:
    """The replies with thinking are copied for the turn, so the stored ones must change too."""
    model = WindowModel(window=10_000, limit=10_000)
    agent = _agent(model, repository)
    _store(repository, _exchanges(12, words=80))
    await _ask(agent, "first")
    thinking: Any = {"reasoningContent": {"reasoningText": {"text": "hmm", "signature": "sig"}}}
    _stored(repository)[-1]["content"].insert(0, thinking)
    model.update_config(context_window_limit=1000)
    model.script = [RuntimeError("the turn fails")]
    with pytest.raises(RuntimeError):
        await _ask(agent, "next")
    assert len(model.summary_requests) == 1

    await _ask(agent, "again")

    assert len(model.summary_requests) == 1


async def test_the_tokens_of_the_summary_call_are_logged(
    repository: FileMultiSourceConversationRepository, caplog: pytest.LogCaptureFixture
) -> None:
    """The metrics of the turn do not count them."""
    _store(repository, _exchanges(12, words=80))
    with caplog.at_level(logging.INFO, logger="agent_builder_sdk"):
        await _ask(_agent(WindowModel(window=1000, limit=1000), repository), "next")

    assert "History summary written with 70 input and 2 output tokens" in caplog.text
    assert "messages replaced by a summary" in caplog.text


@pytest.mark.parametrize("manual", [False, True])
async def test_thinking_is_sent_for_a_summary_only_in_manual_mode(
    repository: FileMultiSourceConversationRepository, manual: bool
) -> None:
    """Newer models refuse a thinking block behind another system prompt."""
    history = _exchanges(12, words=80)
    thinking: Any = {"reasoningContent": {"reasoningText": {"text": "hmm", "signature": "sig"}}}
    history[1]["content"].insert(0, thinking)
    history[3]["content"] = [thinking]
    config = {"params": {"thinking": {"type": "enabled"}}} if manual else {}
    model = WindowModel(window=5000, limit=1000, **config)
    hook = HistorySummaryHookProvider(repository, prompt=PROMPT)
    agent = _agent(model, repository)

    await hook._summarize(agent, history)

    [request] = model.summary_requests
    assert ("reasoningContent" in str(request)) is manual
    assert all(message["content"] for message in request)


async def test_the_aux_model_writes_the_summary(
    repository: FileMultiSourceConversationRepository,
) -> None:
    if "aux_model" not in inspect.signature(Agent.__init__).parameters:
        pytest.skip("this Strands release has no aux_model")
    _store(repository, _exchanges(12, words=80))
    model, small = WindowModel(window=1000, limit=1000), WindowModel(window=5000)

    await _ask(_agent(model, repository, aux_model=small), "next")

    assert (len(model.summary_requests), len(small.summary_requests)) == (0, 1)


_FACTORIES = [
    agent_factory.create_default_orchestrator,
    agent_factory.create_default_async_orchestrator,
    agent_factory.create_default_orchestrator_with_subagent,
    agent_factory.create_default_async_orchestrator_with_subagent,
]


@pytest.mark.parametrize("factory", _FACTORIES, ids=lambda f: f.__name__)
def test_the_factories_add_it_only_on_request(
    factory: Callable[..., Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    added: list[HistorySummaryHookProvider] = []
    register = HistorySummaryHookProvider.register_hooks

    def record(self: HistorySummaryHookProvider, *args: Any, **kwargs: Any) -> None:
        added.append(self)
        register(self, *args, **kwargs)

    monkeypatch.setattr(HistorySummaryHookProvider, "register_hooks", record)
    repository = FileMultiSourceConversationRepository(storage_dir=str(tmp_path))
    kwargs: dict[str, Any] = {
        "system_prompt": "s",
        "storage_dir": str(tmp_path),
        "model": WindowModel(window=1000),
        "conversation_repository": repository,
    }

    factory(**kwargs)
    assert added == []
    factory(**kwargs, summarize_history=True)
    [hook] = added
    assert hook.repository is repository
    parameter = list(inspect.signature(factory).parameters.values())[-1]
    assert (parameter.name, parameter.kind) == ("summarize_history", parameter.KEYWORD_ONLY)


async def test_a_factory_agent_folds_with_the_default_prompt(
    repository: FileMultiSourceConversationRepository, tmp_path: Path
) -> None:
    _store(repository, _exchanges(12, words=80))
    model = WindowModel(window=10_000, limit=1000)
    model.summary_prompt = DEFAULT_HISTORY_SUMMARY_PROMPT
    agent = agent_factory.create_default_async_orchestrator(
        system_prompt="s",
        storage_dir=str(tmp_path),
        model=model,
        conversation_repository=repository,
        summarize_history=True,
    )

    await _ask(agent, "next")

    assert len(model.summary_requests) == 1
    assert _text(_stored(repository)[0]) == SUMMARY
