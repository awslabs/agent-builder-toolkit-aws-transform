# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for Base Server implementation.

Tests the BaseServer abstract class functionality including setup_tracing.
"""

import logging
from typing import Any, Dict, Optional
from unittest import mock

import pytest

from agent_builder_sdk.custom_types.server_types import JsonRpcMethods
from agent_builder_sdk.server.base_server import BaseServer
from agent_builder_sdk.server.server_models import AgentRuntimeContext
from agent_builder_sdk.util.redact import log_id


class ConcreteBaseServer(BaseServer):
    """Concrete implementation of BaseServer for testing."""

    def __init__(self):
        from fastapi import FastAPI

        from agent_builder_sdk.streaming.config import StreamingConfig

        self.initialized = False
        self.context = None
        self.notification_handler = None
        self.task_handler = None
        self.message_handler = None
        self.tracing = None
        self.stop_requested = False
        # Streaming-enabled by default so the _handle_streaming tests exercise the streaming path.
        self.streaming_config = StreamingConfig()
        self.app = FastAPI()
        self.setup_common_routes()

    async def initialize_agent(self, auth_token=None):
        """Mock implementation."""
        pass

    def start(self):
        """Mock implementation."""
        pass


@pytest.fixture
def base_server():
    """Create concrete BaseServer instance for testing."""
    return ConcreteBaseServer()


class TestBaseServer:
    """Test cases for BaseServer functionality."""

    def test_setup_tracing_local(self, base_server):
        """Test setup_tracing with local Jaeger configuration."""
        with mock.patch("os.environ") as mock_env, mock.patch(
            "agent_builder_sdk.server.base_server.StrandsTelemetry"
        ) as mock_telemetry:
            mock_telemetry_instance = mock.Mock()
            mock_telemetry.return_value = mock_telemetry_instance

            base_server.setup_tracing("local")

            mock_env.__setitem__.assert_called_with(
                "OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318"
            )
            mock_telemetry_instance.setup_otlp_exporter.assert_called_once()
            mock_telemetry_instance.setup_console_exporter.assert_called_once()

    def test_is_jsonrpc_request_valid(self, base_server):
        """Test is_jsonrpc_request with valid JSON-RPC request."""
        request = {"jsonrpc": "2.0", "method": "test", "id": 1}
        assert base_server.is_jsonrpc_request(request) is True

    def test_is_jsonrpc_request_invalid(self, base_server):
        """Test is_jsonrpc_request with invalid request."""
        request = {"invalid": "request"}
        assert base_server.is_jsonrpc_request(request) is False

    def test_ping_endpoint_default_healthybusy(self, base_server):
        """Test ping endpoint returns HealthyBusy by default."""
        from fastapi.testclient import TestClient

        client = TestClient(base_server.app)
        response = client.get("/ping")

        assert response.status_code == 200
        assert response.json() == {"status": "HealthyBusy"}

    @pytest.mark.asyncio
    async def test_ping_endpoint_after_stop_request(self, base_server):
        """Test ping endpoint returns Healthy after stop request."""
        from fastapi.testclient import TestClient

        assert base_server.stop_requested is False

        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "atx_agent/stop",
            "params": {"agentInstanceId": "test-agent"},
        }

        await base_server.handle_jsonrpc(request)

        assert base_server.stop_requested is True

        client = TestClient(base_server.app)
        response = client.get("/ping")

        assert response.status_code == 200
        assert response.json() == {"status": "Healthy"}

    @mock.patch.object(ConcreteBaseServer, "get_task")
    async def test_handle_tasks_get_success(self, mock_get_task, base_server):
        """Test handle_tasks_get with valid task id."""
        from agent_builder_sdk.custom_types.common_types import A2AMessage
        from agent_builder_sdk.custom_types.task_types import (
            A2ATask,
            GetTaskResponse,
            TaskState,
            TaskStatus,
        )

        # Mock successful task retrieval
        mock_task = A2ATask(
            id="task-123",
            contextId="ctx-456",
            status=TaskStatus(
                state=TaskState.WORKING,
                message=A2AMessage(
                    role="agent",
                    parts=[{"text": "Processing...", "kind": "text"}],
                    messageId="msg-789",
                    kind="message",
                    contextId="ctx-456",
                ),
            ),
        )
        mock_get_task.return_value = GetTaskResponse(result=mock_task)

        result = await base_server.handle_tasks_get({"id": "task-123"})

        assert isinstance(result, A2ATask)
        assert result.id == "task-123"
        assert result.status.state == TaskState.WORKING

    async def test_handle_tasks_get_missing_id(self, base_server):
        """Test handle_tasks_get returns error when id is missing."""
        from agent_builder_sdk.custom_types.common_types import A2AError, A2AErrorCode

        result = await base_server.handle_tasks_get({})

        assert isinstance(result, A2AError)
        assert result.code == A2AErrorCode.INVALID_REQUEST
        assert "Missing required parameter: id" in result.message

    async def test_handle_tasks_get_none_id(self, base_server):
        """Test handle_tasks_get returns error when id is None."""
        from agent_builder_sdk.custom_types.common_types import A2AError, A2AErrorCode

        result = await base_server.handle_tasks_get({"id": None})

        assert isinstance(result, A2AError)
        assert result.code == A2AErrorCode.INVALID_REQUEST
        assert "Missing required parameter: id" in result.message

    @mock.patch.object(ConcreteBaseServer, "get_task")
    async def test_handle_tasks_get_error_response(self, mock_get_task, base_server):
        """Test handle_tasks_get returns error when get_task fails."""
        from agent_builder_sdk.custom_types.common_types import A2AError, A2AErrorCode
        from agent_builder_sdk.custom_types.task_types import GetTaskResponse

        # Mock error response
        mock_error = A2AError(code=A2AErrorCode.INTERNAL_ERROR, message="Task not found")
        mock_get_task.return_value = GetTaskResponse(error=mock_error)

        result = await base_server.handle_tasks_get({"id": "task-123"})

        assert isinstance(result, A2AError)
        assert result.code == A2AErrorCode.INTERNAL_ERROR
        assert result.message == "Task not found"

    @mock.patch.object(ConcreteBaseServer, "get_task")
    async def test_handle_tasks_get_none_result(self, mock_get_task, base_server):
        """Test handle_tasks_get returns error when result is None."""
        from agent_builder_sdk.custom_types.common_types import A2AError, A2AErrorCode
        from agent_builder_sdk.custom_types.task_types import GetTaskResponse

        # Mock None result
        mock_get_task.return_value = GetTaskResponse(result=None)

        result = await base_server.handle_tasks_get({"id": "task-123"})

        assert isinstance(result, A2AError)
        assert result.code == A2AErrorCode.INTERNAL_ERROR
        assert result.message == "Task not found"
        assert result.code == A2AErrorCode.INTERNAL_ERROR
        assert result.message == "Task not found"

    @pytest.mark.asyncio
    async def test_handshake_returns_success(self, base_server):
        """Test handshake endpoint returns success without initialization."""
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "atx_agent/handshake",
            "params": {},
        }

        response = await base_server.handle_jsonrpc(request)

        assert response["jsonrpc"] == "2.0"
        assert response["id"] == 1
        assert response["result"] == {"status": "ok"}
        assert response.get("error") is None

    @pytest.mark.asyncio
    async def test_handshake_skips_initialization(self, base_server):
        """Test handshake does not trigger agent initialization."""
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "atx_agent/handshake",
            "params": {},
        }

        # Agent should not be initialized before
        assert base_server.initialized is False

        await base_server.handle_jsonrpc(request)

        # Agent should still not be initialized after handshake
        assert base_server.initialized is False

    @pytest.mark.asyncio
    async def test_handshake_logs_request(self, base_server, caplog):
        """Test handshake logs the request."""
        import logging

        caplog.set_level(logging.INFO)

        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "atx_agent/handshake",
            "params": {},
        }

        await base_server.handle_jsonrpc(request)

        assert "Handshake request received" in caplog.text

    @pytest.mark.parametrize(
        "key", ["ATX_A2A.AgentInitializationContext", "agentInitializationContext"]
    )
    async def test_tasks_get_initializes_from_either_metadata_key(
        self, base_server: ConcreteBaseServer, key: str
    ) -> None:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tasks/get",
            "params": {
                "id": "task-1",
                "metadata": {
                    key: {
                        "jobMetadata": {"workspaceId": "ws-1", "jobId": "job-1"},
                        "agentInstanceId": "agent-1",
                        "authorizationToken": "token-1",
                    }
                },
            },
        }

        with mock.patch.object(base_server, "initialize_agent") as initialize_agent:
            await base_server.extract_and_initialize(request)

        initialize_agent.assert_awaited_once_with("token-1")
        assert base_server.context.workspace_id == "ws-1"
        assert base_server.context.job_id == "job-1"
        assert base_server.context.agent_instance_id == "agent-1"

    async def test_tasks_get_prefers_the_message_send_key_when_both_are_present(
        self, base_server: ConcreteBaseServer
    ) -> None:
        def init_context(suffix: str) -> dict[str, Any]:
            return {
                "jobMetadata": {"workspaceId": f"ws-{suffix}", "jobId": f"job-{suffix}"},
                "agentInstanceId": f"agent-{suffix}",
                "authorizationToken": f"token-{suffix}",
            }

        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tasks/get",
            "params": {
                "id": "task-1",
                "metadata": {
                    "agentInitializationContext": init_context("older"),
                    "ATX_A2A.AgentInitializationContext": init_context("current"),
                },
            },
        }

        with mock.patch.object(base_server, "initialize_agent") as initialize_agent:
            await base_server.extract_and_initialize(request)

        initialize_agent.assert_awaited_once_with("token-current")
        assert base_server.context.workspace_id == "ws-current"
        assert base_server.context.job_id == "job-current"
        assert base_server.context.agent_instance_id == "agent-current"

    @pytest.mark.parametrize("metadata", [{}, {"agentInitializationContext": None}])
    async def test_tasks_get_without_initialization_context_is_rejected(
        self, base_server: ConcreteBaseServer, metadata: dict[str, Any]
    ) -> None:
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tasks/get",
            "params": {"id": "task-1", "metadata": metadata},
        }

        with pytest.raises(ValueError, match="Missing required initialization context"):
            await base_server.extract_and_initialize(request)

        assert base_server.context is None


def _request(
    method: str,
    agent_instance_id: str,
    token: Optional[str],
    workspace_id: str = "ws-1",
    job_id: str = "job-1",
) -> Dict[str, Any]:
    """Build an invoke request (full context) or a health check (identifiers and token only)."""
    job_metadata = {"workspaceId": workspace_id, "jobId": job_id}
    if method == JsonRpcMethods.INVOKE:
        params: Dict[str, Any] = {
            "agentInstanceId": agent_instance_id,
            "invocationContext": {
                "jobMetadata": job_metadata,
                "agentMetadata": {"agentId": "agent-1", "agentVersion": "1.0"},
                "userMetadata": {"accountId": "acct-1", "invocationUserCurrentLocale": "ja-JP"},
                "authorizationToken": token,
            },
        }
    else:
        params = {
            "agentInstanceId": agent_instance_id,
            "jobMetadata": job_metadata,
            "authorizationToken": token,
        }
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


class TestContextAcrossRequests:
    """Requests that arrive before initialization finishes share one context."""

    @pytest.mark.parametrize(
        "later_token, expected_token", [(None, "token-1"), ("", "token-1"), ("token-2", "token-2")]
    )
    async def test_later_request_for_same_agent_instance_only_renews_token(
        self, base_server: ConcreteBaseServer, later_token: Optional[str], expected_token: str
    ) -> None:
        with mock.patch.object(base_server, "initialize_agent") as initialize_agent:
            await base_server.ensure_initialized(_request(JsonRpcMethods.INVOKE, "ai-1", "token-1"))
            await base_server.ensure_initialized(
                _request(JsonRpcMethods.HEALTHCHECK, "ai-1", later_token)
            )

        assert base_server.context == AgentRuntimeContext(
            workspace_id="ws-1",
            job_id="job-1",
            agent_instance_id="ai-1",
            agent_id="agent-1",
            agent_version="1.0",
            initial_auth_token=expected_token,
            tenant_account_id="acct-1",
            locale="ja-JP",
        )
        # The earlier token is kept in the context but is not handed out a second time.
        assert initialize_agent.await_args_list == [mock.call("token-1"), mock.call(later_token)]

    @pytest.mark.parametrize("method", [JsonRpcMethods.INVOKE, JsonRpcMethods.RESTORE])
    async def test_later_invoke_or_restore_replaces_context(
        self, base_server: ConcreteBaseServer, method: str
    ) -> None:
        """Invoke and restore carry every field, so a field they leave out is cleared."""
        later = _request(JsonRpcMethods.INVOKE, "ai-1", None)
        later["method"] = method
        later["params"]["invocationContext"].update(agentMetadata={}, userMetadata={})

        await base_server.ensure_initialized(_request(JsonRpcMethods.INVOKE, "ai-1", "token-1"))
        await base_server.ensure_initialized(later)

        assert base_server.context == AgentRuntimeContext(
            workspace_id="ws-1", job_id="job-1", agent_instance_id="ai-1"
        )

    @pytest.mark.parametrize(
        "workspace_id, job_id, agent_instance_id",
        [("ws-2", "job-1", "ai-1"), ("ws-1", "job-2", "ai-1"), ("ws-1", "job-1", "ai-2")],
        ids=["workspace", "job", "agent_instance"],
    )
    async def test_request_for_another_workspace_job_or_agent_instance_replaces_context(
        self,
        base_server: ConcreteBaseServer,
        workspace_id: str,
        job_id: str,
        agent_instance_id: str,
    ) -> None:
        await base_server.ensure_initialized(_request(JsonRpcMethods.INVOKE, "ai-1", "token-1"))
        await base_server.ensure_initialized(
            _request(JsonRpcMethods.HEALTHCHECK, agent_instance_id, None, workspace_id, job_id)
        )

        assert base_server.context == AgentRuntimeContext(
            workspace_id=workspace_id, job_id=job_id, agent_instance_id=agent_instance_id
        )

    async def test_handshake_keeps_context(self, base_server: ConcreteBaseServer) -> None:
        await base_server.ensure_initialized(_request(JsonRpcMethods.INVOKE, "ai-1", "token-1"))
        context = base_server.context

        await base_server.ensure_initialized(
            {"jsonrpc": "2.0", "id": 2, "method": JsonRpcMethods.HANDSHAKE}
        )

        assert base_server.context is context


class TestHandleStreamingPartsParity:
    """message/stream must feed the agent the SAME full parts as message/send (no silent
    drop of data/file parts). Regression guard for the text-only-filter bug."""

    async def test_all_parts_reach_agent_as_json(self):
        import json

        server = ConcreteBaseServer()

        captured = {}

        class _CapturingAgent:
            async def process_message_stream(self, req, conversation_id=None, cfg=None):
                captured["message"] = req.message
                captured["context"] = req.context
                captured["conversation_id"] = conversation_id
                # empty async generator (no frames needed for this assertion)
                return
                yield  # pragma: no cover

        async def _get_agent(source_id, source_type):
            return _CapturingAgent()

        server._get_agent_for_streaming = _get_agent  # type: ignore[assignment]

        params = {
            "message": {
                "role": "user",
                "kind": "message",
                "messageId": "m-1",
                "contextId": "ctx-1",
                "parts": [
                    {"kind": "text", "text": "hello"},
                    {"kind": "file", "file": {"uri": "s3://bucket/key", "name": "a.txt"}},
                    {"kind": "data", "data": {"foo": "bar"}},
                ],
            }
        }

        resp = await server._handle_streaming(params)
        # drain the SSE generator so process_message_stream runs
        async for _ in resp.body_iterator:
            pass

        parts = json.loads(captured["message"])
        kinds_or_types = [p.get("type") or p.get("kind") for p in parts]
        # all three parts survived — data and file were NOT dropped
        assert len(parts) == 3
        assert "file" in kinds_or_types and "data" in kinds_or_types and "text" in kinds_or_types
        # first part normalized kind->type (parity with extract_message_info / message/send)
        assert parts[0]["type"] == "text"
        assert "kind" not in parts[0]


class TestHandleStreamingIds:
    """The streaming ingress: contextId is required, and the threadId (conversation id) is
    derived from the caller's identity, not taken from the request."""

    @staticmethod
    def _server_with_capture(
        captured, workspace_id="ws-1", job_id="job-1", requires_context_id=True
    ):
        from agent_builder_sdk.interfaces import StreamingCapable
        from agent_builder_sdk.server.server_models import AgentRuntimeContext

        server = ConcreteBaseServer()
        server.context = AgentRuntimeContext(
            workspace_id=workspace_id,
            job_id=job_id,
            agent_instance_id="agent-1",
            tenant_account_id="acct-1",
        )

        class _CapturingAgent(StreamingCapable):
            async def process_message_stream(self, req, conversation_id=None, cfg=None):
                captured["conversation_id"] = conversation_id
                return
                yield  # pragma: no cover

            def get_streaming_hook_providers(self, cfg):
                return []

            def requires_context_id(self):
                return requires_context_id

        async def _get_agent(source_id, source_type):
            return _CapturingAgent()

        server._get_agent_for_streaming = _get_agent  # type: ignore[assignment]
        return server

    @staticmethod
    def _params(context_id="ctx-1", user_id="user-1"):
        msg = {
            "role": "user",
            "kind": "message",
            "messageId": "m-1",
            "parts": [{"kind": "text", "text": "hi"}],
            "extensions": ["https://aws.com/transform/ext/source_information/v1"],
            "metadata": {
                "https://aws.com/transform/ext/source_information/v1": {
                    "senderAgentInstanceId": "ATX_CHAT",
                    "onBehalfOfUser": user_id,
                }
            },
        }
        if context_id is not None:
            msg["contextId"] = context_id
        return {"message": msg}

    def test_streaming_off_jsonrpc_is_method_not_found(self):
        """Without a StreamingConfig, message/stream answers -32601 Method not found, as before
        streaming existed."""
        from fastapi.testclient import TestClient

        server = self._server_with_capture({})
        server.streaming_config = None
        server.initialized = True
        response = TestClient(server.app).post(
            "/invocations",
            json={"jsonrpc": "2.0", "id": 7, "method": "message/stream", "params": self._params()},
        )

        assert response.status_code == 200
        assert response.json()["error"]["code"] == -32601
        assert response.json()["id"] == 7

    def test_streaming_rest_route_returns_an_error_body_when_the_agent_is_not_ready(self):
        from fastapi.testclient import TestClient

        server = self._server_with_capture({})

        async def not_ready(source_id, source_type):
            raise RuntimeError("Agent is not ready to stream")

        server._get_agent_for_streaming = not_ready  # type: ignore[assignment]
        response = TestClient(server.app).post("/message/stream", json=self._params())

        assert response.status_code == 200
        assert response.json() == {"error": "Agent is not ready to stream"}

    def test_streaming_off_rest_route_is_404(self):
        """Without a StreamingConfig, REST /message/stream is a 404, as before the route existed."""
        from fastapi.testclient import TestClient

        server = self._server_with_capture({})
        server.streaming_config = None
        response = TestClient(server.app).post("/message/stream", json=self._params())

        assert response.status_code == 404

    async def test_missing_context_id_raises_when_agent_requires_it(self):
        """When the resolved agent requires a contextId (orchestrator policy), a turn without one
        is rejected up front (before the SSE response starts) rather than streamed unpersistably."""
        server = self._server_with_capture({}, requires_context_id=True)
        with pytest.raises(ValueError, match="contextId is required"):
            await server._handle_streaming(self._params(context_id=None))

    async def test_missing_context_id_allowed_when_agent_does_not_require_it(self):
        """When the agent does not require a contextId (sub-agent policy), a turn without one is
        served — the requirement is the agent's policy, not the shared transport's."""
        captured = {}
        server = self._server_with_capture(captured, requires_context_id=False)
        resp = await server._handle_streaming(self._params(context_id=None))
        async for _ in resp.body_iterator:
            pass
        assert "conversation_id" in captured  # reached the agent, no raise

    async def test_thread_id_derived_from_identity_not_context(self):
        """The conversation/thread id is <userId>#<workspaceId>#<jobId> — derived from the
        caller's identity, NOT the request's contextId."""
        captured = {}
        server = self._server_with_capture(captured, workspace_id="ws-9", job_id="job-9")

        resp = await server._handle_streaming(self._params(context_id="ctx-1", user_id="user-9"))
        async for _ in resp.body_iterator:
            pass

        assert captured["conversation_id"] == "user-9#ws-9#job-9"
        assert captured["conversation_id"] != "ctx-1"  # NOT the A2A contextId

    async def test_log_shows_a_hash_in_place_of_the_user_id(self, caplog):
        caplog.set_level(logging.DEBUG)
        captured = {}
        server = self._server_with_capture(captured)
        resp = await server._handle_streaming(self._params(user_id="alice@example.com"))
        async for _ in resp.body_iterator:
            pass

        user = log_id("alice@example.com")
        assert f"userId={user} agentInstanceId=ATX_CHAT conversation={user}#ws-1#job-1" in caplog.text
        assert "alice" not in caplog.text
        assert captured["conversation_id"] == "alice@example.com#ws-1#job-1"  # only the log changes


class TestHandleStreamingTerminalGuarantee:
    """A streaming turn must ALWAYS end with a terminal frame. If an error escapes the agent's own
    handling (or the serialize/yield loop), _handle_streaming emits a fallback failed terminal
    rather than dropping the connection with no terminal (the F1 failure mode)."""

    @staticmethod
    def _parse_frames(body: str):
        import json

        return [
            json.loads(line[len("data: ") :])
            for line in body.split("\n\n")
            if line.startswith("data: ")
        ]

    async def test_stream_ends_with_failed_terminal_when_agent_raises(self):
        server = ConcreteBaseServer()

        class _BoomAgent:
            async def process_message_stream(self, req, conversation_id=None, cfg=None):
                # Emit the opener, then raise WITHOUT emitting a terminal (simulating an error that
                # escapes the agent — e.g. a serialization crash pre-fix, or an unexpected bug).
                yield {
                    "kind": "task",
                    "id": "t-1",
                    "status": {"state": "submitted"},
                    "contextId": "ctx-1",
                }
                raise RuntimeError("kaboom")

        async def _get_agent(source_id, source_type):
            return _BoomAgent()

        server._get_agent_for_streaming = _get_agent  # type: ignore[assignment]

        params = {
            "message": {
                "role": "user",
                "kind": "message",
                "messageId": "m-1",
                "contextId": "ctx-1",
                "parts": [{"kind": "text", "text": "hi"}],
            }
        }
        resp = await server._handle_streaming(params)
        body = "".join([c async for c in resp.body_iterator])

        frames = self._parse_frames(body)
        # opener made it out, then a synthesized terminal failed frame reusing the wire ids.
        assert frames[0]["kind"] == "task"
        assert frames[-1]["status"]["state"] == "failed"
        assert frames[-1]["final"] is True
        assert frames[-1]["taskId"] == "t-1"
        assert frames[-1]["contextId"] == "ctx-1"

    async def test_nonserializable_frame_does_not_crash_stream(self):
        # Backstop: even a frame carrying a non-serializable value streams (default=str) and still
        # reaches a terminal, rather than aborting mid-stream with no terminal.
        server = ConcreteBaseServer()

        class _JunkAgent:
            async def process_message_stream(self, req, conversation_id=None, cfg=None):
                yield {"kind": "task", "id": "t-2", "status": {"state": "submitted"}}
                yield {
                    "kind": "status-update",
                    "taskId": "t-2",
                    "final": False,
                    "status": {"state": "working", "obj": object()},
                }
                yield {
                    "kind": "status-update",
                    "taskId": "t-2",
                    "final": True,
                    "status": {"state": "completed"},
                }

        async def _get_agent(source_id, source_type):
            return _JunkAgent()

        server._get_agent_for_streaming = _get_agent  # type: ignore[assignment]

        params = {
            "message": {
                "role": "user",
                "kind": "message",
                "messageId": "m-2",
                "contextId": "ctx-2",
                "parts": [{"kind": "text", "text": "hi"}],
            }
        }
        resp = await server._handle_streaming(params)
        body = "".join([c async for c in resp.body_iterator])
        frames = self._parse_frames(body)
        assert frames[-1]["status"]["state"] == "completed"  # stream completed, no crash
