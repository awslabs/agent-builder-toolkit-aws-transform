# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the BaseOrchestrator class."""

import asyncio
import logging
from contextvars import ContextVar
from typing import Any
from unittest import mock
from unittest.mock import AsyncMock, Mock, create_autospec, patch

import pytest
from botocore.config import Config as BotocoreConfig
from strands.models import CacheConfig
from strands.models.bedrock import DEFAULT_READ_TIMEOUT
from strands.tools.mcp import MCPAgentTool, MCPClient
from strands.types import PaginatedList
from strands.types.exceptions import ConcurrencyException

from agent_builder_sdk.custom_types.orchestrator_agent_types import (
    A2AContext,
    ConversationContext,
    ProcessMessageRequest,
)
from agent_builder_sdk.orchestrator_strands.base_orchestrator import (
    AsyncBaseOrchestrator,
    BaseOrchestrator,
)
from agent_builder_sdk.orchestrator_strands.conversation.constants import (
    CURRENT_SOURCE_ID_KEY,
    CURRENT_SOURCE_TYPE_KEY,
    MessageSourceType,
)
from agent_builder_sdk.orchestrator_strands.hooks.conversation_hook_provider import (
    ConversationHookProvider,
)
from agent_builder_sdk.orchestrator_strands.hooks.memory_hook_provider import (
    MemoryHookProvider,
)
from agent_builder_sdk.util.redact import log_id

_caller_var: ContextVar[str] = ContextVar("caller_var", default="unset")


@pytest.fixture(autouse=True)
def patch_create_with_shared_capacity_role(mock_model):
    target = "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role"
    with patch(target, spec_set=True, autospec=True, return_value=mock_model) as patched:
        yield patched


@pytest.fixture
def orchestrator():
    return BaseOrchestrator(system_prompt="Test prompt")


@pytest.fixture
def async_orchestrator():
    return AsyncBaseOrchestrator(system_prompt="Test prompt")


def test_streaming_policy_persists_to_chat(async_orchestrator):
    # An orchestrator streams to a human via Chat: persist hook + contextId required.
    from agent_builder_sdk.interfaces import StreamingCapable
    from agent_builder_sdk.streaming.config import StreamingConfig
    from agent_builder_sdk.streaming.response_persist_hook import StreamingResponsePersistHook

    assert isinstance(async_orchestrator, StreamingCapable)
    hooks = async_orchestrator.get_streaming_hook_providers(StreamingConfig())
    assert len(hooks) == 1 and isinstance(hooks[0], StreamingResponsePersistHook)
    assert async_orchestrator.requires_context_id() is True


def test_initialization_defaults(orchestrator):
    """Test orchestrator initialization with default parameters."""
    assert orchestrator.system_prompt == "Test prompt"
    assert orchestrator.model_id == "anthropic.claude-sonnet-5-5"
    assert orchestrator.region_name == "us-east-1"
    assert orchestrator.custom_tools == []
    assert hasattr(orchestrator, "model")


def test_initialization_appends_locale_instruction():
    """A supported locale appends its instruction to the system prompt."""
    orchestrator = BaseOrchestrator(system_prompt="Test prompt", locale="ja")
    assert orchestrator.system_prompt.startswith("Test prompt\n")
    assert "Respond to the user in Japanese" in orchestrator.system_prompt


def test_initialization_locale_none_leaves_prompt_unchanged():
    """No locale leaves the system prompt byte-identical (no behavior change)."""
    orchestrator = BaseOrchestrator(system_prompt="Test prompt", locale=None)
    assert orchestrator.system_prompt == "Test prompt"


def test_initialization_english_or_unknown_locale_leaves_prompt_unchanged():
    """English/unknown locales produce no instruction, so the prompt is unchanged."""
    assert BaseOrchestrator(system_prompt="Test prompt", locale="en").system_prompt == "Test prompt"
    assert BaseOrchestrator(system_prompt="Test prompt", locale="xx").system_prompt == "Test prompt"


def test_initialization_with_custom_parameters(mock_model, mock_repository, mock_memory_manager):
    """Test orchestrator initialization with custom parameters."""
    mock_tools = [Mock(), Mock()]
    # Use real HookProvider instances rather than bare Mock()s. Strands >=1.27 routes each
    # item in hooks=[] to add_hook() only if it satisfies the HookProvider Protocol; anything
    # else callable goes to add_callback(None, hook), which infers the event type from the
    # callback's first type hint and raises ValueError for an untyped/`*args` signature
    # (which is what a bare Mock exposes).
    mock_hooks = [
        ConversationHookProvider(repository=mock_repository),
        MemoryHookProvider(memory_manager=mock_memory_manager),
    ]

    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ):
        orchestrator = BaseOrchestrator(
            system_prompt="Custom prompt",
            custom_tools=mock_tools,
            hooks=mock_hooks,
            region_name="us-west-2",
            model_id="custom-model-id",
        )

    assert orchestrator.system_prompt == "Custom prompt"
    assert orchestrator.model_id == "custom-model-id"
    assert orchestrator.region_name == "us-west-2"
    assert orchestrator.custom_tools == mock_tools


def test_initialization_with_hooks(mock_model, mock_repository, mock_memory_manager):
    """Test orchestrator initialization with explicit hooks."""
    conversation_hook = ConversationHookProvider(repository=mock_repository)
    memory_hook = MemoryHookProvider(memory_manager=mock_memory_manager)
    hooks = [conversation_hook, memory_hook]

    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ):
        orchestrator = BaseOrchestrator(system_prompt="Test prompt", hooks=hooks)

    # We can't easily check the hooks after initialization since they become a HookRegistry
    # But we can verify the orchestrator was created successfully
    assert orchestrator.system_prompt == "Test prompt"


def process_message_cases():
    return [
        (
            ConversationContext(agent_instance_id="test-agent"),
            "test-agent",
            MessageSourceType.SUBAGENT,
        ),
        (ConversationContext(user_id="test-user"), "test-user", MessageSourceType.USER),
        (ConversationContext(), "SYSTEM", MessageSourceType.NOTIFICATION),
    ]


@pytest.mark.parametrize(
    ["context", "expected_id", "expected_type"],
    [
        # subagent: any non-ATX_CHAT agent_instance_id
        (
            ConversationContext(agent_instance_id="sub-agent-1"),
            "sub-agent-1",
            MessageSourceType.SUBAGENT,
        ),
        # ATX_CHAT sender is NOT a subagent — falls through to the user turn
        (
            ConversationContext(agent_instance_id="ATX_CHAT", user_id="u1"),
            "u1",
            MessageSourceType.USER,
        ),
        # plain user turn (no sender)
        (ConversationContext(user_id="u2"), "u2", MessageSourceType.USER),
        # nothing → system notification
        (ConversationContext(), "SYSTEM", MessageSourceType.NOTIFICATION),
    ],
)
def test_classify_source(context, expected_id, expected_type):
    """classify_source is the single source of truth used by the buffered and
    streaming paths + the streaming ingress. ATX_CHAT is the sentinel that means
    'this is a user turn', not a subagent."""
    from agent_builder_sdk.orchestrator_strands.conversation.constants import classify_source

    source_id, source_type = classify_source(context)
    assert source_id == expected_id
    assert source_type == expected_type


@pytest.mark.parametrize(["context", "source_id", "source_type"], process_message_cases())
def test_process_message(orchestrator, agent_result, context, source_id, source_type):
    message = "Test message"
    request = ProcessMessageRequest(message=message, context=context)

    with patch.object(
        orchestrator, "invoke_with_source", autospec=True, return_value=agent_result
    ) as invoke_with_source:
        result = orchestrator.process_message(request)

        invoke_with_source.assert_called_once_with(message, source_id, source_type)
        assert result == agent_result


@pytest.mark.parametrize(["context", "source_id", "source_type"], process_message_cases())
async def test_process_message_async(
    async_orchestrator, agent_result, context, source_id, source_type
):
    message = "Test message"
    request = ProcessMessageRequest(message=message, context=context)

    with patch.object(
        async_orchestrator, "invoke_with_source_async", autospec=True, return_value=agent_result
    ) as invoke_with_source_async:
        result = await async_orchestrator.process_message_async(request)

        invoke_with_source_async.assert_awaited_once_with(message, source_id, source_type)
        assert result == agent_result


def test_invoke_with_source_sets_context(orchestrator):
    """Test that invoke_with_source sets the source context correctly."""
    # Mock the agent's state
    orchestrator.state = Mock()

    # Create a proper mock response
    mock_response = Mock()
    mock_response.message = "Test response"

    # Mock the entire invoke_async method to avoid the streaming issue
    with patch.object(orchestrator, "invoke_async", new_callable=AsyncMock) as mock_invoke_async:
        mock_invoke_async.return_value = mock_response

        # Call invoke_with_source
        result = orchestrator.invoke_with_source(
            "test message", "test-source", MessageSourceType.USER
        )

        # Verify that the source context was set
        orchestrator.state.set.assert_any_call(CURRENT_SOURCE_TYPE_KEY, MessageSourceType.USER)
        orchestrator.state.set.assert_any_call(CURRENT_SOURCE_ID_KEY, "test-source")

        # Verify that invoke_async was called with the message
        mock_invoke_async.assert_called_once_with("test message", invocation_state={})

        # Verify the result
        assert result == mock_response


def test_invoke_with_source_different_source_types(orchestrator):
    """Test invoke_with_source with different source types."""
    orchestrator.state = Mock()

    # Create a proper mock response
    mock_response = Mock()
    mock_response.message = "Test response"

    # Mock the entire invoke_async method to avoid the streaming issue
    with patch.object(orchestrator, "invoke_async", new_callable=AsyncMock) as mock_invoke_async:
        mock_invoke_async.return_value = mock_response

        # Test with SUBAGENT
        orchestrator.invoke_with_source("message1", "agent-123", MessageSourceType.SUBAGENT)
        orchestrator.state.set.assert_any_call(CURRENT_SOURCE_TYPE_KEY, MessageSourceType.SUBAGENT)
        orchestrator.state.set.assert_any_call(CURRENT_SOURCE_ID_KEY, "agent-123")

        # Reset mock
        orchestrator.state.reset_mock()

        # Test with NOTIFICATION
        orchestrator.invoke_with_source("message2", "SYSTEM", MessageSourceType.NOTIFICATION)
        orchestrator.state.set.assert_any_call(
            CURRENT_SOURCE_TYPE_KEY, MessageSourceType.NOTIFICATION
        )
        orchestrator.state.set.assert_any_call(CURRENT_SOURCE_ID_KEY, "SYSTEM")


def test_invoke_with_source_runs_the_turn_in_the_callers_context(
    orchestrator: BaseOrchestrator,
) -> None:
    orchestrator.state = Mock()
    seen: list[str] = []

    async def invoke(*args: Any, **kwargs: Any) -> Mock:
        seen.append(_caller_var.get())
        return Mock(message="Test response")

    token = _caller_var.set("caller")
    try:
        with patch.object(orchestrator, "invoke_async", side_effect=invoke):
            orchestrator.invoke_with_source("test message", "test-source", MessageSourceType.USER)
    finally:
        _caller_var.reset(token)

    assert seen == ["caller"]


async def test_invoke_with_source_async_enters_mcp_client_context(mock_model):
    mock_tool_1 = create_autospec(MCPAgentTool, spec_set=True, instance=True)
    mock_tool_2 = create_autospec(MCPAgentTool, spec_set=True, instance=True)
    mock_mcp_client_1 = create_autospec(MCPClient, spec_set=True, instance=True)
    mock_mcp_client_2 = create_autospec(MCPClient, spec_set=True, instance=True)
    mock_mcp_client_1.list_tools_sync.return_value = PaginatedList([mock_tool_1])
    mock_mcp_client_2.list_tools_sync.return_value = PaginatedList([mock_tool_2])
    # Standalone (not server-shared) clients are inactive → entered/exited per turn.
    mock_mcp_client_1._is_session_active.return_value = False
    mock_mcp_client_2._is_session_active.return_value = False

    orchestrator = AsyncBaseOrchestrator(
        system_prompt="Test prompt",
        mcp_clients=[mock_mcp_client_1, mock_mcp_client_2],
    )

    # Called when combining tools during initialisation
    mock_mcp_client_1.__enter__.reset_mock()
    mock_mcp_client_2.__enter__.reset_mock()
    mock_mcp_client_1.__exit__.reset_mock()
    mock_mcp_client_2.__exit__.reset_mock()

    await orchestrator.invoke_with_source_async("message", "source-id", MessageSourceType.USER)

    assert orchestrator.mcp_clients == [mock_mcp_client_1, mock_mcp_client_2]
    mock_mcp_client_1.__enter__.assert_called_once()
    mock_mcp_client_2.__enter__.assert_called_once()
    mock_mcp_client_1.__exit__.assert_called_once()
    mock_mcp_client_2.__exit__.assert_called_once()


async def test_invoke_with_source_async_skips_already_active_mcp_client(mock_model):
    """The buffered path must NOT re-enter a client that is already active (e.g. a
    shared client the server keeps open for concurrent streaming); re-entering would
    raise 'session already running' and break every buffered turn."""
    mock_client = create_autospec(MCPClient, spec_set=True, instance=True)
    mock_client.list_tools_sync.return_value = PaginatedList([])
    mock_client._is_session_active.return_value = True  # server-shared, already open

    orchestrator = AsyncBaseOrchestrator(
        system_prompt="Test prompt",
        mcp_clients=[mock_client],
    )
    mock_client.__enter__.reset_mock()
    mock_client.__exit__.reset_mock()

    await orchestrator.invoke_with_source_async("message", "source-id", MessageSourceType.USER)

    # active client is used in place — never re-entered/exited by the turn
    mock_client.__enter__.assert_not_called()
    mock_client.__exit__.assert_not_called()


def test_streaming_adapter_symbols_are_lazy_imported():
    """The heavy streaming deps (ag_ui.core + a2a.types, pulled in by the adapter) must NOT
    be bound at base_orchestrator module load, so a partner who never enables concurrent
    streaming pays nothing for them. Only the lightweight StreamingConfig is top-level; the
    adapter symbols (adapt / to_a2a_frames / StreamState) are imported inside the streaming
    methods."""
    import agent_builder_sdk.orchestrator_strands.base_orchestrator as bo

    # lightweight config IS bound at module level (used as signature default)
    assert hasattr(bo, "StreamingConfig")
    assert hasattr(bo, "DEFAULT_STREAMING_CONFIG")
    # adapter symbols are NOT bound at module level (lazy-imported in the methods)
    assert not hasattr(bo, "adapt")
    assert not hasattr(bo, "to_a2a_frames")
    assert not hasattr(bo, "StreamState")


def test_streaming_config_import_does_not_pull_heavy_deps():
    """Importing streaming.config (which base_orchestrator does at module load for signature
    defaults) must NOT drag in the adapter's heavy deps (a2a.types + ag_ui.core), so an agent
    that never enables concurrent streaming doesn't load them. The streaming package __init__
    exposes adapter symbols lazily via __getattr__, so a2a/ag_ui load only when an adapter
    symbol is actually accessed. Run in a subprocess for a clean module table (a2a/ag_ui may
    already be imported by other tests in-process)."""
    import os
    import subprocess
    import sys

    code = (
        "import sys\n"
        "from agent_builder_sdk.streaming.config import StreamingConfig\n"
        "assert not any(m == 'a2a' or m.startswith('a2a.') for m in sys.modules), 'a2a loaded via config import'\n"
        "assert not any(m.startswith('ag_ui') for m in sys.modules), 'ag_ui loaded via config import'\n"
        "from agent_builder_sdk.streaming import adapt, to_a2a_frames, StreamState\n"
        "assert callable(adapt) and callable(to_a2a_frames) and StreamState is not None\n"
        "assert any(m == 'a2a' or m.startswith('a2a.') for m in sys.modules), 'a2a not loaded after adapter access'\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ}
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "OK" in result.stdout


async def test_stream_message_async_error_frame_hides_exception_detail(mock_model):
    """A model/MCP/adapter failure must surface a GENERIC terminal RUN_ERROR to the
    client — the raw exception (which can carry ARNs, account ids, endpoints, or file
    paths) must never reach the SSE stream. Detail stays in the server log only."""
    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    secret = "arn:aws:bedrock:us-east-1:123456789012:model/secret-endpoint"

    async def boom(*args, **kwargs):
        raise RuntimeError(secret)
        yield  # pragma: no cover - makes this an async generator

    with patch.object(orchestrator, "stream_async", side_effect=boom):
        frames = [
            frame
            async for frame in orchestrator._stream_message_async(
                "hello",
                "user-1",
                MessageSourceType.USER,
                conversation_id="conv-1",
                a2a_context=A2AContext(context_id="ctx-1", task_id=None),
            )
        ]

    # a terminal RUN_ERROR frame is emitted, and it does not leak the exception text
    dumped = str(frames)
    assert "RUN_ERROR" in dumped
    assert secret not in dumped
    assert "123456789012" not in dumped
    assert "An internal error occurred while processing the streaming turn." in dumped


async def test_stream_message_async_error_persists_error_message(mock_model):
    """On a turn failure the same generic error is BOTH streamed AND persisted (keyed on the run_id
    the RUN_ERROR frame carries), so a reload shows the error instead of a blank turn."""
    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def boom(*args, **kwargs):
        raise RuntimeError("kaboom")
        yield  # pragma: no cover - async generator

    with patch.object(orchestrator, "stream_async", side_effect=boom), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        frames = [
            frame
            async for frame in orchestrator._stream_message_async(
                "hello",
                "user-1",
                MessageSourceType.USER,
                conversation_id="conv-1",
                a2a_context=A2AContext(context_id="ctx-9", task_id=None),
            )
        ]

    mock_persist.assert_awaited_once()
    args = mock_persist.await_args.args
    assert args[0] == "ctx-9"  # context_id
    assert args[1] == "An internal error occurred while processing the streaming turn."  # same text
    # persisted under the SAME id the terminal RUN_ERROR frame carries (run_id), so they reconcile
    failed = [f for f in frames if f.get("status", {}).get("state") == "failed"]
    assert failed and failed[-1]["taskId"] == args[2]


def _failed_frames(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in frames if f.get("status", {}).get("state") == "failed"]


def _run_error(frame: dict[str, Any]) -> dict[str, Any]:
    (part,) = frame["status"]["message"]["parts"]
    (agui_event,) = part["data"].values()
    result: dict[str, Any] = agui_event
    return result


async def _stream_turn(orchestrator: AsyncBaseOrchestrator, **kwargs: Any) -> list[dict[str, Any]]:
    return [
        frame
        async for frame in orchestrator._stream_message_async(
            "hello",
            "user-1",
            MessageSourceType.USER,
            conversation_id="conv-1",
            a2a_context=A2AContext(context_id="ctx-9", task_id=None),
            **kwargs,
        )
    ]


@pytest.mark.parametrize("wrapped", [False, True])
async def test_stream_message_async_error_note_replaces_the_generic_error(
    mock_model: Mock, wrapped: bool
) -> None:
    """A note a hook left for the exception that ends the turn is the terminal RUN_ERROR text and
    is persisted with its chips under run_id, also when Strands wraps the exception."""
    from strands.types.exceptions import EventLoopException

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def boom(*args: Any, **kwargs: Any) -> Any:
        failure = RuntimeError("kaboom")
        note = kwargs["invocation_state"]["stream_state"].error_note
        note.text, note.suggestions, note.exception = "Reply Continue.", ["Continue"], failure
        if wrapped:
            raise EventLoopException(failure) from failure
        raise failure
        yield  # pragma: no cover - async generator

    with patch.object(orchestrator, "stream_async", side_effect=boom), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        frames = await _stream_turn(orchestrator)

    failed = _failed_frames(frames)
    assert _run_error(failed[-1]) == {"type": "RUN_ERROR", "message": "Reply Continue."}
    mock_persist.assert_awaited_once_with(
        "ctx-9", "Reply Continue.", failed[-1]["taskId"], suggestions=["Continue"]
    )


async def test_stream_message_async_note_for_another_exception_keeps_the_generic_error(
    mock_model: Mock,
) -> None:
    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def boom(*args: Any, **kwargs: Any) -> Any:
        note = kwargs["invocation_state"]["stream_state"].error_note
        note.text, note.exception = "Reply Continue.", RuntimeError("inner")
        raise RuntimeError("outer")
        yield  # pragma: no cover - async generator

    with patch.object(orchestrator, "stream_async", side_effect=boom), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        frames = await _stream_turn(orchestrator)

    generic = "An internal error occurred while processing the streaming turn."
    assert _run_error(_failed_frames(frames)[-1])["message"] == generic
    assert mock_persist.await_args.args[1] == generic


def _streaming_retry_orchestrator(scripts: list[list[Any]]) -> AsyncBaseOrchestrator:
    """An orchestrator with the retry strategy and the streaming persist hook, whose model streams
    one script per call (an exception entry raises after the events before it)."""
    from collections.abc import AsyncGenerator

    from strands.models import Model

    from agent_builder_sdk.orchestrator_strands.hooks.transient_retry_strategy import (
        TransientRetryStrategy,
    )
    from agent_builder_sdk.streaming.config import DEFAULT_STREAMING_CONFIG
    from agent_builder_sdk.streaming.response_persist_hook import StreamingResponsePersistHook

    orchestrator = AsyncBaseOrchestrator(
        system_prompt="Test prompt",
        retry_strategy=TransientRetryStrategy(transient_attempts=2, transient_delays=(0,)),
    )
    orchestrator.callback_handler = lambda *args, **kwargs: None
    orchestrator.model = create_autospec(Model, spec_set=True, instance=True)
    orchestrator.hooks.add_hook(StreamingResponsePersistHook(DEFAULT_STREAMING_CONFIG))
    responses = iter(scripts)

    async def stream(events: list[Any]) -> AsyncGenerator[dict[str, Any], None]:
        for event in events:
            if isinstance(event, BaseException):
                raise event
            yield event

    orchestrator.model.stream.side_effect = lambda *args, **kwargs: stream(next(responses))
    return orchestrator


def _text_events(text: str, stop: bool = True) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"start": {}}},
        {"contentBlockDelta": {"delta": {"text": text}}},
    ]
    if stop:
        events += [{"contentBlockStop": {}}, {"messageStop": {"stopReason": "end_turn"}}]
    return events


def _text_deltas(frames: list[dict[str, Any]]) -> list[str]:
    return [
        event["delta"]
        for frame in frames
        for part in (frame.get("status", {}).get("message", {}).get("parts") or [])
        for event in [next(iter(part.get("data", {}).values()), {})]
        if event.get("type") == "TEXT_MESSAGE_CONTENT"
    ]


async def _run_streamed_retry_turn(
    orchestrator: AsyncBaseOrchestrator,
) -> tuple[list[dict[str, Any]], list[Any]]:
    """Run a streamed turn with Chat stubbed; returns its frames and the messages sent to Chat."""
    from types import SimpleNamespace

    manager = Mock()
    hook_module = "agent_builder_sdk.streaming.response_persist_hook"
    with patch(f"{hook_module}.get_a2a_manager", return_value=manager), patch(
        f"{hook_module}.get_agent_context_from_env",
        return_value=SimpleNamespace(agent_instance_id="agent-1"),
    ):
        frames = await _stream_turn(orchestrator)
    return frames, [call.kwargs["message"] for call in manager.send_message.call_args_list]


async def test_stream_message_async_failure_after_output_ends_the_turn_with_the_note(
    mock_model: Mock,
) -> None:
    """A transient failure after part of the answer reached the client is not retried: the client
    keeps the partial text and gets the resume note as the terminal error, and Chat stores only the
    note, with its Continue chip, under the run id."""
    from urllib3.exceptions import ProtocolError

    from agent_builder_sdk.orchestrator_strands.hooks.transient_retry_strategy import (
        PARTIAL_RESUME_NOTE,
        RESUME_SUGGESTION,
    )
    from agent_builder_sdk.utils import A2A_CHAT_SUGGESTIONS_EXT

    orchestrator = _streaming_retry_orchestrator(
        [
            _text_events("PARTIAL-", stop=False) + [ProtocolError("Connection broken")],
            _text_events("FULL ANSWER"),
        ]
    )

    frames, stored = await _run_streamed_retry_turn(orchestrator)

    assert orchestrator.model.stream.call_count == 1
    assert _text_deltas(frames) == ["PARTIAL-"]
    failed = _failed_frames(frames)
    assert _run_error(failed[-1]) == {"type": "RUN_ERROR", "message": PARTIAL_RESUME_NOTE}
    assert [(m.messageId, m.parts[0]["text"]) for m in stored] == [
        (failed[-1]["taskId"], PARTIAL_RESUME_NOTE)
    ]
    assert stored[0].metadata[A2A_CHAT_SUGGESTIONS_EXT] == [RESUME_SUGGESTION]


async def test_stream_message_async_failure_before_output_is_retried(mock_model: Mock) -> None:
    """A transient failure before any output reached the client is retried, and the live stream
    and the stored message both hold the retry's answer only."""
    from urllib3.exceptions import ReadTimeoutError as StreamReadTimeoutError

    orchestrator = _streaming_retry_orchestrator(
        [
            [StreamReadTimeoutError(None, "/converse-stream", "Read timed out.")],
            _text_events("FULL ANSWER"),
        ]
    )

    frames, stored = await _run_streamed_retry_turn(orchestrator)

    assert orchestrator.model.stream.call_count == 2
    assert _text_deltas(frames) == ["FULL ANSWER"]
    assert not _failed_frames(frames)
    assert [m.parts[0]["text"] for m in stored] == ["FULL ANSWER"]


async def test_stream_message_async_sets_the_turn_deadline_for_hooks(mock_model: Mock) -> None:
    import time

    from agent_builder_sdk.streaming.config import StreamingConfig

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")
    seen: dict[str, Any] = {}

    async def capture(*args: Any, **kwargs: Any) -> Any:
        seen["state"] = kwargs["invocation_state"]["stream_state"]
        seen["at"] = time.monotonic()
        return
        yield  # pragma: no cover - async generator

    with patch.object(orchestrator, "stream_async", side_effect=capture):
        await _stream_turn(orchestrator, cfg=StreamingConfig(turn_timeout_seconds=120))

    assert 118 < seen["state"].turn_deadline - seen["at"] <= 120


async def test_stream_message_async_turn_timeout_emits_clean_terminal(mock_model):
    """A turn that never terminates within turn_timeout_seconds is aborted with a clean terminal
    RUN_ERROR (not left hanging), and the timeout message is persisted for reload."""
    import asyncio as _asyncio

    from agent_builder_sdk.streaming.config import StreamingConfig

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def hang(*args, **kwargs):
        await _asyncio.sleep(60)  # far exceeds the tiny budget below
        yield  # pragma: no cover

    with patch.object(orchestrator, "stream_async", side_effect=hang), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        frames = [
            frame
            async for frame in orchestrator._stream_message_async(
                "hello",
                "user-1",
                MessageSourceType.USER,
                conversation_id="conv-1",
                cfg=StreamingConfig(turn_timeout_seconds=0.05),
                a2a_context=A2AContext(context_id="ctx-t", task_id=None),
            )
        ]

    dumped = str(frames)
    assert "RUN_ERROR" in dumped
    assert "The request took too long to process and was stopped." in dumped
    mock_persist.assert_awaited_once()


async def test_stream_message_async_persists_interruption_when_client_disconnects(mock_model):
    """A disconnect cancels the turn mid-stream; the interruption is persisted for reload."""
    import asyncio as _asyncio

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def stream(*args, **kwargs):
        yield {"data": "partial", "delta": {"text": "partial"}}
        await _asyncio.sleep(60)
        yield {"result": object()}  # pragma: no cover

    async def consume():
        async for _ in orchestrator._stream_message_async(
            "hello",
            "user-1",
            MessageSourceType.USER,
            conversation_id="conv-1",
            a2a_context=A2AContext(context_id="ctx-d", task_id=None),
        ):
            pass

    with patch.object(orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        task = _asyncio.create_task(consume())
        await _asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(_asyncio.CancelledError):
            await task
        await _asyncio.sleep(0.01)

    mock_persist.assert_awaited_once()
    assert mock_persist.call_args[0][1] == "The response was interrupted before it finished."


async def test_stream_message_async_persists_interruption_when_stream_is_closed(mock_model):
    """A server that closes the generator mid-turn (GeneratorExit, not a cancel) also persists the
    interruption."""
    import asyncio as _asyncio

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def stream(*args, **kwargs):
        yield {"data": "partial", "delta": {"text": "partial"}}
        await _asyncio.sleep(60)
        yield {"result": object()}  # pragma: no cover

    with patch.object(orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        gen = orchestrator._stream_message_async(
            "hello",
            "user-1",
            MessageSourceType.USER,
            conversation_id="conv-1",
            a2a_context=A2AContext(context_id="ctx-g", task_id=None),
        )
        await gen.__anext__()
        await gen.aclose()
        await _asyncio.sleep(0.01)

    mock_persist.assert_awaited_once()
    assert mock_persist.call_args[0][1] == "The response was interrupted before it finished."


async def test_stream_message_async_disconnect_after_terminal_is_not_an_interruption(mock_model):
    """Closing the stream after the terminal frame arrived must not persist an interruption."""
    import asyncio as _asyncio

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def stream(*args, **kwargs):
        yield {"data": "hello", "delta": {"text": "hello"}}
        yield {"result": object()}

    with patch.object(orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        gen = orchestrator._stream_message_async(
            "hello",
            "user-1",
            MessageSourceType.USER,
            conversation_id="conv-1",
            a2a_context=A2AContext(context_id="ctx-f", task_id=None),
        )
        async for frame in gen:
            if frame.get("final"):
                break
        await gen.aclose()
        await _asyncio.sleep(0.01)

    mock_persist.assert_not_called()


async def test_stream_message_async_disconnect_during_timeout_error_persists_once(mock_model):
    """A disconnect while the turn-timeout error is being sent must not persist a second error."""
    import asyncio as _asyncio

    from agent_builder_sdk.streaming.config import StreamingConfig

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def stream(*args, **kwargs):
        yield {"data": "partial", "delta": {"text": "partial"}}
        await _asyncio.sleep(60)
        yield {"result": object()}  # pragma: no cover

    with patch.object(orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        gen = orchestrator._stream_message_async(
            "hello",
            "user-1",
            MessageSourceType.USER,
            conversation_id="conv-1",
            cfg=StreamingConfig(turn_timeout_seconds=0.05),
            a2a_context=A2AContext(context_id="ctx-td", task_id=None),
        )
        async for _ in gen:
            if mock_persist.await_count:
                break
        await gen.aclose()
        await _asyncio.sleep(0.01)

    mock_persist.assert_awaited_once()
    assert mock_persist.call_args[0][1] == "The request took too long to process and was stopped."


@pytest.mark.parametrize(
    "stored, settle_after_disconnect, expect_interruption",
    [
        (True, False, False),
        (False, False, True),
        (True, True, False),
        (False, True, True),
    ],
)
async def test_stream_message_async_disconnect_during_final_save(
    mock_model, stored, settle_after_disconnect, expect_interruption
):
    """A disconnect once the final answer's save started records an interruption only if that save
    failed, whether it settles before or after the disconnect."""
    import asyncio as _asyncio

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")
    final_persist = _asyncio.get_running_loop().create_future()

    async def stream(*args, invocation_state, **kwargs):
        yield {"data": "hello", "delta": {"text": "hello"}}
        invocation_state["stream_state"].final_persist = final_persist
        if not settle_after_disconnect:
            final_persist.set_result(stored)
        await _asyncio.sleep(60)
        yield {"result": object()}  # pragma: no cover

    async def consume():
        async for _ in orchestrator._stream_message_async(
            "hello",
            "user-1",
            MessageSourceType.USER,
            conversation_id="conv-1",
            a2a_context=A2AContext(context_id="ctx-fp", task_id=None),
        ):
            pass

    with patch.object(orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        task = _asyncio.create_task(consume())
        await _asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(_asyncio.CancelledError):
            await task
        if settle_after_disconnect:
            await _asyncio.sleep(0.01)
            mock_persist.assert_not_called()
            final_persist.set_result(stored)
        await _asyncio.sleep(0.01)

    if expect_interruption:
        mock_persist.assert_awaited_once()
        assert mock_persist.call_args[0][1] == "The response was interrupted before it finished."
    else:
        mock_persist.assert_not_called()


async def test_stream_message_async_timeout_between_frames_is_persisted_as_timeout(mock_model):
    """A turn timeout that fires while the consumer is outside the generator reaches it as a
    cancel; it is still persisted as the timeout, not as an interruption."""
    import asyncio as _asyncio

    from agent_builder_sdk.streaming.config import StreamingConfig

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def stream(*args, **kwargs):
        for _ in range(100):
            yield {"data": "x", "delta": {"text": "x"}}
            await _asyncio.sleep(0)

    async def slow_consume():
        async for _ in orchestrator._stream_message_async(
            "hello",
            "user-1",
            MessageSourceType.USER,
            conversation_id="conv-1",
            cfg=StreamingConfig(turn_timeout_seconds=0.05),
            a2a_context=A2AContext(context_id="ctx-tc", task_id=None),
        ):
            await _asyncio.sleep(0.04)

    with patch.object(orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        with pytest.raises(_asyncio.CancelledError):
            await _asyncio.create_task(slow_consume())
        await _asyncio.sleep(0.01)

    mock_persist.assert_awaited_once()
    assert mock_persist.call_args[0][1] == "The request took too long to process and was stopped."


def test_stream_message_async_closed_outside_the_loop_keeps_generator_exit(mock_model, caplog):
    """Closing the stream with no running loop cannot persist the interruption; it must not
    replace the GeneratorExit with a RuntimeError."""
    import asyncio as _asyncio

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def stream(*args, **kwargs):
        yield {"data": "partial", "delta": {"text": "partial"}}
        await _asyncio.sleep(60)
        yield {"result": object()}  # pragma: no cover

    with patch.object(orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ) as mock_persist:
        gen = orchestrator._stream_message_async(
            "hello",
            "alice",
            MessageSourceType.USER,
            conversation_id="alice#ws-1#job-1",
            a2a_context=A2AContext(context_id="ctx-nl", task_id=None),
        )
        loop = _asyncio.new_event_loop()
        try:
            loop.run_until_complete(gen.__anext__())
            loop.run_until_complete(gen.__anext__())
        finally:
            loop.close()
        closer = gen.aclose()
        with pytest.raises(StopIteration):
            closer.send(None)

    mock_persist.assert_not_called()
    assert f"not persisted for conversation {log_id('alice')}#ws-1#job-1" in caplog.text


async def test_stream_message_async_drains_side_events_before_terminal(mock_model):
    """Suggestion interactions the persist hook queues on state.side_events must ride the live stream
    BEFORE the terminal RUN_FINISHED frame (so chips arrive with the response, not after the run
    closed), and be drained exactly once. This guards the _stream_frames drain-before-terminal
    integration point end to end."""
    from agent_builder_sdk.streaming.a2a_agui_adapter import (
        build_suggestion_interaction_events,
    )

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    # Fake the model stream: emit one assistant text token, then the terminal AgentResult. Just
    # before the terminal, seed side_events on the SAME per-turn StreamState the orchestrator minted
    # (invocation_state["stream_state"]) — exactly as the persist hook does on the final model call,
    # which precedes the terminal event.
    async def stream(*args, **kwargs):
        state = kwargs["invocation_state"]["stream_state"]
        yield {"data": "hello", "delta": {"text": "hello"}}
        state.side_events.extend(
            build_suggestion_interaction_events(
                chat_suggestions=["Show worklogs", "Stop the job"],
                create_job_suggestion=None,
                message_id="final-msg-1",
            )
        )
        yield {"result": object()}  # terminal AgentResultEvent -> RUN_FINISHED

    captured = {}

    async def stream_capturing(*args, **kwargs):
        captured["state"] = kwargs["invocation_state"]["stream_state"]
        async for e in stream(*args, **kwargs):
            yield e

    with patch.object(orchestrator, "stream_async", side_effect=stream_capturing):
        frames = [
            frame
            async for frame in orchestrator._stream_message_async(
                "hello",
                "user-1",
                MessageSourceType.USER,
                conversation_id="conv-1",
                a2a_context=A2AContext(context_id="ctx-se", task_id=None),
            )
        ]

    def agui_type(frame):
        parts = frame.get("status", {}).get("message", {}).get("parts", [])
        if parts and parts[0].get("kind") == "data":
            data = parts[0]["data"]
            return next(iter(data.values())).get("type")
        return None

    types_in_order = [agui_type(f) for f in frames]
    assert "INTERACTION" in types_in_order, f"expected an INTERACTION frame; got {types_in_order}"
    # the chips ride BEFORE the terminal RUN_FINISHED, not after the run closed
    assert types_in_order.index("INTERACTION") < types_in_order.index("RUN_FINISHED")
    # exactly one INTERACTION (no double-drain) and side_events drained
    assert types_in_order.count("INTERACTION") == 1
    assert captured["state"].side_events == []


async def test_stream_message_async_emits_each_turn_against_the_last_baseline(mock_model):
    from agent_builder_sdk.metrics.metrics_config import MetricsConfig

    orchestrator = AsyncBaseOrchestrator(
        system_prompt="Test prompt", metrics_config=MetricsConfig(enabled=True)
    )

    async def stream(*args, **kwargs):
        yield "result"  # a non-dict event: must not be taken for the terminal
        yield {"result": Mock(state={})}

    with patch.object(orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.metrics.metrics_helper.MetricsHelper.emit_metrics",
        side_effect=[{"turn": 1}, {"turn": 2}],
    ) as emit_metrics:
        for context_id in ("ctx-m1", "ctx-m2"):
            async for frame in orchestrator._stream_message_async(
                "hello",
                "user-1",
                MessageSourceType.USER,
                conversation_id="conv-1",
                a2a_context=A2AContext(context_id=context_id, task_id=None),
            ):
                if frame.get("final"):
                    break

    assert [c.args[1] for c in emit_metrics.call_args_list] == [None, {"turn": 1}]


async def test_stream_message_async_inner_timeout_is_generic_not_turn_timeout(mock_model):
    """An inner TimeoutError (e.g. an MCP tool / boto3 read timeout) that fires BEFORE the turn
    budget expires must be surfaced as the generic internal error, not mislabeled as a turn timeout.
    On 3.11+ TimeoutError is asyncio.TimeoutError, so the handler must guard on the timeout scope
    actually expiring and re-raise otherwise."""
    from agent_builder_sdk.streaming.config import StreamingConfig

    orchestrator = AsyncBaseOrchestrator(system_prompt="Test prompt")

    async def inner_timeout(*args, **kwargs):
        raise TimeoutError("boto3 read timed out")
        yield  # pragma: no cover

    with patch.object(orchestrator, "stream_async", side_effect=inner_timeout), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ):
        frames = [
            frame
            async for frame in orchestrator._stream_message_async(
                "hello",
                "user-1",
                MessageSourceType.USER,
                conversation_id="conv-1",
                # generous budget so the inner TimeoutError, not the scope, is what fires
                cfg=StreamingConfig(turn_timeout_seconds=60),
                a2a_context=A2AContext(context_id="ctx-i", task_id=None),
            )
        ]

    dumped = str(frames)
    assert "RUN_ERROR" in dumped
    # the generic message, NOT the turn-timeout one
    assert "An internal error occurred while processing the streaming turn." in dumped
    assert "took too long" not in dumped


def test_set_current_source_context(orchestrator):
    """Test _set_current_source_context method."""
    orchestrator.state = Mock()
    orchestrator.agent_id = "test-agent-id"

    # Call the method
    orchestrator._set_current_source_context(MessageSourceType.USER, "user-123")

    # Verify state was set correctly
    orchestrator.state.set.assert_any_call(CURRENT_SOURCE_TYPE_KEY, MessageSourceType.USER)
    orchestrator.state.set.assert_any_call(CURRENT_SOURCE_ID_KEY, "user-123")


@pytest.mark.parametrize(
    "source_type, logged",
    [(MessageSourceType.USER, log_id("id-123")), (MessageSourceType.SUBAGENT, "id-123")],
)
def test_source_context_log_hashes_only_a_user_id(orchestrator, caplog, source_type, logged):
    caplog.set_level(logging.INFO)
    orchestrator._set_current_source_context(source_type, "id-123")
    assert f"{source_type.value} (ID: {logged})" in caplog.text


async def _hang(*args, **kwargs):
    yield {"data": "partial", "delta": {"text": "partial"}}
    await asyncio.sleep(60)


def _failing_stream(error):
    async def stream(*args, **kwargs):
        raise error
        yield  # pragma: no cover

    return stream


@pytest.mark.parametrize(
    "stream, close_early, logged",
    [
        (_failing_stream(ValueError("boom")), False, "Streaming turn failed for"),
        (_failing_stream(ConcurrencyException("busy")), False, "stream invocation rejected for"),
        (_hang, False, "Streaming turn exceeded 0s budget for"),
        (_hang, True, "Streaming turn interrupted for"),
    ],
)
async def test_streaming_failure_logs_hash_the_user_id(
    async_orchestrator, caplog, stream, close_early, logged
):
    from agent_builder_sdk.streaming.config import StreamingConfig

    caplog.set_level(logging.DEBUG)
    with patch.object(async_orchestrator, "stream_async", side_effect=stream), patch(
        "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
    ):
        frames = async_orchestrator._stream_message_async(
            "hello",
            "alice",
            MessageSourceType.USER,
            conversation_id="alice#ws-1#job-1",
            cfg=StreamingConfig(turn_timeout_seconds=0.05),
            a2a_context=A2AContext(context_id="ctx-1", task_id=None),
        )
        async for _ in frames:
            if close_early:
                break
        await frames.aclose()

    assert f"{logged} conversation {log_id('alice')}#ws-1#job-1" in caplog.text
    assert "alice" not in caplog.text


def test_orchestrator_with_empty_hooks_list(mock_model):
    """Test orchestrator initialization with empty hooks list."""
    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ):
        orchestrator = BaseOrchestrator(system_prompt="Test prompt", hooks=[])

    assert orchestrator.system_prompt == "Test prompt"


def test_orchestrator_with_none_hooks(mock_model):
    """Test orchestrator initialization with None hooks."""
    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ):
        orchestrator = BaseOrchestrator(system_prompt="Test prompt", hooks=None)

    assert orchestrator.system_prompt == "Test prompt"


def test_orchestrator_with_tools(mock_model):
    """Test orchestrator initialization with tools."""
    mock_tools = [Mock(), Mock()]

    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ):
        orchestrator = BaseOrchestrator(system_prompt="Test prompt", custom_tools=mock_tools)

    assert orchestrator.custom_tools == mock_tools


def test_orchestrator_bedrock_model_creation(mock_model):
    """Test that BedrockModel is created with correct parameters."""
    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ) as mock_factory:
        orchestrator = BaseOrchestrator(
            system_prompt="Test prompt",
            model_id="custom-model",
            region_name="us-west-2",
        )

        # Verify factory was called with correct parameters. guardrail_stream_processing_mode is
        # NOT passed when unset — it's omitted (not None) so BedrockModel keeps its own default
        # (Bedrock treats an absent streamProcessingMode as synchronous).
        mock_factory.assert_called_once_with(
            model_id="custom-model",
            region_name="us-west-2",
            guardrail_id=None,
            guardrail_version=None,
            boto_client_config=None,
        )
        assert orchestrator.model == mock_model


def test_orchestrator_forwards_guardrail_stream_processing_mode(mock_model):
    """When a job-agent owner sets the streaming guardrail mode, it is forwarded to the model
    factory (alongside guardrail_id/version) so it reaches Bedrock's streamProcessingMode."""
    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ) as mock_factory:
        BaseOrchestrator(
            system_prompt="Test prompt",
            model_id="custom-model",
            region_name="us-west-2",
            guardrail_id="gr-1",
            guardrail_version="2",
            guardrail_stream_processing_mode="async",
        )

        mock_factory.assert_called_once_with(
            model_id="custom-model",
            region_name="us-west-2",
            guardrail_id="gr-1",
            guardrail_version="2",
            boto_client_config=None,
            guardrail_stream_processing_mode="async",
        )


def test_orchestrator_omits_guardrail_mode_when_unset(mock_model):
    """An unset guardrail_stream_processing_mode is omitted from the factory call entirely (not
    sent as None), so BedrockModel falls back to Bedrock's default (synchronous) gating."""
    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ) as mock_factory:
        BaseOrchestrator(
            system_prompt="Test prompt",
            guardrail_id="gr-1",
            guardrail_version="2",
        )

        _, kwargs = mock_factory.call_args
        assert "guardrail_stream_processing_mode" not in kwargs


def test_orchestrator_passes_cache_config_when_prompt_caching_is_on(
    patch_create_with_shared_capacity_role,
):
    """The flag hands Strands' automatic cache placement to the model it builds. The default
    call, with no cache_config at all, is pinned by
    test_initialize_bedrock_model_default_credentials."""
    BaseOrchestrator(system_prompt="Test prompt", enable_prompt_caching=True)

    _, kwargs = patch_create_with_shared_capacity_role.call_args
    assert kwargs["cache_config"] == CacheConfig(strategy="auto")


@patch(
    "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role"
)
def test_initialize_bedrock_model_default_credentials(mock_factory, mock_model):
    """Test BedrockModel initialization with default credentials."""
    mock_factory.return_value = mock_model

    orchestrator = BaseOrchestrator(system_prompt="Test prompt")

    # Verify factory was called with default parameters
    mock_factory.assert_called_once_with(
        model_id="anthropic.claude-sonnet-5-5",
        region_name="us-east-1",
        guardrail_id=None,
        guardrail_version=None,
        boto_client_config=None,
    )
    assert orchestrator.model == mock_model


def test_boto_client_config_keeps_strands_default_read_timeout(
    patch_create_with_shared_capacity_role: Mock,
) -> None:
    """A caller Config that leaves read_timeout unset keeps the Strands default, not botocore's."""

    def forwarded_config() -> BotocoreConfig:
        return patch_create_with_shared_capacity_role.call_args.kwargs["boto_client_config"]

    retries_only = BotocoreConfig(retries={"mode": "adaptive"})
    BaseOrchestrator(system_prompt="Test prompt", boto_client_config=retries_only)
    assert forwarded_config().read_timeout == DEFAULT_READ_TIMEOUT
    assert forwarded_config().retries == {"mode": "adaptive"}

    BaseOrchestrator(
        system_prompt="Test prompt", boto_client_config=BotocoreConfig(read_timeout=300)
    )
    assert forwarded_config().read_timeout == 300


class TestBaseOrchestratorIntegration:
    """Integration tests for BaseOrchestrator."""

    def test_full_message_processing_flow(self, mock_model):
        """Test the complete message processing flow."""
        with patch(
            "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
            return_value=mock_model,
        ):
            orchestrator = BaseOrchestrator(system_prompt="Test prompt")

        # Mock the necessary methods
        orchestrator.state = Mock()

        # Create a proper mock response
        mock_response = Mock()
        mock_response.message = "Test response"

        a2a_context = A2AContext(context_id="c-123", task_id=None)

        # Mock the entire invoke_async method to avoid the streaming issue
        with patch.object(
            orchestrator, "invoke_async", new_callable=AsyncMock
        ) as mock_invoke_async:
            mock_invoke_async.return_value = mock_response

            # Create a request
            request = ProcessMessageRequest(
                message="Hello",
                context=ConversationContext(user_id="test-user", a2a_context=a2a_context),
            )

            # Process the message
            result = orchestrator.process_message(request)

            # Verify the flow
            orchestrator.state.set.assert_any_call(CURRENT_SOURCE_TYPE_KEY, MessageSourceType.USER)
            orchestrator.state.set.assert_any_call(CURRENT_SOURCE_ID_KEY, "test-user")

            # Verify invoke_async was called
            mock_invoke_async.assert_called_once_with(
                "Hello", invocation_state={"a2a_context": a2a_context}
            )

            # Verify the result
            assert result == mock_response


def test_initialization_with_mcp_clients(mock_model, mock_repository):
    """Test orchestrator initialization with MCP clients."""
    mock_mcp_client = Mock()
    mock_mcp_client.__enter__ = Mock(return_value=mock_mcp_client)
    mock_mcp_client.__exit__ = Mock(return_value=None)
    mock_mcp_client.list_tools_sync = Mock(return_value=[Mock(), Mock()])

    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ):
        orchestrator = BaseOrchestrator(
            system_prompt="Test prompt",
            mcp_clients=[mock_mcp_client],
        )

        assert orchestrator.mcp_clients == [mock_mcp_client]
        mock_mcp_client.list_tools_sync.assert_called_once()


def test_combine_tools_with_mcp_and_custom():
    """Test combining MCP tools with custom tools."""
    mock_mcp_client = Mock()
    mock_mcp_client.__enter__ = Mock(return_value=mock_mcp_client)
    mock_mcp_client.__exit__ = Mock(return_value=None)
    mock_mcp_tools = [Mock(name="mcp_tool1"), Mock(name="mcp_tool2")]
    mock_mcp_client.list_tools_sync = Mock(return_value=mock_mcp_tools)
    custom_tools = [Mock(name="custom_tool1")]

    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role"
    ):
        orchestrator = BaseOrchestrator(
            system_prompt="Test prompt", mcp_clients=[mock_mcp_client], custom_tools=custom_tools
        )

        combined_tools = orchestrator._combine_tools()
        assert len(combined_tools) == 3
        assert mock_mcp_tools[0] in combined_tools
        assert mock_mcp_tools[1] in combined_tools
        assert custom_tools[0] in combined_tools


def test_combine_tools_with_multiple_mcp_and_custom():
    """Test combining multiple MCP server tools with custom tools."""
    mock_mcp_client1 = Mock()
    mock_mcp_client1.__enter__ = Mock(return_value=mock_mcp_client1)
    mock_mcp_client1.__exit__ = Mock(return_value=None)
    mock_mcp_tools1 = [Mock(name="mcp_tool1"), Mock(name="mcp_tool2")]
    mock_mcp_client1.list_tools_sync = Mock(return_value=mock_mcp_tools1)
    custom_tools = [Mock(name="custom_tool1")]
    mock_mcp_client2 = Mock()
    mock_mcp_client2.__enter__ = Mock(return_value=mock_mcp_client2)
    mock_mcp_client2.__exit__ = Mock(return_value=None)
    mock_mcp_tools2 = [Mock(name="mcp_tool3"), Mock(name="mcp_tool4")]
    mock_mcp_client2.list_tools_sync = Mock(return_value=mock_mcp_tools2)

    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role"
    ):
        orchestrator = BaseOrchestrator(
            system_prompt="Test prompt",
            mcp_clients=[mock_mcp_client1, mock_mcp_client2],
            custom_tools=custom_tools,
        )

        combined_tools = orchestrator._combine_tools()
        assert len(combined_tools) == 5
        assert mock_mcp_tools1[0] in combined_tools
        assert mock_mcp_tools1[1] in combined_tools
        assert custom_tools[0] in combined_tools
        assert mock_mcp_tools2[0] in combined_tools
        assert mock_mcp_tools2[1] in combined_tools


def test_invoke_with_source_with_mcp_clients(mock_model):
    """Test invoke_with_source with MCP clients."""
    mock_mcp_client = Mock()
    mock_mcp_client.__enter__ = Mock(return_value=mock_mcp_client)
    mock_mcp_client.__exit__ = Mock(return_value=None)
    mock_mcp_client.list_tools_sync = Mock(return_value=[])

    with patch(
        "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role",
        return_value=mock_model,
    ):
        orchestrator = BaseOrchestrator(system_prompt="Test prompt", mcp_clients=[mock_mcp_client])

        # Test that MCP clients are properly stored
        assert orchestrator.mcp_clients == [mock_mcp_client]

        # Test context setting
        orchestrator._set_current_source_context(MessageSourceType.USER, "user123")
        assert orchestrator.state.get("current_source_type") == MessageSourceType.USER
        assert orchestrator.state.get("current_source_id") == "user123"


@mock.patch("agent_builder_sdk.orchestrator_strands.base_orchestrator.BedrockModelFactory")
def test_orchestrator_with_model_parameter(mock_bedrock_factory):
    """Test BaseOrchestrator with custom model parameter."""
    mock_model = mock.Mock()

    orchestrator = BaseOrchestrator(system_prompt="Test prompt", model=mock_model)

    # Verify Bedrock factory was not called when model provided
    mock_bedrock_factory.create_with_shared_capacity_role.assert_not_called()

    # Verify model is accessible through parent class
    assert hasattr(orchestrator, "model")


@patch(
    "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role"
)
def test_orchestrator_excluded_mcp_tool_names(mock_factory, mock_model):
    """Test that excluded_mcp_tool_names filters MCP tools."""
    mock_factory.return_value = mock_model

    mock_mcp_client = Mock()
    mock_mcp_client.__enter__ = Mock(return_value=mock_mcp_client)
    mock_mcp_client.__exit__ = Mock(return_value=None)
    mock_mcp_tools = [
        Mock(tool_name="mcp_included"),
        Mock(tool_name="mcp_excluded"),
    ]
    mock_mcp_client.list_tools_sync = Mock(return_value=mock_mcp_tools)

    orchestrator = BaseOrchestrator(
        system_prompt="Test prompt",
        mcp_clients=[mock_mcp_client],
        excluded_mcp_tool_names={"mcp_excluded"},
    )

    combined_tools = orchestrator._combine_tools()
    tool_names = [tool.tool_name for tool in combined_tools]
    assert "mcp_included" in tool_names
    assert "mcp_excluded" not in tool_names


@patch(
    "agent_builder_sdk.bedrock_model_factory.BedrockModelFactory.create_with_shared_capacity_role"
)
def test_orchestrator_excluded_mcp_and_custom_tools(mock_factory, mock_model):
    """Test that both excluded_tool_names and excluded_mcp_tool_names work together."""
    mock_factory.return_value = mock_model

    mock_mcp_client = Mock()
    mock_mcp_client.__enter__ = Mock(return_value=mock_mcp_client)
    mock_mcp_client.__exit__ = Mock(return_value=None)
    mock_mcp_tools = [Mock(tool_name="mcp_excluded")]
    mock_mcp_client.list_tools_sync = Mock(return_value=mock_mcp_tools)

    custom_tools = [Mock(tool_name="custom_excluded")]

    orchestrator = BaseOrchestrator(
        system_prompt="Test prompt",
        mcp_clients=[mock_mcp_client],
        custom_tools=custom_tools,
        excluded_tool_names={"custom_excluded"},
        excluded_mcp_tool_names={"mcp_excluded"},
    )

    combined_tools = orchestrator._combine_tools()
    assert len(combined_tools) == 0
