# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Agent lifecycle management using agentic framework.
"""

import asyncio
import contextvars
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any, Callable, Dict, Iterator, List, Optional, TypeVar, Union

import botocore

from agent_builder_sdk.agentic_framework.agentic_api_helper import AgenticApiHelper
from agent_builder_sdk.agentic_framework.client_factory import get_agentic_api_client
from agent_builder_sdk.env_var import get_agent_context_from_env

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Statuses of an agent instance that does no more work. STOPPING or UNRESPONSIVE may still run.
_ENDED_AGENT_STATUSES = frozenset({"COMPLETED", "FAILED", "STOPPED"})

# One thread, so that the calls of stops and the status reads of setups run one after another. Not
# the shared pool, which sync tools can fill.
_stop_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-stop")


async def _run_in_stop_thread(function: Callable[..., T], *args: str) -> T:
    """Run ``function``, which makes blocking calls, off the event loop and after a running stop.

    A setup reads the agent status this way, so that it gets the status that the stop leaves.
    """
    return await asyncio.get_running_loop().run_in_executor(
        _stop_executor, contextvars.copy_context().run, function, *args
    )


def _live_subagents(
    list_subagents: Callable[[str], List[Dict[str, str]]], agent_instance_id: str
) -> Iterator[str]:
    """Yield the ID of each subagent that has not ended, for a stop.

    Lists again after the caller has stopped them, because a turn that still runs can start more.
    """
    seen: set[str] = set()
    subagents = list_subagents(agent_instance_id)
    while True:
        live = []
        for subagent in subagents:
            subagent_id = subagent["agentInstanceId"]
            if subagent_id in seen:
                continue
            seen.add(subagent_id)
            if subagent.get("agentInstanceStatus") in _ENDED_AGENT_STATUSES:
                logger.info(f"Subagent {subagent_id} has already ended, skipping shutdown")
            else:
                live.append(subagent_id)
        if not live:
            return
        yield from live
        try:
            subagents = list_subagents(agent_instance_id)
        except Exception as e:
            logger.warning(f"Cannot list the subagents again: {e}")
            return


class AgentInstanceManager(AgenticApiHelper):
    """Manages agent instance lifecycle operations."""

    def __init__(self, **kwargs):
        """Initialize AgentInstanceManager."""
        super().__init__(**kwargs)

    def list_agent_instances(self, requester_agent_instance_id: Optional[str] = None) -> dict:
        """List all agent instances, optionally filtered by requester agent instance ID.

        Args:
            requester_agent_instance_id: Optional ID to filter agents by requester. The requester is the agent instance that invoked the underlying agent.

        Returns:
            dict: The last response, with the agentInstanceSummaries of all pages. It has a
                nextToken only when a page token repeats or a later page fails: the list then ends
                there, with a warning in the log.

        Raises:
            Exception: If there's an error listing the first page.
        """
        try:
            request_data = {}

            if requester_agent_instance_id:
                request_data["agentFilter"] = {
                    "requesterAgentInstanceId": requester_agent_instance_id
                }

            request = self._inject_request_context(request_data)
            summaries: List[dict] = []
            tokens = set()
            response = self.client.list_agent_instances(**request)
            while True:
                summaries.extend(response.get("agentInstanceSummaries", []))
                token = response.get("nextToken")
                if not token:
                    break
                if token in tokens:
                    logger.warning("Stopped listing agent instances early: repeated page token")
                    break
                tokens.add(token)
                try:
                    response = self.client.list_agent_instances(**request, nextToken=token)
                except Exception as e:
                    logger.warning(f"Stopped listing agent instances early: {e}")
                    break
            return {**response, "agentInstanceSummaries": summaries}

        except Exception:
            logger.error("Problem listing agent instances")
            raise

    def get_status(self, agent_instance_id: str) -> dict:
        """Get the status of any agent instance by its ID.

        Args:
            agent_instance_id: The unique identifier of the agent instance.

        Returns:
            dict: The agent instance status response from the API.

        Raises:
            Exception: If there's an error retrieving the agent instance status.
        """
        try:
            request_data = {
                "agentInstanceId": agent_instance_id,
            }

            request = self._inject_request_context(request_data)
            return self.client.get_agent_instance(**request)

        except Exception:
            logger.error(
                f"Encountering error when getting status for agentInstance[{agent_instance_id}]"
            )
            raise

    def update_status(
        self,
        agent_instance_id: str,
        status: str,
        status_reason: Optional[str] = None,
        agent_output: Optional[Union[str, Dict[str, str]]] = None,
    ) -> dict:
        """Update the status of any agent instance by its ID.

        Args:
            agent_instance_id: The unique identifier of the agent instance.
            status: The new status to set for the agent instance.
            status_reason: Optional reason for the status change.
            agent_output: Optional output of the agent. A string is sent as
                ``agentOutput.serializedPayload``. A dict is sent unchanged as ``agentOutput``.
                An empty string or an empty dict is not sent.

        Returns:
            dict: The update response from the API.

        Raises:
            Exception: If there's an error updating the agent instance status.
        """
        try:
            request_data: Dict[str, Any] = {
                "agentInstanceId": agent_instance_id,
                "agentInstanceStatus": status,
            }

            if status_reason:
                request_data["agentInstanceStatusReason"] = status_reason
            if agent_output:
                request_data["agentOutput"] = (
                    agent_output
                    if isinstance(agent_output, dict)
                    else {"serializedPayload": agent_output}
                )

            request = self._inject_request_context(request_data)
            return self.client.update_agent_instance(**request)

        except Exception:
            logger.error(
                f"Encountering error when updating status for agentInstance[{agent_instance_id}]"
            )
            raise

    def stop_agent(self, agent_instance_id: str) -> dict:
        """Stop the agent instance by its ID.

        Args:
            agent_instance_id: The unique identifier of the agent instance.

        Returns:
            dict: The stop response from the API.

        Raises:
            Exception: If there's an error stopping the agent instance.
        """
        try:
            request_data = {
                "agentInstanceId": agent_instance_id,
            }

            request = self._inject_request_context(request_data)
            return self.client.stop_agent(**request)

        except Exception:
            logger.error(f"Encountering error when stopping agentInstance[{agent_instance_id}]")
            raise

    def set_running(self, agent_instance_id: str) -> dict:
        """Set agent instance status to RUNNING."""
        logger.info(f"Setting agent instance {agent_instance_id} to RUNNING")
        return self.update_status(agent_instance_id, "RUNNING")

    def set_stopped(self, agent_instance_id: str, reason: Optional[str] = None) -> dict:
        """Set agent instance status to STOPPED."""
        logger.info(f"Setting agent instance {agent_instance_id} to STOPPED")
        return self.update_status(agent_instance_id, "STOPPED", status_reason=reason)

    def set_failed(self, agent_instance_id: str, reason: Optional[str] = None) -> dict:
        """Set agent instance status to FAILED."""
        logger.info(f"Setting agent instance {agent_instance_id} to FAILED")
        return self.update_status(agent_instance_id, "FAILED", status_reason=reason)

    def set_idle(self, agent_instance_id: str, reason: Optional[str] = None) -> dict:
        """Set agent instance status to IDLE."""
        logger.info(f"Setting agent instance {agent_instance_id} to IDLE")
        return self.update_status(agent_instance_id, "IDLE", status_reason=reason)

    def set_completed(
        self,
        agent_instance_id: str,
        reason: Optional[str] = None,
        agent_output: Optional[str] = None,
    ) -> dict:
        """Set agent instance status to COMPLETED, optionally recording its output."""
        logger.info(f"Setting agent instance {agent_instance_id} to COMPLETED")
        return self.update_status(
            agent_instance_id, "COMPLETED", status_reason=reason, agent_output=agent_output
        )

    def restore(self, agent_id: str, agent_type: str) -> dict:
        """Trigger agent restoration for session chaining.

        Args:
            agent_id: The agent identifier
            agent_type: The agent type (ORCHESTRATOR_AGENT / SUB_AGENT)

        Returns:
            dict: Response from the RestoreAgent API
        """

        request_data = {
            "agentId": agent_id,
            "agentInstanceId": self.agent_instance_id,
            "agentType": agent_type,
        }

        try:
            request = self._inject_request_context(request_data)
            return self.client.restore_agent(**request)
        except Exception:
            logger.error(f"Failed to restore agent {agent_id}")
            raise

    def is_invoked(self) -> bool:
        status = self.get_status(self.agent_instance_id).get("agentInstanceStatus")
        return status == "INVOKED"


@lru_cache(maxsize=1)
def get_agent_instance_manager() -> AgentInstanceManager:
    """Get cached AgentInstanceManager from environment variables."""
    context = get_agent_context_from_env()
    client = get_agentic_api_client()

    return AgentInstanceManager(
        workspace_id=context.workspace_id,
        job_id=context.job_id,
        agent_instance_id=context.agent_instance_id,
        client=client,
    )


@lru_cache(maxsize=1)
def get_agent_instance_manager_with_context(
    workspace_id: str, job_id: str, agent_instance_id: str
) -> AgentInstanceManager:
    """Get cached AgentInstanceManager with provided context."""
    client = get_agentic_api_client()

    return AgentInstanceManager(
        workspace_id=workspace_id,
        job_id=job_id,
        agent_instance_id=agent_instance_id,
        client=client,
    )


def initialize_base_orchestrator_agent_instance(
    workspace_id: str, job_id: str, agent_instance_id: str
) -> bool:
    """
    Initialize base orchestrator instance with provided context.
    Return if agent is set to RUNNING
    """
    manager = get_agent_instance_manager_with_context(workspace_id, job_id, agent_instance_id)
    try:
        status = manager.get_status(manager.agent_instance_id).get("agentInstanceStatus")

        # If already RUNNING, return True without doing anything
        if status == "RUNNING":
            logger.info(f"Agent instance {agent_instance_id} is already RUNNING")
            return True

        # If INVOKED, set to RUNNING
        if status == "INVOKED":
            manager.set_running(manager.agent_instance_id)
            return True
        else:
            logger.warning(
                f"Agent instance {agent_instance_id} is {status}. Can't set it to RUNNING"
            )
            return False
    except Exception as e:
        logger.error(
            f"Encountered an error setting agent instance {agent_instance_id} to RUNNING: {e}"
        )
        return False


def create_agent_instance_manager() -> AgentInstanceManager:
    """Create AgentInstanceManager from environment variables."""
    return get_agent_instance_manager()


def initialize_agent_instance() -> None:
    """Initialize agent instance using environment variables."""
    manager = get_agent_instance_manager()
    manager.set_running(manager.agent_instance_id)


def shutdown_base_orchestrator_agent_instance(reason: Optional[str] = None) -> bool:
    """Shutdown base orchestrator instance using environment variables."""
    try:
        manager = get_agent_instance_manager()
        manager.set_stopped(manager.agent_instance_id, reason)
        logger.info(f"Stopped orchestrator agent instance: {manager.agent_instance_id}")
        return True
    except Exception as e:
        logger.warning(
            f"Failed to stop orchestrator agent instance {manager.agent_instance_id}: {e}"
        )
        return False


def idle_base_orchestrator_agent_instance(reason: Optional[str] = None) -> bool:
    """Set base orchestrator instance to IDLE using environment variables."""
    try:
        manager = get_agent_instance_manager()
        manager.set_idle(manager.agent_instance_id, reason)
        logger.info(f"Set orchestrator agent instance to IDLE: {manager.agent_instance_id}")
        return True
    except Exception as e:
        logger.warning(
            f"Failed to set orchestrator agent instance to IDLE {manager.agent_instance_id}: {e}"
        )
        return False


def shutdown_subagent_instance(subagent_instance_id: str) -> bool:
    """Shutdown subagent instance using environment variables.

    Returns:
        bool: True if the subagent was successfully stopped, False otherwise.
    """
    try:
        logger.info(f"Stopping subagent {subagent_instance_id}")
        manager = get_agent_instance_manager()
        manager.stop_agent(subagent_instance_id)
        logger.info(f"Stopped subagent {subagent_instance_id}")
        return True
    except Exception as e:
        logger.warning(f"Failed to stop subagent {subagent_instance_id}: {e}")
        return False


def get_subagent_instances(
    requester_agent_instance_id: Optional[str] = None,
) -> List[Dict[str, str]]:
    """Get all subagent instances.

    Args:
        requester_agent_instance_id: Optional ID to filter agents by requester. The requester is the agent instance that invoked the underlying agent.

    Returns:
        List[Dict[str, str]]: List of subagent summaries with agentInstanceId, agentType, and agentInstanceStatus.
    """
    manager = get_agent_instance_manager()
    agents = manager.list_agent_instances(requester_agent_instance_id)
    return [
        agent
        for agent in agents.get("agentInstanceSummaries", [])
        if agent.get("agentType") == "SUB_AGENT"
    ]


def set_agent_running(workspace_id: str, job_id: str, agent_instance_id: str) -> None:
    """Set agent to RUNNING with retry logic"""
    manager = get_agent_instance_manager_with_context(workspace_id, job_id, agent_instance_id)
    manager.set_running(agent_instance_id)


def get_agent_status(workspace_id: str, job_id: str, agent_instance_id: str) -> str:
    try:
        manager = get_agent_instance_manager_with_context(workspace_id, job_id, agent_instance_id)
        status = manager.get_status(agent_instance_id).get("agentInstanceStatus")
        logger.info(f"Agent instance {agent_instance_id} status: {status}")
        return str(status)
    except botocore.exceptions.ClientError as error:
        # Parse Error message with multiple patterns
        if error.response["Error"]["Code"] == "TerminalResourceException":
            error_message = error.response["Error"]["Message"]

            patterns = [
                r"status (\w+) is not allowed",
                r"Agent instance status is not valid: (\w+)",
            ]

            for pattern in patterns:
                status_match = re.search(pattern, error_message, re.IGNORECASE)
                if status_match:
                    parsed_status = status_match.group(1).upper()
                    logger.info(f"Parsed agent status from error message: {parsed_status}")
                    return parsed_status

        logger.error(f"Error getting agent status: {error}")
        raise


async def wait_for_agent_non_invoking(
    workspace_id: str, job_id: str, agent_instance_id: str, timeout: int = 10
) -> str:
    """Wait for agent status to exit INVOKING state.

    Args:
        workspace_id: The workspace ID
        job_id: The job ID
        agent_instance_id: The agent instance ID
        timeout: Maximum time to wait in seconds

    Returns:
        Final agent status after waiting (could be RUNNING, INVOKED, etc.)
    """
    logger.info("Agent is in INVOKING state, waiting for transition to proceed with initialization")
    start_time = time.monotonic()
    attempt = 0
    status = "INVOKING"

    while (time.monotonic() - start_time) < timeout:
        attempt += 1
        try:
            status = await _run_in_stop_thread(
                get_agent_status, workspace_id, job_id, agent_instance_id
            )

            if status != "INVOKING":
                logger.info(
                    f"Agent transitioned from INVOKING to {status}, proceeding with initialization"
                )
                break

            logger.info(f"Agent is still in INVOKING state (attempt {attempt})")
        except Exception as e:
            logger.warning(f"Failed to check agent status on attempt {attempt}: {e}")

        await asyncio.sleep(0.5)

    if status == "INVOKING":
        logger.warning(f"Timeout: Agent remained in INVOKING state after {timeout} seconds")

    return status


def restore_agent(
    workspace_id: str,
    job_id: str,
    agent_instance_id: str,
    agent_id: str,
    agent_type: str,
) -> None:
    """Call RestoreAgent API to trigger session chaining.

    Invokes a new agent instance that restores from the current instance checkpoint,
    enabling seamless continuation across compute session boundaries.
    The restored instance uses the same agent version as the running job.

    Args:
        workspace_id: The workspace ID
        job_id: The job ID
        agent_instance_id: The current agent instance ID to restore from
        agent_id: The agent identifier
        agent_type: The agent type (ORCHESTRATOR_AGENT / SUB_AGENT)
    """
    manager = get_agent_instance_manager_with_context(workspace_id, job_id, agent_instance_id)
    manager.restore(agent_id, agent_type)
    logger.info(
        f"RestoreAgent called successfully for agent {agent_id} instance {agent_instance_id}"
    )
