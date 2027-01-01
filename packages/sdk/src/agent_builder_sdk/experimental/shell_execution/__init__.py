# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Experimental read-only shell tool. The API may change.

Usage:
    from agent_builder_sdk.experimental.shell_execution import create_shell_tool

    agent = Agent(tools=[create_shell_tool()])

Or via the agent factory:
    agent = create_default_async_orchestrator_with_subagent(enable_shell=True)
"""

from agent_builder_sdk.experimental.shell_execution.shell_execution_tool import create_shell_tool

__all__ = ["create_shell_tool"]
