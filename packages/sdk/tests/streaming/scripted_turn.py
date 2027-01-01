# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Runs real streamed turns of an orchestrator on a scripted model, with the chat service faked."""

import itertools
import json
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import Mock, patch

from strands.models.model import Model

from agent_builder_sdk.custom_types.orchestrator_agent_types import (
    A2AContext,
    ConversationContext,
    ProcessMessageRequest,
)
from agent_builder_sdk.orchestrator_strands.base_orchestrator import AsyncBaseOrchestrator
from agent_builder_sdk.streaming.config import StreamingConfig
from agent_builder_sdk.utils import A2A_CHAT_SUGGESTIONS_EXT, A2A_MESSAGE_TYPE_EXT

HOOK_MODULE = "agent_builder_sdk.streaming.response_persist_hook"
_IDS = itertools.count(1)


def model_call(*blocks: Any, stop_reason: str | None = None) -> list[dict[str, Any]]:
    """The stream events of one model call. A block is a text or a (tool name, arguments) pair;
    the arguments arrive in pieces of 7 characters."""
    events: list[dict[str, Any]] = [{"messageStart": {"role": "assistant"}}]
    for block in blocks:
        if isinstance(block, str):
            deltas: list[dict[str, Any]] = [{"text": block}]
        else:
            name, arguments = block
            start = {"toolUse": {"toolUseId": f"tool-{next(_IDS)}", "name": name}}
            events.append({"contentBlockStart": {"start": start}})
            text = json.dumps(arguments)
            deltas = [{"toolUse": {"input": text[i : i + 7]}} for i in range(0, len(text), 7)]
        events += [{"contentBlockDelta": {"delta": delta}} for delta in deltas]
        events.append({"contentBlockStop": {}})
    used_tool = any(not isinstance(block, str) for block in blocks)
    reason = stop_reason or ("tool_use" if used_tool else "end_turn")
    return [*events, {"messageStop": {"stopReason": reason}}]


class ScriptedModel(Model):
    """Plays one script per model call, and awaits or raises what a script holds between events."""

    def __init__(self, calls: Any) -> None:
        self.calls = list(calls)
        self.requests: list[Any] = []

    def update_config(self, **model_config: Any) -> None:
        pass

    def get_config(self) -> dict[str, Any]:
        return {}

    def structured_output(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    async def stream(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        self.requests.append(json.loads(json.dumps(messages)))
        for event in self.calls.pop(0):
            if isinstance(event, Exception):
                raise event
            if callable(event):
                await event()
            else:
                yield event


def streaming_agent(cfg: StreamingConfig, *calls: Any, tools: Any = ()) -> AsyncBaseOrchestrator:
    agent = AsyncBaseOrchestrator(
        system_prompt="",
        custom_tools=list(tools),
        model=ScriptedModel(calls),
        callback_handler=None,
    )
    for hook in agent.get_streaming_hook_providers(cfg):
        agent.hooks.add_hook(hook)
    return agent


def frames_of(
    agent: AsyncBaseOrchestrator, cfg: StreamingConfig, context_id: str | None = "ctx-1"
) -> Any:
    context = ConversationContext(
        user_id="user-1", a2a_context=A2AContext(context_id=context_id, task_id=None)
    )
    return agent.process_message_stream(ProcessMessageRequest("go", context), "conv-1", cfg)


def event_of(frame: dict[str, Any]) -> dict[str, Any]:
    """The AG-UI event that a frame carries."""
    (event,) = frame["status"]["message"]["parts"][0]["data"].values()
    return event


@contextmanager
def fake_chat() -> Iterator[Mock]:
    """The chat service that a streamed turn stores its messages in."""
    sender = SimpleNamespace(agent_instance_id="agent-1")
    with (
        patch(f"{HOOK_MODULE}.get_a2a_manager") as manager,
        patch(f"{HOOK_MODULE}.get_agent_context_from_env", return_value=sender),
    ):
        yield manager.return_value


def stored(chat: Mock) -> list[tuple[str, str, str, Any]]:
    """(message id, "partial_update" or "final", text, suggestions) of each stored message."""
    messages = [call.kwargs["message"] for call in chat.send_message.call_args_list]
    return [
        (
            m.messageId,
            (m.metadata.get(A2A_MESSAGE_TYPE_EXT) or {}).get("messageType", "final"),
            m.parts[0]["text"],
            m.metadata.get(A2A_CHAT_SUGGESTIONS_EXT),
        )
        for m in messages
    ]


async def run_turn(cfg: StreamingConfig, *calls: Any, tools: Any = ()) -> tuple[Any, Any]:
    """Run one turn. Returns its AG-UI events and what it stored in the chat."""
    agent = streaming_agent(cfg, *calls, tools=tools)
    with fake_chat() as chat:
        frames = [frame async for frame in frames_of(agent, cfg)]
    return [event_of(frame) for frame in frames], stored(chat)
