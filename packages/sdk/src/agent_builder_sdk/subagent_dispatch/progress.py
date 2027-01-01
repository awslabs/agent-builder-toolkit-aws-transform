# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Progress rows that a dispatched subagent writes while it works."""

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

from strands.hooks import BeforeToolsEvent, HookProvider, HookRegistry

from agent_builder_sdk.agentic_framework.agent_lifecycle import get_agent_instance_manager
from agent_builder_sdk.agentic_framework.client_factory import get_agentic_api_client
from agent_builder_sdk.agentic_framework.job_manager import JobManager
from agent_builder_sdk.env_var import get_agent_context_from_env

logger = logging.getLogger(__name__)

# The service's limit for the text of a worklog row.
MAX_ROW_CHARS = 250
# How long the tool calls of the turn wait for their row.
WRITE_TIMEOUT_SECONDS = 5.0


def _read_plan_step_id() -> Optional[str]:
    """The plan step that ``SubagentDispatcher`` put into the input of this agent's instance."""
    instance_id = get_agent_context_from_env().agent_instance_id
    instance = get_agent_instance_manager().get_status(instance_id)
    try:
        agent_input = json.loads((instance.get("agentInput") or {}).get("serializedPayload") or "")
    except ValueError:
        return None
    return agent_input.get("planStepId") if isinstance(agent_input, dict) else None


class StepProgressHook(HookProvider):
    """Writes what a subagent says before its tool calls to the worklog of its plan step.

    Add it to a subagent that ``SubagentDispatcher`` gives plan steps to::

        subagent.hooks.add_hook(StepProgressHook())

    The user of the job sees the rows while the subagent works, and the orchestrator runs no turn
    for them. The text of a model call without a tool call is not a row. A row that cannot be
    written is logged, and the turn goes on. An agent that got no plan step writes no rows.
    """

    def __init__(self) -> None:
        self._plan_step_id: Optional[str] = None
        self._plan_step_read = False
        # One thread of its own: the rows keep their order, and a call that hangs holds neither the
        # threads that run the tools nor the end of a sync subagent's turn.
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="step-progress")

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeToolsEvent, self._on_tool_calls)

    async def _on_tool_calls(self, event: BeforeToolsEvent) -> None:
        text = " ".join(
            " ".join(block["text"] for block in event.message["content"] if "text" in block).split()
        )
        if not text:
            return
        if len(text) > MAX_ROW_CHARS:
            text = text[: MAX_ROW_CHARS - 3] + "..."
        try:
            async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(self._writer, self._write_row, text)
        except Exception as error:
            logger.warning(f"A progress row was not confirmed: {error!r}")

    def _write_row(self, text: str) -> None:
        if not self._plan_step_read:
            self._plan_step_id = _read_plan_step_id()
            self._plan_step_read = True
        if self._plan_step_id:
            context = get_agent_context_from_env()
            JobManager(
                workspace_id=context.workspace_id,
                job_id=context.job_id,
                agent_instance_id=context.agent_instance_id,
                client=get_agentic_api_client(),
            ).create_worklog(self._plan_step_id, text)
