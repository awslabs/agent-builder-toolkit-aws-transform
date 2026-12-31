# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A stop during the initialization must be the last thing that happens to the agent status."""

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from agent_builder_sdk.server import agent_runtime_server, stateless_agent_runtime_server

RUNTIME = (agent_runtime_server, agent_runtime_server.AgentRuntimeServer)
STATELESS = (stateless_agent_runtime_server, stateless_agent_runtime_server.StatelessAgentRuntimeServer)


@pytest.mark.parametrize(("module", "server_class"), [RUNTIME, STATELESS])
@pytest.mark.parametrize("status", ["INVOKING", "IDLE", "INVOKED"])
@pytest.mark.parametrize("stop_during", ["wait", "build"])
async def test_agent_is_not_set_running_after_a_stop(
    module: Any,
    server_class: Any,
    status: str,
    stop_during: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INVOKING waits, then builds in the background; the other two build at once."""
    if stop_during == "wait" and status != "INVOKING":
        pytest.skip("only INVOKING waits")
    for name in ("WORKSPACE_ID", "JOB_ID", "AGENT_INSTANCE_ID"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("STAGE", "beta")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    events: list[str] = []
    waiting, invoked, building = asyncio.Event(), asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    async def wait_for_agent_non_invoking(*_args: str) -> str:
        waiting.set()
        if stop_during == "wait":
            await invoked.wait()
        return "INVOKED"

    def factory(mcp_client: Any, storage_dir: str) -> Any:
        loop.call_soon_threadsafe(building.set)
        time.sleep(0.2)
        events.append("built")
        return mock.Mock()

    monkeypatch.setattr(module, "get_agent_status", lambda *args: status)
    monkeypatch.setattr(module, "wait_for_agent_non_invoking", wait_for_agent_non_invoking)
    monkeypatch.setattr(module, "set_agent_running", lambda *args: events.append("running"))
    monkeypatch.setattr(module.MCPClientFactory, "setup_ab_mcp_client", lambda args: mock.Mock())
    monkeypatch.setattr(module, "get_agentic_api_client", mock.Mock())
    monkeypatch.setattr(module, "JobManager", mock.Mock())
    if module is agent_runtime_server:
        monkeypatch.setattr(module, "get_auth_token_refresher", mock.Mock())
        monkeypatch.setattr(module, "get_subagent_instances", lambda *args: [])
        monkeypatch.setattr(module, "shutdown_base_orchestrator_agent_instance", lambda: True)
    server = server_class(agent_factory=factory, storage_dir=str(tmp_path))

    async def call(method: str) -> dict[str, Any]:
        request = {
            "jsonrpc": "2.0",
            "id": "1",
            "method": method,
            "params": {
                "agentInstanceId": "agent",
                "jobMetadata": {"workspaceId": "ws", "jobId": "job"},
            },
        }
        await server.ensure_initialized(request)
        return await server.handle_jsonrpc(request)

    first = asyncio.create_task(call("atx_agent/healthcheck"))
    await asyncio.wait_for((waiting if stop_during == "wait" else building).wait(), timeout=5)
    stopped = await call("atx_agent/stop")
    events.append("stopped")
    invoked.set()
    await first
    await asyncio.sleep(0.4)  # longer than a build that a pending initialization would start

    assert stopped["error"] is None
    assert "running" not in events[events.index("stopped") :]
    if stop_during == "wait":
        assert events == ["stopped"]


async def test_stateless_server_builds_at_once_when_a_request_finds_invoking_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The server has no queue, so a message that arrives before the next poll needs the agent."""
    module = stateless_agent_runtime_server
    monkeypatch.setenv("STAGE", "beta")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr(module, "set_runtime_env_vars", mock.Mock())
    statuses = mock.Mock(side_effect=["INVOKING", "INVOKING", "INVOKED"])
    monkeypatch.setattr(module, "get_agent_status", statuses)
    fail = asyncio.Event()

    async def wait_for_agent_non_invoking(*_args: str) -> str:
        await fail.wait()
        raise RuntimeError("status call failed")

    wait = mock.Mock(side_effect=wait_for_agent_non_invoking)
    monkeypatch.setattr(module, "wait_for_agent_non_invoking", wait)
    monkeypatch.setattr(module, "set_agent_running", mock.Mock())
    monkeypatch.setattr(module.MCPClientFactory, "setup_ab_mcp_client", lambda args: mock.Mock())
    monkeypatch.setattr(module, "get_agentic_api_client", mock.Mock())
    monkeypatch.setattr(module, "JobManager", mock.Mock())
    server = module.StatelessAgentRuntimeServer(
        agent_factory=lambda mcp, storage: mock.Mock(), storage_dir=str(tmp_path)
    )
    server.context = mock.Mock(workspace_id="ws", job_id="job", agent_instance_id="agent")

    await server.initialize_agent()
    await server.initialize_agent()
    await asyncio.sleep(0)
    assert wait.call_count == 1
    assert not server.initialized

    await server.initialize_agent()
    assert server.initialized
    assert server.message_handler

    fail.set()
    await asyncio.sleep(0.01)
    assert "Background initialization failed" in caplog.text
