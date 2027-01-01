# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A dispatch and its write-up through the real queue worker, orchestrator and tool calls."""

import asyncio
import json
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional
from unittest.mock import AsyncMock

import pytest
from strands.models import Model
from strands.tools import tool

from agent_builder_sdk.custom_types.notification_types import NotificationType
from agent_builder_sdk.message_queue import QueueService
from agent_builder_sdk.notification.notification_handler import NotificationHandler
from agent_builder_sdk.orchestrator_strands.base_orchestrator import (
    AsyncBaseOrchestrator,
    BaseOrchestrator,
)
from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
    FileMultiSourceConversationRepository,
)
from agent_builder_sdk.orchestrator_strands.conversation.repository import turn_deadline
from agent_builder_sdk.orchestrator_strands.hooks.conversation_hook_provider import (
    ConversationHookProvider,
)
from agent_builder_sdk.request_handler.queue_handler import QueueRequestHandler
from agent_builder_sdk.subagent_dispatch import SubagentDispatcher

from .conftest import FakePlatform

STEP = "0001-3f2a8c1e-0000-4000-8000-000000000001"


class _ScriptedModel(Model):
    """Streams one scripted response for each call, and keeps what each call saw."""

    def __init__(self, *responses: Any) -> None:
        self.responses = list(responses)
        self.seen: List[str] = []
        self.tool_specs: Any = None

    def update_config(self, **model_config: Any) -> None:
        pass

    def get_config(self) -> Dict[str, Any]:
        return {}

    async def structured_output(self, *args: Any, **kwargs: Any) -> AsyncGenerator[Any, None]:
        raise NotImplementedError
        yield

    async def stream(
        self,
        messages: Any,
        tool_specs: Optional[Any] = None,
        system_prompt: Optional[str] = None,
        **kwargs: Any,
    ) -> AsyncGenerator[Any, None]:
        self.seen.append(json.dumps(messages))
        self.tool_specs = tool_specs
        response = self.responses.pop(0)
        yield {"messageStart": {"role": "assistant"}}
        if isinstance(response, str):
            yield {"contentBlockDelta": {"delta": {"text": response}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}
            return
        name, arguments, *texts = response
        for text in texts:
            yield {"contentBlockDelta": {"delta": {"text": text}}}
            yield {"contentBlockStop": {}}
        tool_use = {"toolUseId": f"use-{len(self.seen)}", "name": name}
        yield {"contentBlockStart": {"start": {"toolUse": tool_use}}}
        yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(arguments)}}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use"}}


async def _run_waiting_turns(queue: QueueService, agent: Any) -> None:
    handler = QueueRequestHandler(queue.request_queue, queue.response_store)
    worker = asyncio.create_task(handler.start_processing(AsyncMock(return_value=agent)))
    while await queue.request_queue.size() or handler.get_current_request_id():
        await asyncio.sleep(0.02)
    worker.cancel()
    await worker


@pytest.mark.parametrize("orchestrator_class", [AsyncBaseOrchestrator, BaseOrchestrator])
async def test_the_model_dispatches_a_step_and_closes_it_in_the_same_conversation(
    platform: FakePlatform, tmp_path: Path, orchestrator_class: Any
) -> None:
    queue = QueueService(storage_path=str(tmp_path / "queue"))
    dispatcher = SubagentDispatcher(storage_dir=str(tmp_path / "agent"))
    notifications = NotificationHandler(queue)
    notifications.register_processor(NotificationType.AGENT_STATUS_CHANGE, dispatcher)
    closed: List[Any] = []

    @tool
    def update_job_plan_step(plan_step: dict) -> dict:
        """Stand-in for the platform tool."""
        closed.append((plan_step, turn_deadline.get()))
        return {}

    brief = {"plan_step_id": STEP, "agent_id": "schema-agent", "brief": "Convert the schema."}
    model = _ScriptedModel(
        ("dispatch_subagent", brief),
        "I have started the conversion.",
        ("update_job_plan_step", {"plan_step": {"stepId": STEP, "status": "SUCCEEDED"}}),
        "Closed.",
    )
    repository = FileMultiSourceConversationRepository(storage_dir=str(tmp_path / "agent"))
    agent = orchestrator_class(
        system_prompt="You run the job.",
        model=model,
        custom_tools=[*dispatcher.tools, update_job_plan_step],
        hooks=[ConversationHookProvider(repository=repository)],
        callback_handler=None,
    )

    await queue.submit_request(
        "Please migrate my database.", user_id="user-1", sender="ATX_CHAT", context_id="chat-1"
    )
    await _run_waiting_turns(queue, agent)
    [instance_id] = platform.instances
    platform.end(instance_id, "COMPLETED", report="42 tables converted")
    detail = {"agentInstanceId": instance_id, "oldStatus": "RUNNING", "newStatus": "COMPLETED"}
    await notifications.handle_notification(
        {"type": "AgentStatusChangeNotification", "detail": json.dumps(detail)}
    )
    await _run_waiting_turns(queue, agent)

    assert closed == [({"stepId": STEP, "status": "SUCCEEDED"}, None)]
    write_up = model.seen[2]
    assert "42 tables converted" in write_up
    assert "Please migrate my database." in write_up, "not the conversation that dispatched"
    assert model.responses == []
    specs = {spec["name"]: spec["inputSchema"]["json"] for spec in model.tool_specs}
    assert specs["dispatch_subagent"]["required"] == ["plan_step_id", "agent_id", "brief"]
    assert specs["steer_subagent"]["required"] == ["plan_step_id", "message"]
    assert specs["stop_subagent"]["required"] == ["plan_step_id"]
