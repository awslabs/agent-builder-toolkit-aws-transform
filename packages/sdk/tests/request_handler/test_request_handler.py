# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for message processing module."""

import asyncio
import contextvars
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest
from strands.agent import AgentResult
from strands.agent.state import AgentState
from strands.types.exceptions import EventLoopException

from agent_builder_sdk.custom_types.common_types import A2AMessage
from agent_builder_sdk.custom_types.orchestrator_agent_types import ProcessMessageRequest
from agent_builder_sdk.interfaces import AsyncBaseAgent, BaseAgent
from agent_builder_sdk.message_queue import (
    QueueRequest,
    QueueResponse,
    RequestQueue,
    RequestStatus,
    ResponseStore,
)
from agent_builder_sdk.orchestrator_strands.base_orchestrator import BaseOrchestrator
from agent_builder_sdk.orchestrator_strands.conversation.constants import (
    CURRENT_SOURCE_TYPE_KEY,
    MessageSourceType,
)
from agent_builder_sdk.orchestrator_strands.conversation.repository import (
    conversation_persist,
    conversation_source_type,
    turn_deadline,
    turn_error_note,
)
from agent_builder_sdk.request_handler import RequestHandler
from agent_builder_sdk.request_handler.context import RequestContext
from agent_builder_sdk.request_handler.queue_handler import QueueRequestHandler
from agent_builder_sdk.ui_chat.artifact_delivery import _DELIVERED_ARTIFACTS_STATE_KEY
from agent_builder_sdk.util.suggestions_manager import (
    add_suggestions,
    clear_suggestions,
    get_and_consume_suggestions,
)
from agent_builder_sdk.utils import (
    A2A_CHAT_SUGGESTIONS_EXT,
    convert_queue_response_to_send_message_output,
)


class TestRequestHandler(unittest.TestCase):
    """Test the abstract RequestHandler class."""

    def test_message_processor_is_abstract(self):
        """Test that RequestHandler cannot be instantiated directly."""
        with self.assertRaises(TypeError):
            RequestHandler()

    def test_required_methods(self):
        """Test that required methods are defined in the interface."""
        # Check that the methods are defined in the interface
        self.assertTrue(
            hasattr(RequestHandler, "receive_request"), "receive_request method not defined"
        )
        self.assertTrue(
            hasattr(RequestHandler, "store_response"), "store_response method not defined"
        )


class MockProcessor(RequestHandler):
    """Mock implementation of RequestHandler for testing."""

    async def receive_request(self):
        """Mock implementation."""
        pass

    async def store_response(self, message, recipient_id=None):
        """Mock implementation."""
        pass


class TestRequestHandlerImplementation(unittest.TestCase):
    """Test an implementation of the RequestHandler."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_processor = MockProcessor()

    def test_mock_processor_receive(self):
        """Test mocked receive_request method."""
        # Create an event loop for async testing
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            # Mock the receive_request method
            self.mock_processor.receive_request = AsyncMock(return_value={"text": "Test message"})

            # Call the method
            result = loop.run_until_complete(self.mock_processor.receive_request())

            # Check the result
            self.assertEqual(result, {"text": "Test message"})
            self.assertTrue(self.mock_processor.receive_request.called)
        finally:
            # Clean up loop
            loop.close()

    def test_mock_processor_send(self):
        """Test mocked store_response method."""
        # Create an event loop for async testing
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        try:
            # Mock the store_response method
            self.mock_processor.store_response = AsyncMock(return_value=True)

            # Call the method
            result = loop.run_until_complete(
                self.mock_processor.store_response("Hello", "recipient-123")
            )

            # Check the result
            self.assertTrue(result)
            self.mock_processor.store_response.assert_called_with("Hello", "recipient-123")
        finally:
            # Clean up loop
            loop.close()


class TestResponseStore(ResponseStore):
    def __init__(self):
        self.responses = {}

    async def get_response(self, request_id: str) -> Optional[QueueResponse]:
        return self.responses.get(request_id)

    async def delete_response(self, request_id: str) -> bool:
        return self.responses.pop(request_id, False) or True

    async def list_responses(self, limit: Optional[int] = None) -> List[QueueResponse]:
        return list(self.responses.values())

    async def cleanup_old_responses(self, max_age_hours: int = 24) -> int:
        pass

    async def health_check(self) -> bool:
        return True

    async def store_response(self, response: QueueResponse) -> bool:
        self.responses[response.request_id] = response
        return True


# Pytest-style tests for QueueRequestHandler
@pytest.fixture
def queue_request_handler():
    """Create QueueRequestHandler instance for testing."""
    mock_request_queue = create_autospec(RequestQueue, spec_set=True, instance=True)
    return QueueRequestHandler(request_queue=mock_request_queue, response_store=TestResponseStore())


@pytest.mark.parametrize(
    ["agent_class", "process_method"],
    [
        (BaseAgent, "process_message"),
        (AsyncBaseAgent, "process_message_async"),
    ],
)
async def test_processing(queue_request_handler, agent_result, agent_class, process_method):
    request = QueueRequest(context=dict(context_id="context-id"))
    queue_request_handler.request_queue.dequeue.return_value = request

    mock_agent = create_autospec(agent_class, spec_set=True, instance=True)
    getattr(mock_agent, process_method).side_effect = [agent_result, asyncio.CancelledError()]
    mock_get_agent = AsyncMock(return_value=mock_agent)

    await queue_request_handler.start_processing(mock_get_agent)
    response = await queue_request_handler.response_store.get_response(request.request_id)

    assert response is not None
    assert response.context_id == "context-id"
    assert response.message == "test agent result"
    assert response.status is RequestStatus.COMPLETED


NEW_LINK = "[Report](aws-transform://~/artifacts/new)"


def _agent_with_a_delivered_artifact(
    result: Any, source: Optional[MessageSourceType] = MessageSourceType.USER, sync: bool = False
) -> MagicMock:
    """An agent whose turn returns ``result`` with one verified deliverable on its state."""
    agent = MagicMock()
    if sync:
        del agent.process_message_async
        agent.process_message = MagicMock(return_value=result)
    else:
        agent.process_message_async = AsyncMock(return_value=result)
    agent.state = AgentState()
    if source is not None:
        agent.state.set(CURRENT_SOURCE_TYPE_KEY, source)
    agent.state.set(_DELIVERED_ARTIFACTS_STATE_KEY, [{"artifact_id": "new", "title": "Report"}])
    return agent


async def _stored_reply(
    handler: QueueRequestHandler, agent: Any, turn_source: Optional[MessageSourceType] = None
) -> QueueResponse:
    """Run one turn in a fresh context, so no source ContextVar set elsewhere leaks in;
    ``turn_source`` is the ContextVar value the orchestrator would have set for the turn."""
    request = QueueRequest(context=dict(context_id="context-id"))
    handler.request_queue.dequeue.side_effect = [request, asyncio.CancelledError()]
    context = contextvars.Context()
    if turn_source is not None:
        context.run(conversation_source_type.set, turn_source)
    await asyncio.create_task(
        handler.start_processing(AsyncMock(return_value=agent)), context=context
    )
    response = await handler.response_store.get_response(request.request_id)
    assert response is not None
    assert response.status is RequestStatus.COMPLETED
    return response


async def test_reply_links_the_turns_delivered_artifacts_it_does_not_link_yet(
    queue_request_handler: QueueRequestHandler, agent_result: AgentResult
) -> None:
    agent_result.message["content"] = [{"text": "Done. See [it](aws-transform://~/artifacts/old)."}]
    agent = _agent_with_a_delivered_artifact(agent_result)
    agent.state.set(
        _DELIVERED_ARTIFACTS_STATE_KEY,
        [{"artifact_id": "old", "title": "L"}, {"artifact_id": "new", "title": "Report"}],
    )

    response = await _stored_reply(queue_request_handler, agent)

    assert response.message == f"Done. See [it](aws-transform://~/artifacts/old).\n\n{NEW_LINK}"


async def test_a_sync_agents_reply_is_linked_from_the_state_copy_of_the_source(
    queue_request_handler: QueueRequestHandler, agent_result: AgentResult
) -> None:
    """A sync agent runs on another thread, so the turn's ContextVar is not visible here."""
    for source, expected in (
        (MessageSourceType.USER, f"test agent result\n\n{NEW_LINK}"),
        (MessageSourceType.SUBAGENT, "test agent result"),
    ):
        agent = _agent_with_a_delivered_artifact(agent_result, source, sync=True)
        response = await _stored_reply(queue_request_handler, agent)
        assert response.message == expected, source


async def test_a_force_stop_reply_is_linked(
    queue_request_handler: QueueRequestHandler, agent_result: AgentResult
) -> None:
    agent_result.state = {"force_stop_response": "All set."}

    response = await _stored_reply(
        queue_request_handler, _agent_with_a_delivered_artifact(agent_result)
    )

    assert response.message == f"All set.\n\n{NEW_LINK}"


async def test_a_result_without_a_stop_reason_is_stored_with_its_links(
    queue_request_handler: QueueRequestHandler,
) -> None:
    """A partner's own result object may carry only ``message`` and ``state``."""
    result = SimpleNamespace(message={"content": [{"text": "Done."}]}, state={})

    response = await _stored_reply(
        queue_request_handler, _agent_with_a_delivered_artifact(result, source=None)
    )

    assert response.message == f"Done.\n\n{NEW_LINK}"


@pytest.mark.parametrize("stop_reason", ["guardrail_intervened", "content_filtered"])
async def test_a_guardrail_refusal_is_not_given_artifact_links(
    queue_request_handler: QueueRequestHandler, agent_result: AgentResult, stop_reason: str
) -> None:
    agent_result.stop_reason = stop_reason  # type: ignore[assignment]

    response = await _stored_reply(
        queue_request_handler, _agent_with_a_delivered_artifact(agent_result)
    )

    assert response.message == "test agent result"


async def test_a_user_turns_reply_is_linked_and_a_subagents_is_not(
    queue_request_handler: QueueRequestHandler, agent_result: AgentResult
) -> None:
    """The turn's ContextVar decides, even when the shared state copy says otherwise."""
    for source, other, linked in (
        (MessageSourceType.USER, MessageSourceType.SUBAGENT, True),
        (MessageSourceType.SUBAGENT, MessageSourceType.USER, False),
    ):
        response = await _stored_reply(
            queue_request_handler, _agent_with_a_delivered_artifact(agent_result, other), source
        )
        assert (NEW_LINK in response.message) is linked, source


async def test_reply_is_stored_when_the_artifact_state_cannot_be_read(
    queue_request_handler: QueueRequestHandler, agent_result: AgentResult
) -> None:
    agent = MagicMock()
    agent.process_message_async = AsyncMock(return_value=agent_result)

    def read(key: str) -> Any:
        if key == _DELIVERED_ARTIFACTS_STATE_KEY:
            raise RuntimeError("state unavailable")
        return MessageSourceType.USER

    agent.state.get.side_effect = read

    response = await _stored_reply(queue_request_handler, agent)

    assert response.message == "test agent result"


@pytest.mark.asyncio
async def test_start_processing_with_factory_returning_none_async_agent(queue_request_handler):
    """Test start_processing works when checkpoint provider returns None (async agent)."""
    # Mock checkpoint provider that returns None
    mock_checkpoint_provider = MagicMock(return_value=None)

    # Mock message processing flow
    mock_message_data = {
        "request_id": "test-123",
        "message": "test message",
        "context": RequestContext(user_id="user1", context_id="ctx-123"),
        "transaction_id": "t-123",
    }

    # Mock agent with process_message_async (async path)
    mock_agent = MagicMock()
    mock_agent.process_message_async = AsyncMock(return_value="agent response")
    mock_get_agent = AsyncMock(return_value=mock_agent)

    # Mock queue_request_handler methods - process one message then cancel
    queue_request_handler.receive_request = AsyncMock(
        side_effect=[mock_message_data, asyncio.CancelledError()]
    )
    queue_request_handler.store_response = AsyncMock()

    with patch(
        "agent_builder_sdk.request_handler.queue_handler.extract_text_from_strands_agent_response",
        return_value="extracted text",
    ):
        # Test with checkpoint provider that returns None
        await queue_request_handler.start_processing(mock_get_agent, mock_checkpoint_provider)

        # Verify workflow completed
        mock_checkpoint_provider.assert_called_once()  # Provider called
        mock_agent.process_message_async.assert_called_once()  # Async message processed


@pytest.mark.asyncio
async def test_start_processing_with_factory_returning_none_sync_agent(queue_request_handler):
    """Test start_processing works when checkpoint provider returns None (sync agent)."""
    # Mock checkpoint provider that returns None
    mock_checkpoint_provider = MagicMock(return_value=None)

    # Mock message processing flow
    mock_message_data = {
        "request_id": "test-123",
        "message": "test message",
        "context": RequestContext(user_id="user1", context_id="ctx-123"),
        "transaction_id": "t-123",
    }

    # Mock agent with only process_message (sync path)
    mock_agent = MagicMock()
    mock_agent.process_message = MagicMock(return_value="agent response")
    # Ensure hasattr(agent, "process_message_async") returns False
    if hasattr(mock_agent, "process_message_async"):
        delattr(mock_agent, "process_message_async")

    mock_get_agent = AsyncMock(return_value=mock_agent)

    # Mock queue_request_handler methods - process one message then cancel
    queue_request_handler.receive_request = AsyncMock(
        side_effect=[mock_message_data, asyncio.CancelledError()]
    )
    queue_request_handler.store_response = AsyncMock()

    with patch(
        "agent_builder_sdk.request_handler.queue_handler.extract_text_from_strands_agent_response",
        return_value="extracted text",
    ):
        # Test with checkpoint provider that returns None
        await queue_request_handler.start_processing(mock_get_agent, mock_checkpoint_provider)

        # Verify workflow completed
        mock_checkpoint_provider.assert_called_once()  # Provider called
        mock_agent.process_message.assert_called_once()  # Sync message processed


async def _run_one_turn_for(
    handler: QueueRequestHandler, request: QueueRequest, process: Any
) -> None:
    handler.request_queue.dequeue.side_effect = [request, asyncio.CancelledError()]
    agent = create_autospec(AsyncBaseAgent, spec_set=True, instance=True)
    agent.process_message_async.side_effect = process
    await handler.start_processing(AsyncMock(return_value=agent))


def _user_handler(**kwargs: Any) -> QueueRequestHandler:
    return QueueRequestHandler(
        request_queue=create_autospec(RequestQueue, spec_set=True, instance=True),
        response_store=TestResponseStore(),
        **kwargs,
    )


def _chat_user_request() -> QueueRequest:
    return QueueRequest(context=dict(context_id="c", user_id="user-1", sender="ATX_CHAT"))


@pytest.mark.parametrize(["sender", "remaining"], [("ATX_CHAT", 50), (None, 3)])
async def test_a_user_turn_runs_with_the_reply_deadline_counted_from_its_arrival(
    agent_result: AgentResult, sender: Optional[str], remaining: float
) -> None:
    """The deadline is the request's arrival plus the delayed wait when a sender gets the late
    reply, else plus the synchronous wait, so time spent in the queue counts against it. The
    delayed wait alone holds when an extension handler acknowledges the request at once."""
    handler = _user_handler(timeout=28, delayed_timeout=300)
    request = QueueRequest(
        context=dict(context_id="c", user_id="user-1", sender=sender),
        created_at=datetime.now(timezone.utc) - timedelta(seconds=25 if sender is None else 250),
    )
    seen: dict[str, float] = {}

    async def process(_request: Any) -> AgentResult:
        seen["remaining"] = turn_deadline.get() - time.monotonic()
        return agent_result

    await _run_one_turn_for(handler, request, process)

    assert remaining - 2 < seen["remaining"] <= remaining
    assert turn_deadline.get() is None
    assert turn_error_note.get() is None


@pytest.mark.parametrize(
    "context", [dict(context_id="c", agent_instance_id="agent-7"), dict(context_id="hitl-task-1")]
)
async def test_turns_from_other_sources_run_without_a_deadline_or_a_note(
    agent_result: AgentResult, context: dict[str, Any]
) -> None:
    handler = _user_handler()
    seen: dict[str, Any] = {}

    async def process(_request: Any) -> AgentResult:
        seen["deadline"], seen["note"] = turn_deadline.get(), turn_error_note.get()
        return agent_result

    await _run_one_turn_for(handler, QueueRequest(context=context), process)

    assert seen == {"deadline": None, "note": None}


@pytest.mark.parametrize("wrapped", [False, True])
async def test_a_user_turn_that_ends_with_a_note_stores_the_note_as_its_reply(
    wrapped: bool,
) -> None:
    """A note left for the exception that ends the turn, raised as is or inside the
    EventLoopException Strands raises after a tool call, is stored with its chip as a completed
    reply; the raw exception text reaches nobody. The chip rides on the stored reply, not on the
    shared suggestion holder, so a reply nobody reads cannot put it on the next one. Chips a tool
    left pending in the failed turn are dropped: they belong to a step the model never showed."""
    clear_suggestions()
    handler = _user_handler()
    request = _chat_user_request()
    failure = RuntimeError('Read timeout on endpoint URL: "https://bedrock-runtime..."')

    async def process(_request: Any) -> AgentResult:
        add_suggestions(["Approve", "Reject"])
        note = turn_error_note.get()
        assert note is not None
        note.text, note.suggestions, note.exception = "Reply Continue.", ["Continue"], failure
        if wrapped:
            raise EventLoopException(failure) from failure
        raise failure

    await _run_one_turn_for(handler, request, process)

    response = await handler.response_store.get_response(request.request_id)
    assert response.status is RequestStatus.COMPLETED
    assert response.message == "Reply Continue."
    assert response.error_message is None
    assert get_and_consume_suggestions() is None
    request_message = A2AMessage(role="user", parts=[], messageId="m", kind="message")
    output = convert_queue_response_to_send_message_output(response, request_message)
    assert output.result is not None
    assert output.result.metadata[A2A_CHAT_SUGGESTIONS_EXT] == ["Continue"]
    assert A2A_CHAT_SUGGESTIONS_EXT in output.result.extensions
    handler.request_queue.update_request_status.assert_awaited_once_with(
        request.request_id, RequestStatus.COMPLETED
    )
    assert turn_error_note.get() is None


async def test_a_note_for_another_exception_does_not_mask_the_one_ending_the_turn() -> None:
    handler = _user_handler()
    request = _chat_user_request()

    async def process(_request: Any) -> AgentResult:
        note = turn_error_note.get()
        assert note is not None
        note.text, note.exception = "note", RuntimeError("inner")
        raise RuntimeError("outer")

    await _run_one_turn_for(handler, request, process)

    response = await handler.response_store.get_response(request.request_id)
    assert response.status is RequestStatus.FAILED
    assert response.error_message == "outer"


async def test_each_user_turn_gets_a_fresh_note() -> None:
    """A note left on one turn does not reach the next turn's error handling."""
    handler = _user_handler()
    first, second = _chat_user_request(), _chat_user_request()
    handler.request_queue.dequeue.side_effect = [first, second, asyncio.CancelledError()]
    agent = create_autospec(AsyncBaseAgent, spec_set=True, instance=True)
    failures = iter([RuntimeError("first"), RuntimeError("second")])

    async def process(_request: Any) -> AgentResult:
        failure = next(failures)
        note = turn_error_note.get()
        assert note is not None and note.text is None
        if str(failure) == "first":
            note.text, note.exception = "note", failure
        raise failure

    agent.process_message_async.side_effect = process
    await handler.start_processing(AsyncMock(return_value=agent))

    assert (await handler.response_store.get_response(first.request_id)).message == "note"
    assert (await handler.response_store.get_response(second.request_id)).error_message == "second"


@pytest.mark.parametrize("persist", [False, True, None])
@pytest.mark.parametrize(
    ["agent_class", "process_method"],
    [(BaseAgent, "process_message"), (AsyncBaseAgent, "process_message_async")],
)
async def test_turn_runs_with_conversation_persist_from_its_request(
    queue_request_handler: QueueRequestHandler,
    agent_result: AgentResult,
    persist: Optional[bool],
    agent_class: type,
    process_method: str,
) -> None:
    context: dict[str, Any] = {} if persist is None else {"persist": persist}
    queue_request_handler.request_queue.dequeue.side_effect = [
        QueueRequest(context=context),
        asyncio.CancelledError(),
    ]
    seen: list[bool] = []

    def record(request: ProcessMessageRequest) -> AgentResult:
        seen.append(conversation_persist.get())
        return agent_result

    mock_agent = create_autospec(agent_class, spec_set=True, instance=True)
    getattr(mock_agent, process_method).side_effect = record

    await queue_request_handler.start_processing(AsyncMock(return_value=mock_agent))

    assert seen == [persist is not False]
    assert conversation_persist.get() is True


async def test_conversation_persist_is_reset_when_the_turn_fails(
    queue_request_handler: QueueRequestHandler,
) -> None:
    queue_request_handler.request_queue.dequeue.side_effect = [
        QueueRequest(context={"persist": False}),
        asyncio.CancelledError(),
    ]
    mock_agent = create_autospec(AsyncBaseAgent, spec_set=True, instance=True)
    mock_agent.process_message_async.side_effect = RuntimeError("model unavailable")

    await queue_request_handler.start_processing(AsyncMock(return_value=mock_agent))

    mock_agent.process_message_async.assert_awaited_once()
    assert conversation_persist.get() is True


@pytest.mark.parametrize("persist", [False, True])
async def test_persist_reaches_the_turn_of_a_sync_base_orchestrator(
    queue_request_handler: QueueRequestHandler, agent_result: AgentResult, persist: bool
) -> None:
    queue_request_handler.request_queue.dequeue.side_effect = [
        QueueRequest(message="hi", context={"persist": persist}),
        asyncio.CancelledError(),
    ]
    seen: List[bool] = []

    async def invoke(*args: Any, **kwargs: Any) -> AgentResult:
        seen.append(conversation_persist.get())
        return agent_result

    orchestrator = BaseOrchestrator(system_prompt="s", model=MagicMock())
    with patch.object(orchestrator, "_invoke_with_source", side_effect=invoke):
        await queue_request_handler.start_processing(AsyncMock(return_value=orchestrator))

    assert seen == [persist]


async def test_only_stored_turns_count_as_started(
    queue_request_handler: QueueRequestHandler,
) -> None:
    queue_request_handler.request_queue.dequeue.side_effect = [
        QueueRequest(context={"persist": False}),
        QueueRequest(context={}),
        QueueRequest(context={"persist": True}),
    ]

    for _ in range(3):
        await queue_request_handler.receive_request()

    assert queue_request_handler.persisted_turns_started == 2


async def test_the_note_of_a_turn_after_an_unstored_turn_keeps_its_own_chip() -> None:
    """Chips of an earlier persist=False turn do not replace the Continue chip of the next turn."""
    handler = _user_handler()
    unstored, failing = QueueRequest(context={"persist": False}), _chat_user_request()
    handler.request_queue.dequeue.side_effect = [unstored, failing, asyncio.CancelledError()]
    agent = create_autospec(AsyncBaseAgent, spec_set=True, instance=True)
    failure = RuntimeError("model unavailable")

    async def process(_request: Any) -> AgentResult:
        note = turn_error_note.get()
        if note is None:
            add_suggestions(["Tell me more"])
            return AgentResult(
                stop_reason="end_turn",
                message={"role": "assistant", "content": [{"text": "Hello"}]},
                metrics=MagicMock(),
                state={},
            )
        note.text, note.suggestions, note.exception = "note", ["Continue"], failure
        raise failure

    agent.process_message_async.side_effect = process
    await handler.start_processing(AsyncMock(return_value=agent))

    first = await handler.response_store.get_response(unstored.request_id)
    second = await handler.response_store.get_response(failing.request_id)
    assert first.metadata[A2A_CHAT_SUGGESTIONS_EXT] == ["Tell me more"]
    assert second.message == "note"
    assert second.metadata[A2A_CHAT_SUGGESTIONS_EXT] == ["Continue"]
    assert second.extensions == [A2A_CHAT_SUGGESTIONS_EXT]


async def test_an_unstored_user_turn_runs_with_a_deadline_but_without_a_note(
    agent_result: AgentResult,
) -> None:
    """A "Continue" reply cannot resume a turn whose messages are not in the conversation history."""
    handler = _user_handler()
    request = QueueRequest(context=dict(context_id="c", user_id="user-1", persist=False))
    seen: dict[str, Any] = {}

    async def process(_request: Any) -> AgentResult:
        seen["deadline"], seen["note"] = turn_deadline.get(), turn_error_note.get()
        return agent_result

    await _run_one_turn_for(handler, request, process)

    assert seen["deadline"] is not None
    assert seen["note"] is None


async def test_one_worker_links_a_finished_turn_and_ends_a_failed_one_with_its_note(
    agent_result: AgentResult,
) -> None:
    """A finished user turn has a deadline and gets its artifact links; the next turn fails, and
    its note goes out as written, with the Continue chip."""
    handler = _user_handler()
    finished, failing = _chat_user_request(), _chat_user_request()
    handler.request_queue.dequeue.side_effect = [finished, failing, asyncio.CancelledError()]
    agent = _agent_with_a_delivered_artifact(agent_result)
    failure = RuntimeError("model failed")
    deadlines: List[Optional[float]] = []

    async def process(_request: Any) -> AgentResult:
        deadlines.append(turn_deadline.get())
        if len(deadlines) == 1:
            return agent_result
        note = turn_error_note.get()
        assert note is not None
        note.text, note.suggestions, note.exception = "note", ["Continue"], failure
        raise failure

    agent.process_message_async.side_effect = process
    await asyncio.create_task(
        handler.start_processing(AsyncMock(return_value=agent)), context=contextvars.Context()
    )

    first = await handler.response_store.get_response(finished.request_id)
    second = await handler.response_store.get_response(failing.request_id)
    assert first.message == f"test agent result\n\n{NEW_LINK}"
    assert second.message == "note"
    assert second.metadata[A2A_CHAT_SUGGESTIONS_EXT] == ["Continue"]
    assert None not in deadlines


@pytest.mark.parametrize("sync_agent", [False, True], ids=["async agent", "sync agent"])
async def test_the_chips_of_a_turn_go_with_its_own_reply(
    agent_result: AgentResult, sync_agent: bool
) -> None:
    """A reply to another message that is built while the turn runs takes none of its chips."""
    clear_suggestions()
    handler = _user_handler()
    request = _chat_user_request()
    other_message = A2AMessage(role="user", parts=[], messageId="other", kind="message")
    other_replies: List[Any] = []

    def process(_request: Any) -> AgentResult:
        add_suggestions(["Approve the plan"])
        # What the message handler does for another user's message whose wait has ended.
        contextvars.Context().run(
            lambda: other_replies.append(
                convert_queue_response_to_send_message_output(None, other_message).result
            )
        )
        return agent_result

    agent = create_autospec(
        BaseAgent if sync_agent else AsyncBaseAgent, spec_set=True, instance=True
    )
    (agent.process_message if sync_agent else agent.process_message_async).side_effect = process
    handler.request_queue.dequeue.side_effect = [request, asyncio.CancelledError()]
    await handler.start_processing(AsyncMock(return_value=agent))

    assert [reply.metadata for reply in other_replies] == [{}]
    response = await handler.response_store.get_response(request.request_id)
    assert response.metadata[A2A_CHAT_SUGGESTIONS_EXT] == ["Approve the plan"]
    own = convert_queue_response_to_send_message_output(response, other_message).result
    assert own.metadata[A2A_CHAT_SUGGESTIONS_EXT] == ["Approve the plan"]
    assert own.extensions.count(A2A_CHAT_SUGGESTIONS_EXT) == 1


async def test_the_chips_of_a_failed_turn_reach_no_reply(agent_result: AgentResult) -> None:
    clear_suggestions()
    handler = _user_handler()
    failing, following = _chat_user_request(), _chat_user_request()
    handler.request_queue.dequeue.side_effect = [failing, following, asyncio.CancelledError()]
    agent = create_autospec(AsyncBaseAgent, spec_set=True, instance=True)

    async def process(_request: Any) -> AgentResult:
        if agent.process_message_async.await_count == 1:
            add_suggestions(["Approve the plan"])
            raise RuntimeError("tool failed")
        return agent_result

    agent.process_message_async.side_effect = process
    await handler.start_processing(AsyncMock(return_value=agent))

    response = await handler.response_store.get_response(following.request_id)
    message = A2AMessage(role="user", parts=[], messageId="m", kind="message")
    assert convert_queue_response_to_send_message_output(response, message).result.metadata == {}


def test_the_chips_stored_with_a_reply_win_over_pending_ones() -> None:
    """Chips that were added outside a turn wait for a reply that has none of its own."""
    clear_suggestions()
    add_suggestions(["pending"])
    response = QueueResponse(
        request_id="r",
        message="done",
        metadata={A2A_CHAT_SUGGESTIONS_EXT: ["own"]},
        extensions=[A2A_CHAT_SUGGESTIONS_EXT],
    )
    message = A2AMessage(role="user", parts=[], messageId="m", kind="message")

    reply = convert_queue_response_to_send_message_output(response, message).result

    assert reply.metadata[A2A_CHAT_SUGGESTIONS_EXT] == ["own"]
    assert reply.extensions == [A2A_CHAT_SUGGESTIONS_EXT]
    assert get_and_consume_suggestions() == ["pending"]
