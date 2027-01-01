# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A message that is delivered again runs one turn, and every delivery gets that turn's answer."""

import asyncio
import copy
import logging
from typing import Any, Optional
from unittest.mock import patch

import pytest

from agent_builder_sdk.custom_types.common_types import A2AMessage, InvocationRequest
from agent_builder_sdk.custom_types.extension_types import ExtensionResponse
from agent_builder_sdk.extensions.base_extension_handler import BaseExtensionHandler
from agent_builder_sdk.message_queue import QueueResponse
from agent_builder_sdk.message_queue.interface import RequestStatus
from agent_builder_sdk.messages import message_handler
from agent_builder_sdk.messages.message_handler import MessageHandler
from agent_builder_sdk.utils import A2A_SOURCE_INFORMATION_EXT

ACK_EXT = "https://example.com/ext/ack"


class _Acknowledge(BaseExtensionHandler):
    """Answers each delivery at once; the turn's answer follows as a delayed reply."""

    def should_process(self, **_: Any) -> bool:
        return True

    def process_request(self, **_: Any) -> ExtensionResponse:
        return ExtensionResponse(message="On it")


@pytest.fixture(autouse=True)
def agent_environment(monkeypatch):
    with patch("agent_builder_sdk.env_var.retrieve_auth_token"):
        for name in ("JOB_ID", "WORKSPACE_ID", "AGENT_INSTANCE_ID"):
            monkeypatch.setenv(name, name.lower())
        yield


@pytest.fixture
def handler(mock_queue_service) -> MessageHandler:
    """Each submit gets its own request id, and the answer of a request names it."""

    async def submit(**_: Any) -> str:
        return f"request-{mock_queue_service.submit_request.call_count}"

    async def answer(request_id: str, **_: Any) -> QueueResponse:
        return QueueResponse(request_id=request_id, message=f"answer of {request_id}")

    mock_queue_service.submit_request.side_effect = submit
    mock_queue_service.wait_for_response.side_effect = answer
    return MessageHandler(mock_queue_service)


@pytest.fixture
def sent_later():
    """The client that delayed replies are sent with."""
    with patch.object(message_handler, "get_agentic_api_client") as client:
        yield client.return_value.send_message


async def _deliver(handler: MessageHandler, message: A2AMessage) -> Optional[str]:
    # A delivery is parsed from its own request body, and the handler edits the parsed message.
    output = await handler.send_message(InvocationRequest(copy.deepcopy(message)))
    return output.result.parts[0]["text"] if output.result else output.error.message


async def test_a_redelivered_message_gets_the_answer_of_the_first_delivery(
    handler, a2a_message, caplog
):
    with caplog.at_level(logging.INFO):
        answers = [await _deliver(handler, a2a_message) for _ in range(3)]

    assert answers == ["answer of request-1"] * 3
    handler.queue.submit_request.assert_awaited_once()
    lines = [r for r in caplog.records if "delivered again" in r.getMessage()]
    assert [r.levelno for r in lines] == [logging.INFO] * 2
    assert all("msg-123" in r.getMessage() for r in lines)


async def test_a_copy_that_arrives_during_the_first_submit_waits_for_it(handler, a2a_message):
    release = asyncio.Event()

    async def slow_submit(**_: Any) -> str:
        await release.wait()
        return "request-1"

    handler.queue.submit_request.side_effect = slow_submit
    deliveries = [asyncio.create_task(_deliver(handler, a2a_message)) for _ in range(2)]
    await asyncio.sleep(0.01)
    release.set()

    assert await asyncio.gather(*deliveries) == ["answer of request-1"] * 2
    handler.queue.submit_request.assert_awaited_once()


async def test_a_copy_still_gets_the_answer_when_the_first_delivery_is_cancelled(
    handler, a2a_message
):
    """A caller that gave up and sends again must not take the queued request with it."""
    release = asyncio.Event()

    async def slow_submit(**_: Any) -> str:
        await release.wait()
        return "request-1"

    handler.queue.submit_request.side_effect = slow_submit
    first = asyncio.create_task(_deliver(handler, a2a_message))
    await asyncio.sleep(0.01)
    second = asyncio.create_task(_deliver(handler, a2a_message))
    await asyncio.sleep(0.01)
    first.cancel()
    await asyncio.sleep(0.01)
    release.set()

    assert await second == "answer of request-1"
    assert first.cancelled()
    handler.queue.submit_request.assert_awaited_once()


@pytest.mark.parametrize(
    "change",
    [
        {"parts": [{"kind": "text", "text": "Another message"}]},
        {"contextId": "ctx-other"},
        {"taskId": "task-other"},
        {
            "metadata": {
                A2A_SOURCE_INFORMATION_EXT: {
                    "senderAgentInstanceId": "ATX_CHAT",
                    "onBehalfOfUser": "another-user",
                }
            }
        },
    ],
    ids=["text", "context", "task", "user"],
)
async def test_the_same_message_id_with_other_content_is_new_work(
    handler, a2a_message, caplog, change
):
    other = copy.deepcopy(a2a_message)
    for name, value in change.items():
        setattr(other, name, value)

    answers = [await _deliver(handler, m) for m in (a2a_message, other)]

    assert answers == ["answer of request-1", "answer of request-2"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "msg-123" in warnings[0]


async def test_the_same_message_id_from_another_sender_is_new_work(handler, a2a_message, caplog):
    other = copy.deepcopy(a2a_message)
    other.metadata = {A2A_SOURCE_INFORMATION_EXT: {"senderAgentInstanceId": "agent-2"}}

    answers = [await _deliver(handler, m) for m in (a2a_message, other)]

    assert answers == ["answer of request-1", "answer of request-2"]
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


async def test_messages_without_an_id_are_all_new_work(handler, a2a_message):
    a2a_message.messageId = ""

    answers = [await _deliver(handler, a2a_message) for _ in range(2)]

    assert answers == ["answer of request-1", "answer of request-2"]


async def test_a_failed_submit_is_forgotten(handler, a2a_message):
    handler.queue.submit_request.side_effect = [RuntimeError("disk full"), "request-2"]

    answers = [await _deliver(handler, a2a_message) for _ in range(2)]

    assert answers == ["Failed to process message: disk full", "answer of request-2"]


async def test_a_failed_submit_does_not_forget_the_message_that_took_its_place(
    handler, a2a_message
):
    release = asyncio.Event()

    async def fail_late(**_: Any) -> str:
        await release.wait()
        raise RuntimeError("disk full")

    submit = handler.queue.submit_request.side_effect
    other = copy.deepcopy(a2a_message)
    other.parts = [{"kind": "text", "text": "Another message"}]
    handler.queue.submit_request.side_effect = fail_late
    first = asyncio.create_task(_deliver(handler, a2a_message))
    await asyncio.sleep(0.01)
    handler.queue.submit_request.side_effect = submit
    answers = [await _deliver(handler, other)]
    release.set()
    await first
    answers.append(await _deliver(handler, other))

    assert answers == ["answer of request-2"] * 2


@pytest.mark.parametrize("late", [False, True], ids=["in time", "after the timeout"])
@pytest.mark.parametrize(
    "failure",
    [{"error_message": "model is busy"}, {"status": RequestStatus.TIMEOUT, "message": "too long"}],
    ids=["error", "timeout status"],
)
async def test_a_message_whose_turn_failed_can_be_sent_again(
    handler, a2a_message, sent_later, failure, late
):
    """Copies that wait for the turn share its failure; a later delivery runs a new turn."""

    async def answer(request_id: str, poll_interval: float, **_: Any) -> Optional[QueueResponse]:
        if request_id != "request-1":
            return QueueResponse(request_id=request_id, message=f"answer of {request_id}")
        await asyncio.sleep(0.01)
        return None if late and poll_interval < 1 else QueueResponse(request_id, **failure)

    handler.queue.wait_for_response.side_effect = answer
    await asyncio.gather(*(_deliver(handler, a2a_message) for _ in range(2)))
    handler.queue.submit_request.assert_awaited_once()
    await asyncio.sleep(0.03)

    assert await _deliver(handler, a2a_message) == "answer of request-2"


@pytest.mark.parametrize("acknowledged", [False, True], ids=["after the timeout", "after an ack"])
async def test_the_delayed_reply_is_sent_once(handler, a2a_message, sent_later, acknowledged):
    """Also when a copy arrives after the delayed reply went out."""
    ready = asyncio.Event()

    async def answer(request_id: str, poll_interval: float, **_: Any) -> Optional[QueueResponse]:
        if poll_interval < 1:  # the wait inside the send window
            return None
        await ready.wait()
        return QueueResponse(request_id=request_id, message="late answer")

    handler.queue.wait_for_response.side_effect = answer
    if acknowledged:
        handler.extension_handlers = [_Acknowledge(uri=ACK_EXT)]
        a2a_message.extensions.append(ACK_EXT)

    first, second = [await _deliver(handler, a2a_message) for _ in range(2)]
    ready.set()
    await asyncio.sleep(0.01)
    third = await _deliver(handler, a2a_message)
    await asyncio.sleep(0.01)

    assert first == second == third
    sent_later.assert_called_once()
    assert sent_later.call_args.kwargs["params"]["message"]["parts"][0]["text"] == "late answer"


@pytest.mark.parametrize("problem", ["the send fails", "no answer in time"])
async def test_a_copy_starts_the_delayed_reply_that_did_not_reach_the_sender(
    handler, a2a_message, sent_later, problem
):
    late_answers = [QueueResponse(request_id="request-1", message="late answer")] * 2
    if problem == "the send fails":
        sent_later.side_effect = [RuntimeError("throttled"), None, None]
    else:
        late_answers[0] = None

    async def answer(poll_interval: float, **_: Any) -> Optional[QueueResponse]:
        return None if poll_interval < 1 else late_answers.pop(0)

    handler.queue.wait_for_response.side_effect = answer
    for _ in range(3):
        await _deliver(handler, a2a_message)
        await asyncio.sleep(0.01)

    handler.queue.submit_request.assert_awaited_once()
    assert sent_later.call_count == 2
    last = sent_later.call_args.kwargs["params"]["message"]
    assert last["parts"][0]["text"] == "late answer"


async def test_only_recent_messages_are_remembered(handler, a2a_message, monkeypatch):
    monkeypatch.setattr(message_handler, "_REMEMBERED_MESSAGES", 2)
    messages = [copy.deepcopy(a2a_message) for _ in range(3)]
    for number, message in enumerate(messages):
        message.messageId = f"msg-{number}"
        await _deliver(handler, message)

    assert await _deliver(handler, messages[2]) == "answer of request-3"
    assert await _deliver(handler, messages[0]) == "answer of request-4"


async def test_a_message_id_that_came_with_other_content_is_recent_again(
    handler, a2a_message, monkeypatch
):
    monkeypatch.setattr(message_handler, "_REMEMBERED_MESSAGES", 2)
    first, second, third = [copy.deepcopy(a2a_message) for _ in range(3)]
    second.messageId, third.messageId = "msg-2", "msg-3"
    changed = copy.deepcopy(first)
    changed.parts = [{"kind": "text", "text": "Another message"}]
    for message in (first, second, changed, third):
        await _deliver(handler, message)

    assert await _deliver(handler, changed) == "answer of request-3"
