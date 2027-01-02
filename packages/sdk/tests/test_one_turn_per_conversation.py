# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""One turn at a time per conversation: the queue worker and the streams of one server.

The queue, its worker, the orchestrators and the conversation history are real. The model is
scripted and the chat send is replaced.
"""

import asyncio
import contextlib
import gc
import json
import shutil
from importlib.metadata import version
from pathlib import Path
from typing import Any, AsyncGenerator, AsyncIterator, Callable, Iterator, Optional, cast
from unittest import mock

import pytest
from strands import tool
from strands.models import Model
from strands.types.content import Message, Messages
from strands.types.streaming import StreamEvent

from agent_builder_sdk.custom_types.orchestrator_agent_types import (
    A2AContext,
    ConversationContext,
    ProcessMessageRequest,
)
from agent_builder_sdk.message_queue import (
    LocalRequestQueue,
    QueueService,
    RequestQueue,
    RequestStatus,
)
from agent_builder_sdk.orchestrator_strands.base_orchestrator import AsyncBaseOrchestrator
from agent_builder_sdk.orchestrator_strands.conversation.constants import MessageSourceType
from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
    FileMultiSourceConversationRepository,
)
from agent_builder_sdk.orchestrator_strands.hooks import ConversationHookProvider
from agent_builder_sdk.request_handler import QueueRequestHandler, RequestContext, RequestHandler
from agent_builder_sdk.server.agent_runtime_server import AgentRuntimeServer
from agent_builder_sdk.server.server_models import AgentRuntimeContext
from agent_builder_sdk.streaming.config import StreamingConfig
from agent_builder_sdk.utils import A2A_SOURCE_INFORMATION_EXT

SERVER = "agent_builder_sdk.server.agent_runtime_server"
WAIT_LIMIT = "agent_builder_sdk.orchestrator_strands.conversation.turns.STREAM_WAIT_SECONDS"
PERSIST_ERROR = "agent_builder_sdk.streaming.response_persist_hook.persist_stream_error"
BUSY = "Agent is already processing another request for this session."


def _unpaired_tool_blocks(messages: Messages) -> list[str]:
    """Breaks of the Converse rule: a toolUse is answered by the very next message, and a
    toolResult answers a toolUse of the message right before it."""

    def ids(message: Optional[Message], kind: str) -> set[str]:
        blocks: list[Any] = list(message["content"]) if message else []
        return {block[kind]["toolUseId"] for block in blocks if kind in block}

    padded: list[Optional[Message]] = [None, *messages, None]
    return [
        f"messages.{i}"
        for i, message in enumerate(messages)
        if not ids(message, "toolUse") <= ids(padded[i + 2], "toolResult")
        or not ids(message, "toolResult") <= ids(padded[i], "toolUse")
    ]


class _Gate:
    """A point that a turn reaches and where it stays until the test opens it."""

    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.open = asyncio.Event()

    async def pass_through(self) -> None:
        self.reached.set()
        await self.open.wait()


class _Conversations:
    """A queue worker and streaming agents on one history, as the server wires them."""

    def __init__(self, storage_dir: Path) -> None:
        self.storage_dir = storage_dir
        self.queue = QueueService(storage_path=str(storage_dir / "queue"))
        self.handler = QueueRequestHandler(self.queue.request_queue, self.queue.response_store)
        self.repository = FileMultiSourceConversationRepository(str(storage_dir / "history"))
        self.gates: dict[str, _Gate] = {}  # in a tool call of the turn
        self.model_gates: dict[str, _Gate] = {}  # in the model call of the turn
        self.started: list[str] = []
        self.fail: set[str] = set()
        self.agent = self.build_agent()
        self.worker: Optional[asyncio.Task[None]] = None

    def gate(self, prompt: str) -> _Gate:
        """The turn of ``prompt`` calls a tool that stays open until the gate opens."""
        return self.gates.setdefault(prompt, _Gate())

    def build_agent(self) -> AsyncBaseOrchestrator:
        @tool
        async def wait_at_gate(prompt: str) -> str:
            """Wait."""
            await self.gates[prompt].pass_through()
            return "done"

        async def stream(
            messages: Messages, *args: Any, **kwargs: Any
        ) -> AsyncGenerator[StreamEvent, None]:
            assert _unpaired_tool_blocks(messages) == []
            last: Any = messages[-1]["content"][0]
            prompt = last.get("text", "")
            if prompt:
                self.started.append(prompt)
            if prompt in self.model_gates:
                await self.model_gates[prompt].pass_through()
            if prompt in self.fail:
                raise RuntimeError("the model failed")
            yield {"messageStart": {"role": "assistant"}}
            if prompt in self.gates:
                call: Any = {"toolUseId": f"call of {prompt}", "name": "wait_at_gate"}
                arguments = json.dumps({"prompt": prompt})
                yield {"contentBlockStart": {"start": {"toolUse": call}}}
                yield {"contentBlockDelta": {"delta": {"toolUse": {"input": arguments}}}}
            else:
                yield {"contentBlockDelta": {"delta": {"text": f"answer to {prompt or 'tool'}"}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use" if prompt in self.gates else "end_turn"}}

        model = mock.create_autospec(Model, spec_set=True, instance=True)
        model.stream.side_effect = stream
        agent = AsyncBaseOrchestrator(
            "P",
            model=model,
            custom_tools=[wait_at_gate],
            hooks=[ConversationHookProvider(self.repository)],
        )
        agent.callback_handler = lambda **kwargs: None
        return agent

    def streaming_agent(self) -> AsyncBaseOrchestrator:
        agent = self.build_agent()
        agent._conversation_turns = self.handler._conversation_turns
        return agent

    def start_worker(self) -> None:
        async def ready_agent() -> AsyncBaseOrchestrator:
            return self.agent

        self.worker = asyncio.create_task(self.handler.start_processing(ready_agent))

    async def stop_worker(self) -> None:
        if self.worker is not None:
            self.worker.cancel()
            await self.worker

    async def submit(self, prompt: str, user: Optional[str] = "user-a") -> str:
        return await self.queue.submit_request(message=prompt, user_id=user)

    async def set_aside(self, count: int) -> None:
        """Wait until the worker has set ``count`` requests aside."""
        await _until(lambda: len(self.handler._set_aside) == count)

    async def reply(self, request_id: str) -> tuple[RequestStatus, str]:
        response = await self.queue.wait_for_response(request_id, timeout=10, poll_interval=0.01)
        assert response is not None
        return response.status, response.message

    def server(self, storage_dir: Path, agent: AsyncBaseOrchestrator) -> AgentRuntimeServer:
        """A server that streams with ``agent``, on the turns of the queue worker."""
        server = AgentRuntimeServer(
            agent_factory=lambda mcp_client, storage_dir, **kwargs: agent,
            storage_dir=str(storage_dir / "server"),
            mcp_client=mock.Mock(),
            streaming_config=StreamingConfig(),
        )
        server.request_handler = self.handler
        server.context = AgentRuntimeContext("workspace-1", "job-1", "agent-1")
        with mock.patch(f"{SERVER}.mcp_session_active", return_value=True):
            server._setup_concurrent_streaming()
        server.agent_ready_event.set()
        return server

    def stored(self, user: str = "user-a") -> Messages:
        entries = self.repository.conversations[MessageSourceType.USER.value].get(user, [])
        return [entry.message for entry in entries]

    def prompts(self, user: str = "user-a") -> list[str]:
        """The stored messages as text, a tool call as its id."""
        names = []
        for message in self.stored(user):
            block: Any = message["content"][0]
            kind = next(k for k in ("text", "toolUse", "toolResult") if k in block)
            names.append(block["text"] if kind == "text" else f"{kind} {block[kind]['toolUseId']}")
        return names


def _request(prompt: str, user: Optional[str]) -> ProcessMessageRequest:
    context = ConversationContext(user_id=user, a2a_context=A2AContext(context_id="chat-1"))
    return ProcessMessageRequest(prompt, context)


def _message(prompt: str, user: str = "user-a") -> dict[str, Any]:
    """The params of a message/stream request."""
    return {
        "message": {
            "role": "user",
            "kind": "message",
            "messageId": "message-1",
            "contextId": "chat-1",
            "parts": [{"kind": "text", "text": prompt}],
            "extensions": [A2A_SOURCE_INFORMATION_EXT],
            "metadata": {A2A_SOURCE_INFORMATION_EXT: {"onBehalfOfUser": user}},
        }
    }


def _stream(
    agent: AsyncBaseOrchestrator, prompt: str, user: Optional[str] = "user-a"
) -> "asyncio.Task[list[dict[str, Any]]]":
    async def frames() -> list[dict[str, Any]]:
        stream = agent.process_message_stream(_request(prompt, user), "conversation-1")
        return [frame async for frame in stream]

    return asyncio.create_task(frames())


def _ended(frames: list[dict[str, Any]]) -> tuple[str, Optional[str]]:
    """The state of the terminal frame and the text of its error."""
    (data,) = frames[-1]["status"]["message"]["parts"][0]["data"].values()
    return frames[-1]["status"]["state"], data.get("message")


@pytest.fixture(autouse=True)
def persist_error() -> Iterator[mock.AsyncMock]:
    with (
        mock.patch("agent_builder_sdk.streaming.response_persist_hook.get_a2a_manager"),
        mock.patch(PERSIST_ERROR, new=mock.AsyncMock()) as persist,
    ):
        yield persist


@pytest.fixture
async def chat(tmp_path: Path) -> AsyncIterator[_Conversations]:
    conversations = _Conversations(tmp_path)
    async with asyncio.timeout(30):
        yield conversations
        for gate in (*conversations.gates.values(), *conversations.model_gates.values()):
            gate.open.set()
        await conversations.stop_worker()


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


async def _run_what_can_run() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


async def _parked(task: "asyncio.Task[Any]") -> None:
    """Let ``task`` run until it waits for something that only the test can give."""
    await _run_what_can_run()
    assert not task.done()


async def test_a_stream_waits_for_the_queued_turn_and_the_history_stays_valid(
    chat: _Conversations,
) -> None:
    gate = chat.gate("migrate")
    chat.start_worker()
    queued = await chat.submit("migrate")
    await gate.reached.wait()

    stream = _stream(chat.streaming_agent(), "status?")
    await _parked(stream)
    assert chat.started == ["migrate"]

    gate.open.set()
    assert _ended(await stream) == ("completed", None)
    assert await chat.reply(queued) == (RequestStatus.COMPLETED, "answer to tool")
    assert chat.prompts() == [
        "migrate",
        "toolUse call of migrate",
        "toolResult call of migrate",
        "answer to tool",
        "status?",
        "answer to status?",
    ]
    assert _unpaired_tool_blocks(chat.stored()) == []


async def test_a_queued_request_waits_for_the_stream_while_other_conversations_go_on(
    chat: _Conversations,
) -> None:
    gate = chat.gate("migrate")
    stream = _stream(chat.streaming_agent(), "migrate")
    await gate.reached.wait()
    chat.start_worker()
    first = await chat.submit("first")
    second = await chat.submit("second")
    other = await chat.submit("other", user="user-b")

    assert (await chat.reply(other))[0] is RequestStatus.COMPLETED
    assert chat.started == ["migrate", "other"]

    gate.open.set()
    assert _ended(await stream) == ("completed", None)
    for request_id in (first, second):
        assert (await chat.reply(request_id))[0] is RequestStatus.COMPLETED
    assert chat.started == ["migrate", "other", "first", "second"]
    assert _unpaired_tool_blocks(chat.stored()) == []


async def test_a_newer_request_never_overtakes_the_one_that_was_set_aside(
    chat: _Conversations,
) -> None:
    """The stream ends while the worker takes the newer request from the queue."""
    turns, queue = chat.handler._conversation_turns, chat.queue.request_queue
    dequeue = queue.dequeue

    async def dequeue_as_the_stream_ends(timeout: Optional[float] = None) -> Any:
        request = await dequeue(timeout)
        if request is not None and request.message == "second":
            turns.end_stream("user-a")
        return request

    await turns.begin_stream("user-a")
    await chat.submit("first")
    await chat.submit("second")
    with mock.patch.object(queue, "dequeue", dequeue_as_the_stream_ends):
        taken = await asyncio.wait_for(chat.handler._next_turn(), 10)
    assert taken["message"] == "first"
    assert await queue.size() == 1
    assert await queue.peek() is None


async def test_a_user_who_streams_without_a_pause_does_not_block_a_queued_request(
    chat: _Conversations,
) -> None:
    gate = chat.gate("first")
    agent = chat.streaming_agent()
    first = _stream(agent, "first")
    await gate.reached.wait()
    chat.start_worker()
    queued = await chat.submit("queued")
    await chat.set_aside(1)

    gate.open.set()
    await first
    assert _ended(await _stream(agent, "second")) == ("completed", None)
    assert (await chat.reply(queued))[0] is RequestStatus.COMPLETED
    assert chat.started == ["first", "queued", "second"]


async def test_streams_go_on_while_the_worker_runs_the_turn_of_another_conversation(
    chat: _Conversations,
) -> None:
    gate, other_gate = chat.gate("first"), chat.gate("other")
    agent = chat.streaming_agent()
    first = _stream(agent, "first")
    await gate.reached.wait()
    chat.start_worker()
    queued = await chat.submit("queued")
    await chat.submit("other", user="user-b")
    await other_gate.reached.wait()

    gate.open.set()
    await first
    assert _ended(await _stream(agent, "second")) == ("completed", None)
    assert chat.started == ["first", "other", "second"]

    other_gate.open.set()
    assert (await chat.reply(queued))[0] is RequestStatus.COMPLETED


async def test_a_request_that_is_withdrawn_while_it_is_set_aside_never_runs(
    chat: _Conversations,
) -> None:
    await chat.handler._conversation_turns.begin_stream("user-a")
    chat.start_worker()
    withdrawn, kept = await chat.submit("withdrawn"), await chat.submit("kept")
    await chat.set_aside(2)
    await chat.queue.request_queue.update_request_status(withdrawn, RequestStatus.FAILED)

    chat.handler._conversation_turns.end_stream("user-a")
    assert (await chat.reply(kept))[0] is RequestStatus.COMPLETED
    assert chat.started == ["kept"]
    assert await chat.queue.get_request_status(withdrawn) is RequestStatus.FAILED


async def test_a_request_that_was_set_aside_keeps_its_place_for_the_next_process(
    chat: _Conversations,
) -> None:
    queue = chat.queue.request_queue
    first, _ = await chat.submit("first"), await chat.submit("second")
    assert await queue.dequeue() is not None
    await queue.set_aside(first)
    next_process = _Conversations(chat.storage_dir).queue.request_queue
    request = await next_process.dequeue()
    assert request is not None and request.message == "first"


async def test_only_a_request_that_was_dequeued_is_set_aside(chat: _Conversations) -> None:
    queue = chat.queue.request_queue
    request_id = await chat.submit("migrate")
    assert await queue.dequeue() is not None
    await queue.update_request_status(request_id, RequestStatus.FAILED)
    await queue.set_aside(request_id)
    assert await chat.queue.get_request_status(request_id) is RequestStatus.FAILED
    assert not await queue.resume(request_id)


async def test_a_queue_that_cannot_set_aside_still_runs_the_request_later(
    chat: _Conversations,
) -> None:
    class _OwnQueue(LocalRequestQueue):
        set_aside = RequestQueue.set_aside
        resume = RequestQueue.resume

    chat.queue.request_queue = _OwnQueue(str(chat.storage_dir / "own"))
    chat.handler.request_queue = chat.queue.request_queue
    await chat.handler._conversation_turns.begin_stream("user-a")
    chat.start_worker()
    request_id = await chat.submit("migrate")
    await chat.set_aside(1)
    chat.handler._conversation_turns.end_stream("user-a")
    assert (await chat.reply(request_id))[0] is RequestStatus.COMPLETED


async def test_two_users_stream_at_the_same_time(chat: _Conversations) -> None:
    gates = {user: chat.gate(f"turn of {user}") for user in ("user-a", "user-b")}
    streams = [_stream(chat.streaming_agent(), f"turn of {user}", user) for user in gates]
    for gate in gates.values():
        await gate.reached.wait()
    for gate in gates.values():
        gate.open.set()
    assert [_ended(await stream) for stream in streams] == [("completed", None)] * 2


async def test_a_second_stream_is_busy_at_once_while_the_first_runs_or_waits(
    chat: _Conversations, persist_error: mock.AsyncMock
) -> None:
    gate = chat.gate("migrate")
    chat.start_worker()
    await chat.submit("migrate")
    await gate.reached.wait()
    agent = chat.streaming_agent()
    first_gate = chat.gate("first")
    first = _stream(agent, "first")
    await _parked(first)

    assert _ended(await _stream(agent, "second")) == ("failed", BUSY)
    gate.open.set()
    await first_gate.reached.wait()
    assert _ended(await _stream(agent, "third")) == ("failed", BUSY)

    first_gate.open.set()
    assert _ended(await first) == ("completed", None)
    assert [call.args[1] for call in persist_error.await_args_list] == [BUSY, BUSY]
    assert _ended(await _stream(agent, "fourth")) == ("completed", None)
    assert chat.started == ["migrate", "first", "fourth"]


async def test_a_stream_that_waited_too_long_is_busy_and_leaves_the_conversation_free(
    chat: _Conversations,
) -> None:
    gate = chat.gate("migrate")
    chat.start_worker()
    await chat.submit("migrate")
    await gate.reached.wait()

    with mock.patch(WAIT_LIMIT, 0.01):
        assert _ended(await _stream(chat.streaming_agent(), "status?")) == ("failed", BUSY)

    gate.open.set()
    assert (await chat.reply(await chat.submit("next")))[0] is RequestStatus.COMPLETED
    assert chat.started == ["migrate", "next"]


async def test_a_stream_that_is_cancelled_while_it_waits_leaves_the_conversation_free(
    chat: _Conversations,
) -> None:
    gate = chat.gate("migrate")
    chat.start_worker()
    await chat.submit("migrate")
    await gate.reached.wait()
    stream = _stream(chat.streaming_agent(), "status?")
    await _parked(stream)
    stream.cancel()
    await asyncio.wait({stream})

    gate.open.set()
    assert (await chat.reply(await chat.submit("next")))[0] is RequestStatus.COMPLETED
    assert chat.started == ["migrate", "next"]


@pytest.mark.parametrize("end", ["model error", "turn timeout", "cancel", "close"])
async def test_every_end_of_a_stream_frees_its_conversation(
    chat: _Conversations, end: str
) -> None:
    gate = chat.gate("migrate")
    agent = chat.streaming_agent()
    if end == "model error":
        chat.fail.add("migrate")
        assert _ended(await _stream(agent, "migrate"))[0] == "failed"
    elif end == "turn timeout":
        config = StreamingConfig(turn_timeout_seconds=0.05)
        stream = agent.process_message_stream(_request("migrate", "user-a"), "c", config)
        assert _ended([frame async for frame in stream])[0] == "failed"
    elif end == "cancel":
        task = _stream(agent, "migrate")
        await gate.reached.wait()
        task.cancel()
        await asyncio.wait({task})
    else:
        stream = agent.process_message_stream(_request("migrate", "user-a"), "c")
        await anext(stream)
        await stream.aclose()

    chat.start_worker()
    assert (await chat.reply(await chat.submit("next")))[0] is RequestStatus.COMPLETED
    assert _ended(await _stream(agent, "again")) == ("completed", None)


@pytest.mark.skipif(
    tuple(int(n) for n in version("strands-agents").split(".")[:2]) < (1, 71),
    reason="earlier versions do not close the tools of a stream that is closed",
)
@pytest.mark.parametrize("leaves", ["between two frames", "while a frame is sent"])
async def test_a_client_that_leaves_ends_the_turn_before_the_conversation_is_free(
    chat: _Conversations, tmp_path: Path, leaves: str
) -> None:
    """The client leaves at a frame that one tool sends while another tool of the turn runs."""
    tool_runs, at_frame, may_clean_up = asyncio.Event(), asyncio.Event(), asyncio.Event()
    log: list[str] = []

    @tool
    async def deploy() -> str:
        """Deploy."""
        try:
            tool_runs.set()
            await asyncio.Event().wait()
        finally:
            await may_clean_up.wait()
            log.append("the old turn cleaned up")
        return ""

    @tool(name="send_message_to_subagent_and_relay")
    async def relay() -> AsyncGenerator[dict[str, str], None]:
        """Relay."""
        await tool_runs.wait()
        yield {"data": "relayed"}
        await asyncio.Event().wait()

    async def stream(*args: Any, **kwargs: Any) -> AsyncGenerator[StreamEvent, None]:
        yield {"messageStart": {"role": "assistant"}}
        for name in ("deploy", "send_message_to_subagent_and_relay"):
            call: Any = {"toolUseId": name, "name": name}
            yield {"contentBlockStart": {"start": {"toolUse": call}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": "{}"}}}}
            yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use"}}

    agent = chat.streaming_agent()
    agent.tool_registry.process_tools([deploy, relay])
    agent.model.stream.side_effect = stream  # type: ignore[attr-defined]

    async def read_and_leave() -> None:
        frames = agent.process_message_stream(_request("migrate", "user-a"), "conversation-1")
        async for frame in frames:
            if "relayed" in json.dumps(frame, default=str):
                break
        at_frame.set()
        await cast(AsyncGenerator[Any, None], frames).aclose()

    async def leave_while_a_frame_is_sent() -> None:
        async def send(message: Any) -> None:
            if b"relayed" in message.get("body", b""):
                at_frame.set()
                await asyncio.Event().wait()

        async def receive() -> dict[str, str]:
            await at_frame.wait()
            return {"type": "http.disconnect"}

        server = chat.server(tmp_path, agent)
        response = await server._handle_streaming(_message("migrate"))
        await response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)

    gc.disable()  # a conversation that only the garbage collector frees is not free
    try:
        client = asyncio.create_task(
            read_and_leave() if leaves == "between two frames" else leave_while_a_frame_is_sent()
        )
        await at_frame.wait()
        await _run_what_can_run()
        chat.start_worker()
        queued = await chat.submit("next")
        await chat.set_aside(1)
        assert chat.started == []
        may_clean_up.set()
        assert (await chat.reply(queued))[0] is RequestStatus.COMPLETED
        await client
    finally:
        may_clean_up.set()
        gc.enable()
    assert log == ["the old turn cleaned up"] and chat.started == ["next"]


async def test_a_failed_queued_turn_frees_its_conversation(chat: _Conversations) -> None:
    chat.fail.add("migrate")
    chat.start_worker()
    assert (await chat.reply(await chat.submit("migrate")))[0] is RequestStatus.FAILED
    assert _ended(await _stream(chat.streaming_agent(), "next")) == ("completed", None)


async def test_a_request_without_a_valid_context_fails_alone(chat: _Conversations) -> None:
    class _NoContextOnce(QueueRequestHandler):
        async def receive_request(self) -> Optional[dict[str, Any]]:
            received = await super().receive_request()
            if received and received["message"] == "bad":
                del received["context"]
            return received

    chat.handler = _NoContextOnce(chat.queue.request_queue, chat.queue.response_store)
    chat.start_worker()
    bad, good = await chat.submit("bad"), await chat.submit("good")
    assert (await chat.reply(bad))[0] is RequestStatus.FAILED
    assert (await chat.reply(good))[0] is RequestStatus.COMPLETED


async def test_a_worker_that_stops_during_a_turn_frees_its_conversation(
    chat: _Conversations,
) -> None:
    gate = chat.gate("migrate")
    chat.start_worker()
    await chat.submit("migrate")
    await gate.reached.wait()
    stream = _stream(chat.streaming_agent(), "next")
    await _parked(stream)
    await chat.stop_worker()
    assert _ended(await stream) == ("completed", None)


async def test_a_handler_with_its_own_source_receives_nothing_while_a_request_waits(
    chat: _Conversations,
) -> None:
    """The subclass keeps the sender of the request that it received last, and replies to it."""
    inbox = [("user-b", "other"), ("user-a", "migrate")]
    replies: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    class _OwnInbox(QueueRequestHandler):
        async def receive_request(self) -> Optional[dict[str, Any]]:
            await asyncio.sleep(0)
            if not inbox:
                return None
            self.user, prompt = inbox.pop()
            context = RequestContext(context_id="chat-1", user_id=self.user, sender="ATX_CHAT")
            return {"request_id": "1", "message": prompt, "context": context, "transaction_id": None}

        async def store_response(self, message: str, *args: Any, **kwargs: Any) -> bool:
            await replies.put((self.user, message))
            return True

    chat.handler = _OwnInbox(None, None)  # type: ignore[arg-type]
    await chat.handler._conversation_turns.begin_stream("user-a")
    chat.start_worker()
    await chat.set_aside(1)
    chat.handler._conversation_turns.end_stream("user-a")
    assert await replies.get() == ("user-a", "answer to migrate")
    assert await replies.get() == ("user-b", "answer to other")


async def test_a_request_that_stores_nothing_runs_beside_the_stream(chat: _Conversations) -> None:
    gate = chat.gate("migrate")
    stream = _stream(chat.streaming_agent(), "migrate")
    await gate.reached.wait()
    chat.start_worker()
    waits = await chat.submit("waits")
    await chat.set_aside(1)
    step = await chat.queue.submit_request(message="step", user_id="user-a", persist=False)
    assert await chat.reply(step) == (RequestStatus.COMPLETED, "answer to step")

    gate.open.set()
    assert _ended(await stream) == ("completed", None)
    assert (await chat.reply(waits))[0] is RequestStatus.COMPLETED
    assert chat.started == ["migrate", "step", "waits"]
    assert _unpaired_tool_blocks(chat.stored()) == []


async def test_a_handler_that_only_wraps_receive_request_goes_on_with_other_users(
    chat: _Conversations,
) -> None:
    class _Wrapped(QueueRequestHandler):
        async def receive_request(self) -> Optional[dict[str, Any]]:
            return await super().receive_request()

    chat.handler = _Wrapped(chat.queue.request_queue, chat.queue.response_store)
    await chat.handler._conversation_turns.begin_stream("user-a")
    chat.start_worker()
    await chat.submit("waits")
    await chat.set_aside(1)
    other = await chat.submit("other", user="user-b")
    assert (await chat.reply(other))[0] is RequestStatus.COMPLETED


async def test_a_request_that_stores_nothing_leaves_the_conversation_free(
    chat: _Conversations,
) -> None:
    """The stream ends while the worker takes the request, so the worker held its conversation."""
    turns, queue = chat.handler._conversation_turns, chat.queue.request_queue
    dequeue = queue.dequeue

    async def dequeue_as_the_stream_ends(timeout: Optional[float] = None) -> Any:
        request = await dequeue(timeout)
        if request is not None and request.message == "step":
            turns.end_stream("user-a")
        return request

    await turns.begin_stream("user-a")
    await chat.submit("waits")
    await chat.queue.submit_request(message="step", user_id="user-a", persist=False)
    with mock.patch.object(queue, "dequeue", dequeue_as_the_stream_ends):
        taken = await asyncio.wait_for(chat.handler._next_turn(), 10)
    assert taken["message"] == "step"
    with mock.patch(WAIT_LIMIT, 0):
        await turns.begin_stream("user-a")


async def test_requests_that_were_set_aside_run_after_the_process_was_killed(
    chat: _Conversations, tmp_path: Path
) -> None:
    await chat.handler._conversation_turns.begin_stream("user-a")
    first, second = await chat.submit("first"), await chat.submit("second")
    chat.start_worker()
    await chat.set_aside(2)
    assert await chat.queue.get_request_status(first) is RequestStatus.PENDING
    assert await chat.queue.request_queue.size() == 2

    shutil.copytree(tmp_path / "queue", tmp_path / "after the kill" / "queue")
    restarted = _Conversations(tmp_path / "after the kill")
    restarted.start_worker()
    for request_id in (first, second):
        assert (await restarted.reply(request_id))[0] is RequestStatus.COMPLETED
    await restarted.stop_worker()
    assert restarted.started == ["first", "second"]


async def test_a_worker_that_stopped_takes_no_conversation(chat: _Conversations) -> None:
    await chat.handler._conversation_turns.begin_stream("user-a")
    chat.start_worker()
    await chat.submit("migrate")
    await chat.set_aside(1)
    await chat.stop_worker()
    chat.handler._conversation_turns.end_stream("user-a")
    assert _ended(await _stream(chat.streaming_agent(), "next")) == ("completed", None)
    assert chat.started == ["next"]


async def test_a_users_stream_does_not_wait_for_a_notification_turn(
    chat: _Conversations,
) -> None:
    gate = chat.model_gates["task done"] = _Gate()
    chat.start_worker()
    notification = await chat.submit("task done", user=None)
    await gate.reached.wait()

    assert _ended(await _stream(chat.streaming_agent(), "status?")) == ("completed", None)

    gate.open.set()
    assert (await chat.reply(notification))[0] is RequestStatus.COMPLETED
    assert chat.prompts() == ["status?", "answer to status?"]


async def test_a_stream_without_a_user_waits_for_a_notification_turn(
    chat: _Conversations,
) -> None:
    gate = chat.gate("task done")
    chat.start_worker()
    await chat.submit("task done", user=None)
    await gate.reached.wait()
    stream = _stream(chat.streaming_agent(), "wake up", user=None)
    await _parked(stream)
    gate.open.set()
    assert _ended(await stream) == ("completed", None)
    assert chat.started == ["task done", "wake up"]


async def test_the_server_gives_its_streaming_agents_the_turns_of_its_queue_worker(
    chat: _Conversations, tmp_path: Path
) -> None:
    server = chat.server(tmp_path, chat.build_agent())
    agent = await server._get_agent_for_streaming("user-a", MessageSourceType.USER)
    assert agent._conversation_turns is chat.handler._conversation_turns

    server.request_handler = mock.Mock(spec=RequestHandler)
    agent = await server._get_agent_for_streaming("user-b", MessageSourceType.USER)
    assert agent._conversation_turns is None


async def test_random_starts_cancels_and_ends_never_overlap_and_never_block(
    chat: _Conversations,
) -> None:
    """Every conversation gets a mix of queued turns and streams, some of them cancelled. At the
    end each request has its reply and each conversation takes a turn: the model of the tests
    refuses a history with an unpaired tool block."""
    import random

    rng = random.Random(7)
    users = ["user-a", "user-b", "user-c"]
    agents = {user: chat.streaming_agent() for user in users}
    chat.start_worker()
    requests: list[str] = []
    streams: list["asyncio.Task[list[dict[str, Any]]]"] = []
    for i in range(60):
        user = rng.choice(users)
        prompt = f"turn {i}"
        if rng.random() < 0.7:
            chat.gate(prompt)
        if rng.random() < 0.4:
            requests.append(await chat.submit(prompt, user))
        else:
            streams.append(_stream(agents[user], prompt, user))
        for _ in range(rng.randrange(8)):
            await asyncio.sleep(0)
        if streams and rng.random() < 0.3:
            rng.choice(streams).cancel()
        for gate in rng.sample(list(chat.gates.values()), k=len(chat.gates) // 2):
            gate.open.set()
    for gate in chat.gates.values():
        gate.open.set()

    for request_id in requests:
        assert (await chat.reply(request_id))[0] is RequestStatus.COMPLETED
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.gather(*streams, return_exceptions=True)
    for user in users:
        assert _ended(await _stream(agents[user], "last", user)) == ("completed", None)
