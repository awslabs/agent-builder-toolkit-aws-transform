# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A slow synchronous agent factory must not stop the server from answering (issue 69)."""

import asyncio
import threading
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

import httpx
import pytest

from agent_builder_sdk.server import agent_runtime_server, stateless_agent_runtime_server

RUNTIME = (agent_runtime_server, agent_runtime_server.AgentRuntimeServer)
STATELESS = (stateless_agent_runtime_server, stateless_agent_runtime_server.StatelessAgentRuntimeServer)


@pytest.mark.parametrize(("module", "server_class"), [RUNTIME, STATELESS])
@pytest.mark.parametrize("status", ["COMPLETED", "INVOKING"])
async def test_server_answers_while_a_sync_factory_builds(
    module: ModuleType,
    server_class: Any,
    status: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/ping answers during the build, and a second request does not start another build.

    COMPLETED builds the agent inside the request, INVOKING in a background task.
    """
    # The initialization writes these; monkeypatch restores them after the test.
    for name in ("WORKSPACE_ID", "JOB_ID", "AGENT_INSTANCE_ID"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("STAGE", "beta")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    building, release = threading.Event(), threading.Event()
    released: list[bool] = []

    def factory(mcp_client: Any, storage_dir: str) -> Any:
        building.set()
        # On the event loop nothing could set the event, so the wait would time out.
        released.append(release.wait(timeout=5))
        return mock.Mock()

    monkeypatch.setattr(module, "get_agent_status", lambda *args: status)
    monkeypatch.setattr(
        module, "wait_for_agent_non_invoking", mock.AsyncMock(return_value="COMPLETED")
    )
    monkeypatch.setattr(module.MCPClientFactory, "setup_ab_mcp_client", lambda args: mock.Mock())
    monkeypatch.setattr(module, "get_agentic_api_client", mock.Mock())
    monkeypatch.setattr(module, "JobManager", mock.Mock())
    server = server_class(agent_factory=factory, storage_dir=str(tmp_path))
    invoke = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "atx_agent/invoke",
        "params": {
            "agentInstanceId": "agent",
            "invocationContext": {"jobMetadata": {"workspaceId": "ws", "jobId": "job"}},
        },
    }

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = asyncio.create_task(client.post("/invocations", json=invoke))
        assert await asyncio.to_thread(building.wait, 5)

        assert (await client.get("/ping")).json() == {"status": "HealthyBusy"}
        second = asyncio.create_task(client.post("/invocations", json=invoke))
        await asyncio.sleep(0.05)
        release.set()

        for response in (await first, await second):
            assert response.json()["error"] is None
        async with asyncio.timeout(5):
            while not server.initialized:
                await asyncio.sleep(0.01)
    assert released == [True]
