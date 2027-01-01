# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Experimental tools that run code in an Amazon Bedrock AgentCore Code Interpreter sandbox. The API
may change.

Usage:
    from agent_builder_sdk.experimental.code_interpreter import create_code_interpreter_tools

    agent = Agent(tools=create_code_interpreter_tools())

Or via the agent factory, which also loads the ``sandbox-compute`` skill:
    agent = create_default_async_orchestrator_with_subagent(
        system_prompt="...", enable_code_interpreter=True
    )

Pass ``stop_sandbox_sessions`` to the server's job-end and agent-stop processors.
"""

from pathlib import Path

from agent_builder_sdk.experimental.code_interpreter.code_interpreter_tool import (
    create_code_interpreter_tools,
    stop_sandbox_sessions,
)

SKILLS_DIR = Path(__file__).parent / "skills"

__all__ = ["SKILLS_DIR", "create_code_interpreter_tools", "stop_sandbox_sessions"]
