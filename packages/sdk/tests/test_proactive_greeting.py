# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the proactive greeting of AgentRuntimeServer.

The server, its queue and its request handler are real, and the first test also runs a real
orchestrator with its conversation history. The platform calls of agent initialization, the
model and the chat send are replaced.
"""

import asyncio
import contextlib
import copy
import functools
import logging
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator, Optional
from unittest import mock

import pytest
from strands.agent import AgentResult
from strands.models import Model
from strands.telemetry import EventLoopMetrics
from strands.types.content import ContentBlock, Message, Messages
from strands.types.streaming import StreamEvent

from agent_builder_sdk.custom_types.common_types import A2AMessage
from agent_builder_sdk.custom_types.orchestrator_agent_types import ProcessMessageRequest
from agent_builder_sdk.custom_types.server_types import JsonRpcMethods
from agent_builder_sdk.message_queue import QueueResponse, RequestStatus
from agent_builder_sdk.orchestrator_strands.base_orchestrator import AsyncBaseOrchestrator
from agent_builder_sdk.orchestrator_strands.conversation.constants import MessageSourceType
from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
    FileMultiSourceConversationRepository,
)
from agent_builder_sdk.orchestrator_strands.conversation.message_type import ConversationMessage
from agent_builder_sdk.orchestrator_strands.hooks import ConversationHookProvider
from agent_builder_sdk.server.agent_runtime_server import AgentRuntimeServer
from agent_builder_sdk.util.suggestions_manager import add_suggestions, clear_suggestions
from agent_builder_sdk.utils import (
    A2A_CHAT_SUGGESTIONS_EXT,
    convert_queue_response_to_send_message_output,
)

SERVER = "agent_builder_sdk.server.agent_runtime_server"
PROMPT = "Greet the user in one short message."
GREETING = "Hello! I migrate databases."
GREETING_CHIPS = ["Migrate my database"]

Turn = Callable[[ProcessMessageRequest], Awaitable[AgentResult]]


def _result(text: str) -> AgentResult:
    return AgentResult(
        message=Message(role="assistant", content=[ContentBlock(text=text)]),
        stop_reason="end_turn",
        metrics=EventLoopMetrics(),
        state={},
    )


class _AsyncAgent:
    """An async agent that records its turns; ``turn`` may replace the default reply."""

    def __init__(self, turn: Optional[Turn] = None) -> None:
        self.turn = turn
        self.messages: list[str] = []

    async def process_message_async(self, request: ProcessMessageRequest) -> AgentResult:
        self.messages.append(request.message)
        if self.turn is not None:
            return await self.turn(request)
        return _result(GREETING)


class _SyncAgent:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def process_message(self, request: ProcessMessageRequest) -> AgentResult:
        self.messages.append(request.message)
        return _result(GREETING)


@pytest.fixture
def send() -> Iterator[mock.AsyncMock]:
    """The chat send of the greeting."""
    with mock.patch(f"{SERVER}.send_message", new=mock.AsyncMock()) as send_message:
        yield send_message


@contextlib.asynccontextmanager
async def _running_server(
    agent: Any, storage_dir: Path, greeting_prompt: Optional[str] = PROMPT
) -> AsyncIterator[AgentRuntimeServer]:
    """A started server with its queue worker, not yet initialized."""
    server = AgentRuntimeServer(
        agent_factory=lambda mcp_client, storage_dir, **kwargs: agent,
        storage_dir=str(storage_dir),
        greeting_prompt=greeting_prompt,
    )
    fast_wait = functools.partial(server.queue.wait_for_response, poll_interval=0.01)
    with (
        mock.patch(f"{SERVER}.has_mde_environment", return_value=False),
        mock.patch.object(server.queue, "wait_for_response", fast_wait),
    ):
        await server._startup()
        try:
            yield server
        finally:
            await server._cleanup()


def _request(method: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": method,
        "params": {
            "agentInstanceId": "agent-instance-id",
            "invocationContext": {
                "jobMetadata": {"workspaceId": "workspace-id", "jobId": "job-id"}
            },
        },
    }


async def _initialize(
    server: AgentRuntimeServer,
    status: str = "INVOKED",
    restored: bool = False,
    wait_for_greeting: bool = True,
    method: str = JsonRpcMethods.INVOKE,
) -> None:
    """Send the ``method`` request that initializes the agent, with the platform reporting
    ``status`` for it."""
    checkpoints = mock.Mock()
    checkpoints.restore_if_available.return_value = restored
    with (
        mock.patch(f"{SERVER}.get_agent_status", return_value=status),
        mock.patch(f"{SERVER}.set_agent_running"),
        mock.patch(f"{SERVER}.set_runtime_env_vars"),
        mock.patch(f"{SERVER}.get_auth_token_refresher"),
        mock.patch(f"{SERVER}.build_agentic_api_endpoint_from_env"),
        mock.patch(f"{SERVER}.MCPClientFactory.setup_ab_mcp_client"),
        mock.patch(f"{SERVER}.get_agentic_api_client"),
        mock.patch(f"{SERVER}.JobManager"),
        mock.patch(
            "agent_builder_sdk.checkpoint.checkpoint_service.create_checkpoint_repository",
            return_value=checkpoints,
        ),
    ):
        await server.ensure_initialized(_request(method))
        if server._initialization_task is not None:
            await server._initialization_task
    assert server.initialized
    if wait_for_greeting and server._greeting_task is not None:
        await server._greeting_task


async def _wait_until(condition: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=5)


async def _user_turn(server: AgentRuntimeServer, message: str) -> None:
    request_id = await server.queue.submit_request(message=message, user_id="user-1")
    response = await server.queue.wait_for_response(request_id, timeout=5)
    assert response is not None and response.status == RequestStatus.COMPLETED


@pytest.fixture
def no_pending_suggestions() -> Iterator[None]:
    clear_suggestions()
    yield
    clear_suggestions()


def _reply_chips(response: Optional[QueueResponse]) -> Optional[list[str]]:
    """The chips of the message/send reply that ``response`` becomes."""
    message = A2AMessage(role="user", parts=[], messageId="m-1", kind="message")
    result = convert_queue_response_to_send_message_output(response, message).result
    assert isinstance(result, A2AMessage)
    return (result.metadata or {}).get(A2A_CHAT_SUGGESTIONS_EXT)


async def _greets_with_chips(request: ProcessMessageRequest) -> AgentResult:
    if request.message == PROMPT:
        await asyncio.to_thread(add_suggestions, GREETING_CHIPS)  # a sync tool runs on a thread
    return _result(GREETING)


async def test_first_boot_posts_one_greeting_and_stores_no_turn(
    tmp_path: Path, send: mock.AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    repository = FileMultiSourceConversationRepository(storage_dir=str(tmp_path / "history"))
    orchestrator = AsyncBaseOrchestrator("", hooks=[ConversationHookProvider(repository)])
    orchestrator.callback_handler = lambda *args, **kwargs: None
    orchestrator.model = mock.create_autospec(Model, spec_set=True, instance=True)
    model_inputs: list[Messages] = []

    async def stream(
        messages: Messages, *args: Any, **kwargs: Any
    ) -> AsyncGenerator[StreamEvent, None]:
        model_inputs.append(copy.deepcopy(messages))
        text = GREETING if len(model_inputs) == 1 else "Sure."
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockDelta": {"delta": {"text": text}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "end_turn"}}

    orchestrator.model.stream.side_effect = stream

    async with _running_server(orchestrator, tmp_path) as server:
        with caplog.at_level(logging.INFO, logger=SERVER):
            await _initialize(server)

        send.assert_awaited_once()
        assert send.await_args.kwargs["message"] == GREETING
        assert send.await_args.kwargs["target_agent_instance_id"] == "ATX_CHAT"
        uuid.UUID(send.await_args.kwargs["context_id"])
        assert "Proactive greeting sent to chat" in caplog.text
        assert model_inputs == [[{"role": "user", "content": [{"text": PROMPT}]}]]
        assert not any(
            messages
            for sources in repository.conversations.values()
            for messages in sources.values()
        )

        await _user_turn(server, "Migrate my database")

        assert model_inputs[1] == [{"role": "user", "content": [{"text": "Migrate my database"}]}]
        stored = repository.conversations[MessageSourceType.USER.value]["user-1"]
        assert [m.message["role"] for m in stored] == ["user", "assistant"]

        await _initialize(server)
        send.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "restored", "method", "greeting_prompt", "log"),
    [
        pytest.param(
            "RUNNING",
            False,
            JsonRpcMethods.INVOKE,
            PROMPT,
            "(status=RUNNING, checkpoint restored=False, restore requested=False)",
            id="container-rotation-running",
        ),
        pytest.param(
            "IDLE",
            False,
            JsonRpcMethods.INVOKE,
            PROMPT,
            "(status=IDLE, checkpoint restored=False, restore requested=False)",
            id="container-rotation-idle",
        ),
        pytest.param(
            "INVOKED",
            True,
            JsonRpcMethods.INVOKE,
            PROMPT,
            "(status=INVOKED, checkpoint restored=True, restore requested=False)",
            id="checkpoint-restored",
        ),
        pytest.param(
            "INVOKED",
            False,
            JsonRpcMethods.RESTORE,
            PROMPT,
            "(status=INVOKED, checkpoint restored=False, restore requested=True)",
            id="restore-without-checkpoint",
        ),
        pytest.param("INVOKED", False, JsonRpcMethods.INVOKE, None, None, id="no-prompt"),
        pytest.param("INVOKED", False, JsonRpcMethods.INVOKE, "  ", None, id="blank-prompt"),
    ],
)
async def test_no_greeting_without_a_prompt_or_after_the_first_boot(
    tmp_path: Path,
    send: mock.AsyncMock,
    caplog: pytest.LogCaptureFixture,
    status: str,
    restored: bool,
    method: str,
    greeting_prompt: Optional[str],
    log: Optional[str],
) -> None:
    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path, greeting_prompt) as server:
        with caplog.at_level(logging.INFO, logger=SERVER):
            await _initialize(server, status=status, restored=restored, method=method)

        assert server._greeting_task is None
    assert agent.messages == []
    send.assert_not_awaited()
    greeting_logs = [r.getMessage() for r in caplog.records if "greeting" in r.getMessage()]
    assert greeting_logs == (
        [f"Proactive greeting skipped: not the first boot {log}"] if log else []
    )


async def test_sync_orchestrator_gets_a_warning_and_no_greeting(
    tmp_path: Path, send: mock.AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    agent = _SyncAgent()
    async with _running_server(agent, tmp_path) as server:
        with caplog.at_level(logging.WARNING, logger=SERVER):
            await _initialize(server)

        assert server._greeting_task is None
    assert agent.messages == []
    send.assert_not_awaited()
    assert "requires an async orchestrator" in caplog.text


@mock.patch(f"{SERVER}._GREETING_TIMEOUT_SECONDS", 2.0)
async def test_no_greeting_when_a_turn_is_waiting_in_the_queue(
    tmp_path: Path, send: mock.AsyncMock
) -> None:
    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path) as server:
        assert server.message_processor_task is not None
        server.message_processor_task.cancel()
        await server.queue.submit_request(message="Hi", user_id="user-1")
        await _initialize(server)

        assert await server.queue.request_queue.size() == 1
    send.assert_not_awaited()


async def test_no_greeting_when_a_turn_started_before_the_agent_was_ready(
    tmp_path: Path, send: mock.AsyncMock
) -> None:
    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path) as server:
        request_id = await server.queue.submit_request(message="Hi", user_id="user-1")
        await _wait_until(lambda: server.request_handler.persisted_turns_started == 1)
        await _initialize(server)
        await server.queue.wait_for_response(request_id, timeout=5)

    assert agent.messages == ["Hi"]
    send.assert_not_awaited()


async def test_no_greeting_when_a_streamed_turn_already_wrote_history(
    tmp_path: Path, send: mock.AsyncMock
) -> None:
    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path) as server:
        repository = FileMultiSourceConversationRepository(storage_dir=str(tmp_path / "history"))
        repository.conversations[MessageSourceType.USER.value]["user-1"] = [
            ConversationMessage(Message(role="user", content=[ContentBlock(text="Hi")]))
        ]
        server._shared_conversation_repository = repository
        await _initialize(server)

    assert agent.messages == []
    send.assert_not_awaited()


async def test_greeting_is_not_sent_when_a_turn_arrives_while_it_is_written(
    tmp_path: Path, send: mock.AsyncMock
) -> None:
    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path) as server:

        async def user_writes_during_the_greeting(request: ProcessMessageRequest) -> AgentResult:
            if request.message == PROMPT:
                await server.queue.submit_request(message="Hi", user_id="user-1")
            return _result(GREETING)

        agent.turn = user_writes_during_the_greeting
        await _initialize(server)

    assert agent.messages[0] == PROMPT
    send.assert_not_awaited()


async def test_greeting_is_not_sent_when_a_restore_arrives_while_it_is_written(
    tmp_path: Path, send: mock.AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path) as server:

        async def restore_during_the_greeting(request: ProcessMessageRequest) -> AgentResult:
            await server.ensure_initialized(_request(JsonRpcMethods.RESTORE))
            return _result(GREETING)

        agent.turn = restore_during_the_greeting
        with caplog.at_level(logging.INFO, logger=SERVER):
            await _initialize(server)

    assert agent.messages == [PROMPT]
    send.assert_not_awaited()
    assert "Proactive greeting not sent: a restore was requested" in caplog.text


@pytest.mark.usefixtures("no_pending_suggestions")
async def test_greeting_carries_its_chips_and_the_next_reply_does_not(
    tmp_path: Path, send: mock.AsyncMock
) -> None:
    async with _running_server(_AsyncAgent(_greets_with_chips), tmp_path) as server:
        await _initialize(server)
        request_id = await server.queue.submit_request(message="Hi", user_id="user-1")
        reply = await server.queue.wait_for_response(request_id, timeout=5)

    send.assert_awaited_once()
    assert send.await_args.kwargs["suggestions"] == GREETING_CHIPS
    assert _reply_chips(reply) is None


@pytest.mark.usefixtures("no_pending_suggestions")
@pytest.mark.parametrize("user_chips", [None, ["Start now"]])
async def test_chips_of_a_dropped_greeting_do_not_reach_the_user_turn(
    tmp_path: Path, send: mock.AsyncMock, user_chips: Optional[list[str]]
) -> None:
    """The user turn ends before the greeting task reads its own reply."""
    request_ids: list[str] = []
    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path) as server:
        wait_for_response = server.queue.wait_for_response

        async def turn(request: ProcessMessageRequest) -> AgentResult:
            if request.message == PROMPT:
                request_ids.append(await server.queue.submit_request("Hi", user_id="user-1"))
            elif user_chips:
                add_suggestions(user_chips)
            return await _greets_with_chips(request)

        async def slow_wait(request_id: str, timeout: float) -> Optional[QueueResponse]:
            await _wait_until(lambda: bool(request_ids))
            await wait_for_response(request_ids[0], timeout=5)
            return await wait_for_response(request_id, timeout=timeout)

        agent.turn = turn
        with mock.patch.object(server.queue, "wait_for_response", slow_wait):
            await _initialize(server)
        reply = await wait_for_response(request_ids[0], timeout=5)

    send.assert_not_awaited()
    assert _reply_chips(reply) == user_chips


@pytest.mark.usefixtures("no_pending_suggestions")
@mock.patch(f"{SERVER}._GREETING_TIMEOUT_SECONDS", 0.05)
async def test_chips_of_a_slow_greeting_do_not_reach_a_reply(
    tmp_path: Path, send: mock.AsyncMock
) -> None:
    chips_set, finish = asyncio.Event(), asyncio.Event()

    async def slow_turn(request: ProcessMessageRequest) -> AgentResult:
        result = await _greets_with_chips(request)
        chips_set.set()
        if request.message == PROMPT:
            await finish.wait()
        return result

    async with _running_server(_AsyncAgent(slow_turn), tmp_path) as server:
        await _initialize(server)
        await asyncio.wait_for(chips_set.wait(), timeout=5)
        # The interim "working on it" reply to a user message that waits behind the greeting.
        interim = _reply_chips(QueueResponse(request_id="user", message="Working on it."))
        request_id = await server.queue.submit_request(message="Hi", user_id="user-1")
        finish.set()
        reply = await server.queue.wait_for_response(request_id, timeout=5)

    send.assert_not_awaited()
    assert interim is None
    assert _reply_chips(reply) is None


async def _fails(request: ProcessMessageRequest) -> AgentResult:
    raise RuntimeError("model unavailable")


async def _returns_blank_text(request: ProcessMessageRequest) -> AgentResult:
    result = _result("")
    result.state["force_stop_response"] = "  "
    return result


async def _never_returns(request: ProcessMessageRequest) -> AgentResult:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


@pytest.mark.parametrize(
    ("turn", "log"),
    [
        pytest.param(_fails, "status=failed", id="turn-failed"),
        pytest.param(_returns_blank_text, "returned no text", id="blank-reply"),
        pytest.param(_never_returns, "no reply in time", id="timeout"),
    ],
)
async def test_greeting_is_not_sent_when_its_turn_gives_no_reply(
    tmp_path: Path, send: mock.AsyncMock, caplog: pytest.LogCaptureFixture, turn: Turn, log: str
) -> None:
    agent = _AsyncAgent(turn)
    async with _running_server(agent, tmp_path) as server:
        wait = mock.AsyncMock(wraps=server.queue.wait_for_response)
        with (
            mock.patch(f"{SERVER}._GREETING_TIMEOUT_SECONDS", 0.2),
            mock.patch.object(server.queue, "wait_for_response", wait),
            caplog.at_level(logging.WARNING, logger=SERVER),
        ):
            await _initialize(server)

    wait.assert_awaited_once_with(request_id=mock.ANY, timeout=0.2)
    assert agent.messages == [PROMPT]
    send.assert_not_awaited()
    assert log in caplog.text


async def test_failed_chat_send_is_logged_once_and_the_agent_keeps_serving(
    tmp_path: Path, send: mock.AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    send.side_effect = RuntimeError("chat unavailable")
    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path) as server:
        with caplog.at_level(logging.WARNING, logger=SERVER):
            await _initialize(server)

        assert server._greeting_task is not None
        assert server._greeting_task.exception() is None
        await _user_turn(server, "Hi")

    send.assert_awaited_once()
    assert [r.message for r in caplog.records if "greeting" in r.message] == [
        "Proactive greeting failed; the agent keeps serving requests"
    ]
    assert agent.messages == [PROMPT, "Hi"]


async def test_queue_whose_submit_request_takes_no_persist_runs_no_greeting_turn(
    tmp_path: Path, send: mock.AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    async def submit_request(message: str, sender: Optional[str] = None) -> str:
        raise AssertionError("the turn would be stored")

    agent = _AsyncAgent()
    async with _running_server(agent, tmp_path) as server:
        with (
            mock.patch.object(server.queue, "submit_request", submit_request),
            caplog.at_level(logging.ERROR, logger=SERVER),
        ):
            await _initialize(server)

    assert agent.messages == []
    send.assert_not_awaited()
    assert "Proactive greeting failed" in caplog.text
    assert "unexpected keyword argument 'persist'" in caplog.text


@mock.patch(f"{SERVER}._GREETING_TIMEOUT_SECONDS", 2.0)
async def test_cleanup_cancels_a_greeting_that_is_still_running(
    tmp_path: Path, send: mock.AsyncMock
) -> None:
    turn_started = asyncio.Event()

    async def blocks(request: ProcessMessageRequest) -> AgentResult:
        turn_started.set()
        return await _never_returns(request)

    async with _running_server(_AsyncAgent(blocks), tmp_path) as server:
        await _initialize(server, wait_for_greeting=False)
        await asyncio.wait_for(turn_started.wait(), timeout=5)
        greeting = server._greeting_task
        assert greeting is not None

        await server._cleanup()

        assert greeting.cancelled()
    send.assert_not_awaited()
