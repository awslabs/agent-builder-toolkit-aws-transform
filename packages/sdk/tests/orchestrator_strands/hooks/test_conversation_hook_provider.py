# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the ConversationHookProvider class."""

import asyncio
import copy
from pathlib import Path
from typing import Any, Iterator, List, Tuple
from unittest.mock import Mock, patch

import pytest
from strands.agent import Agent
from strands.hooks.events import AfterInvocationEvent, BeforeInvocationEvent, MessageAddedEvent
from strands.hooks.registry import HookRegistry
from strands.models import Model
from strands.types.content import ContentBlock, Message

from agent_builder_sdk.orchestrator_strands.conversation.repository import (
    ConversationRepository,
    conversation_persist,
)
from agent_builder_sdk.orchestrator_strands.hooks.conversation_hook_provider import (
    ConversationHookProvider,
)


@pytest.fixture
def mock_repository():
    """Create a mock conversation repository."""
    return Mock(spec=ConversationRepository)


@pytest.fixture
def hook_provider(mock_repository):
    """Create a ConversationHookProvider instance."""
    return ConversationHookProvider(repository=mock_repository)


@pytest.fixture
def mock_registry():
    """Create a mock hook registry."""
    return Mock(spec=HookRegistry)


@pytest.fixture
def mock_agent():
    """Create a mock agent."""
    agent = Mock(spec=Agent)
    agent.agent_id = "test-agent-id"  # Add agent_id attribute
    return agent


def test_initialization_with_repository(mock_repository):
    """Test initialization with provided repository."""
    provider = ConversationHookProvider(repository=mock_repository)
    assert provider.repository == mock_repository


def test_initialization_without_repository():
    """Test initialization without repository."""
    with patch(
        "agent_builder_sdk.orchestrator_strands.hooks.conversation_hook_provider.FileMultiSourceConversationRepository"
    ) as mock_file_repo:
        provider = ConversationHookProvider()
        mock_file_repo.assert_called_once_with(storage_dir=None)
        assert provider.repository == mock_file_repo.return_value


def test_register_hooks(hook_provider, mock_registry):
    """Test hook registration."""
    hook_provider.register_hooks(mock_registry)

    # Verify all hooks were registered
    assert mock_registry.add_callback.call_count == 4

    # Get the registered event types
    registered_events = [call.args[0] for call in mock_registry.add_callback.call_args_list]

    # Verify correct events were registered
    assert BeforeInvocationEvent in registered_events
    assert MessageAddedEvent in registered_events
    assert AfterInvocationEvent in registered_events


def test_before_invocation_hook(hook_provider, mock_agent):
    """Test before invocation hook."""
    # Setup mock repository response
    history = [Message(role="user", content=[ContentBlock(text="Test message")])]
    hook_provider.repository.get_conversation_history_for_agent.return_value = history

    # Create event
    event = BeforeInvocationEvent(agent=mock_agent)

    # Call hook
    hook_provider._before_invocation(event)

    # Verify repository was queried
    hook_provider.repository.get_conversation_history_for_agent.assert_called_once_with(mock_agent)

    # Verify agent's messages were updated
    assert mock_agent.messages == history


def test_message_added_hook(hook_provider, mock_agent):
    """Test message added hook."""
    # Create message and event
    message = Message(role="user", content=[ContentBlock(text="Test message")])
    event = MessageAddedEvent(message=message, agent=mock_agent)

    # Call hook
    hook_provider._on_message_added(event)

    # Verify message was stored
    hook_provider.repository.add_message_for_agent.assert_called_once_with(message, mock_agent)


def test_after_invocation_hook(hook_provider, mock_agent):
    """Test after invocation hook."""
    # Create event
    event = AfterInvocationEvent(agent=mock_agent)

    # Call hook
    hook_provider._after_invocation(event)

    # Verify conversation state was saved
    hook_provider.repository.save.assert_called_once()


class _ScriptedModel(Model):
    """A Strands model that plays scripted turns and records the messages each call received."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.seen = []

    def update_config(self, **model_config):
        pass

    def get_config(self):
        return {}

    async def structured_output(self, *args, **kwargs):  # pragma: no cover
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        import copy

        self.seen.append(copy.deepcopy(messages))
        for event in self.turns.pop(0):
            yield event


def _tool_use_turn(name):
    return [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockStart": {"start": {"toolUse": {"toolUseId": "t1", "name": name}}}},
        {"contentBlockDelta": {"delta": {"toolUse": {"input": "{}"}}}},
        {"contentBlockStop": {}},
        {"messageStop": {"stopReason": "tool_use"}},
    ]


def _text_turn(text):
    return [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockDelta": {"delta": {"text": text}}},
        {"contentBlockStop": {}},
        {"messageStop": {"stopReason": "end_turn"}},
    ]


def test_force_stopped_turn_is_stored_with_its_answer(tmp_path):
    """A terminating tool ends the turn on its toolResult; the answer the user got is stored as the
    reply, so the next turn sees it instead of an "interrupted" placeholder."""
    from strands import tool
    from strands.types.tools import ToolContext

    from agent_builder_sdk.orchestrator_strands.conversation.constants import MessageSourceType
    from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
        FileMultiSourceConversationRepository,
    )
    from agent_builder_sdk.orchestrator_strands.conversation.repository import (
        conversation_source_id,
        conversation_source_type,
    )
    from agent_builder_sdk.utils import INTERRUPTED_TURN_TEXT

    @tool(context=True)
    def finish(tool_context: ToolContext) -> str:
        """End the turn with a fixed answer."""
        request_state = tool_context.invocation_state["request_state"]
        request_state["force_stop_response"] = "FORCED ANSWER"
        request_state["stop_event_loop"] = True
        return "done"

    model = _ScriptedModel([_tool_use_turn("finish"), _text_turn("ok")])
    repository = FileMultiSourceConversationRepository(storage_dir=str(tmp_path))
    agent = Agent(
        model=model,
        tools=[finish],
        hooks=[ConversationHookProvider(repository=repository)],
        callback_handler=None,
    )
    conversation_source_type.set(MessageSourceType.USER)
    conversation_source_id.set("u1")

    agent("first")
    agent("second")

    second_input = model.seen[-1]
    assert [m["role"] for m in second_input] == ["user", "assistant", "user", "assistant", "user"]
    assert second_input[3]["content"] == [{"text": "FORCED ANSWER"}]
    assert INTERRUPTED_TURN_TEXT not in str(second_input)


def test_a_user_turn_beside_a_running_notification_turn_stores_no_repair_text(
    tmp_path: Path,
) -> None:
    """A user turn that runs while a notification turn is inside a tool sends the model a request
    with that call answered, and stores none of the repair: the notification turn's own result
    arrives later and is what every later view holds."""
    from agent_builder_sdk.orchestrator_strands.conversation.constants import (
        DEFAULT_SOURCE_ID,
        MessageSourceType,
    )
    from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
        FileMultiSourceConversationRepository,
    )
    from agent_builder_sdk.orchestrator_strands.conversation.repository import (
        conversation_source_id,
        conversation_source_type,
    )
    from agent_builder_sdk.utils import INTERRUPTED_TURN_TEXT

    def as_source(source_type: MessageSourceType, source_id: str) -> None:
        conversation_source_type.set(source_type)
        conversation_source_id.set(source_id)

    repository = FileMultiSourceConversationRepository(storage_dir=str(tmp_path))
    notification_agent = Mock(spec=Agent)
    notification = Message(role="user", content=[ContentBlock(text="HITL task 1 is submitted")])
    tool_use = ContentBlock(toolUse={"toolUseId": "N1", "name": "preflight", "input": {}})
    as_source(MessageSourceType.NOTIFICATION, DEFAULT_SOURCE_ID)
    repository.add_message_for_agent(notification, notification_agent)
    repository.add_message_for_agent(
        Message(role="assistant", content=[tool_use]), notification_agent
    )

    def stored(source_type: MessageSourceType, source_id: str) -> List[Tuple[str, Any]]:
        # Role and content only: Strands stamps a tracking id into each message it loads.
        conversation = repository.conversations[source_type.value][source_id]
        return [(entry.message["role"], entry.message["content"]) for entry in conversation]

    before = copy.deepcopy(stored(MessageSourceType.NOTIFICATION, DEFAULT_SOURCE_ID))

    model = _ScriptedModel([_text_turn("It is still checking.")])
    agent = Agent(
        model=model,
        hooks=[ConversationHookProvider(repository=repository)],
        callback_handler=None,
    )
    as_source(MessageSourceType.USER, "u1")
    agent("is it working?")

    request = model.seen[0]
    assert [message["role"] for message in request] == ["user", "assistant"] * 2 + ["user"]
    assert request[2]["content"][0]["toolResult"]["toolUseId"] == "N1"
    assert request[3]["content"] == [{"text": INTERRUPTED_TURN_TEXT}]
    assert stored(MessageSourceType.NOTIFICATION, DEFAULT_SOURCE_ID) == before
    assert stored(MessageSourceType.USER, "u1") == [
        ("user", [{"text": "is it working?"}]),
        ("assistant", [{"text": "It is still checking."}]),
    ]

    real_result = ContentBlock(
        toolResult={"toolUseId": "N1", "content": [{"text": "preflight ok"}], "status": "success"}
    )
    as_source(MessageSourceType.NOTIFICATION, DEFAULT_SOURCE_ID)
    repository.add_message_for_agent(
        Message(role="user", content=[real_result]), notification_agent
    )
    repository.add_message_for_agent(
        Message(role="assistant", content=[ContentBlock(text="verified")]), notification_agent
    )
    as_source(MessageSourceType.USER, "u1")
    view = repository.get_conversation_history_for_agent(agent)

    assert [message["content"] for message in view[2:]] == [
        [{"text": "HITL task 1 is submitted"}],
        [tool_use],
        [real_result],
        [{"text": "verified"}],
    ]


async def test_a_fold_by_the_conversation_manager_shortens_the_next_turns(tmp_path: Path) -> None:
    """The messages a manager reads from ``agent.messages`` are the stored ones, so the fold it
    asks for is found in the store and the next turn starts from the summary."""
    from strands.agent.conversation_manager import ConversationManager

    from agent_builder_sdk.orchestrator_strands.base_orchestrator import AsyncBaseOrchestrator
    from agent_builder_sdk.orchestrator_strands.conversation.constants import MessageSourceType
    from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
        FileMultiSourceConversationRepository,
    )

    repository = FileMultiSourceConversationRepository(storage_dir=str(tmp_path))
    folds: list[bool] = []
    read_the_stored_objects: list[bool] = []

    class KeepLastTwo(ConversationManager):
        def apply_management(self, agent: Agent, **kwargs: object) -> None:
            folded = agent.messages[:-2]
            if not folded:
                return
            replacement: list[Message] = [
                {"role": "user", "content": [{"text": "SUMMARY"}]},
                {"role": "assistant", "content": [{"text": "Understood."}]},
            ]
            agent.messages[:-2] = replacement
            stored = repository.conversations[MessageSourceType.USER.value]["u1"]
            stored_objects = {id(entry.message) for entry in stored}
            read_the_stored_objects.append(all(id(m) in stored_objects for m in folded))
            folds.append(repository.fold_history_for_agent(folded, replacement, agent))

        def reduce_context(
            self, agent: Agent, e: Exception | None = None, **kwargs: object
        ) -> None:
            raise NotImplementedError

    model = _ScriptedModel([_text_turn(f"a{i}") for i in range(4)])
    orchestrator = AsyncBaseOrchestrator(
        system_prompt="s",
        model=model,
        hooks=[ConversationHookProvider(repository=repository)],
        conversation_manager=KeepLastTwo(),
        callback_handler=None,
    )

    for i in range(4):
        await orchestrator.invoke_with_source_async(f"q{i}", "u1", MessageSourceType.USER)

    def texts(messages: list[Message]) -> list[str]:
        return [message["content"][0]["text"] for message in messages]

    # Without a ``tracking_id`` (older Strands) only the same object is found in the store.
    assert read_the_stored_objects == [True, True, True]
    assert folds == [True, True, True]
    assert texts(model.seen[-1]) == ["SUMMARY", "Understood.", "q2", "a2", "q3"]
    stored = repository.conversations[MessageSourceType.USER.value]["u1"]
    assert texts([entry.message for entry in stored]) == ["SUMMARY", "Understood.", "q3", "a3"]


@pytest.fixture
def persist_off() -> Iterator[None]:
    """Run the test as a turn whose messages are not stored."""
    token = conversation_persist.set(False)
    yield
    conversation_persist.reset(token)


def test_message_added_hook_stores_nothing_when_persist_is_off(
    hook_provider: ConversationHookProvider, mock_agent: Mock, persist_off: None
) -> None:
    message = Message(role="user", content=[ContentBlock(text="Test message")])

    hook_provider._on_message_added(MessageAddedEvent(message=message, agent=mock_agent))

    hook_provider.repository.add_message_for_agent.assert_not_called()


def test_after_invocation_hook_stores_no_forced_reply_when_persist_is_off(
    hook_provider: ConversationHookProvider, mock_agent: Mock, persist_off: None
) -> None:
    mock_agent.messages = [Message(role="user", content=[ContentBlock(text="Test message")])]
    result = Mock(state={"force_stop_response": "forced answer"})

    hook_provider._after_invocation(AfterInvocationEvent(agent=mock_agent, result=result))

    hook_provider.repository.add_message_for_agent.assert_not_called()
    hook_provider.repository.save.assert_not_called()
    assert len(mock_agent.messages) == 1


@pytest.mark.parametrize("end", ["finishes", "fails", "is cancelled", "fails and a hook fails"])
async def test_a_user_turn_sees_whether_the_notification_turn_beside_it_still_runs(
    tmp_path: Path, end: str
) -> None:
    """While the notification turn is inside its tool, the user's model reads that the call still
    runs. Once that turn is over, the next user turn reads how it ended."""
    from strands import tool

    from agent_builder_sdk.orchestrator_strands.conversation.constants import (
        DEFAULT_SOURCE_ID,
        MessageSourceType,
    )
    from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
        FileMultiSourceConversationRepository,
    )
    from agent_builder_sdk.orchestrator_strands.conversation.repository import (
        conversation_source_id,
        conversation_source_type,
    )
    from agent_builder_sdk.utils import RUNNING_TOOL_TEXT, RUNNING_TURN_TEXT

    repository = FileMultiSourceConversationRepository(storage_dir=str(tmp_path))
    in_tool, leave_tool = asyncio.Event(), asyncio.Event()

    @tool
    async def preflight() -> str:
        """Check the upload."""
        in_tool.set()
        await leave_tool.wait()
        return "preflight ok"

    async def turn(model: _ScriptedModel, source: Tuple[MessageSourceType, str], text: str) -> None:
        conversation_source_type.set(source[0])
        conversation_source_id.set(source[1])
        hooks = [ConversationHookProvider(repository=repository)]
        agent = Agent(model=model, tools=[preflight], hooks=hooks, callback_handler=None)
        if end == "fails and a hook fails" and source[0] == MessageSourceType.NOTIFICATION:
            agent.hooks.add_callback(AfterInvocationEvent, Mock(side_effect=RuntimeError("hook")))
        await agent.invoke_async(text)

    def tool_result(request: List[Message]) -> Tuple[str, str]:
        (result,) = [b["toolResult"] for m in request for b in m["content"] if "toolResult" in b]
        return result["status"], result["content"][0]["text"]

    # A scripted model with no turn left raises: the notification turn fails after its tool.
    reply = [_text_turn("verified")] if end == "finishes" else []
    notification_model = _ScriptedModel([_tool_use_turn("preflight"), *reply])
    user_model = _ScriptedModel([_text_turn("It is still checking."), _text_turn("It is done.")])
    user = (MessageSourceType.USER, "u1")
    notification_turn = asyncio.create_task(
        turn(notification_model, (MessageSourceType.NOTIFICATION, DEFAULT_SOURCE_ID), "submitted")
    )
    await in_tool.wait()
    await asyncio.create_task(turn(user_model, user, "is it working?"))

    assert tool_result(user_model.seen[0]) == ("success", RUNNING_TOOL_TEXT)

    if end == "is cancelled":
        notification_turn.cancel()
    leave_tool.set()
    await asyncio.wait([notification_turn])
    await asyncio.create_task(turn(user_model, user, "and now?"))

    assert RUNNING_TURN_TEXT not in str(user_model.seen[1])
    status, text = tool_result(user_model.seen[1])
    if end == "is cancelled":  # the text is the SDK's or, in later Strands releases, Strands' own
        assert status == "error" and "interrupted" in text
    else:
        assert (status, text) == ("success", "preflight ok")


def test_a_turn_that_is_not_stored_is_not_reported_to_the_repository(
    mock_repository: Mock, mock_agent: Mock
) -> None:
    """The greeting turn stores no message, so no other turn can see a call of it."""
    provider = ConversationHookProvider(repository=mock_repository)
    mock_repository.get_conversation_history_for_agent.return_value = []
    token = conversation_persist.set(False)
    try:
        provider._before_invocation(BeforeInvocationEvent(agent=mock_agent))
        provider._turn_ended(AfterInvocationEvent(agent=mock_agent))
    finally:
        conversation_persist.reset(token)

    mock_repository.turn_started.assert_not_called()
    mock_repository.turn_ended.assert_not_called()
