# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Sessions that start from one memory snapshot must not repeat random values."""

import random
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

import pytest
from opentelemetry.sdk.trace import TracerProvider

from agent_builder_sdk.server.agent_runtime_server import AgentRuntimeServer
from agent_builder_sdk.server.stateless_agent_runtime_server import StatelessAgentRuntimeServer

HEALTHCHECK = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "atx_agent/healthcheck",
    "params": {"agentInstanceId": "orch", "jobMetadata": {"workspaceId": "ws", "jobId": "job"}},
}


@pytest.fixture(autouse=True)
def keep_random_state() -> Iterator[None]:
    state = random.getstate()
    yield
    random.setstate(state)


@pytest.mark.parametrize("server_class", [AgentRuntimeServer, StatelessAgentRuntimeServer])
async def test_sessions_from_one_snapshot_draw_different_values(
    server_class: Any, tmp_path: Path
) -> None:
    snapshot = random.getstate()
    tracer = TracerProvider().get_tracer("test")
    values, trace_ids = set(), set()
    for _session in range(3):
        random.setstate(snapshot)
        server = server_class(
            agent_factory=lambda mcp_client, storage_dir: mock.Mock(), storage_dir=str(tmp_path)
        )
        with mock.patch.object(server, "initialize_agent"):
            await server.ensure_initialized(HEALTHCHECK)
        values.add(random.random())
        trace_ids.add(tracer.start_span("turn").get_span_context().trace_id)

    assert len(values) == 3
    assert len(trace_ids) == 3


async def test_a_seed_that_the_agent_sets_is_kept(tmp_path: Path) -> None:
    """Only the first request of a session draws a new seed, also while the setup still runs."""
    server = AgentRuntimeServer(
        agent_factory=lambda mcp_client, storage_dir: mock.Mock(), storage_dir=str(tmp_path)
    )
    with mock.patch.object(server, "initialize_agent", side_effect=lambda token: random.seed(7)):
        await server.ensure_initialized(HEALTHCHECK)
    with mock.patch.object(server, "initialize_agent"):
        await server.ensure_initialized(HEALTHCHECK)

    assert random.random() == random.Random(7).random()
