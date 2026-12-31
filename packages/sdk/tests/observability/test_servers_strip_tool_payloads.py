# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""ATX_OTEL_STRIP_TOOL_PAYLOADS alone must be enough on every SDK server."""

import asyncio
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from agent_builder_sdk import cli, fastapi_server, subagent_server
from agent_builder_sdk.orchestrator_strands import _base_agent_server
from agent_builder_sdk.server import agent_runtime_server, stateless_agent_runtime_server


@pytest.mark.parametrize(
    ("module", "server_class"),
    [
        (agent_runtime_server, agent_runtime_server.AgentRuntimeServer),
        (stateless_agent_runtime_server, stateless_agent_runtime_server.StatelessAgentRuntimeServer),
    ],
)
def test_runtime_server_does_not_start_when_payloads_cannot_be_stripped(
    module: Any, server_class: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "has_mde_environment", lambda: False)
    server = server_class(agent_factory=mock.Mock(), storage_dir=str(tmp_path))
    strip = mock.Mock(side_effect=ImportError("no ADOT"))
    monkeypatch.setattr(module, "strip_tool_payloads", strip)

    with pytest.raises(ImportError, match="no ADOT"), TestClient(server.app):
        pass

    strip.side_effect = None
    with TestClient(server.app) as client:
        assert client.get("/ping").status_code == 200


@pytest.mark.parametrize(
    ("module", "start"),
    [
        (fastapi_server, fastapi_server.start_api_server),
        (subagent_server, subagent_server.start_subagent_api_server),
    ],
)
def test_legacy_server_does_not_start_when_payloads_cannot_be_stripped(
    module: Any, start: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = mock.Mock()
    monkeypatch.setattr(module.uvicorn, "run", run)
    monkeypatch.setattr(module, "strip_tool_payloads", mock.Mock(side_effect=ImportError("no ADOT")))

    with pytest.raises(ImportError, match="no ADOT"):
        start(mock.Mock())

    run.assert_not_called()


@pytest.mark.parametrize("module", [cli, _base_agent_server])
def test_queue_server_strips_payloads_in_the_agent_process(
    module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """These servers run the agent in the parent of the API server process."""
    process, refresher = mock.Mock(), mock.Mock()
    monkeypatch.setattr(module, "Process", process)
    monkeypatch.setattr(module, "get_auth_token_refresher", refresher)
    strip = mock.Mock(side_effect=ImportError("no ADOT"))
    monkeypatch.setattr(module, "strip_tool_payloads", strip)
    monkeypatch.setattr("sys.argv", ["agent"])

    with pytest.raises(ImportError, match="no ADOT"):
        if module is cli:
            asyncio.run(cli.main())
        else:
            _base_agent_server.BaseAgentServer(system_prompt="x")

    process.assert_not_called()
    refresher.assert_not_called()
