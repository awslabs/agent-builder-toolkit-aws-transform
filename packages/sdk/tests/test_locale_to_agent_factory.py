# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The servers give the user's locale to an agent factory that names a ``locale`` parameter."""

import functools
import logging
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Optional
from unittest import mock

import httpx
import pytest

from agent_builder_sdk.agent_factory import create_default_orchestrator
from agent_builder_sdk.interfaces import StreamingCapable
from agent_builder_sdk.orchestrator_strands.conversation.constants import MessageSourceType
from agent_builder_sdk.server import agent_runtime_server, stateless_agent_runtime_server
from agent_builder_sdk.streaming.config import StreamingConfig

RUNTIME = (agent_runtime_server, agent_runtime_server.AgentRuntimeServer)
STATELESS = (
    stateless_agent_runtime_server,
    stateless_agent_runtime_server.StatelessAgentRuntimeServer,
)
both_servers = pytest.mark.parametrize(
    ("module", "server_class"), [RUNTIME, STATELESS], ids=["runtime", "stateless"]
)
NOT_PASSED = "does not take a 'locale' argument"

Calls = list[dict[str, Any]]
Factory = Callable[..., Any]


@pytest.fixture(autouse=True)
def platform(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("WORKSPACE_ID", "JOB_ID", "AGENT_INSTANCE_ID"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("STAGE", "prod")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    for module, _ in (RUNTIME, STATELESS):
        monkeypatch.setattr(module, "get_agent_status", lambda *args: "COMPLETED")
        monkeypatch.setattr(
            module, "wait_for_agent_non_invoking", mock.AsyncMock(return_value="COMPLETED")
        )
        monkeypatch.setattr(
            module.MCPClientFactory, "setup_ab_mcp_client", lambda args: mock.Mock()
        )
        monkeypatch.setattr(module, "get_agentic_api_client", mock.Mock())
        monkeypatch.setattr(module, "JobManager", mock.Mock())


async def _invoke(server: Any, locale: Any) -> None:
    """Send the platform's invoke request and wait until the agent is built."""
    request = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "atx_agent/invoke",
        "params": {
            "agentInstanceId": "agent",
            "invocationContext": {
                "jobMetadata": {"workspaceId": "ws", "jobId": "job"},
                "userMetadata": {"accountId": "a", "invocationUserCurrentLocale": locale},
            },
        },
    }
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/invocations", json=request)
    assert response.json()["error"] is None
    if server._initialization_task:
        await server._initialization_task
    assert server.initialized


def _named(calls: Calls) -> Factory:
    def factory(mcp_client: Any, storage_dir: str, locale: Optional[str] = "default") -> Any:
        calls.append({"locale": locale})
        return mock.Mock()

    return factory


def _named_and_kwargs(calls: Calls) -> Factory:
    def factory(
        mcp_client: Any, storage_dir: str, *, locale: str = "default", **kwargs: Any
    ) -> Any:
        calls.append({"locale": locale, **kwargs})
        return mock.Mock()

    return factory


def _kwargs_only(calls: Calls) -> Factory:
    def factory(mcp_client: Any, storage_dir: str, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return mock.Mock()

    return factory


def _two_arguments(calls: Calls) -> Factory:
    def factory(mcp_client: Any, storage_dir: str) -> Any:
        calls.append({})
        return mock.Mock()

    return factory


def _positional_only(calls: Calls) -> Factory:
    def factory(mcp_client: Any, storage_dir: str, locale: str = "default", /) -> Any:
        calls.append({"locale": locale})
        return mock.Mock()

    return factory


def _pinned(calls: Calls) -> Factory:
    return functools.partial(_named(calls), locale="default")


def _injecting_wrapper(calls: Calls) -> Factory:
    inner = _named(calls)

    @functools.wraps(inner)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return inner(*args, locale="default", **kwargs)

    return wrapper


def _two_argument_wrapper(calls: Calls) -> Factory:
    inner = _named(calls)

    @functools.wraps(inner)
    def wrapper(mcp_client: Any, storage_dir: str) -> Any:
        return inner(mcp_client, storage_dir)

    return wrapper


def _wrapper_without_signature(calls: Calls) -> Factory:
    return functools.lru_cache(_named(calls))


@both_servers
@pytest.mark.parametrize("status", ["COMPLETED", "INVOKING"])
@pytest.mark.parametrize("make_factory", [_named, _named_and_kwargs])
async def test_factory_that_names_locale_gets_it(
    module: ModuleType,
    server_class: Any,
    status: str,
    make_factory: Callable[[Calls], Factory],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COMPLETED builds the agent inside the request, INVOKING in a background task."""
    monkeypatch.setattr(module, "get_agent_status", lambda *args: status)
    calls: Calls = []

    await _invoke(server_class(make_factory(calls), storage_dir=str(tmp_path)), "ja")

    assert [call["locale"] for call in calls] == ["ja"]


async def test_async_factory_gets_the_locale(tmp_path: Path) -> None:
    calls: Calls = []

    async def factory(mcp_client: Any, storage_dir: str, locale: str = "", **kwargs: Any) -> Any:
        calls.append({"locale": locale})
        return mock.Mock()

    await _invoke(agent_runtime_server.AgentRuntimeServer(factory, storage_dir=str(tmp_path)), "ja")

    assert calls == [{"locale": "ja"}]


@both_servers
@pytest.mark.parametrize(
    "make_factory",
    [
        _kwargs_only,
        _two_arguments,
        _positional_only,
        _pinned,
        _injecting_wrapper,
        _two_argument_wrapper,
        _wrapper_without_signature,
    ],
)
async def test_other_factories_are_called_as_before(
    module: ModuleType,
    server_class: Any,
    make_factory: Callable[[Calls], Factory],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: Calls = []
    with caplog.at_level(logging.INFO):
        await _invoke(server_class(make_factory(calls), storage_dir=str(tmp_path)), "ja")

    assert [call.get("locale", "default") for call in calls] == ["default"]
    assert [r.levelname for r in caplog.records if NOT_PASSED in r.message] == ["INFO"]


@both_servers
@pytest.mark.parametrize("locale", [None, "", 5, ["ja"]])
async def test_missing_or_non_string_locale_keeps_the_factory_default(
    module: ModuleType,
    server_class: Any,
    locale: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: Calls = []
    with caplog.at_level(logging.INFO):
        await _invoke(server_class(_named(calls), storage_dir=str(tmp_path)), locale)

    assert calls == [{"locale": "default"}]
    assert NOT_PASSED not in caplog.text


@pytest.mark.parametrize(
    ("make_factory", "expected"),
    [(_named_and_kwargs, "ko"), (_kwargs_only, "ko"), (_named, "default")],
)
async def test_locale_of_a_subclass_is_handled_as_before(
    make_factory: Callable[[Calls], Factory],
    expected: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Values from _get_agent_params reach only a factory that takes **kwargs."""

    class Server(agent_runtime_server.AgentRuntimeServer):
        def _get_agent_params(self) -> dict[str, Any]:
            return {**super()._get_agent_params(), "locale": "ko"}

    calls: Calls = []
    with caplog.at_level(logging.INFO):
        await _invoke(Server(make_factory(calls), storage_dir=str(tmp_path)), "ja")
    assert [call["locale"] for call in calls] == [expected]
    assert NOT_PASSED not in caplog.text


async def test_per_user_streaming_agent_gets_the_locale(tmp_path: Path) -> None:
    calls: Calls = []

    class Agent(StreamingCapable):
        async def process_message_stream(self, request: Any, conversation_id: str, cfg: Any) -> Any:
            yield {}

        def get_streaming_hook_providers(self, cfg: Any) -> list[Any]:
            return []

        def requires_context_id(self) -> bool:
            return False

    def factory(mcp_client: Any, storage_dir: str, locale: str = "", **kwargs: Any) -> Any:
        calls.append({"locale": locale, "storage_dir": storage_dir})
        return Agent()

    server = agent_runtime_server.AgentRuntimeServer(
        factory, storage_dir=str(tmp_path), streaming_config=StreamingConfig()
    )
    await _invoke(server, "ja")
    await server._get_agent_for_streaming("user-1", MessageSourceType.USER)

    assert [call["locale"] for call in calls] == ["ja", "ja"]
    assert calls[0]["storage_dir"] != calls[1]["storage_dir"]


@both_servers
async def test_regional_code_reaches_the_system_prompt(
    module: ModuleType, server_class: Any, tmp_path: Path
) -> None:
    def factory(mcp_client: Any, storage_dir: str, locale: Optional[str] = None) -> Any:
        return create_default_orchestrator(
            storage_dir=storage_dir, system_prompt="Base.", locale=locale
        )

    server = server_class(factory, storage_dir=str(tmp_path))
    await _invoke(server, "ja-JP")

    assert server.agent.system_prompt.startswith("Base.\nRespond to the user in Japanese.")
