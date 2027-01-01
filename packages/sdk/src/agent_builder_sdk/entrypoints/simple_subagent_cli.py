#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Simple command-line interface for running a subagent with AgentRuntimeServer.
"""

import argparse
import logging
import os

from agent_builder_sdk.agent_factory import (
    create_default_async_subagent,
    create_default_subagent,
)
from agent_builder_sdk.bedrock_model_factory import BedrockModelFactory, resolve_model_id
from agent_builder_sdk.logging_config import configure_logging
from agent_builder_sdk.server.agent_runtime_server import AgentRuntimeServer
from agent_builder_sdk.streaming.config import StreamingConfig
from agent_builder_sdk.utils import get_prompt_with_name

logger = logging.getLogger(__name__)


def create_parser() -> argparse.ArgumentParser:
    """Create command line argument parser."""
    parser = argparse.ArgumentParser(description="Run Base Subagent with AgentRuntimeServer")

    parser.add_argument(
        "--binary-location",
        help="Filepath to the location of the agentic MCP server binary",
        default="/home/amazon/AgentBuilderAgenticMCP/bin/agent-builder-agentic-mcp",
    )

    parser.add_argument(
        "--model-id",
        help="Bedrock model ID to use (default: ATX_MODEL_ID, else the default model in --region)",
    )

    parser.add_argument(
        "--region", default=os.getenv("AWS_REGION", "us-west-2"), help="AWS region for Bedrock"
    )

    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="Host to bind the server to",
    )

    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="Port to run the server on",
    )

    parser.add_argument(
        "--storage-dir", default="/tmp/sub_agent", help="Storage directory for agent data"
    )

    parser.add_argument(
        "--concurrent-streaming",
        action="store_true",
        help="Opt into streaming (per-user agents over a shared MCP client).",
    )
    parser.add_argument(
        "--emit-reasoning",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Emit reasoning/thinking on the stream (default: on). Only used with "
        "--concurrent-streaming.",
    )
    parser.add_argument(
        "--emit-tool-calls",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Emit tool-call events on the stream (default: on). Only used with "
        "--concurrent-streaming.",
    )

    return parser


def main():
    """Main entry point."""
    configure_logging()
    parser = create_parser()
    args = parser.parse_args()

    # Create agent factory with default configuration.
    # **kwargs absorbs server-provided params (e.g. conversation_repository when
    # concurrent streaming is enabled); a minimal subagent has no conversation history,
    # so it simply ignores them.
    def agent_factory(mcp_client, storage_dir, **kwargs):
        # If you're writing your own entry point based off this code,
        # use create_default_async_subagent instead. Streaming requires it: only the async
        # subagent is StreamingCapable.
        factory = (
            create_default_async_subagent if args.concurrent_streaming else create_default_subagent
        )
        return factory(
            mcp_client=mcp_client,
            system_prompt=get_prompt_with_name("test_subagent_prompt"),
            model=BedrockModelFactory.create_with_shared_capacity_role(
                model_id=resolve_model_id(args.model_id, args.region), region_name=args.region
            ),
        )

    # Passing a StreamingConfig opts into streaming; None (no --concurrent-streaming) leaves it off.
    streaming_config = (
        StreamingConfig(
            emit_reasoning=args.emit_reasoning,
            emit_tool_calls=args.emit_tool_calls,
        )
        if args.concurrent_streaming
        else None
    )

    # Create and start server
    server = AgentRuntimeServer(
        agent_factory=agent_factory,
        host=args.host,
        port=args.port,
        binary_location=args.binary_location,
        storage_dir=args.storage_dir,
        streaming_config=streaming_config,
    )

    # This will set up everything and run the server
    server.start()


if __name__ == "__main__":
    main()
