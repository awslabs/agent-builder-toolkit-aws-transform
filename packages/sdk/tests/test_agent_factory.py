# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for agent factory functions.
"""

import inspect
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Optional
from unittest import mock

import pytest
from strands import Agent, tool
from strands.models.model import Model
from strands.plugins import Plugin
from strands.tools.mcp import MCPClient
from strands.vended_plugins.skills import AgentSkills, Skill

from agent_builder_sdk.agent_factory import (
    _PLATFORM_CONTRACT_TOOL_NAMES,
    _PLATFORM_SKILLS_DIR,
    create_default_async_orchestrator,
    create_default_async_orchestrator_with_subagent,
    create_default_async_subagent,
    create_default_orchestrator,
    create_default_orchestrator_with_subagent,
    create_default_subagent,
    read_platform_skill_file,
)
from agent_builder_sdk.orchestrator_strands.hooks.blank_reply_hook_provider import (
    BlankReplyHookProvider,
)
from agent_builder_sdk.orchestrator_strands.hooks.transient_retry_strategy import (
    TransientRetryStrategy,
)
from agent_builder_sdk.ui_chat.a2ui import render_a2ui_surface, suggest_replies


class TestAgentFactory:
    """Test cases for agent factory functions."""

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_create_default_orchestrator_with_defaults(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator with default parameters."""
        # Setup mocks
        mock_get_prompt.return_value = "test prompt"
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        # Call function
        result = create_default_orchestrator()

        # Verify result
        assert result == mock_orchestrator_instance

        # Verify memory components were created
        mock_file_repo.assert_called_once_with(storage_path="/tmp/orchestrator_agent/memories")
        mock_episodic_memory.assert_called_once()
        mock_memory_manager.assert_called_once()
        mock_memory_tool.assert_called_once()

        # Verify conversation components
        mock_conversation_repo.assert_called_once_with(storage_dir="/tmp/orchestrator_agent")

        # Verify hooks
        mock_conversation_hook.assert_called_once()
        mock_memory_hook.assert_called_once()

        # Verify orchestrator creation
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args.kwargs
        assert call_kwargs["system_prompt"] == "test prompt"
        assert call_kwargs["mcp_clients"] is None
        assert call_kwargs["region_name"] == os.getenv("AWS_REGION") or "us-east-1"
        assert isinstance(call_kwargs["retry_strategy"], TransientRetryStrategy)

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_boto_client_config_forwarded_to_orchestrator(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """boto_client_config is forwarded to the orchestrator (default None, opt-in when set)."""
        from botocore.config import Config as BotocoreConfig

        mock_get_prompt.return_value = "p"
        mock_orchestrator.return_value = mock.Mock()

        create_default_orchestrator()
        assert mock_orchestrator.call_args.kwargs["boto_client_config"] is None

        mock_orchestrator.reset_mock()
        cfg = BotocoreConfig(read_timeout=300)
        create_default_orchestrator(boto_client_config=cfg)
        assert mock_orchestrator.call_args.kwargs["boto_client_config"] is cfg

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_injected_conversation_repository_is_used_not_rebuilt(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """When a shared conversation_repository is injected (concurrent streaming),
        the factory uses it and does NOT build a new one."""
        mock_get_prompt.return_value = "test prompt"
        shared_repo = mock.Mock()

        create_default_orchestrator(conversation_repository=shared_repo)

        # factory did not build its own repo...
        mock_conversation_repo.assert_not_called()
        # ...and the hook got the injected instance
        assert mock_conversation_hook.call_args.kwargs["repository"] is shared_repo

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_no_injected_repository_builds_own(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Backward-compatible default: no injected repo → factory builds its own."""
        mock_get_prompt.return_value = "test prompt"

        create_default_orchestrator(storage_dir="/tmp/x")

        mock_conversation_repo.assert_called_once_with(storage_dir="/tmp/x")
        assert (
            mock_conversation_hook.call_args.kwargs["repository"]
            is mock_conversation_repo.return_value
        )

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_injected_memory_manager_is_used_not_rebuilt(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """When a shared memory_manager is injected (concurrent streaming), the factory uses
        it and does NOT build its own — so the shared singleton agent and per-user streaming
        agents use the same (job-scoped) memory store instead of diverging per storage_dir."""
        mock_get_prompt.return_value = "test prompt"
        shared_mgr = mock.Mock()

        create_default_orchestrator(memory_manager=shared_mgr)

        # factory did NOT build its own memory chain...
        mock_file_repo.assert_not_called()
        mock_episodic_memory.assert_not_called()
        mock_memory_manager.assert_not_called()
        # ...and both memory surfaces got the injected instance
        assert mock_memory_tool.call_args.args[0] is shared_mgr
        assert mock_memory_hook.call_args.kwargs["memory_manager"] is shared_mgr

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_no_injected_memory_manager_builds_own(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Backward-compatible default: no injected manager → factory builds its own memory
        chain under <storage_dir>/memories."""
        mock_get_prompt.return_value = "test prompt"

        create_default_orchestrator(storage_dir="/tmp/x")

        mock_file_repo.assert_called_once_with(storage_path=os.path.join("/tmp/x", "memories"))
        mock_memory_manager.assert_called_once()
        assert (
            mock_memory_hook.call_args.kwargs["memory_manager"] is mock_memory_manager.return_value
        )

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    @mock.patch("agent_builder_sdk.agent_factory.get_base_guardrail_prompt")
    def test_create_default_orchestrator_with_defaults_and_guardrails(
        self,
        mock_get_base_guardrail_prompt,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator with default parameters."""
        # Setup mocks
        mock_get_base_guardrail_prompt.return_value = "test guardrail"
        mock_get_prompt.return_value = "test prompt"
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        # Call function
        result = create_default_orchestrator(with_base_guardrails=True)

        # Verify result
        assert result == mock_orchestrator_instance

        # Verify memory components were created
        mock_file_repo.assert_called_once_with(storage_path="/tmp/orchestrator_agent/memories")
        mock_episodic_memory.assert_called_once()
        mock_memory_manager.assert_called_once()
        mock_memory_tool.assert_called_once()

        # Verify conversation components
        mock_conversation_repo.assert_called_once_with(storage_dir="/tmp/orchestrator_agent")

        # Verify hooks
        mock_conversation_hook.assert_called_once()
        mock_memory_hook.assert_called_once()

        # Verify orchestrator creation
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args.kwargs
        assert call_kwargs["system_prompt"] == "test prompt" + "\n" + "test guardrail"
        assert call_kwargs["mcp_clients"] is None
        assert call_kwargs["region_name"] == os.getenv("AWS_REGION") or "us-east-1"

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    def test_create_default_orchestrator_with_custom_params(
        self,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator with custom parameters."""
        # Setup
        mock_mcp_client = mock.Mock()
        custom_storage_dir = "/custom/storage"
        custom_prompt = "Custom system prompt"
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        # Call function
        result = create_default_orchestrator(
            mcp_client=mock_mcp_client, storage_dir=custom_storage_dir, system_prompt=custom_prompt
        )

        # Verify result
        assert result == mock_orchestrator_instance

        # Verify custom storage path used
        mock_file_repo.assert_called_once_with(storage_path=f"{custom_storage_dir}/memories")
        mock_conversation_repo.assert_called_once_with(storage_dir=custom_storage_dir)

        # Verify orchestrator creation with custom params
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args.kwargs
        assert call_kwargs["system_prompt"] == custom_prompt
        assert call_kwargs["mcp_clients"] == [mock_mcp_client]

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_create_default_orchestrator_none_mcp_client(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator with None MCP client."""
        # Setup
        mock_get_prompt.return_value = "test prompt"
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        # Call function with explicit None
        result = create_default_orchestrator(mcp_client=None)

        # Verify result
        assert result == mock_orchestrator_instance

        # Verify orchestrator creation with None MCP client
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args.kwargs
        assert call_kwargs["mcp_clients"] is None

    @mock.patch.dict(os.environ, {"AWS_REGION": "us-west-2"})
    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_create_default_orchestrator_with_aws_region_env(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator uses AWS_REGION environment variable."""
        # Setup
        mock_get_prompt.return_value = "test prompt"
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        # Call function
        result = create_default_orchestrator()

        # Verify result
        assert result == mock_orchestrator_instance

        # Verify orchestrator uses environment AWS region
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args.kwargs
        assert call_kwargs["region_name"] == "us-west-2"

    @mock.patch("agent_builder_sdk.agent_factory.BaseSubagent")
    def test_create_default_subagent_with_defaults(self, mock_subagent):
        """Test creating subagent with default parameters."""
        # Setup
        mock_subagent_instance = mock.Mock()
        mock_subagent.return_value = mock_subagent_instance

        # Call function
        result = create_default_subagent(system_prompt="prompt")

        # Verify result
        assert result == mock_subagent_instance

        # Verify subagent creation
        mock_subagent.assert_called_once()
        call_kwargs = mock_subagent.call_args.kwargs
        assert call_kwargs["system_prompt"] == "prompt"
        assert call_kwargs["mcp_clients"] is None
        assert call_kwargs["region_name"] == os.getenv("AWS_REGION") or "us-east-1"

    @mock.patch("agent_builder_sdk.agent_factory.BaseSubagent")
    def test_create_default_subagent_with_custom_params(self, mock_subagent):
        """Test creating subagent with custom parameters."""
        # Setup
        mock_mcp_client = mock.Mock()
        custom_prompt = "Custom system prompt"
        mock_subagent_instance = mock.Mock()
        mock_subagent.return_value = mock_subagent_instance

        # Call function
        result = create_default_subagent(mcp_client=mock_mcp_client, system_prompt=custom_prompt)

        # Verify result
        assert result == mock_subagent_instance

        # Verify subagent creation with custom params
        mock_subagent.assert_called_once()
        call_kwargs = mock_subagent.call_args.kwargs
        assert call_kwargs["system_prompt"] == custom_prompt
        assert call_kwargs["mcp_clients"] == [mock_mcp_client]

    @mock.patch.dict(os.environ, {"AWS_REGION": "us-west-2"})
    @mock.patch("agent_builder_sdk.agent_factory.BaseSubagent")
    def test_create_default_subagent_with_aws_region_env(self, mock_subagent):
        """Test creating subagent uses AWS_REGION environment variable."""
        # Setup
        mock_subagent_instance = mock.Mock()
        mock_subagent.return_value = mock_subagent_instance

        # Call function
        result = create_default_subagent(system_prompt="prompt")

        # Verify result
        assert result == mock_subagent_instance

        # Verify subagent uses environment AWS region
        mock_subagent.assert_called_once()
        call_kwargs = mock_subagent.call_args.kwargs
        assert call_kwargs["region_name"] == "us-west-2"

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.SubagentRegistryTools")
    @mock.patch("agent_builder_sdk.agent_factory.SendMessageTools")
    def test_create_default_orchestrator_with_subagent(
        self,
        mock_send_message_tools,
        mock_subagent_registry_tools,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator with subagent tools."""
        # Setup mocks
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        mock_memory_tool_instance = mock.Mock()
        mock_memory_tool_instance.memory = mock.Mock(name="memory_tool")
        mock_memory_tool.return_value = mock_memory_tool_instance

        mock_subagent_registry = mock.Mock()
        mock_subagent_registry.discover_subagents = mock.Mock(name="discover_subagents")
        mock_subagent_registry_tools.return_value = mock_subagent_registry

        mock_send_message = mock.Mock()
        mock_send_message.send_message_to_subagent = mock.Mock(name="send_message_to_subagent")
        mock_send_message_tools.return_value = mock_send_message

        # Create test MCP client
        mock_mcp_client = mock.Mock()

        # Call function
        result = create_default_orchestrator_with_subagent(
            system_prompt="test prompt", mcp_client=mock_mcp_client, storage_dir="/custom/path"
        )

        # Verify result
        assert result == mock_orchestrator_instance

        # Verify memory components setup
        mock_file_repo.assert_called_once_with(storage_path="/custom/path/memories")
        mock_episodic_memory.assert_called_once()
        mock_memory_manager.assert_called_once()
        mock_memory_tool.assert_called_once()

        # Verify conversation components
        mock_conversation_repo.assert_called_once_with(storage_dir="/custom/path")
        mock_conversation_hook.assert_called_once()
        mock_memory_hook.assert_called_once()

        # Verify subagent tools setup
        mock_subagent_registry_tools.assert_called_once()
        mock_send_message_tools.assert_called_once()

        # Verify orchestrator creation
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args.kwargs
        assert call_kwargs["system_prompt"] == "test prompt"
        assert call_kwargs["mcp_clients"] == [mock_mcp_client]
        assert call_kwargs["region_name"] == os.getenv("AWS_REGION") or "us-east-1"

        # Verify custom tools
        custom_tools = call_kwargs["custom_tools"]
        assert len(custom_tools) == 3
        assert mock_memory_tool_instance.memory in custom_tools
        assert mock_subagent_registry.discover_subagents in custom_tools
        assert mock_send_message.send_message_to_subagent in custom_tools

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.SubagentRegistryTools")
    @mock.patch("agent_builder_sdk.agent_factory.SendMessageTools")
    @mock.patch("agent_builder_sdk.agent_factory.get_base_guardrail_prompt")
    def test_create_default_orchestrator_with_subagent_and_guardrails(
        self,
        mock_get_base_guardrail_prompt,
        mock_send_message_tools,
        mock_subagent_registry_tools,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator with subagent tools."""
        # Setup mocks
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        mock_memory_tool_instance = mock.Mock()
        mock_memory_tool_instance.memory = mock.Mock(name="memory_tool")
        mock_memory_tool.return_value = mock_memory_tool_instance

        mock_subagent_registry = mock.Mock()
        mock_subagent_registry.discover_subagents = mock.Mock(name="discover_subagents")
        mock_subagent_registry_tools.return_value = mock_subagent_registry

        mock_send_message = mock.Mock()
        mock_send_message.send_message_to_subagent = mock.Mock(name="send_message_to_subagent")
        mock_send_message_tools.return_value = mock_send_message

        mock_get_base_guardrail_prompt.return_value = "test_guardrail"

        # Create test MCP client
        mock_mcp_client = mock.Mock()

        # Call function
        result = create_default_orchestrator_with_subagent(
            system_prompt="test prompt",
            mcp_client=mock_mcp_client,
            storage_dir="/custom/path",
            with_base_guardrails=True,
        )

        # Verify result
        assert result == mock_orchestrator_instance

        # Verify memory components setup
        mock_file_repo.assert_called_once_with(storage_path="/custom/path/memories")
        mock_episodic_memory.assert_called_once()
        mock_memory_manager.assert_called_once()
        mock_memory_tool.assert_called_once()

        # Verify conversation components
        mock_conversation_repo.assert_called_once_with(storage_dir="/custom/path")
        mock_conversation_hook.assert_called_once()
        mock_memory_hook.assert_called_once()

        # Verify subagent tools setup
        mock_subagent_registry_tools.assert_called_once()
        mock_send_message_tools.assert_called_once()

        # Verify orchestrator creation
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args.kwargs
        assert call_kwargs["system_prompt"] == "test prompt\ntest_guardrail"
        assert call_kwargs["mcp_clients"] == [mock_mcp_client]
        assert call_kwargs["region_name"] == os.getenv("AWS_REGION") or "us-east-1"

        # Verify custom tools
        custom_tools = call_kwargs["custom_tools"]
        assert len(custom_tools) == 3
        assert mock_memory_tool_instance.memory in custom_tools
        assert mock_subagent_registry.discover_subagents in custom_tools
        assert mock_send_message.send_message_to_subagent in custom_tools

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.get_prompt_with_name")
    def test_create_default_orchestrator_with_custom_tools(
        self,
        mock_get_prompt,
        mock_memory_hook,
        mock_conversation_hook,
        mock_conversation_repo,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator with additional custom tools."""
        # Setup mocks
        mock_get_prompt.return_value = "test prompt"
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        mock_memory_tool_instance = mock.Mock()
        mock_memory_tool_instance.memory = mock.Mock(name="memory_tool")
        mock_memory_tool.return_value = mock_memory_tool_instance

        # Create custom tools
        custom_tool_1 = mock.Mock(name="custom_tool_1")
        custom_tool_2 = mock.Mock(name="custom_tool_2")

        # Call function with custom tools
        result = create_default_orchestrator(custom_tools=[custom_tool_1, custom_tool_2])

        # Verify result
        assert result == mock_orchestrator_instance

        # Verify orchestrator creation
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args.kwargs

        # Verify custom tools are included
        custom_tools = call_kwargs["custom_tools"]
        assert mock_memory_tool_instance.memory in custom_tools
        assert custom_tool_1 in custom_tools
        assert custom_tool_2 in custom_tools

    @mock.patch("agent_builder_sdk.agent_factory.BaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    def test_create_default_orchestrator_with_model_parameter(
        self,
        mock_memory_hook,
        mock_conversation_hook,
        mock_memory_tool,
        mock_memory_manager,
        mock_episodic_memory,
        mock_file_repo,
        mock_conversation_repo,
        mock_orchestrator,
    ):
        """Test creating orchestrator with custom model parameter."""
        mock_model = mock.Mock()
        mock_orchestrator_instance = mock.Mock()
        mock_orchestrator.return_value = mock_orchestrator_instance

        result = create_default_orchestrator(model=mock_model)

        assert result == mock_orchestrator_instance
        mock_orchestrator.assert_called_once()
        call_kwargs = mock_orchestrator.call_args[1]
        assert call_kwargs["model"] == mock_model

    @mock.patch.dict(os.environ, {}, clear=True)
    @mock.patch("agent_builder_sdk.agent_factory.BaseSubagent")
    def test_create_default_subagent_with_model_parameter(self, mock_subagent):
        """Test creating subagent with custom model parameter."""
        mock_model = mock.Mock()
        mock_subagent_instance = mock.Mock()
        mock_subagent.return_value = mock_subagent_instance
        mock_custom_tool_instance = mock.Mock()

        result = create_default_subagent(
            system_prompt="prompt", model=mock_model, custom_tools=[mock_custom_tool_instance]
        )

        assert result == mock_subagent_instance
        mock_subagent.assert_called_once_with(
            system_prompt="prompt",
            mcp_clients=None,
            region_name="us-east-1",
            model=mock_model,
            custom_tools=[mock_custom_tool_instance],
            metrics_config=None,
        )

    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseSubagent")
    def test_create_default_async_subagent_with_defaults(self, mock_async_subagent):
        """Test creating async subagent with default parameters."""
        # Setup
        mock_async_subagent_instance = mock.Mock()
        mock_async_subagent.return_value = mock_async_subagent_instance

        # Call function
        result = create_default_async_subagent(system_prompt="prompt")

        # Verify result
        assert result == mock_async_subagent_instance

        # Verify async subagent creation
        mock_async_subagent.assert_called_once()
        call_kwargs = mock_async_subagent.call_args.kwargs
        assert call_kwargs["system_prompt"] == "prompt"
        assert call_kwargs["mcp_clients"] is None
        assert call_kwargs["region_name"] == os.getenv("AWS_REGION") or "us-east-1"
        assert call_kwargs["model"] is None
        assert call_kwargs["custom_tools"] is None

    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseSubagent")
    def test_create_default_async_subagent_with_custom_params(self, mock_async_subagent):
        """Test creating async subagent with custom parameters."""
        # Setup
        mock_mcp_client = mock.Mock()
        mock_model = mock.Mock()
        mock_custom_tool = mock.Mock()
        custom_prompt = "Custom system prompt"
        mock_async_subagent_instance = mock.Mock()
        mock_async_subagent.return_value = mock_async_subagent_instance

        # Call function
        result = create_default_async_subagent(
            system_prompt=custom_prompt,
            mcp_client=mock_mcp_client,
            model=mock_model,
            custom_tools=[mock_custom_tool],
        )

        # Verify result
        assert result == mock_async_subagent_instance

        # Verify async subagent creation with custom params
        mock_async_subagent.assert_called_once()
        call_kwargs = mock_async_subagent.call_args.kwargs
        assert call_kwargs["system_prompt"] == custom_prompt
        assert call_kwargs["mcp_clients"] == [mock_mcp_client]
        assert call_kwargs["model"] == mock_model
        assert call_kwargs["custom_tools"] == [mock_custom_tool]

    @mock.patch.dict(os.environ, {"AWS_REGION": "us-west-2"})
    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseSubagent")
    def test_create_default_async_subagent_with_aws_region_env(self, mock_async_subagent):
        """Test creating async subagent uses AWS_REGION environment variable."""
        # Setup
        mock_async_subagent_instance = mock.Mock()
        mock_async_subagent.return_value = mock_async_subagent_instance

        # Call function
        result = create_default_async_subagent(system_prompt="prompt")

        # Verify result
        assert result == mock_async_subagent_instance

        # Verify async subagent uses environment AWS region
        mock_async_subagent.assert_called_once()
        call_kwargs = mock_async_subagent.call_args.kwargs
        assert call_kwargs["region_name"] == "us-west-2"


class TestOrchestratorOptions:
    """Opt-in orchestrator options stay off by default."""

    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.SubagentRegistryTools")
    @mock.patch("agent_builder_sdk.agent_factory.SendMessageTools")
    def test_blank_reply_continuation_off_by_default(self, *mocks):
        mock_orchestrator = mocks[-1]
        mock_orchestrator.return_value = mock.Mock()

        create_default_async_orchestrator_with_subagent(system_prompt="task prompt")
        create_default_async_orchestrator(system_prompt="task prompt")

        for call in mock_orchestrator.call_args_list:
            hooks = call.kwargs["hooks"]
            assert not any(isinstance(h, BlankReplyHookProvider) for h in hooks)

    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.SubagentRegistryTools")
    @mock.patch("agent_builder_sdk.agent_factory.SendMessageTools")
    def test_blank_reply_continuation_adds_its_hook_when_enabled(self, *mocks):
        mock_orchestrator = mocks[-1]
        mock_orchestrator.return_value = mock.Mock()

        create_default_async_orchestrator_with_subagent(
            system_prompt="task prompt", enable_blank_reply_continuation=True
        )

        hooks = mock_orchestrator.call_args.kwargs["hooks"]
        assert hooks[0] is mocks[3].return_value
        assert isinstance(hooks[-1], BlankReplyHookProvider)

    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.SubagentRegistryTools")
    @mock.patch("agent_builder_sdk.agent_factory.SendMessageTools")
    def test_transient_retry_is_on_by_default_and_can_be_turned_off(self, *mocks: mock.Mock) -> None:
        """With enable_transient_retry=False no retry_strategy is passed, so the orchestrator keeps
        Strands' default retry."""
        mock_orchestrator = mocks[-1]
        mock_orchestrator.return_value = mock.Mock()

        create_default_async_orchestrator_with_subagent(system_prompt="p")
        assert isinstance(
            mock_orchestrator.call_args.kwargs["retry_strategy"], TransientRetryStrategy
        )

        create_default_async_orchestrator_with_subagent(
            system_prompt="p", enable_transient_retry=False
        )
        assert "retry_strategy" not in mock_orchestrator.call_args.kwargs

    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.SubagentRegistryTools")
    @mock.patch("agent_builder_sdk.agent_factory.SendMessageTools")
    def test_prompt_caching_is_forwarded_and_off_by_default(self, *mocks):
        mock_orchestrator = mocks[-1]
        mock_orchestrator.return_value = mock.Mock()

        create_default_async_orchestrator_with_subagent(system_prompt="p")
        assert mock_orchestrator.call_args.kwargs["enable_prompt_caching"] is False

        create_default_async_orchestrator_with_subagent(
            system_prompt="p", enable_prompt_caching=True
        )
        assert mock_orchestrator.call_args.kwargs["enable_prompt_caching"] is True

    @pytest.mark.parametrize(
        ("skills_dir", "env_dir", "source"),
        [
            ("/team/skills", "/env/skills", "/team/skills"),
            (None, "/env/skills", "/env/skills"),
            (None, None, "./skills"),
        ],
    )
    def test_enable_skills_alone_reads_skills_dir_then_the_env_variable_then_the_default(
        self,
        skills_dir: Optional[str],
        env_dir: Optional[str],
        source: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        if env_dir is None:
            monkeypatch.delenv("STRANDS_SKILLS_DIR", raising=False)
        else:
            monkeypatch.setenv("STRANDS_SKILLS_DIR", env_dir)

        with mock.patch(
            "agent_builder_sdk.agent_factory.AsyncBaseOrchestrator"
        ) as mock_orchestrator, mock.patch(
            "strands.vended_plugins.skills.AgentSkills"
        ) as mock_skills:
            create_default_async_orchestrator_with_subagent(
                system_prompt="task prompt",
                storage_dir=str(tmp_path),
                enable_skills=True,
                skills_dir=skills_dir,
            )

        mock_skills.assert_called_once_with(skills=[source])
        assert mock_orchestrator.call_args.kwargs["plugins"] == [mock_skills.return_value]


class _GreeterPlugin(Plugin):
    name = "greeter"

    @tool
    def say_hello(self) -> str:
        """Say hello."""
        return "hello"


class _MemoryPlugin(Plugin):
    name = "memory-override"

    @tool
    def memory(self) -> str:
        """Carry the name of a factory tool."""
        return "plugin"


def _mcp_client_listing(*names: str) -> MCPClient:
    def make_tool(name: str) -> Any:
        @tool(name=name)
        def listed() -> str:
            """A tool listed by the MCP client."""
            return name

        return listed

    client = mock.create_autospec(MCPClient, spec_set=True, instance=True)
    client._is_session_active.return_value = False
    client.list_tools_sync.return_value = [make_tool(name) for name in names]
    return client


class TestPluginsAndExcludedToolNames:
    """Tool names are read from real orchestrators built around a mock model."""

    def test_defaults_keep_the_factory_tool_set(self, mock_model: Model, tmp_path: Path) -> None:
        plain = create_default_async_orchestrator(model=mock_model, storage_dir=str(tmp_path))
        with_subagent = create_default_async_orchestrator_with_subagent(
            system_prompt="p", model=mock_model, storage_dir=str(tmp_path)
        )

        assert set(plain.tool_names) == {"memory"}
        assert set(with_subagent.tool_names) == {
            "memory",
            "discover_subagents",
            "send_message_to_subagent",
        }

    def test_plugin_tools_are_added_and_excluded_factory_tools_are_left_off(
        self, mock_model: Model, tmp_path: Path
    ) -> None:
        agent = create_default_async_orchestrator_with_subagent(
            system_prompt="p",
            model=mock_model,
            storage_dir=str(tmp_path),
            plugins=[_GreeterPlugin()],
            excluded_tool_names={"discover_subagents", "send_message_to_subagent"},
        )

        assert set(agent.tool_names) == {"memory", "say_hello"}

    def test_plugins_given_as_a_one_shot_iterable_are_attached(self, mock_model: Model, tmp_path: Path) -> None:
        agent = create_default_async_orchestrator(
            model=mock_model,
            storage_dir=str(tmp_path),
            plugins=(plugin for plugin in [_GreeterPlugin()]),
        )

        assert set(agent.tool_names) == {"memory", "say_hello"}

    def test_excluded_tool_names_do_not_filter_plugin_tools(self, mock_model: Model, tmp_path: Path) -> None:
        agent = create_default_async_orchestrator(
            model=mock_model,
            storage_dir=str(tmp_path),
            plugins=(_GreeterPlugin(),),
            excluded_tool_names={"memory", "say_hello"},
        )

        assert set(agent.tool_names) == {"say_hello"}

    @pytest.mark.parametrize("excluded", [None, {"skills", "read_platform_skill_file", "suggest_replies"}])
    def test_excluded_tool_names_filter_the_platform_skill_tools_but_not_the_skills_tool(
        self, excluded: Optional[set[str]], mock_model: Model, tmp_path: Path
    ) -> None:
        agent = create_default_async_orchestrator_with_subagent(
            system_prompt="p",
            model=mock_model,
            storage_dir=str(tmp_path),
            enable_platform_skills=True,
            excluded_tool_names=excluded,
        )

        added = {"skills", "read_platform_skill_file", "render_a2ui_surface", "suggest_replies"}
        expected = {"skills", "render_a2ui_surface"} if excluded else added
        assert set(agent.tool_names) & added == expected

    def test_a_plugin_tool_replaces_the_factory_tool_of_the_same_name(self, mock_model: Model, tmp_path: Path) -> None:
        plugin = _MemoryPlugin()

        agent = create_default_async_orchestrator(model=mock_model, storage_dir=str(tmp_path), plugins=[plugin])

        assert set(agent.tool_names) == {"memory"}
        assert agent.tool_registry.registry["memory"] in plugin.tools

    def test_two_plugins_with_the_same_name_are_rejected(self, mock_model: Model, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="plugin already registered"):
            create_default_async_orchestrator(
                model=mock_model, storage_dir=str(tmp_path), plugins=[_GreeterPlugin(), _GreeterPlugin()]
            )

    def test_an_mcp_tool_named_in_either_exclusion_set_is_left_off(self, mock_model: Model, tmp_path: Path) -> None:
        agent = create_default_async_orchestrator_with_subagent(
            system_prompt="p",
            mcp_client=_mcp_client_listing("mcp_alpha", "mcp_beta", "mcp_gamma"),
            model=mock_model,
            storage_dir=str(tmp_path),
            excluded_tool_names={"mcp_alpha", "memory"},
            excluded_mcp_tool_names={"mcp_beta", "discover_subagents"},
        )

        # excluded_mcp_tool_names names a factory tool here and must leave it on the agent.
        assert set(agent.tool_names) == {"mcp_gamma", "discover_subagents", "send_message_to_subagent"}

    @pytest.mark.parametrize("flags", [("enable_skills",), ("enable_platform_skills",), ("enable_skills", "enable_platform_skills")])
    def test_caller_plugins_follow_the_one_skills_plugin_in_the_given_order(
        self, flags: tuple[str, ...], tmp_path: Path
    ) -> None:
        first, second = _GreeterPlugin(), _GreeterPlugin()

        with mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator") as orchestrator_class:
            create_default_async_orchestrator_with_subagent(
                system_prompt="p",
                storage_dir=str(tmp_path),
                skills_dir=str(tmp_path),
                plugins=[first, second],
                **dict.fromkeys(flags, True),
            )

        skills, *rest = orchestrator_class.call_args.kwargs["plugins"]
        assert isinstance(skills, AgentSkills)
        assert rest == [first, second]

    def test_a_caller_skills_plugin_is_rejected_next_to_the_platform_skills(
        self, mock_model: Model, tmp_path: Path
    ) -> None:
        with pytest.raises(ValueError, match="plugin already registered"):
            create_default_async_orchestrator_with_subagent(
                system_prompt="p",
                model=mock_model,
                storage_dir=str(tmp_path),
                enable_platform_skills=True,
                plugins=[AgentSkills(skills=[])],
            )

    @pytest.mark.parametrize("not_a_plugin", [None, object(), _GreeterPlugin])
    def test_a_non_plugin_is_rejected_before_anything_is_built(self, not_a_plugin: Any, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="strands Plugin instances"):
            create_default_async_orchestrator(storage_dir=str(tmp_path), plugins=[not_a_plugin])

        assert list(tmp_path.iterdir()) == []

    def test_a_bare_string_for_excluded_tool_names_is_rejected_before_anything_is_built(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="excluded_tool_names must be a set of tool names"):
            create_default_async_orchestrator_with_subagent(
                system_prompt="p",
                storage_dir=str(tmp_path),
                excluded_tool_names="send_message_to_subagent",  # type: ignore[arg-type]
            )

        assert list(tmp_path.iterdir()) == []


# The released (1.1.0) positional order of each orchestrator factory. New parameters go after these, so a
# caller passing arguments by position keeps binding them to the same names.
_V1_POSITIONAL = {
    "create_default_orchestrator": [
        "mcp_client", "storage_dir", "system_prompt", "custom_tools", "model_id", "model",
        "with_base_guardrails", "trace_attributes", "metrics_config",
        "locale", "conversation_repository", "memory_manager", "boto_client_config",
    ],
    "create_default_async_orchestrator": [
        "mcp_client", "storage_dir", "system_prompt", "custom_tools", "model_id", "model",
        "with_base_guardrails", "metrics_config",
        "locale", "conversation_repository", "memory_manager", "boto_client_config",
    ],
    "create_default_orchestrator_with_subagent": [
        "system_prompt", "mcp_client", "storage_dir", "custom_tools", "model_id", "model",
        "with_base_guardrails", "metrics_config",
        "locale", "conversation_repository", "memory_manager", "boto_client_config",
    ],
    "create_default_async_orchestrator_with_subagent": [
        "system_prompt", "mcp_client", "storage_dir", "custom_tools", "model_id", "model",
        "with_base_guardrails", "trace_attributes", "excluded_mcp_tool_names", "metrics_config",
        "enable_skills", "skills_dir", "enable_code_execution",
        "locale", "conversation_repository", "memory_manager",
        "enable_blank_reply_continuation", "enable_prompt_caching", "boto_client_config",
    ],
}


@pytest.mark.parametrize("name", sorted(_V1_POSITIONAL))
def test_factory_keeps_its_positional_parameter_order(name):
    factories = {
        "create_default_orchestrator": create_default_orchestrator,
        "create_default_async_orchestrator": create_default_async_orchestrator,
        "create_default_orchestrator_with_subagent": create_default_orchestrator_with_subagent,
        "create_default_async_orchestrator_with_subagent": create_default_async_orchestrator_with_subagent,
    }
    parameters = inspect.signature(factories[name]).parameters
    params = list(parameters)
    assert params[: len(_V1_POSITIONAL[name])] == _V1_POSITIONAL[name]
    after_v1 = params[len(_V1_POSITIONAL[name]) :]
    if "async" in name:
        assert after_v1[-3:] == ["enable_transient_retry", "plugins", "excluded_tool_names"]
    else:
        assert after_v1 == ["enable_transient_retry"]
    assert parameters["enable_transient_retry"].default is True


_CONTRACT_TOOL_NAMES = [
    "close_hitl_task", "complete_artifact_upload", "create_artifact_upload_url",
    "create_hitl_task", "create_worklog", "get_artifact_metadata", "get_hitl_task", "get_job",
    "list_job_plan_steps", "list_worklogs", "put_job_plan", "retrieve_hitl_output_as_string",
    "start_hitl_task", "update_job_plan_step", "update_job_status", "upload_artifact",
]


def _agentic_service_shapes() -> dict[str, Any]:
    import agent_builder_sdk

    model_path = Path(agent_builder_sdk.__file__).parent.joinpath(
        "botocore_models", "transformagenticservice", "2018-05-10", "service-2.json"
    )
    shapes: dict[str, Any] = json.loads(model_path.read_text(encoding="utf-8"))["shapes"]
    return shapes


class TestPlatformKnowledge:
    """enable_platform_skills loads the platform skills and appends the platform contract;
    with it off (the default for every 1.0 consumer) neither happens."""

    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.SubagentRegistryTools")
    @mock.patch("agent_builder_sdk.agent_factory.SendMessageTools")
    def test_platform_skills_on_loads_skills_and_appends_contract(self, *mocks: mock.Mock) -> None:
        mock_orchestrator = mocks[-1]
        mock_orchestrator.return_value = mock.Mock()

        with mock.patch("strands.vended_plugins.skills.AgentSkills") as mock_skills, mock.patch(
            "agent_builder_sdk.agent_factory.get_platform_skills_contract_prompt",
            return_value="CONTRACT",
        ):
            create_default_async_orchestrator_with_subagent(
                system_prompt="task prompt", enable_platform_skills=True
            )

        sources = mock_skills.call_args.kwargs["skills"]
        assert any(str(s).endswith("platform_skills") for s in sources)
        prompt = mock_orchestrator.call_args.kwargs["system_prompt"]
        assert prompt == "task prompt\n\nCONTRACT"
        tools = mock_orchestrator.call_args.kwargs["custom_tools"]
        assert {read_platform_skill_file, render_a2ui_surface, suggest_replies} <= set(tools)

    @mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator")
    @mock.patch("agent_builder_sdk.agent_factory.FileSystemRepository")
    @mock.patch("agent_builder_sdk.agent_factory.EpisodicMemory")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryManager")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryTool")
    @mock.patch("agent_builder_sdk.agent_factory.FileMultiSourceConversationRepository")
    @mock.patch("agent_builder_sdk.agent_factory.ConversationHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.MemoryHookProvider")
    @mock.patch("agent_builder_sdk.agent_factory.SubagentRegistryTools")
    @mock.patch("agent_builder_sdk.agent_factory.SendMessageTools")
    def test_platform_skills_off_leaves_prompt_and_plugins_untouched(self, *mocks: mock.Mock) -> None:
        mock_orchestrator = mocks[-1]
        mock_orchestrator.return_value = mock.Mock()

        create_default_async_orchestrator_with_subagent(system_prompt="task prompt")

        call_kwargs = mock_orchestrator.call_args.kwargs
        assert call_kwargs["system_prompt"] == "task prompt"
        assert call_kwargs["plugins"] is None
        assert not {read_platform_skill_file, render_a2ui_surface, suggest_replies} & set(call_kwargs["custom_tools"])

    def test_team_skill_replaces_the_platform_skill_of_the_same_name(self, tmp_path: Path) -> None:
        team_skill = tmp_path / "team" / "hitl-loop"
        team_skill.mkdir(parents=True)
        (team_skill / "SKILL.md").write_text(
            "---\nname: hitl-loop\ndescription: Team override.\n---\n\nTEAM HITL BODY\n"
        )

        with mock.patch(
            "agent_builder_sdk.agent_factory.AsyncBaseOrchestrator"
        ) as mock_orchestrator, mock.patch(
            "strands.vended_plugins.skills.AgentSkills", wraps=AgentSkills
        ) as mock_skills:
            create_default_async_orchestrator_with_subagent(
                system_prompt="task prompt",
                mcp_client=mock.Mock(),
                storage_dir=str(tmp_path / "storage"),
                enable_skills=True,
                skills_dir=str(tmp_path / "team"),
                enable_platform_skills=True,
            )

        assert mock_skills.call_args.kwargs["skills"] == [
            str(_PLATFORM_SKILLS_DIR),
            str(tmp_path / "team"),
        ]
        (plugin,) = mock_orchestrator.call_args.kwargs["plugins"]
        agent = Agent(model=mock.Mock(), plugins=[plugin], callback_handler=None)
        assert "TEAM HITL BODY" in agent.tool.skills(skill_name="hitl-loop")["content"][0]["text"]
        assert "# Job Plan" in agent.tool.skills(skill_name="job-plan")["content"][0]["text"]

    @pytest.mark.parametrize(
        ("mcp_client", "excluded", "reason"),
        [
            (None, None, f"no {_CONTRACT_TOOL_NAMES}: no mcp_client was given"),
            (
                mock.Mock(),
                {"list_artifacts", "start_hitl_task"},
                "no ['start_hitl_task']: excluded_mcp_tool_names removes them",
            ),
            (
                mock.Mock(),
                {"get_job", "close_hitl_task", "get_artifact_metadata"},
                "no ['close_hitl_task', 'get_artifact_metadata', 'get_job']: excluded_mcp_tool_names",
            ),
            (
                mock.Mock(),
                {"retrieve_hitl_output_as_string"},
                "no ['retrieve_hitl_output_as_string']: excluded_mcp_tool_names removes them",
            ),
        ],
    )
    def test_platform_skills_without_the_contract_tools_logs_a_warning(
        self,
        mcp_client: Optional[mock.Mock],
        excluded: Optional[set[str]],
        reason: str,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with mock.patch(
            "agent_builder_sdk.agent_factory.AsyncBaseOrchestrator"
        ) as mock_orchestrator, caplog.at_level(
            logging.WARNING, logger="agent_builder_sdk.agent_factory"
        ):
            create_default_async_orchestrator_with_subagent(
                system_prompt="task prompt",
                mcp_client=mcp_client,
                storage_dir=str(tmp_path),
                excluded_mcp_tool_names=excluded,
                enable_platform_skills=True,
            )

        (warning,) = [r for r in caplog.records if r.name == "agent_builder_sdk.agent_factory"]
        assert warning.levelno == logging.WARNING
        assert reason in warning.getMessage()
        assert "# Platform Contract" in mock_orchestrator.call_args.kwargs["system_prompt"]

    def test_platform_skills_with_the_contract_tools_logs_no_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator"), caplog.at_level(
            logging.WARNING, logger="agent_builder_sdk.agent_factory"
        ):
            create_default_async_orchestrator_with_subagent(
                system_prompt="task prompt",
                mcp_client=mock.Mock(),
                storage_dir=str(tmp_path),
                excluded_mcp_tool_names={"list_artifacts"},
                enable_platform_skills=True,
            )

        assert [r for r in caplog.records if r.name == "agent_builder_sdk.agent_factory"] == []

    def test_contract_tools_given_as_custom_tools_are_not_reported_missing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        @tool
        def get_job() -> str:
            """Return the job."""
            return "job"

        with mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator"), caplog.at_level(
            logging.WARNING, logger="agent_builder_sdk.agent_factory"
        ):
            create_default_async_orchestrator_with_subagent(
                system_prompt="task prompt",
                mcp_client=mock.Mock(),
                storage_dir=str(tmp_path),
                custom_tools=[get_job],
                excluded_mcp_tool_names={"get_job"},
                enable_platform_skills=True,
            )
            assert [r for r in caplog.records if r.name == "agent_builder_sdk.agent_factory"] == []

            create_default_async_orchestrator_with_subagent(
                system_prompt="task prompt",
                storage_dir=str(tmp_path),
                custom_tools=[get_job],
                enable_platform_skills=True,
            )

        (warning,) = [r for r in caplog.records if r.name == "agent_builder_sdk.agent_factory"]
        assert "'get_job'" not in warning.getMessage()
        assert "'put_job_plan'" in warning.getMessage()

    @pytest.mark.parametrize(
        ("excluded", "excluded_mcp", "warning"),
        [
            ({"put_job_plan", "memory"}, None, "no ['put_job_plan']: excluded_tool_names removes them"),
            (
                {"put_job_plan"},
                {"close_hitl_task"},
                "no ['close_hitl_task', 'put_job_plan']: excluded_tool_names and excluded_mcp_tool_names remove them",
            ),
            # The custom get_job is left on the agent by excluded_mcp_tool_names only.
            (None, {"get_job"}, None),
            ({"get_job"}, None, "no ['get_job']: excluded_tool_names removes them"),
            # The plugin's upload_artifact is never filtered.
            ({"upload_artifact"}, {"upload_artifact"}, None),
        ],
    )
    def test_contract_warning_counts_excluded_tool_names_and_plugin_tools(
        self,
        excluded: Optional[set[str]],
        excluded_mcp: Optional[set[str]],
        warning: Optional[str],
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        @tool
        def get_job() -> str:
            """Return the job."""
            return "job"

        class UploadPlugin(Plugin):
            name = "upload"

            @tool
            def upload_artifact(self) -> str:
                """Upload."""
                return "uploaded"

        with mock.patch("agent_builder_sdk.agent_factory.AsyncBaseOrchestrator"), caplog.at_level(
            logging.WARNING, logger="agent_builder_sdk.agent_factory"
        ):
            create_default_async_orchestrator_with_subagent(
                system_prompt="p",
                mcp_client=mock.Mock(),
                storage_dir=str(tmp_path),
                custom_tools=[get_job],
                plugins=[UploadPlugin()],
                excluded_tool_names=excluded,
                excluded_mcp_tool_names=excluded_mcp,
                enable_platform_skills=True,
            )

        messages = [r.getMessage() for r in caplog.records if r.name == "agent_builder_sdk.agent_factory"]
        assert len(messages) == (1 if warning else 0)
        assert all(warning in message for message in messages)

    def test_contract_tool_names_are_taught_by_the_packaged_skills(self) -> None:
        taught = "".join(p.read_text(encoding="utf-8") for p in _PLATFORM_SKILLS_DIR.rglob("*.md"))
        assert [name for name in sorted(_PLATFORM_CONTRACT_TOOL_NAMES) if name not in taught] == []

    def test_job_plan_skill_teaches_the_status_info_shape_of_the_service_model(self) -> None:
        shapes = _agentic_service_shapes()
        taught = (_PLATFORM_SKILLS_DIR / "job-plan" / "SKILL.md").read_text(encoding="utf-8")

        needed = [f'"{m}"' for m in shapes["StatusInfo"]["members"]]
        needed += [f'"{c}"' for c in shapes["FailureCategory"]["enum"]]
        assert [text for text in needed if text not in taught] == []

    def test_hitl_loop_poll_table_has_a_row_for_every_task_status_of_the_service_model(
        self,
    ) -> None:
        skill = (_PLATFORM_SKILLS_DIR / "hitl-loop" / "SKILL.md").read_text(encoding="utf-8")
        table = skill.split("Branch on what you see:\n\n")[1].split("\n\n")[0]
        do_by_status = {
            status: row.split("|")[3]
            for row in table.splitlines()[2:]
            for status in re.findall(r"`([A-Z_]+)`", row.split("|")[1])
        }

        assert set(do_by_status) == set(_agentic_service_shapes()["HitlTaskStatus"]["enum"])
        assert "keep waiting" in do_by_status["AWAITING_APPROVAL"]

    def test_hitl_loop_answer_rule_leaves_out_an_approver_wait_and_a_rejected_task(self) -> None:
        skill = (_PLATFORM_SKILLS_DIR / "hitl-loop" / "SKILL.md").read_text(encoding="utf-8")
        rule = skill.split("End the loop when **the answer exists**")[1].split("\n\n")[0]
        (answered_row,) = [row for row in skill.splitlines() if row.startswith("| `SUBMITTED`")]

        assert "`AWAITING_APPROVAL`" in rule
        assert "`REJECT`" in rule
        assert "`REJECT`" in answered_row.split("|")[3]

    @pytest.mark.parametrize(
        ("skill_name", "response_shape"),
        [
            ("knowledge-base", "RetrievalResultContent"),
            ("subagent-orchestration", "InvokeAgentResponse"),
        ],
    )
    def test_skill_shows_a_tool_result_with_the_member_names_of_the_service_model(
        self, skill_name: str, response_shape: str
    ) -> None:
        taught = (_PLATFORM_SKILLS_DIR / skill_name / "SKILL.md").read_text(encoding="utf-8")
        members = _agentic_service_shapes()[response_shape]["members"]
        assert [m for m in members if f'{{"{m}": ' not in taught] == []

    def test_packaged_platform_skills_load_strictly(self) -> None:
        names = {Skill.from_file(p, strict=True).name for p in _PLATFORM_SKILLS_DIR.glob("*/SKILL.md")}
        assert names == {
            "a2ui-rendering",
            "a2ui-ux-patterns",
            "artifact-io",
            "episodic-memory",
            "hitl-forms",
            "hitl-loop",
            "job-plan",
            "knowledge-base",
            "subagent-orchestration",
            "user-chat",
        }

    def test_read_platform_skill_file_reads_the_a2ui_catalog(self) -> None:
        text = read_platform_skill_file(skill_name="a2ui-rendering", path="references/catalog.json")
        assert '"catalogId": "atx-hitl/v1"' in text

    def test_read_platform_skill_file_reads_a_reference(self) -> None:
        text = read_platform_skill_file(skill_name="hitl-loop", path="references/recovery.md")
        assert text.startswith("# HITL Recovery")

    def test_read_platform_skill_file_stays_inside_platform_skills(self) -> None:
        for skill_name, path in [
            ("hitl-loop", "../../agent_factory.py"),
            ("hitl-loop", "../job-plan/SKILL.md"),
            ("..", "agent_factory.py"),
            ("hitl-loop", "/etc/passwd"),
            ("/etc", "passwd"),
            ("hitl-loop", "references/missing.md"),
        ]:
            assert read_platform_skill_file(skill_name=skill_name, path=path).startswith("Error:")

    def test_read_platform_skill_file_rejects_symlink_escape_and_oversize(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        skill_dir = tmp_path / "skills" / "demo"
        skill_dir.mkdir(parents=True)
        (tmp_path / "outside.md").write_text("outside")
        (skill_dir / "link.md").symlink_to(tmp_path / "outside.md")
        (skill_dir / "big.md").write_text("x" * (128 * 1024 + 1))
        monkeypatch.setattr("agent_builder_sdk.agent_factory._PLATFORM_SKILLS_DIR", tmp_path / "skills")

        assert read_platform_skill_file(skill_name="demo", path="link.md").startswith("Error:")
        assert read_platform_skill_file(skill_name="demo", path="big.md").startswith("Error:")

    def test_read_platform_skill_file_returns_an_error_for_an_unresolvable_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        skill_dir = tmp_path / "skills" / "demo"
        skill_dir.mkdir(parents=True)
        (skill_dir / "loop.md").symlink_to(skill_dir / "loop.md")
        monkeypatch.setattr(
            "agent_builder_sdk.agent_factory._PLATFORM_SKILLS_DIR", tmp_path / "skills"
        )

        for path in ["a\x00b", "x" * 300, "loop.md"]:
            result = read_platform_skill_file(skill_name="demo", path=path)
            assert result.startswith("Error: no platform skill file")
