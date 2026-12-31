# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A request after a stop can set the agent up again in the same container."""

import asyncio
import threading
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import httpx
import pytest

from agent_builder_sdk.server import agent_runtime_server as module


@pytest.fixture
def make_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., tuple[module.AgentRuntimeServer, httpx.AsyncClient]]:
    # The initialization writes these; monkeypatch restores them after the test.
    for name in ("WORKSPACE_ID", "JOB_ID", "AGENT_INSTANCE_ID"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("STAGE", "beta")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    for name in (
        "MCPClientFactory",
        "JobManager",
        "get_agentic_api_client",
        "get_auth_token_refresher",
        "get_subagent_instances",
        "set_agent_running",
        "shutdown_base_orchestrator_agent_instance",
    ):
        monkeypatch.setattr(module, name, mock.MagicMock())

    def make(
        factory: Callable[[Any, str], Any], statuses: list[str]
    ) -> tuple[module.AgentRuntimeServer, httpx.AsyncClient]:
        monkeypatch.setattr(module, "get_agent_status", mock.Mock(side_effect=statuses))
        server = module.AgentRuntimeServer(agent_factory=factory, storage_dir=str(tmp_path))
        transport = httpx.ASGITransport(app=server.app)
        return server, httpx.AsyncClient(transport=transport, base_url="http://test")

    return make


async def _send(client: httpx.AsyncClient, method: str) -> None:
    job = {"workspaceId": "ws", "jobId": "job"}
    params = {
        "agentInstanceId": "agent",
        "jobMetadata": job,
        "invocationContext": {"jobMetadata": job},
    }
    request = {"jsonrpc": "2.0", "id": "1", "method": f"atx_agent/{method}", "params": params}
    response = await client.post("/invocations", json=request)
    assert response.json()["error"] is None


async def _wait_initialized(server: module.AgentRuntimeServer) -> None:
    async with asyncio.timeout(5):
        while not server.initialized:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("status", "method"),
    [("STOPPED", "healthcheck"), ("RUNNING", "restore"), ("INVOKED", "restore")],
)
async def test_setup_after_a_stop_during_invoking(
    make_client: Any, monkeypatch: pytest.MonkeyPatch, status: str, method: str
) -> None:
    waiting = asyncio.Event()

    async def wait_forever(*args: Any) -> None:
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(module, "wait_for_agent_non_invoking", wait_forever)
    server, client = make_client(lambda mcp, storage: mock.Mock(), ["INVOKING", status])
    async with client:
        await _send(client, "healthcheck")
        await asyncio.wait_for(waiting.wait(), 5)
        await _send(client, "stop")
        assert not server.initialized

        await _send(client, method)
        await _wait_initialized(server)


async def test_setup_after_a_stop_waits_for_the_build_that_still_runs(make_client: Any) -> None:
    """A stop cannot end a factory call in its thread, and two calls must not overlap."""
    building, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def factory(mcp_client: Any, storage_dir: str) -> Any:
        calls.append("start")
        building.set()
        release.wait(timeout=5)
        calls.append("end")
        return mock.Mock()

    server, client = make_client(factory, ["RUNNING", "RUNNING"])
    async with client:
        await _send(client, "healthcheck")
        assert await asyncio.to_thread(building.wait, 5)
        await _send(client, "stop")

        await _send(client, "restore")
        await asyncio.sleep(0.05)
        assert calls == ["start"]

        release.set()
        await _wait_initialized(server)
    assert calls == ["start", "end", "start", "end"]
