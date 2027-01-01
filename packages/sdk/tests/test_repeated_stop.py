# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Stop requests that repeat or overlap, and what a stop does with agents that have ended."""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import httpx
import pytest

from agent_builder_sdk.agentic_framework import agent_lifecycle
from agent_builder_sdk.server import agent_runtime_server
from agent_builder_sdk.server.agent_runtime_server import AgentRuntimeServer
from agent_builder_sdk.server.server_models import AgentRuntimeContext

STOP = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "atx_agent/stop",
    "params": {"agentInstanceId": "orch", "jobMetadata": {"workspaceId": "ws", "jobId": "job"}},
}
STOP_EVENT = {
    "type": "OrchAgentStopEvent",
    "detail": json.dumps(
        {
            "workspaceId": "ws",
            "jobId": "job",
            "orchAgentInstanceId": "orch",
            "newStatus": "STOPPING",
        }
    ),
}


class StubClient:
    """The service: it knows the status of each subagent and records each call."""

    def __init__(self, **subagents: str) -> None:
        self.subagents = subagents
        self.calls: list[str] = []
        self.failures = 0
        self.delay = 0.0
        self.on_call: Callable[[str], None] = lambda call: None

    def _record(self, call: str) -> None:
        self.calls.append(call)
        self.on_call(call)
        time.sleep(self.delay)

    def list_agent_instances(self, **_request: Any) -> dict[str, Any]:
        self._record("list")
        return {
            "agentInstanceSummaries": [
                {"agentInstanceId": name, "agentType": "SUB_AGENT", "agentInstanceStatus": status}
                for name, status in self.subagents.items()
            ]
        }

    def stop_agent(self, *, agentInstanceId: str, **_request: Any) -> dict[str, Any]:
        self._record(f"stop {agentInstanceId}")
        self.subagents[agentInstanceId] = "STOPPED"
        return {}

    def update_agent_instance(self, *, agentInstanceStatus: str, **_request: Any) -> dict[str, Any]:
        self._record(f"orchestrator {agentInstanceStatus}")
        if self.failures:
            self.failures -= 1
            raise RuntimeError("service unavailable")
        return {}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> StubClient:
    client = StubClient(live="RUNNING")
    manager = agent_lifecycle.AgentInstanceManager(
        workspace_id="ws", job_id="job", agent_instance_id="orch", client=client
    )
    monkeypatch.setattr(manager, "_inject_request_context", lambda request: request)
    monkeypatch.setattr(agent_lifecycle, "get_agent_instance_manager", lambda: manager)
    return client


@pytest.fixture
def server(client: StubClient, tmp_path: Path) -> AgentRuntimeServer:
    """A server that is set up, with a final checkpoint that takes a moment."""
    server = AgentRuntimeServer(
        agent_factory=lambda mcp_client, storage_dir: mock.Mock(), storage_dir=str(tmp_path)
    )
    server.initialized = True

    def force_checkpoint() -> bool:
        client.calls.append("checkpoint")
        time.sleep(0.05)
        return True

    server.checkpoint_service.manager = mock.Mock(force_checkpoint=force_checkpoint)
    return server


def _request(method: str) -> dict[str, Any]:
    job = {"workspaceId": "ws", "jobId": "job"}
    params = {
        "agentInstanceId": "orch",
        "jobMetadata": job,
        "invocationContext": {"jobMetadata": job},
    }
    return {**STOP, "method": f"atx_agent/{method}", "params": params}


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def test_repeated_stops_get_the_result_of_the_first(
    server: AgentRuntimeServer, client: StubClient
) -> None:
    replies = await asyncio.gather(*(server.handle_jsonrpc(STOP) for _ in range(3)))
    replies.append(await server.handle_jsonrpc(STOP))

    assert client.calls == ["checkpoint", "list", "stop live", "list", "orchestrator STOPPED"]
    message = replies[0]["result"]["message"]
    assert message == "Stopped the orchestration agent. Stopped 1 subagent(s)"
    assert all(reply == replies[0] for reply in replies)


async def test_failed_stop_can_be_tried_again(
    server: AgentRuntimeServer, client: StubClient
) -> None:
    client.failures = 3  # all attempts of the first stop
    with mock.patch("tenacity.nap.time.sleep"):
        first, second = await asyncio.gather(
            server.handle_jsonrpc(STOP), server.handle_jsonrpc(STOP)
        )

    assert first["result"]["message"].startswith("Failed to stop the orchestration agent.")
    assert second["result"]["message"] == "Stopped the orchestration agent. Stopped 0 subagent(s)"
    assert client.calls.count("checkpoint") == 1
    assert client.calls.count("stop live") == 1


async def test_stop_that_raises_lets_the_next_one_run(
    server: AgentRuntimeServer, client: StubClient
) -> None:
    with mock.patch.object(client, "list_agent_instances", side_effect=RuntimeError("no list")):
        first = await server.handle_jsonrpc(STOP)
    second = await asyncio.wait_for(server.handle_jsonrpc(STOP), 5)

    assert first["error"]["message"] == "no list"
    assert second["result"]["message"] == "Stopped the orchestration agent. Stopped 1 subagent(s)"


@pytest.mark.parametrize("path", ["rpc", "event"])
async def test_ended_subagents_are_not_stopped_again(
    server: AgentRuntimeServer, client: StubClient, path: str
) -> None:
    client.subagents = {
        "done": "COMPLETED",
        "failed": "FAILED",
        "stopped": "STOPPED",
        "idle": "IDLE",
        "silent": "UNRESPONSIVE",
    }
    if path == "rpc":
        await server.handle_stop(STOP["params"])
    else:
        await server.handle_mde_notification(STOP_EVENT)

    assert client.calls == ["list", "stop idle", "stop silent", "list", "orchestrator STOPPED"]


@pytest.mark.parametrize("path", ["rpc", "event"])
@pytest.mark.parametrize("second_list", ["works", "fails"])
async def test_stop_reaches_a_subagent_that_a_running_turn_starts(
    server: AgentRuntimeServer, client: StubClient, path: str, second_list: str
) -> None:
    def on_call(call: str) -> None:
        if call == "stop live":
            client.subagents["new"] = "RUNNING"
        if client.calls.count("list") == 2 and second_list == "fails":
            client.on_call = lambda call: None
            raise RuntimeError("service unavailable")

    client.on_call = on_call
    if path == "rpc":
        await server.handle_stop(STOP["params"])
    else:
        await server.handle_mde_notification(STOP_EVENT)

    new = ["stop new", "list"] if second_list == "works" else []
    assert client.calls == ["list", "stop live", "list", *new, "orchestrator STOPPED"]


@pytest.mark.parametrize("name", ["message_processor_task", "_initialization_task"])
async def test_stop_goes_on_when_a_cancelled_task_hangs(
    server: AgentRuntimeServer,
    client: StubClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
) -> None:
    """Code of the agent, such as a tool that closes a connection, can hang after the cancel."""
    monkeypatch.setattr(agent_runtime_server, "_CANCEL_TIMEOUT_SECONDS", 0.05)
    release = asyncio.Event()

    async def hang() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await release.wait()

    task = asyncio.create_task(hang())
    await asyncio.sleep(0)
    setattr(server, name, task)
    reply = await asyncio.wait_for(server.handle_jsonrpc(STOP), 5)
    release.set()
    await asyncio.wait({task})

    assert reply["result"]["message"].startswith("Stopped the orchestration agent.")
    assert client.calls[0] == "checkpoint"
    assert "still runs" in caplog.text


@pytest.mark.parametrize("path", ["rpc", "event"])
async def test_ping_is_answered_while_the_stop_calls_run(
    server: AgentRuntimeServer, client: StubClient, path: str
) -> None:
    client.delay = 0.2
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        body = STOP if path == "rpc" else STOP_EVENT
        stop = asyncio.create_task(http.post("/invocations", json=body))
        await _until(lambda: "list" in client.calls)
        ping = await http.get("/ping")
        assert not stop.done()
        reply = (await stop).json()

    assert ping.json() == {"status": "HealthyBusy"}
    message = (reply["result"] if path == "rpc" else reply)["message"]
    assert message.startswith("Stopped the orchestration agent")


async def test_stop_and_stop_event_do_not_overlap(
    server: AgentRuntimeServer, client: StubClient
) -> None:
    client.delay = 0.05
    await asyncio.gather(
        server.handle_stop(STOP["params"]), server.handle_mde_notification(STOP_EVENT)
    )

    one_stop = ["list", "stop live", "list", "orchestrator STOPPED"]
    assert client.calls == [*one_stop, "list", "orchestrator STOPPED"]


@pytest.mark.parametrize("read", ["first read", "wait for the invoke"])
async def test_setup_gets_the_status_that_a_stop_event_leaves(
    server: AgentRuntimeServer, client: StubClient, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    def get_agent_status(*_args: str) -> str:
        return "STOPPED" if "orchestrator STOPPED" in client.calls else "INVOKED"

    monkeypatch.setattr(agent_lifecycle, "get_agent_status", get_agent_status)
    monkeypatch.setattr(agent_runtime_server, "get_agent_status", get_agent_status)
    server.context = AgentRuntimeContext(workspace_id="ws", job_id="job", agent_instance_id="orch")
    client.delay = 0.05
    event = asyncio.create_task(server.handle_mde_notification(STOP_EVENT))
    await _until(lambda: "list" in client.calls)
    if read == "first read":
        status = await server._get_agent_status_with_retry()
    else:
        status = await agent_lifecycle.wait_for_agent_non_invoking("ws", "job", "orch")
    await event

    assert status == "STOPPED"


async def test_stop_does_not_wait_for_the_shared_thread_pool(
    server: AgentRuntimeServer, client: StubClient
) -> None:
    """Sync tools run in the shared pool and can fill it. The stop keeps the caller's context."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    release = threading.Event()
    tool = loop.run_in_executor(None, release.wait, 10)
    request_id: ContextVar[str] = ContextVar("request_id", default="none")
    request_id.set("request-1")
    seen: list[str] = []
    client.on_call = lambda call: seen.append(request_id.get())
    try:
        await asyncio.wait_for(server.handle_stop(STOP["params"]), 5)
    finally:
        release.set()
        await tool

    assert set(seen) == {"request-1"}


@pytest.mark.parametrize("method", ["healthcheck", "restore", "stop"])
@pytest.mark.parametrize("stop_fails", [False, True])
async def test_setup_waits_for_a_stop_that_runs(
    server: AgentRuntimeServer, client: StubClient, method: str, stop_fails: bool
) -> None:
    """A setup that starts behind the cleanup of a stop would go on after the stop. A repeated stop
    needs a setup only when the first one failed: it can carry a newer token."""
    server.initialized = False
    server.context = AgentRuntimeContext(workspace_id="ws", job_id="job", agent_instance_id="orch")
    client.delay = 0.05
    client.failures = 3 if stop_fails else 0
    with mock.patch("tenacity.nap.time.sleep"), mock.patch.object(
        server, "initialize_agent", side_effect=lambda token: client.calls.append("setup")
    ):
        stop = asyncio.create_task(server.handle_jsonrpc(STOP))
        await _until(lambda: "list" in client.calls)
        await server.ensure_initialized(_request(method))
        calls = list(client.calls)
        await stop

    if method == "stop" and not stop_fails:
        assert calls[-1] == "orchestrator STOPPED"
    else:
        assert calls[-2:] == ["orchestrator STOPPED", "setup"]


@pytest.mark.parametrize("method", ["restore", "invoke"])
@pytest.mark.parametrize("during_the_stop", [False, True])
async def test_stop_after_a_restore_is_a_new_stop(
    server: AgentRuntimeServer, client: StubClient, method: str, during_the_stop: bool
) -> None:
    client.delay = 0.05
    stop = asyncio.create_task(server.handle_jsonrpc(STOP))
    if during_the_stop:
        await _until(lambda: "list" in client.calls)
    else:
        await stop
    await server.ensure_initialized(_request(method))
    await stop
    client.subagents["later"] = "RUNNING"
    client.calls.clear()
    await server.handle_jsonrpc(STOP)

    assert client.calls == ["list", "stop later", "list", "orchestrator STOPPED"]
