# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Dispatch of plan steps: the record, the write-up turn, and every order of events."""

import asyncio
import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

from agent_builder_sdk.custom_types.common_types import A2AMessage, InvocationRequest
from agent_builder_sdk.custom_types.notification_types import NotificationType
from agent_builder_sdk.custom_types.task_types import TaskState
from agent_builder_sdk.message_queue import QueueRequest, QueueService, RequestStatus
from agent_builder_sdk.messages.message_handler import MessageHandler
from agent_builder_sdk.notification.notification_handler import NotificationHandler
from agent_builder_sdk.orchestrator_strands.base_orchestrator import (
    a2a_context_id_var,
    a2a_user_id_var,
)
from agent_builder_sdk.subagent_dispatch import SubagentDispatcher
from agent_builder_sdk.subagent_dispatch import dispatcher as dispatcher_module

from .conftest import FakePlatform, error

STEP = "0001-3f2a8c1e-0000-4000-8000-000000000001"


class Agent:
    """What one process of the orchestrator holds: the queue, the dispatcher, the notifications."""

    def __init__(self, storage: Path) -> None:
        self.storage = storage
        self.queue = QueueService(storage_path=str(storage / "queue"))
        self.dispatcher = SubagentDispatcher(storage_dir=str(storage / "agent"))
        self._notifications = NotificationHandler(self.queue)
        self._notifications.register_processor(
            NotificationType.AGENT_STATUS_CHANGE, self.dispatcher
        )

    def restarted(self) -> "Agent":
        return Agent(self.storage)

    async def dispatch(self, step_id: str = STEP, **kwargs: Any) -> str:
        arguments = {"agent_id": "schema-agent", "brief": "Convert the schema.", **kwargs}
        return await self.dispatcher.dispatch_subagent(plan_step_id=step_id, **arguments)

    async def event(self, instance_id: str, status: str, old: str = "RUNNING") -> Dict[str, str]:
        detail = {"agentInstanceId": instance_id, "oldStatus": old, "newStatus": status}
        return await self._notifications.handle_notification(
            {"type": "AgentStatusChangeNotification", "detail": json.dumps(detail)}
        )

    async def start_next_turn(self) -> Optional[QueueRequest]:
        return await self.queue.request_queue.dequeue()

    async def turns(self) -> List[QueueRequest]:
        """Start every waiting turn, and return them."""
        started = []
        while turn := await self.start_next_turn():
            started.append(turn)
        return started

    async def state(self, step_id: str = STEP) -> Optional[TaskState]:
        task = await self.dispatcher._store.get_task(step_id)
        return task.status.state if task else None


@pytest.fixture
def agent(platform: FakePlatform, tmp_path: Path) -> Agent:
    return Agent(tmp_path)


def _instance(platform: FakePlatform, number: int = 1) -> str:
    return list(platform.instances)[number - 1]


def _sent_text(platform: FakePlatform, number: int = -1) -> str:
    return platform.named("SendMessage")[number]["params"]["message"]["parts"][0]["text"]


# --- dispatch ---


async def test_the_subagent_gets_the_brief_when_it_is_ready(
    agent: Agent, platform: FakePlatform
) -> None:
    platform.start_status = "INVOKING"

    def start_slowly(request: Dict[str, Any]) -> None:
        reads = len(platform.named("GetAgentInstance"))
        assert not platform.named("SendMessage")
        platform.end(request["agentInstanceId"], "INVOKED" if reads < 3 else "RUNNING")

    platform.on["GetAgentInstance"] = start_slowly

    result = await agent.dispatch()

    instance_id = _instance(platform)
    assert instance_id in result and STEP in result
    assert [call["agentId"] for call in platform.named("InvokeAgent")] == ["schema-agent"]
    [sent] = platform.named("SendMessage")
    assert sent["agentInstanceId"] == instance_id
    text = _sent_text(platform)
    assert text.startswith("Convert the schema.\n")
    assert STEP in text and instance_id in text and "update_agent_instance" in text
    assert await agent.state() is TaskState.WORKING


async def test_an_idle_subagent_is_ready(agent: Agent, platform: FakePlatform) -> None:
    platform.start_status = "IDLE"

    assert "has the brief" in await agent.dispatch()


async def test_the_brief_names_no_sender_and_no_task(agent: Agent, platform: FakePlatform) -> None:
    """An SDK agent sends a late reply to the sender, which would be one more turn here. And it
    looks for the task in its own store, which does not have it."""
    await agent.dispatch()

    message = platform.named("SendMessage")[0]["params"]["message"]
    assert message["metadata"] is None and message["extensions"] is None
    assert message["taskId"] is None


async def test_a_reply_of_the_subagent_reaches_the_model(
    agent: Agent, platform: FakePlatform
) -> None:
    platform.on["SendMessage"] = lambda _: {
        "result": {"parts": [{"kind": "text", "text": "Which region?"}]}
    }

    assert (await agent.dispatch()).endswith(" Its reply: Which region?")


async def test_a_step_has_one_running_subagent(agent: Agent, platform: FakePlatform) -> None:
    await agent.dispatch()

    with pytest.raises(ValueError, match="has a running subagent"):
        await agent.dispatch()
    await agent.dispatch("step-2")

    assert len(platform.named("InvokeAgent")) == 2


async def test_two_dispatches_of_a_step_at_the_same_time_start_one_subagent(
    agent: Agent, platform: FakePlatform
) -> None:
    results = await asyncio.gather(agent.dispatch(), agent.dispatch(), return_exceptions=True)

    assert {type(result) for result in results} == {str, ValueError}
    assert len(platform.named("InvokeAgent")) == 1


def test_two_dispatches_from_two_event_loops_start_one_subagent(
    platform: FakePlatform, tmp_path: Path
) -> None:
    """A sync orchestrator runs each of its tools on an event loop of its own."""
    agent = Agent(tmp_path)
    together = threading.Barrier(2)

    def call(_: int) -> Any:
        together.wait()
        return asyncio.run(asyncio.wait_for(agent.dispatch(), 10))

    with ThreadPoolExecutor(2) as threads:
        calls = [threads.submit(call, number) for number in range(2)]

    assert [type(call.exception()) for call in calls].count(ValueError) == 1
    assert len(platform.named("InvokeAgent")) == 1


async def test_artifacts_are_checked_before_anything_starts(
    agent: Agent, platform: FakePlatform
) -> None:
    platform.artifacts = {"good": {"privateBucket": True}, "empty": {"privateBucket": False}}

    with pytest.raises(ValueError) as refused:
        await agent.dispatch(artifact_ids=["good", "empty", "unknown"])

    lines = str(refused.value).splitlines()[1:]
    assert [line.split(":")[0] for line in lines] == ["empty", "unknown"]
    assert not platform.named("InvokeAgent")
    assert await agent.state() is None

    await agent.dispatch(artifact_ids=["good"])
    assert "Input artifacts: good" in _sent_text(platform)


@pytest.mark.parametrize("step_id", ["", "../../etc/passwd", "a" * 42, "Convert schema"])
async def test_a_text_that_is_no_step_id_is_refused(
    agent: Agent, platform: FakePlatform, step_id: str
) -> None:
    with pytest.raises(ValueError, match="not a plan step ID"):
        await agent.dispatch(step_id)
    for call in (
        agent.dispatcher.steer_subagent(plan_step_id=step_id, message="x"),
        agent.dispatcher.stop_subagent(plan_step_id=step_id),
    ):
        with pytest.raises(ValueError, match="No subagent was dispatched"):
            await call
    assert not platform.calls


async def test_a_dispatcher_that_gets_no_events_refuses_to_dispatch(
    platform: FakePlatform, tmp_path: Path
) -> None:
    dispatcher = SubagentDispatcher(storage_dir=str(tmp_path))

    with pytest.raises(RuntimeError, match="notification_processors"):
        await dispatcher.dispatch_subagent(plan_step_id=STEP, agent_id="a", brief="b")

    assert not platform.calls


async def test_dispatch_works_after_a_restore_removed_the_folder(
    agent: Agent, platform: FakePlatform
) -> None:
    shutil.rmtree(agent.storage / "agent")

    await agent.dispatcher.resume()
    await agent.dispatch()

    assert await agent.state() is TaskState.WORKING


# --- a dispatch that fails ---


async def test_a_failed_invoke_frees_the_step(agent: Agent, platform: FakePlatform) -> None:
    platform.on["InvokeAgent"] = lambda _: error("ResourceNotFoundException")

    with pytest.raises(ClientError, match="ResourceNotFoundException"):
        await agent.dispatch()

    assert not platform.named("StopAgent")
    assert await agent.state() is TaskState.CANCELED
    platform.on.clear()
    await agent.dispatch()
    assert await agent.turns() == []


@pytest.mark.parametrize("reason", ["refused", "no connection"])
async def test_a_subagent_that_cannot_get_the_brief_is_stopped(
    agent: Agent, platform: FakePlatform, reason: str
) -> None:
    def fail(_: Dict[str, Any]) -> Dict[str, Any]:
        if reason == "refused":
            return error("AccessDeniedException")
        raise EndpointConnectionError(endpoint_url="https://example.invalid")

    platform.on["SendMessage"] = fail

    with pytest.raises((ClientError, EndpointConnectionError)):
        await agent.dispatch()

    assert [call["agentInstanceId"] for call in platform.named("StopAgent")] == [
        _instance(platform)
    ]
    assert await agent.state() is TaskState.CANCELED
    await agent.event(_instance(platform), "STOPPED")
    assert await agent.turns() == []


@pytest.mark.parametrize("reason", ["server error", "read timeout"])
async def test_a_failed_send_that_may_have_arrived_keeps_the_step(
    agent: Agent, platform: FakePlatform, reason: str
) -> None:
    """The service answers so when the subagent works longer than one request may take."""

    def fail(_: Dict[str, Any]) -> Dict[str, Any]:
        if reason == "read timeout":
            raise ReadTimeoutError(endpoint_url="https://example.invalid")
        answer = error("DependencyInternalServerException")
        return {**answer, "ResponseMetadata": {"HTTPStatusCode": 500}}

    platform.on["SendMessage"] = fail

    dispatched = await agent.dispatch()
    steered = await agent.dispatcher.steer_subagent(plan_step_id=STEP, message="More.")

    for result in (dispatched, steered):
        assert "can still be at work" in result and "call stop_subagent" in result
    assert not platform.named("StopAgent")
    assert await agent.state() is TaskState.WORKING


@pytest.mark.parametrize("queued", [True, False])
async def test_a_first_turn_longer_than_the_reply_may_take_keeps_the_step(
    agent: Agent, platform: FakePlatform, tmp_path: Path, queued: bool
) -> None:
    """Through the message handler of an SDK subagent, with its queue and without one."""
    handler = MessageHandler(
        queue=QueueService(storage_path=str(tmp_path / "subagent")) if queued else None,
        agent=None if queued else Mock(process_message_async=lambda _: asyncio.sleep(60)),
        timeout=1,
    )
    loop = asyncio.get_running_loop()

    def through_the_handler(request: Dict[str, Any]) -> Dict[str, Any]:
        message = A2AMessage(**request["params"]["message"])
        reply = handler.send_message(InvocationRequest(message=message))
        output = asyncio.run_coroutine_threadsafe(reply, loop).result(timeout=10)
        return {key: value for key, value in asdict(output).items() if value is not None}

    platform.on["SendMessage"] = through_the_handler

    result = await agent.dispatch()

    assert "has the brief" in result
    assert ("but the subagent can still be at work" in result) is not queued
    assert not platform.named("StopAgent")
    assert await agent.state() is TaskState.WORKING
    await agent.event(_instance(platform), "COMPLETED")
    assert len(await agent.turns()) == 1


async def test_a_subagent_that_cannot_be_stopped_keeps_the_step(
    agent: Agent, platform: FakePlatform
) -> None:
    """A free step would get a second subagent beside the one that still runs."""
    platform.on["SendMessage"] = lambda _: error("AccessDeniedException")
    platform.on["StopAgent"] = lambda _: error("AccessDeniedException")

    with pytest.raises(RuntimeError, match="could not be stopped.*Call stop_subagent"):
        await agent.dispatch()

    assert await agent.state() is TaskState.WORKING
    del platform.on["StopAgent"]
    assert "Stopped." in await agent.dispatcher.stop_subagent(plan_step_id=STEP)


async def test_an_end_that_only_the_failed_stop_shows_is_written_up(
    agent: Agent, platform: FakePlatform
) -> None:
    platform.on["SendMessage"] = lambda _: error("AccessDeniedException")

    def too_late(_: Dict[str, Any]) -> Dict[str, Any]:
        platform.end(_instance(platform), "FAILED", report="no credentials")
        return error("AccessDeniedException")

    platform.on["StopAgent"] = too_late

    with pytest.raises(ClientError):
        await agent.dispatch()

    [turn] = await agent.turns()
    assert "no credentials" in turn.message


async def test_a_subagent_that_does_not_start_is_stopped(
    agent: Agent, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.start_status = "INVOKED"
    monkeypatch.setattr(dispatcher_module, "READY_TIMEOUT_SECONDS", 0.05)

    with pytest.raises(TimeoutError, match="status INVOKED"):
        await agent.dispatch()

    assert len(platform.named("StopAgent")) == 1
    assert await agent.state() is TaskState.CANCELED


async def test_a_failed_status_read_is_tried_again(agent: Agent, platform: FakePlatform) -> None:
    platform.on["GetAgentInstance"] = lambda _: (
        error("AccessDeniedException") if len(platform.named("GetAgentInstance")) == 1 else None
    )

    await agent.dispatch()

    assert await agent.state() is TaskState.WORKING


@pytest.mark.parametrize("cancelled_in", ["InvokeAgent", "GetAgentInstance", "SendMessage"])
async def test_a_cancelled_turn_leaves_no_subagent_and_no_taken_step(
    agent: Agent, platform: FakePlatform, cancelled_in: str
) -> None:
    loop = asyncio.get_running_loop()
    dispatch = asyncio.create_task(agent.dispatch())

    def cancel(_: Dict[str, Any]) -> None:
        loop.call_soon_threadsafe(dispatch.cancel)

    platform.on[cancelled_in] = cancel

    with pytest.raises(asyncio.CancelledError):
        await dispatch

    assert len(platform.named("StopAgent")) == 1
    assert await agent.state() is TaskState.CANCELED


async def test_a_turn_cancelled_while_a_failed_dispatch_is_given_up_leaves_no_subagent(
    agent: Agent, platform: FakePlatform
) -> None:
    loop = asyncio.get_running_loop()
    dispatch = asyncio.create_task(agent.dispatch())

    def fail(_: Dict[str, Any]) -> Dict[str, Any]:
        platform.on["GetAgentInstance"] = cancel
        return error("AccessDeniedException")

    def cancel(_: Dict[str, Any]) -> None:
        loop.call_soon_threadsafe(dispatch.cancel)
        time.sleep(0.1)

    platform.on["SendMessage"] = fail

    with pytest.raises(asyncio.CancelledError):
        await dispatch
    while await agent.state() is not TaskState.CANCELED:
        await asyncio.sleep(0.01)

    assert len(platform.named("StopAgent")) == 1


# --- the end ---


@pytest.mark.parametrize("status", ["COMPLETED", "FAILED"])
async def test_the_end_runs_one_turn_in_the_conversation_that_dispatched(
    agent: Agent, platform: FakePlatform, status: str
) -> None:
    a2a_user_id_var.set("user-1")
    a2a_context_id_var.set("chat-1")
    await agent.dispatch()
    platform.end(_instance(platform), status, report="42 tables {converted}")

    await agent.event(_instance(platform), status)

    [turn] = await agent.turns()
    assert turn.context["user_id"] == "user-1"
    assert turn.context["context_id"] == "chat-1"
    assert turn.context["agent_instance_id"] is None
    assert turn.context["reply_expected"] is False
    for part in (STEP, "schema-agent", status, "Convert the schema.", "42 tables {converted}"):
        assert part in turn.message
    assert "update_job_plan_step" in turn.message


async def test_a_dispatch_outside_a_user_turn_is_written_up_without_a_user(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()

    await agent.event(_instance(platform), "COMPLETED")

    [turn] = await agent.turns()
    assert turn.context["user_id"] is None and turn.context["context_id"] is None
    assert "(The subagent gave none.)" in turn.message


async def test_an_idle_subagent_that_completes_is_written_up(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()

    await agent.event(_instance(platform), "IDLE")
    assert await agent.state() is TaskState.WORKING
    await agent.event(_instance(platform), "COMPLETED", old="IDLE")

    assert len(await agent.turns()) == 1


async def test_a_stopped_subagent_gets_no_turn(agent: Agent, platform: FakePlatform) -> None:
    """The end of the job stops the subagents: no model turn may start then."""
    await agent.dispatch()

    await agent.event(_instance(platform), "STOPPED", old="STOPPING")

    assert await agent.turns() == []
    assert await agent.state() is TaskState.CANCELED


async def test_events_of_other_agents_and_other_statuses_start_no_turn(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()

    other = await agent.event("00000000-0000-4000-8000-0000000000ff", "COMPLETED")
    invoked = await agent.event(_instance(platform), "INVOKED", old="INVOKING")
    await agent.event(_instance(platform), "RUNNING", old="INVOKED")

    assert other == {"message": "Not a dispatched subagent"}
    assert invoked == {"message": "No processing needed"}
    assert await agent.turns() == []


async def test_a_report_that_cannot_be_read_does_not_cost_the_turn(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    platform.on["GetAgentInstance"] = lambda _: error("AccessDeniedException")

    await agent.event(_instance(platform), "COMPLETED")

    [turn] = await agent.turns()
    assert "could not be read" in turn.message


async def test_a_long_report_is_cut(
    agent: Agent, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dispatcher_module, "MAX_REPORT_CHARS", 5)
    await agent.dispatch()
    platform.end(_instance(platform), "COMPLETED", report="12345678")

    await agent.event(_instance(platform), "COMPLETED")

    [turn] = await agent.turns()
    assert "\n12345\n(Cut." in turn.message and "678" not in turn.message


async def test_each_loss_of_contact_is_told_once_and_ends_nothing(
    agent: Agent, platform: FakePlatform
) -> None:
    """The platform can bring an UNRESPONSIVE subagent back, so only its end closes the step."""
    await agent.dispatch()
    instance_id = _instance(platform)

    first = await agent.event(instance_id, "UNRESPONSIVE")
    assert await agent.event(instance_id, "UNRESPONSIVE") == first
    [turn] = await agent.turns()
    assert "lost contact" in turn.message and instance_id in turn.message
    await agent.event(instance_id, "RUNNING", old="UNRESPONSIVE")
    assert await agent.turns() == []
    await agent.event(instance_id, "UNRESPONSIVE")
    [second] = await agent.turns()

    assert second.message == turn.message and second.request_id != turn.request_id
    assert await agent.state() is TaskState.WORKING
    await agent.event(instance_id, "COMPLETED")
    [turn] = await agent.turns()
    assert turn.request_id.startswith("write-up-")


async def test_contact_lost_before_the_brief_is_left_to_the_dispatch(
    agent: Agent, platform: FakePlatform
) -> None:
    platform.start_status = "INVOKED"
    dispatch = asyncio.create_task(agent.dispatch())
    while not platform.named("GetAgentInstance"):
        await asyncio.sleep(0.01)

    await agent.event(_instance(platform), "UNRESPONSIVE")

    assert await agent.state() is TaskState.SUBMITTED
    assert await agent.turns() == []
    platform.end(_instance(platform), "RUNNING")
    assert "has the brief" in await dispatch


async def test_a_waiting_turn_about_lost_contact_is_taken_back_when_contact_is_back(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    await agent.event(_instance(platform), "UNRESPONSIVE")

    await agent.event(_instance(platform), "RUNNING", old="UNRESPONSIVE")

    assert await agent.turns() == []
    await agent.event(_instance(platform), "UNRESPONSIVE")
    assert len(await agent.turns()) == 1


@pytest.mark.parametrize(["end", "turns"], [("COMPLETED", 1), ("STOPPED", 0)])
async def test_an_end_takes_back_a_waiting_turn_about_lost_contact(
    agent: Agent, platform: FakePlatform, end: str, turns: int
) -> None:
    await agent.dispatch()
    await agent.event(_instance(platform), "UNRESPONSIVE")

    await agent.event(_instance(platform), end)

    started = await agent.turns()
    assert [turn.request_id.startswith("write-up-") for turn in started] == [True] * turns


# --- two ends, and an end that comes early ---


@pytest.mark.parametrize("second", ["COMPLETED", "FAILED", "STOPPED", "UNRESPONSIVE"])
async def test_a_second_end_event_changes_nothing(
    agent: Agent, platform: FakePlatform, second: str
) -> None:
    await agent.dispatch()
    await agent.event(_instance(platform), "COMPLETED")
    reads = len(platform.named("GetAgentInstance"))

    await agent.event(_instance(platform), second)

    assert len(platform.named("GetAgentInstance")) == reads
    assert len(await agent.turns()) == 1
    assert await agent.state() is TaskState.COMPLETED


async def test_two_end_events_at_the_same_time_run_one_turn(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()

    answers = await asyncio.gather(
        *(agent.event(_instance(platform), "COMPLETED") for _ in range(5))
    )

    assert len(await agent.turns()) == 1
    assert [answer["message"] for answer in answers].count("Already processed") == 4


@pytest.mark.parametrize("ends_in", ["InvokeAgent", "GetAgentInstance", "SendMessage"])
@pytest.mark.parametrize("send_fails", [False, True])
async def test_an_end_event_before_the_dispatch_call_returns_runs_one_turn(
    agent: Agent, platform: FakePlatform, ends_in: str, send_fails: bool
) -> None:
    """Before the record knows the instance, the event finds no dispatch; the status does."""
    loop = asyncio.get_running_loop()

    def end_first(_: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        del platform.on[ends_in]
        answer = platform.answer("InvokeAgent", {}) if ends_in == "InvokeAgent" else None
        platform.end(_instance(platform), "COMPLETED", report="done")
        event = agent.event(_instance(platform), "COMPLETED")
        asyncio.run_coroutine_threadsafe(event, loop).result(timeout=10)
        if ends_in == "SendMessage" and send_fails:
            return error("TerminalResourceException")
        return answer

    platform.on[ends_in] = end_first

    result = await agent.dispatch()

    assert "ended with status COMPLETED" in result and "done" in result
    assert "You get a turn" in result
    [turn] = await agent.turns()
    assert "done" in turn.message
    assert not platform.named("StopAgent")
    assert await agent.state() is TaskState.COMPLETED


async def test_an_end_that_only_the_failed_send_shows_runs_one_turn(
    agent: Agent, platform: FakePlatform
) -> None:
    """The subagent ended while it had the brief, and its end event comes after the send error."""

    def refuse(_: Dict[str, Any]) -> Dict[str, Any]:
        platform.end(_instance(platform), "COMPLETED", report="done")
        return error("TerminalResourceException")

    platform.on["SendMessage"] = refuse

    await agent.dispatch()
    await agent.event(_instance(platform), "COMPLETED")

    assert len(await agent.turns()) == 1
    assert not platform.named("StopAgent")


# --- restart ---


async def test_an_end_while_the_agent_was_away_is_written_up(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    await agent.dispatch("step-2")
    platform.end(_instance(platform), "COMPLETED", report="done")

    restarted = agent.restarted()
    await restarted.dispatcher.resume()
    await restarted.event(_instance(platform), "COMPLETED")

    [turn] = await restarted.turns()
    assert STEP in turn.message and "done" in turn.message
    assert await restarted.state("step-2") is TaskState.WORKING


async def test_a_restart_between_the_end_event_and_its_turn_keeps_the_turn(
    agent: Agent, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    await agent.dispatch()

    async def crash(**_: Any) -> str:
        raise RuntimeError("the process ends here")

    monkeypatch.setattr(agent.queue, "submit_request", crash)
    await agent.event(_instance(platform), "COMPLETED")
    assert await agent.turns() == []

    restarted = agent.restarted()
    await restarted.dispatcher.resume()
    await restarted.dispatcher.resume()

    assert len(await restarted.turns()) == 1


async def test_two_resumes_at_the_same_time_queue_one_turn(
    agent: Agent,
    platform: FakePlatform,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The server calls the agent factory for each user, so also for two at once."""
    await agent.dispatch()
    monkeypatch.setattr(agent.queue, "submit_request", AsyncMock(side_effect=RuntimeError))
    await agent.event(_instance(platform), "COMPLETED")
    restarted = agent.restarted()
    get_request = restarted.queue.request_queue.get_request

    async def get_slowly(request_id: str) -> Optional[QueueRequest]:
        request = await get_request(request_id)
        await asyncio.sleep(0.01)
        return request

    monkeypatch.setattr(restarted.queue.request_queue, "get_request", get_slowly)

    await asyncio.gather(restarted.dispatcher.resume(), restarted.dispatcher.resume())

    assert len(await restarted.turns()) == 1
    assert "Could not resume" not in caplog.text


async def test_a_turn_that_waits_in_the_queue_is_not_queued_again(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    await agent.event(_instance(platform), "COMPLETED")

    restarted = agent.restarted()
    await restarted.dispatcher.resume()

    assert len(await restarted.turns()) == 1


async def test_a_turn_that_a_restart_cut_runs_again_and_a_finished_one_does_not(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    await agent.event(_instance(platform), "COMPLETED")
    cut = await agent.start_next_turn()
    assert cut is not None

    restarted = agent.restarted()
    await restarted.dispatcher.resume()
    again = await restarted.start_next_turn()
    assert again is not None and again.request_id != cut.request_id
    assert again.message == cut.message
    # The turn runs in this process now: another call of the agent factory leaves it alone.
    await restarted.dispatcher.resume()
    assert await restarted.turns() == []

    await restarted.queue.request_queue.update_request_status(
        again.request_id, RequestStatus.COMPLETED
    )
    last = restarted.restarted()
    await last.dispatcher.resume()
    assert await last.turns() == []


async def test_a_turn_that_fails_each_time_runs_three_times(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    await agent.event(_instance(platform), "FAILED")

    runs = 0
    for _ in range(5):
        for turn in await agent.turns():
            runs += 1
            await agent.queue.request_queue.update_request_status(
                turn.request_id, RequestStatus.FAILED
            )
        agent = agent.restarted()
        await agent.dispatcher.resume()

    assert runs == 3


@pytest.mark.parametrize("invoked", [False, True])
async def test_a_dispatch_that_a_restart_cut_ends_as_failed(
    agent: Agent, platform: FakePlatform, invoked: bool
) -> None:
    platform.start_status = "INVOKED"
    if not invoked:
        platform.on["InvokeAgent"] = lambda _: asyncio.run(asyncio.sleep(0.3))
    dispatch = asyncio.create_task(agent.dispatch())
    while not platform.named("GetAgentInstance" if invoked else "InvokeAgent"):
        await asyncio.sleep(0.01)
    assert await agent.state() is TaskState.SUBMITTED

    restarted = agent.restarted()
    await restarted.dispatcher.resume()

    [turn] = await restarted.turns()
    assert "FAILED" in turn.message and "may not have had its brief" in turn.message
    assert len(platform.named("StopAgent")) == (1 if invoked else 0)
    dispatch.cancel()
    await asyncio.gather(dispatch, return_exceptions=True)


@pytest.mark.parametrize("ended", [False, True])
async def test_a_restart_while_the_subagent_works_on_its_first_reply_keeps_it(
    agent: Agent, platform: FakePlatform, ended: bool
) -> None:
    """The reply to the brief can take about 30 seconds, and the subagent is at work by then."""
    release = threading.Event()
    platform.on["SendMessage"] = lambda _: {} if release.wait(10) else None
    dispatch = asyncio.create_task(agent.dispatch())
    while not platform.named("SendMessage"):
        await asyncio.sleep(0.01)
    if ended:
        platform.end(_instance(platform), "COMPLETED", report="42 tables")

    restarted = agent.restarted()
    await restarted.dispatcher.resume()

    assert not platform.named("StopAgent")
    turns = await restarted.turns()
    assert ["42 tables" in turn.message for turn in turns] == ([True] if ended else [])
    dispatch.cancel()
    release.set()
    await asyncio.gather(dispatch, return_exceptions=True)


async def test_an_end_before_the_brief_while_the_agent_was_away_is_told_as_it_was(
    agent: Agent, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.start_status = "INVOKED"
    monkeypatch.setattr(dispatcher_module, "READY_POLL_SECONDS", 60)
    dispatch = asyncio.create_task(agent.dispatch())
    while not platform.named("GetAgentInstance"):
        await asyncio.sleep(0.01)
    platform.end(_instance(platform), "FAILED", report="no credentials")

    restarted = agent.restarted()
    await restarted.dispatcher.resume()

    [turn] = await restarted.turns()
    assert "no credentials" in turn.message
    assert not platform.named("StopAgent")
    dispatch.cancel()
    await asyncio.gather(dispatch, return_exceptions=True)


async def test_a_cut_dispatch_that_cannot_be_stopped_says_so(
    agent: Agent, platform: FakePlatform
) -> None:
    platform.start_status = "INVOKED"
    dispatch = asyncio.create_task(agent.dispatch())
    while not platform.named("GetAgentInstance"):
        await asyncio.sleep(0.01)
    platform.on["StopAgent"] = lambda _: error("AccessDeniedException")

    restarted = agent.restarted()
    await restarted.dispatcher.resume()

    [turn] = await restarted.turns()
    assert "It still runs" in turn.message and "Use stop_agent" in turn.message
    dispatch.cancel()
    await asyncio.gather(dispatch, return_exceptions=True)


async def test_contact_lost_while_the_agent_was_away_is_told_once(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    platform.end(_instance(platform), "UNRESPONSIVE")

    for _ in range(2):
        agent = agent.restarted()
        await agent.dispatcher.resume()

    [turn] = await agent.turns()
    assert "lost contact" in turn.message


@pytest.mark.parametrize(
    ["status", "turns"],
    [(RequestStatus.COMPLETED, 1), (RequestStatus.FAILED, 3), (RequestStatus.PROCESSING, 3)],
)
async def test_a_turn_about_lost_contact_runs_again_when_it_failed_or_was_cut(
    agent: Agent, platform: FakePlatform, status: RequestStatus, turns: int
) -> None:
    """Without it nothing would start the agent again while the instance stays UNRESPONSIVE."""
    await agent.dispatch()
    await agent.event(_instance(platform), "UNRESPONSIVE")
    platform.end(_instance(platform), "UNRESPONSIVE")

    runs = 0
    for _ in range(5):
        for turn in await agent.turns():
            runs += 1
            await agent.queue.request_queue.update_request_status(turn.request_id, status)
        agent = agent.restarted()
        await agent.dispatcher.resume()

    assert runs == turns


async def test_resume_leaves_a_dispatch_of_its_own_process_alone(
    agent: Agent, platform: FakePlatform
) -> None:
    """The agent factory can run again, for the agent of another user, while a turn dispatches."""
    platform.start_status = "INVOKED"
    dispatch = asyncio.create_task(agent.dispatch())
    while not platform.named("GetAgentInstance"):
        await asyncio.sleep(0.01)

    await agent.dispatcher.resume()

    platform.end(_instance(platform), "RUNNING")
    assert "has the brief" in await dispatch
    assert not platform.named("StopAgent")


async def test_an_error_for_one_step_does_not_stop_the_resume(
    agent: Agent, platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    await agent.dispatch("step-1")
    await agent.dispatch("step-2")
    for number in (1, 2):
        platform.end(_instance(platform, number), "COMPLETED")
    restarted = agent.restarted()
    submit = restarted.queue.submit_request

    async def fail_for_the_first(**request: Any) -> str:
        if "step-1" in request["request_id"]:
            raise RuntimeError("disk full")
        return await submit(**request)

    monkeypatch.setattr(restarted.queue, "submit_request", fail_for_the_first)

    await restarted.dispatcher.resume()

    [turn] = await restarted.turns()
    assert "step-2" in turn.message


# --- steer ---


async def test_steer_sends_the_instruction(agent: Agent, platform: FakePlatform) -> None:
    await agent.dispatch()

    result = await agent.dispatcher.steer_subagent(plan_step_id=STEP, message="Skip the views.")

    assert result == f"Sent to the subagent for plan step {STEP}."
    assert _sent_text(platform) == "Skip the views."
    assert platform.named("SendMessage")[-1]["agentInstanceId"] == _instance(platform)


async def test_steer_waits_for_the_brief(agent: Agent, platform: FakePlatform) -> None:
    platform.start_status = "INVOKED"
    dispatch = asyncio.create_task(agent.dispatch())
    while not platform.named("GetAgentInstance"):
        await asyncio.sleep(0.01)

    result = await agent.dispatcher.steer_subagent(plan_step_id=STEP, message="More.")

    assert "has no brief yet" in result
    platform.end(_instance(platform), "RUNNING")
    await dispatch
    assert len(platform.named("SendMessage")) == 1


async def test_a_step_id_never_leaves_the_folder_of_the_records(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    records = agent.storage / "agent" / "subagent_dispatch" / "tasks"
    shutil.copy(records / f"{STEP}.json", records.parent / f"{STEP}.json")

    with pytest.raises(ValueError, match="No subagent was dispatched"):
        await agent.dispatcher.steer_subagent(plan_step_id=f"../{STEP}", message="More.")


async def test_steer_after_the_end_sends_nothing_and_tells_the_end(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    platform.end(_instance(platform), "COMPLETED", report="42 tables")
    await agent.event(_instance(platform), "COMPLETED")

    before = await agent.dispatcher.steer_subagent(plan_step_id=STEP, message="More.")
    [turn] = await agent.turns()
    during = await agent.dispatcher.steer_subagent(plan_step_id=STEP, message="More.")

    assert len(platform.named("SendMessage")) == 1
    for result in (before, during):
        assert result.startswith("Not sent.") and "COMPLETED" in result and "42 tables" in result
    assert "You get a turn" in before and "You get a turn" not in during


async def test_steer_finds_an_end_whose_event_has_not_come_yet(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    platform.end(_instance(platform), "FAILED", report="no access")
    platform.on["SendMessage"] = lambda _: error("TerminalResourceException")

    result = await agent.dispatcher.steer_subagent(plan_step_id=STEP, message="More.")
    await agent.event(_instance(platform), "FAILED")

    assert "FAILED" in result and "no access" in result
    assert len(await agent.turns()) == 1


async def test_steer_reports_an_error_of_a_running_subagent(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    platform.on["SendMessage"] = lambda _: error("AccessDeniedException")

    with pytest.raises(ClientError, match="AccessDenied"):
        await agent.dispatcher.steer_subagent(plan_step_id=STEP, message="More.")

    assert await agent.state() is TaskState.WORKING


# --- stop ---


async def test_stop_ends_the_subagent_without_a_turn_and_frees_the_step(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()

    result = await agent.dispatcher.stop_subagent(plan_step_id=STEP)
    await agent.event(_instance(platform), "STOPPED")

    assert result.startswith("Stopped.")
    assert len(platform.named("StopAgent")) == 1
    assert await agent.turns() == []
    await agent.dispatch()
    await agent.event(_instance(platform, 1), "COMPLETED")
    assert await agent.turns() == [], "an end of the earlier subagent is not an end of this one"
    await agent.event(_instance(platform, 2), "COMPLETED")
    assert len(await agent.turns()) == 1


async def test_stop_after_the_end_takes_the_waiting_turn_back(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    platform.end(_instance(platform), "COMPLETED", report="42 tables")
    await agent.event(_instance(platform), "COMPLETED")

    result = await agent.dispatcher.stop_subagent(plan_step_id=STEP)

    assert "COMPLETED" in result and "42 tables" in result and "Close the plan step now" in result
    assert not platform.named("StopAgent")
    assert await agent.turns() == []
    restarted = agent.restarted()
    await restarted.dispatcher.resume()
    assert await restarted.turns() == []


async def test_stop_in_the_write_up_turn_changes_nothing(
    agent: Agent, platform: FakePlatform
) -> None:
    await agent.dispatch()
    await agent.event(_instance(platform), "COMPLETED")
    await agent.start_next_turn()

    result = await agent.dispatcher.stop_subagent(plan_step_id=STEP)

    assert "COMPLETED" in result and "Close the plan step now" not in result


@pytest.mark.parametrize(["status", "turns"], [("COMPLETED", 0), ("RUNNING", 0)])
async def test_stop_refused_as_terminal_counts_as_ended(
    agent: Agent, platform: FakePlatform, status: str, turns: int
) -> None:
    """The instance ended first, or the whole job did (then its status cannot be read either)."""
    await agent.dispatch()
    platform.end(_instance(platform), status, report="done")
    platform.on["StopAgent"] = lambda _: error("TerminalResourceException")
    if status == "RUNNING":
        platform.on["GetAgentInstance"] = lambda _: error("TerminalResourceException")

    result = await agent.dispatcher.stop_subagent(plan_step_id=STEP)

    assert f"ended with status {'STOPPED' if status == 'RUNNING' else status}" in result
    assert len(await agent.turns()) == turns


async def test_a_stop_that_fails_keeps_the_step_taken(agent: Agent, platform: FakePlatform) -> None:
    await agent.dispatch()
    platform.on["StopAgent"] = lambda _: error("AccessDeniedException")

    with pytest.raises(ClientError, match="AccessDenied"):
        await agent.dispatcher.stop_subagent(plan_step_id=STEP)

    assert await agent.state() is TaskState.WORKING


@pytest.mark.parametrize("stopped_in", ["InvokeAgent", "GetAgentInstance", "SendMessage"])
async def test_stop_during_the_dispatch_leaves_no_subagent(
    agent: Agent, platform: FakePlatform, stopped_in: str
) -> None:
    loop = asyncio.get_running_loop()

    def stop_first(_: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        del platform.on[stopped_in]
        stop = agent.dispatcher.stop_subagent(plan_step_id=STEP)
        asyncio.run_coroutine_threadsafe(stop, loop).result(timeout=10)
        return None

    platform.on[stopped_in] = stop_first

    result = await agent.dispatch()

    assert "ended with status STOPPED" in result
    assert platform.instances[_instance(platform)]["agentInstanceStatus"] == "STOPPED"
    assert await agent.turns() == []


# --- the step after an end ---


async def test_a_dispatch_that_was_stopped_does_not_touch_the_next_one(
    agent: Agent, platform: FakePlatform
) -> None:
    """The first call still waits for its send when the step is stopped and dispatched again."""
    loop = asyncio.get_running_loop()
    second: List[asyncio.Task[str]] = []

    async def stop_and_dispatch_again() -> None:
        await agent.dispatcher.stop_subagent(plan_step_id=STEP)
        platform.start_status = "INVOKED"
        second.append(asyncio.create_task(agent.dispatch()))
        while len(platform.instances) < 2:
            await asyncio.sleep(0.01)

    def during_the_first_send(_: Dict[str, Any]) -> None:
        del platform.on["SendMessage"]
        asyncio.run_coroutine_threadsafe(stop_and_dispatch_again(), loop).result(timeout=10)

    platform.on["SendMessage"] = during_the_first_send

    assert "was dispatched again" in await agent.dispatch()

    assert await agent.state() is TaskState.SUBMITTED
    platform.end(_instance(platform, 2), "RUNNING")
    assert "has the brief" in await second[0]


async def test_a_step_is_dispatched_again_in_its_write_up_turn_not_before(
    agent: Agent, platform: FakePlatform
) -> None:
    """A dispatch before that turn would let the turn close a step that runs again."""
    await agent.dispatch()
    await agent.event(_instance(platform), "FAILED")

    with pytest.raises(ValueError, match="in that turn"):
        await agent.dispatch()
    await agent.start_next_turn()
    await agent.dispatch()

    assert len(platform.named("InvokeAgent")) == 2


async def test_the_turn_counts_the_subagents_that_had_the_brief(
    agent: Agent, platform: FakePlatform
) -> None:
    """A dispatch that never reached a subagent says nothing about the brief."""
    platform.on["InvokeAgent"] = lambda _: error("AccessDeniedException")
    with pytest.raises(ClientError):
        await agent.dispatch()
    del platform.on["InvokeAgent"]

    for number in (1, 2):
        await agent.dispatch()
        await agent.event(_instance(platform, number), "FAILED")
        [turn] = await agent.turns()
        assert f"so far {number} got a brief" in turn.message
