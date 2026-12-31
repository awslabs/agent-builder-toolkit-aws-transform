# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Stateless Agent Runtime Server implementation
"""

import asyncio
import inspect
import logging
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, Optional

import uvicorn
from fastapi import FastAPI
from strands.agent import AgentResult

from agent_builder_sdk._auth_token_refresher import (
    get_default_auth_token_file_path,
    setup_initial_auth_token,
)
from agent_builder_sdk.agentic_framework.agent_lifecycle import (
    get_agent_status,
    set_agent_running,
    wait_for_agent_non_invoking,
)
from agent_builder_sdk.agentic_framework.client_factory import get_agentic_api_client
from agent_builder_sdk.agentic_framework.job_manager import JobManager
from agent_builder_sdk.constants import (
    DEFAULT_SEND_MESSAGE_DELAYED_TIMEOUT_SECONDS,
    DEFAULT_SEND_MESSAGE_TIMEOUT_SECONDS,
)
from agent_builder_sdk.env_var import has_mde_environment, set_runtime_env_vars
from agent_builder_sdk.heartbeat import HeartbeatService
from agent_builder_sdk.interfaces import AnyBaseAgent
from agent_builder_sdk.mcp_client_factory import MCPClientFactory
from agent_builder_sdk.messages.message_handler import MessageHandler
from agent_builder_sdk.observability.tool_payloads import strip_tool_payloads
from agent_builder_sdk.orchestrator_strands.conversation.constants import MessageSourceType
from agent_builder_sdk.server.base_server import BaseServer
from agent_builder_sdk.server.request_context import RequestContextMiddleware
from agent_builder_sdk.server.server_models import AgentRuntimeContext
from agent_builder_sdk.task_handler import TaskHandler
from agent_builder_sdk.utils import build_agentic_api_endpoint_from_env

logger = logging.getLogger(__name__)


class StatelessAgentRuntimeServer(BaseServer):
    """
    Stateless Agent Runtime Server compatible with multiple agent execution environments.

    Provides JSON-RPC endpoints for agent communication, message processing, and health monitoring.
    Supports both Bedrock AgentCore runtime protocols and ATX internal messaging formats.
    """

    def __init__(
        self,
        agent_factory: Callable[..., AnyBaseAgent[str, AgentResult]],
        host: str = "0.0.0.0",
        port: int = 8080,
        binary_location: str = "/home/amazon/AgentBuilderAgenticMCP/bin/agent-builder-agentic-mcp",
        storage_dir: str = "/tmp/orchestrator_agent",
        auto_transition_job_to_executing: bool = True,
        tracing: Optional[str] = None,
        close_connections: bool = False,
    ):
        """
        Initialize the Stateless Agent Runtime Server.

        Args:
            agent_factory: Factory function for creating custom agents (required). A sync factory runs
                in a worker thread, so ``asyncio.get_running_loop()`` fails in it.
            host: Server host address
            port: Server port
            binary_location: Path to the MCP binary for tool integration
            storage_dir: Directory for agent data storage
            auto_transition_job_to_executing: Automatically transition job from ASSESSING to EXECUTING on agent initialization
            tracing: Type of tracing to use (optional)
            close_connections: Send ``Connection: close`` on every response, so each request uses
                a new connection and a proxy in front of the server cannot reuse a keep-alive
                connection that the server has already closed. Turn it on when the first request
                after an idle period fails with a connection error. False (default) keeps
                connections alive.
        """
        self.stop_requested = False
        self.agent_factory = agent_factory
        self.host = host
        self.port = port
        self.close_connections = close_connections
        self.binary_location = binary_location
        self.storage_dir = storage_dir
        self.auto_transition_job_to_executing = auto_transition_job_to_executing

        # Agent state
        self.agent: Optional[AnyBaseAgent[str, AgentResult]] = None
        self.initialized = False
        self._initialization_lock = asyncio.Lock()
        self._initialization_task: Optional[asyncio.Task] = None
        self.context: Optional[AgentRuntimeContext] = None

        # Set timeouts
        self._timeout = DEFAULT_SEND_MESSAGE_TIMEOUT_SECONDS
        self._delayed_timeout = DEFAULT_SEND_MESSAGE_DELAYED_TIMEOUT_SECONDS

        # Initialize components
        self.notification_handler = None  # TODO: add non-queue notification handler
        self.task_handler = TaskHandler()
        self.message_handler: Optional[MessageHandler] = None

        self.heartbeat_service: Optional[HeartbeatService] = None
        self._cleanup_started = False

        # Create FastAPI app with lifespan
        self.app = FastAPI(
            title="ATX AgentCore Compatible Stateless Agent Server", lifespan=self._lifespan
        )
        self.app.add_middleware(RequestContextMiddleware)
        self.setup_common_routes()

        # Setup tracing
        if tracing:
            self.setup_tracing(tracing)

    async def initialize_agent(self, auth_token: Optional[str] = None) -> None:
        """
        Initialize the agent with stored context and authentication token.

        Args:
            auth_token: Initial authentication token (optional)
        """
        if not self.context:
            raise ValueError("Agent context not set. Initialize context first.")

        logger.info(
            f"Initializing agent for workspace: {self.context.workspace_id}, job: {self.context.job_id}"
        )

        # 1. Set runtime environment variables (for AgentCore)
        set_runtime_env_vars(
            job_id=self.context.job_id,
            workspace_id=self.context.workspace_id,
            agent_instance_id=self.context.agent_instance_id,
        )

        # 2. Set up initial token if it is provided
        if auth_token:
            setup_initial_auth_token(auth_token)

        async with self._initialization_lock:
            if self.initialized:
                logger.info("Agent finished initialization during waiting the lock")
                return

            # 3. check agent status
            try:
                agent_status = get_agent_status(
                    self.context.workspace_id, self.context.job_id, self.context.agent_instance_id
                )
                if agent_status == "INVOKING":
                    if not self._initialization_task or self._initialization_task.done():
                        self._initialization_task = asyncio.create_task(
                            self._wait_for_non_invoking_and_initialize()
                        )
                    return
                else:
                    logger.info(f"Agent status is {agent_status}, finalizing agent setup")
                    await self._finalize_agent_setup(agent_status)
                    return
            except Exception as e:
                logger.warning(f"Cannot initializate agent with exception: {e}")

    async def _cleanup(self) -> None:
        """Runs on a stop request and on server shutdown. Cancel a pending background initialization
        (after a stop it would build the agent and set it to RUNNING again), then stop the heartbeat.
        """
        self._cleanup_started = True
        if self._initialization_task and not self._initialization_task.done():
            logger.info("Stopping background initialization...")
            self._initialization_task.cancel()
            await asyncio.wait({self._initialization_task})
        if self.heartbeat_service:
            await self.heartbeat_service.stop()

    async def _wait_for_non_invoking_and_initialize(self) -> None:
        """Wait for agent status to exit INVOKING state, then complete initialization."""

        assert self.context

        try:
            final_status = await wait_for_agent_non_invoking(
                self.context.workspace_id, self.context.job_id, self.context.agent_instance_id
            )
            if final_status != "INVOKING":
                # The build leaves the event loop, so a request that arrives during it must wait here.
                async with self._initialization_lock:
                    if not self.initialized:
                        await self._finalize_agent_setup(final_status)
        except Exception:
            logger.exception("Background initialization failed")  # the next request tries again

    async def _finalize_agent_setup(self, agent_status: str = "RUNNING") -> None:
        assert self.context

        agentic_api_endpoint = build_agentic_api_endpoint_from_env()

        required_mcp_args: Dict[str, str] = {
            "binaryLocation": self.binary_location,
            "workspaceId": self.context.workspace_id,
            "jobId": self.context.job_id,
            "agentInstanceId": self.context.agent_instance_id,
            "agenticApiEndpoint": agentic_api_endpoint,
            "authTokenFile": get_default_auth_token_file_path(),
        }

        try:
            # Set up MCP client
            mcp_client = MCPClientFactory.setup_ab_mcp_client(required_mcp_args)
            if not mcp_client:
                logger.error("Failed to create MCP client")
                raise ValueError("MCP client initialization failed")

            # Use agent factory to create agent
            # Check if agent_factory can accept kwargs for backward compatibility
            def accepts_kwargs(func):
                sig = inspect.signature(func)
                return any(
                    param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
                )

            # Create a dictionary of all potential parameters
            agent_params = {
                "workspace_id": self.context.workspace_id,
                "job_id": self.context.job_id,
                "agent_instance_id": self.context.agent_instance_id,
            }

            # In a worker thread: a slow factory on the event loop would stall /ping.
            if accepts_kwargs(self.agent_factory):
                # If agent_factory has **kwargs, pass all parameters
                self.agent = await asyncio.to_thread(
                    self.agent_factory, mcp_client, self.storage_dir, **agent_params
                )
            else:
                # Fall back to original signature for backward compatibility
                self.agent = await asyncio.to_thread(
                    self.agent_factory, mcp_client, self.storage_dir
                )

            # Auto-transition job from ASSESSING to EXECUTING if enabled
            if self.auto_transition_job_to_executing:
                client = get_agentic_api_client()
                job_manager = JobManager(
                    workspace_id=self.context.workspace_id,
                    job_id=self.context.job_id,
                    agent_instance_id=self.context.agent_instance_id,
                    client=client,
                )
                job_manager.transition_to_executing_if_assessing()

            # Set up message handler
            logger.info("Initializing message handler...")
            self.message_handler = MessageHandler(
                agent=self.agent, timeout=self._timeout, delayed_timeout=self._delayed_timeout
            )

            # Set agent to running
            if agent_status == "INVOKED":
                set_agent_running(
                    self.context.workspace_id, self.context.job_id, self.context.agent_instance_id
                )

            # Start heartbeat service (opt-in based on agent's MonitoringType).
            # Setup can run twice here (INVOKING poller + a later request); start one loop only.
            # Setup can also run after _cleanup (a request that comes after a stop);
            # a heartbeat started then would run until the server shuts down.
            if self.heartbeat_service is None and not self._cleanup_started:
                self.heartbeat_service = HeartbeatService(self.context)
                await self.heartbeat_service.start()
            self.initialized = True
            logger.info("Agent initialization completed successfully")

        except Exception as e:
            logger.error(f"Agent initialization failed: {e}")
            raise

    async def handle_mde_notification(self, request: Dict[str, Any]) -> Dict[str, Any]:
        logger.info("Received notification request - implementing as no-op")
        return {"status": "acknowledged"}

    async def _get_agent_for_streaming(self, source_id: str, source_type: MessageSourceType):
        """Streaming ingress hook. The stateless server does not support concurrent
        streaming; it rejects rather than serving multiple sources off one shared agent."""
        raise NotImplementedError("This server does not support streaming")

    @asynccontextmanager
    async def _lifespan(self, app: FastAPI):
        """FastAPI lifespan for graceful startup and shutdown."""
        await self._startup()
        yield
        await self._cleanup()

    async def _startup(self) -> None:
        """Unified startup logic."""
        logger.info("Starting up Agent Runtime Server...")
        strip_tool_payloads()

        # Initialize agent if environment is available (MDE mode)
        if has_mde_environment():
            logger.info("MDE mode: Initializing agent from environment...")
            await self._initialize_mde_mode()
        else:
            logger.info("AgentCore mode: Agent will be initialized on first request")

    def start(self) -> None:
        """
        Start the Stateless Agent Runtime Server with FastAPI

        Initializes the message handler and starts the FastAPI server with uvicorn. Supports only sync
        request processing modes.
        """
        logger.info(f"Starting Stateless AgentCore server on {self.host}:{self.port}")

        uvicorn.run(
            self.app,
            host=self.host,
            port=self.port,
            headers=[("Connection", "close")] if self.close_connections else None,
        )
