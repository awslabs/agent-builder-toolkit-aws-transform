# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Default notification processors.

This module provides default implementations of NotificationProcessor for handling
various ATX platform notification types. Processors can be registered with the
NotificationHandler to handle specific notification events.

## Default Processors

The AgentRuntimeServer automatically registers these default processors:

- **HitlTaskProcessor**: Handles `HITL_TASK_STATUS_CHANGE` notifications for human-in-the-loop task updates
- **OrchAgentStopProcessor**: Handles `ORCH_AGENT_STOP_EVENT` notifications for graceful orchestrator shutdown

## Opt-in Processors

- **JobStatusProcessor**: Handles `JOB_STATUS_CHANGE` notifications and runs a cleanup callback
  when the job ends

Pass `on_stop` to `OrchAgentStopProcessor` and `on_job_end` to `JobStatusProcessor` to release
resources the agent holds (sandboxes, sessions, temporary files). Register them through the
server's `notification_processors` option.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from functools import partial

from agent_builder_sdk.agentic_framework.agent_lifecycle import (
    get_subagent_instances,
    shutdown_base_orchestrator_agent_instance,
    shutdown_subagent_instance,
)
from agent_builder_sdk.custom_types.notification_types import (
    AgentInstanceStatus,
    AgentStatusChangeDetail,
    HitlTaskStatus,
    HitlTaskStatusChangeDetail,
    JobStatusChangeDetail,
    Notification,
    OrchAgentStopEventDetail,
)
from agent_builder_sdk.message_queue import QueueService
from agent_builder_sdk.message_queue.interface import RequestPriority

from .notifier import Notifier

logger = logging.getLogger(__name__)

# Job statuses after which the job does no more work.
TERMINAL_JOB_STATUSES = frozenset({"COMPLETED", "FAILED", "STOPPED"})

# Time limit for on_stop and on_job_end. The platform waits for the reply to a stop or notification
# request and sends it again if none comes. 10s is enough for a few cleanup API calls and leaves
# time to stop the agents before the platform gives up.
DEFAULT_CALLBACK_TIMEOUT_SECONDS = 10.0


def _check_timeout(timeout: float) -> float:
    """Refuse None, which turns the limit off, and a value that cancels the callback before it runs."""
    if timeout is None or not timeout > 0:
        raise ValueError(f"timeout must be a positive number of seconds, not {timeout!r}")
    return timeout


async def _run_callback(name: str, callback: Callable[[], Awaitable[None]], timeout: float) -> bool:
    """Run a cleanup callback. Log an error or a timeout, and return whether it succeeded."""
    try:
        task = asyncio.ensure_future(callback())
        # Not asyncio.wait_for: it waits for the cancelled callback, which can hang in its cleanup.
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            task.cancel()
            raise TimeoutError(f"no result after {timeout}s")
        if task.cancelled():
            raise RuntimeError("the callback was cancelled")
        task.result()
        return True
    except Exception:
        logger.exception(f"{name} callback failed")
        return False


class HitlTaskProcessor:
    """Default processor for HITL task status change notifications.

    Handles NotificationType.HITL_TASK_STATUS_CHANGE events. Notifies waiting agent code
    or queues SUBMITTED tasks for processing.
    """

    def __init__(self, notifier: Notifier[HitlTaskStatusChangeDetail] | None = None):
        self.notifier = notifier
        self.queue: QueueService | None = None  # Injected by NotificationHandler

    async def process(self, notification: Notification) -> dict[str, str]:
        logger.info("Processing HITL notification")

        detail = notification.detail
        if not isinstance(detail, HitlTaskStatusChangeDetail):
            logger.warning("Invalid detail type for HITL notification")
            return {"message": "Invalid HITL notification detail"}

        logger.info(
            f"HITL Task {detail.hitl_task_id}: {detail.old_status.value} -> {detail.new_status.value}"
        )

        if self.notifier and self.notifier.notify(detail):
            return {
                "message": "Notified waiter of HITL task status change",
                "hitlTaskId": detail.hitl_task_id,
            }

        if detail.new_status == HitlTaskStatus.SUBMITTED:
            if not self.queue:
                logger.warning("Queue not available for HITL task processing")
                return {"message": "Queue not available"}

            prompt = f"HITL Task {detail.hitl_task_id} is submitted"
            request_id = await self.queue.submit_request(
                message=prompt,
                sender="hitl_notification",
                context_id=detail.hitl_task_id,
                priority=RequestPriority.HIGH,
            )
            logger.info(f"Submitted HITL notification request {request_id} to queue")
            return {
                "message": "HITL notification processed",
                "hitlTaskId": detail.hitl_task_id,
                "requestId": request_id,
            }

        return {
            "message": "No processing needed",
        }


class OrchAgentStopProcessor:
    """Default processor for orchestrator agent stop event notifications.

    Handles NotificationType.ORCH_AGENT_STOP_EVENT events. Performs graceful shutdown
    of all subagents and the orchestrator agent.

    Args:
        on_stop: Optional async callback that runs before the shutdown, to release resources
            the agent holds. It runs once, for the stop event or the JSON-RPC ``atx_agent/stop``
            method, whichever comes first. Turns may still be running when it is called. On
            ``atx_agent/stop`` the server has already stopped its queue, checkpoint service, auth
            token refresher and own shared MCP client, so do not use them in it. An error or a
            timeout in it is logged and the shutdown goes on. A sync function is not supported. It
            runs, but is logged as failed. Do not block the event loop in it, because the time
            limit cannot stop a blocking call.
        timeout: Time limit in seconds for ``on_stop``. Raises ``ValueError`` if it is not positive.
    """

    # Class defaults, so a subclass that does not call super().__init__() still stops.
    on_stop: Callable[[], Awaitable[None]] | None = None
    timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS
    _on_stop_task: asyncio.Future[bool] | None = None

    def __init__(
        self,
        on_stop: Callable[[], Awaitable[None]] | None = None,
        timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS,
    ):
        self.on_stop = on_stop
        self.timeout = _check_timeout(timeout)

    async def run_on_stop(self) -> None:
        """Run ``on_stop`` if it has not run yet. A concurrent call waits until it is done."""
        if self.on_stop is None:
            return
        if self._on_stop_task is None:
            self._on_stop_task = asyncio.ensure_future(
                _run_callback("Agent stop", self.on_stop, self.timeout)
            )
        await asyncio.shield(self._on_stop_task)

    async def process(self, notification: Notification) -> dict[str, str]:
        logger.info("Processing agent stop event notification")

        detail = notification.detail
        if not isinstance(detail, OrchAgentStopEventDetail):
            logger.warning("Invalid detail type for agent stop notification")
            return {"message": "Invalid agent stop notification detail"}

        try:
            await self.run_on_stop()
        except Exception:
            logger.exception("Agent stop callback failed")

        agent_instance_id = detail.orch_agent_instance_id
        subagents = get_subagent_instances(agent_instance_id)

        stopped_count = 0
        for subagent in subagents:
            if shutdown_subagent_instance(subagent["agentInstanceId"]):
                stopped_count += 1

        shutdown_base_orchestrator_agent_instance()

        return {
            "message": f"Stopped the orchestration agent and {stopped_count} subagent(s)",
            "agentInstanceId": agent_instance_id,
        }


class JobStatusProcessor:
    """Processor for job status change notifications.

    Handles NotificationType.JOB_STATUS_CHANGE events. When the job reaches a terminal status
    (COMPLETED, FAILED or STOPPED), runs ``on_job_end`` with that status. The platform can end a
    job without an agent stop event, so put cleanup in both callbacks. It may run more than once
    (from both callbacks, or from a repeated notification), so make it idempotent. A repeated
    notification can start ``on_job_end`` while an earlier run still goes on.

    Args:
        on_job_end: Optional async callback that gets the terminal job status. Turns may still be
            running when it is called. An error or a timeout in it is logged, not raised. A sync
            function is not supported. It runs, but is logged as failed. Do not block the event
            loop in it, because the time limit cannot stop a blocking call.
        timeout: Time limit in seconds for ``on_job_end``. Raises ``ValueError`` if it is not positive.
    """

    def __init__(
        self,
        on_job_end: Callable[[str], Awaitable[None]] | None = None,
        timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS,
    ):
        self.on_job_end = on_job_end
        self.timeout = _check_timeout(timeout)

    async def process(self, notification: Notification) -> dict[str, str]:
        detail = notification.detail
        if not isinstance(detail, JobStatusChangeDetail):
            logger.warning("Invalid detail type for job status notification")
            return {"message": "Invalid job status notification detail"}

        logger.info(f"Job status: {detail.old_status} -> {detail.new_status}")
        if detail.new_status not in TERMINAL_JOB_STATUSES:
            return {"message": "No processing needed"}

        if self.on_job_end is not None:
            on_job_end = partial(self.on_job_end, detail.new_status)
            if not await _run_callback("Job end", on_job_end, self.timeout):
                return {"message": f"Job {detail.new_status}: job end callback failed"}

        return {"message": f"Job {detail.new_status}: job end processed"}


class SubagentStatusChangeProcessor:
    """Example processor that queues subagent status change notifications.

    Handles NotificationType.AGENT_STATUS_CHANGE events by queuing them for agent processing
    when the status change involves a subagent. A subagent that becomes IDLE, or goes from IDLE
    back to RUNNING, is not queued: it has not ended.
    """

    def __init__(self, notifier: Notifier[AgentStatusChangeDetail] | None = None):
        self.notifier = notifier
        self.queue: QueueService | None = None  # Injected by NotificationHandler

    async def process(self, notification: Notification) -> dict[str, str]:
        logger.info("Processing subagent status change notification")

        detail = notification.detail
        if not isinstance(detail, AgentStatusChangeDetail):
            logger.warning("Invalid detail type for agent status notification")
            return {"message": "Invalid agent status notification detail"}

        logger.info(
            f"Agent {detail.agent_instance_id}: {detail.old_status.value} -> {detail.new_status.value}"
        )

        idle, running = AgentInstanceStatus.IDLE, AgentInstanceStatus.RUNNING
        if detail.new_status is idle or (detail.old_status, detail.new_status) == (idle, running):
            return {"message": "No processing needed"}

        if self.notifier and self.notifier.notify(detail):
            return {"message": "Notified waiter of agent status change"}

        # Queue subagent status changes for processing
        if not self.queue:
            logger.warning("Queue not available for subagent status processing")
            return {"message": "Queue not available"}

        prompt = f"Subagent {detail.agent_instance_id} status changed to {detail.new_status.value}"
        request_id = await self.queue.submit_request(
            message=prompt,
            sender="subagent_status_notification",
            context_id=detail.agent_instance_id,
            priority=RequestPriority.NORMAL,
        )
        logger.info(f"Submitted subagent status notification request {request_id} to queue")

        return {
            "message": "Subagent status change queued for processing",
            "requestId": request_id,
        }
