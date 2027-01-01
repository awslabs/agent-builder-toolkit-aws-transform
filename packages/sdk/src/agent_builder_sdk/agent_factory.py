# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Agent factory functions for creating orchestrator instances.
"""

import logging
import os
from pathlib import Path
from typing import Any, Iterable, Optional, Set, TypeVar, Union

from botocore.config import Config as BotocoreConfig
from strands.hooks import HookProvider
from strands.models.model import Model
from strands.plugins import Plugin
from strands.tools import tool
from strands.tools.mcp.mcp_client import MCPClient

from agent_builder_sdk.base_subagent.base_subagent import AsyncBaseSubagent, BaseSubagent
from agent_builder_sdk.memory.episodic_memory import EpisodicMemory
from agent_builder_sdk.memory.file_memory_repository import FileSystemRepository
from agent_builder_sdk.memory.memory_manager import MemoryManager
from agent_builder_sdk.metrics.metrics_config import MetricsConfig
from agent_builder_sdk.orchestrator_strands.base_orchestrator import (
    AsyncBaseOrchestrator,
    BaseOrchestrator,
)
from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
    FileMultiSourceConversationRepository,
)
from agent_builder_sdk.orchestrator_strands.hooks.blank_reply_hook_provider import (
    BlankReplyHookProvider,
)
from agent_builder_sdk.orchestrator_strands.hooks.conversation_hook_provider import (
    ConversationHookProvider,
)
from agent_builder_sdk.orchestrator_strands.hooks.memory_hook_provider import (
    MemoryHookProvider,
)
from agent_builder_sdk.orchestrator_strands.hooks.transient_retry_strategy import (
    TransientRetryStrategy,
)
from agent_builder_sdk.orchestrator_strands.tools.memory_tool import MemoryTool
from agent_builder_sdk.orchestrator_strands.tools.send_message_tools import SendMessageTools
from agent_builder_sdk.orchestrator_strands.tools.subagent_registry_tools import (
    SubagentRegistryTools,
)
from agent_builder_sdk.ui_chat.a2ui import render_a2ui_surface, suggest_replies
from agent_builder_sdk.utils import (
    get_base_guardrail_prompt,
    get_platform_skills_contract_prompt,
    get_prompt_with_name,
)

OrchestratorT = TypeVar("OrchestratorT", BaseOrchestrator, AsyncBaseOrchestrator)
SubagentT = TypeVar("SubagentT", BaseSubagent, AsyncBaseSubagent)

logger = logging.getLogger(__name__)

_PLATFORM_SKILLS_DIR = Path(__file__).parent / "platform_skills"
_MAX_PLATFORM_SKILL_FILE_BYTES = 128 * 1024  # the A2UI catalog is ~84 KB
# The MCP tools that the platform contract's rules need on every job: orient (rule 1), plan,
# status and worklogs (rules 2, 3, 7, 9), the approval round trip (rule 4) and a verified
# customer deliverable (rule 6).
_PLATFORM_CONTRACT_TOOL_NAMES = frozenset(
    {
        "get_job",
        "list_job_plan_steps",
        "list_worklogs",
        "put_job_plan",
        "update_job_plan_step",
        "update_job_status",
        "create_worklog",
        "create_hitl_task",
        "start_hitl_task",
        "get_hitl_task",
        "retrieve_hitl_output_as_string",
        "close_hitl_task",
        "create_artifact_upload_url",
        "upload_artifact",
        "complete_artifact_upload",
        "get_artifact_metadata",
    }
)


@tool
def read_platform_skill_file(skill_name: str, path: str) -> str:
    """Read a file that ships with a platform skill, such as one listed under its References.

    Reads only the skills packaged with the SDK, never a skill loaded from skills_dir: when a
    skills_dir skill replaces a platform skill of the same name, this tool still returns the
    packaged skill's files. Files larger than 64 KiB are refused.

    Args:
        skill_name: Name of the platform skill, e.g. "hitl-loop".
        path: File path inside that skill, e.g. "references/recovery.md".

    Returns:
        The file's text, or a message that starts with "Error:" when the path is absolute,
        contains "..", does not name a readable file inside the packaged skills, or the file is
        too large.
    """
    relative = Path(skill_name, path)
    if relative.is_absolute() or ".." in relative.parts:
        return f"Error: '{relative}' must be a relative path without '..'"
    root = _PLATFORM_SKILLS_DIR.resolve()
    try:
        target = (root / relative).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return f"Error: no platform skill file '{relative}'"
        if target.stat().st_size > _MAX_PLATFORM_SKILL_FILE_BYTES:
            return f"Error: '{relative}' is larger than {_MAX_PLATFORM_SKILL_FILE_BYTES} bytes"
        return target.read_text(encoding="utf-8")
    except (OSError, ValueError, RuntimeError) as e:
        # pathlib raises ValueError for a NUL byte, OSError for an over-long name and, before
        # Python 3.13, RuntimeError for a symlink loop.
        logger.warning(f"read_platform_skill_file cannot read {str(relative)!r}: {e}")
        return f"Error: no platform skill file {str(relative)!r}"


def _create_default_orchestrator(
    agent_class: type[OrchestratorT],
    mcp_client: Optional[MCPClient] = None,
    storage_dir: str = "/tmp/orchestrator_agent",
    system_prompt: Optional[str] = None,
    *,
    with_subagent: bool = False,
    additional_custom_tools: Optional[list[Any]] = None,
    model_id: str = "anthropic.claude-sonnet-5-5",
    model: Union[Model, str, None] = None,
    boto_client_config: Optional[BotocoreConfig] = None,
    with_base_guardrails: bool = False,
    trace_attributes: Optional[dict[str, Any]] = None,
    excluded_mcp_tool_names: Optional[Set[str]] = None,
    metrics_config: Optional[MetricsConfig] = None,
    enable_skills: bool = False,
    skills_dir: Optional[str] = None,
    enable_platform_skills: bool = False,
    enable_code_execution: bool = False,
    enable_blank_reply_continuation: bool = False,
    enable_prompt_caching: bool = False,
    locale: Optional[str] = None,
    conversation_repository: Optional[FileMultiSourceConversationRepository] = None,
    memory_manager: Optional[MemoryManager] = None,
    enable_transient_retry: bool = True,
    plugins: Optional[Iterable[Plugin]] = None,
    excluded_tool_names: Optional[Set[str]] = None,
) -> OrchestratorT:
    caller_plugins = list(plugins or ())
    for plugin in caller_plugins:
        if not isinstance(plugin, Plugin):
            raise TypeError(f"plugins must contain strands Plugin instances, got {plugin!r}")
    if isinstance(excluded_tool_names, str):
        raise TypeError(f"excluded_tool_names must be a set of tool names, got the str {excluded_tool_names!r}")

    logger.info("Creating default orchestrator with full feature set")

    custom_tools: list[Any] = []

    # Create memory components. A shared MemoryManager may be injected (e.g. for concurrent
    # streaming, so the shared singleton agent and per-user streaming agents use the SAME memory
    # store for a job — otherwise each agent derives its own <storage_dir>/memories and the same
    # job's message/send vs message/stream turns read/write disjoint stores). Memory is
    # job-scoped (the same behavior as the existing shared singleton agent). When not injected,
    # build a per-agent one as before (backward compatible).
    if memory_manager is None:
        memory_storage_path = os.path.join(storage_dir, "memories")
        repository = FileSystemRepository(storage_path=memory_storage_path)
        episodic_memory = EpisodicMemory(repository=repository)
        memory_manager = MemoryManager(memories=[episodic_memory])

    # Create memory tool
    memory_tool = MemoryTool(memory_manager)
    custom_tools.append(memory_tool.memory)

    if with_subagent:
        # Create subagent discovery tool
        subagent_registry_tools = SubagentRegistryTools()
        custom_tools.append(subagent_registry_tools.discover_subagents)

        # Create send message to subagent tool
        send_message_tools = SendMessageTools()
        custom_tools.append(send_message_tools.send_message_to_subagent)

    # Build the skills plugin from whichever sources are turned on. The packaged platform skills
    # (HITL protocol, job plan, artifact I/O, ...) teach an agent the platform; a team's
    # own skills_dir layers on top. Both are opt-in, so with neither flag set no plugin is built
    # and behavior is unchanged. The order is load-bearing: AgentSkills keeps the later source
    # when two skills share a name, so the team's skill replaces the packaged one.
    skills_sources: list[Any] = []
    if enable_platform_skills:
        skills_sources.append(str(_PLATFORM_SKILLS_DIR))
        # The skills tool only lists a skill's reference files; this tool reads them.
        custom_tools.append(read_platform_skill_file)
        # The a2ui-rendering and a2ui-ux-patterns skills deliver through these.
        custom_tools.extend([render_a2ui_surface, suggest_replies])
    if enable_skills:
        skills_sources.append(skills_dir or os.environ.get("STRANDS_SKILLS_DIR") or "./skills")

    agent_plugins: list[Plugin] = []
    if skills_sources:
        from strands.vended_plugins.skills import AgentSkills

        agent_plugins.append(AgentSkills(skills=skills_sources))
        logger.info(f"Created AgentSkills plugin for orchestrator: {skills_sources}")
    agent_plugins.extend(caller_plugins)

    # Add experimental code execution tool if enabled
    if enable_code_execution:
        from agent_builder_sdk.experimental.code_execution import python_repl

        custom_tools.append(python_repl)
        logger.info("Added experimental python_repl tool to orchestrator")

    # Add any additional custom tools provided by caller
    if additional_custom_tools:
        custom_tools.extend(additional_custom_tools)

    # Create conversation repository. A shared instance may be injected (e.g. for
    # concurrent streaming, where per-user agents must all read/write the SAME history
    # store — separate instances on one storage_dir would overwrite each other's saves).
    # When not injected, build a per-agent one as before (backward compatible).
    if conversation_repository is None:
        conversation_repository = FileMultiSourceConversationRepository(storage_dir=storage_dir)

    # Create hooks
    hooks: list[HookProvider] = [
        ConversationHookProvider(repository=conversation_repository),
        MemoryHookProvider(memory_manager=memory_manager),
    ]
    if enable_blank_reply_continuation:
        hooks.append(BlankReplyHookProvider())

    # Use provided system prompt or default
    if system_prompt is None:
        system_prompt = get_prompt_with_name("test_orchestrator_prompt")

    # Add guardrails if flag set True
    if with_base_guardrails:
        guardrail_prompt = get_base_guardrail_prompt()
        system_prompt += "\n" + guardrail_prompt

    # A platform-skills agent must obey the platform contract (plan-first, HITL approval before
    # mutations, artifacts as the durable sink) whatever its task prompt says, so it is appended
    # rather than left to the caller's system_prompt.
    if enable_platform_skills:
        excluded = set(excluded_tool_names or ())
        excluded_from_mcp = excluded.union(excluded_mcp_tool_names or ())
        not_from_mcp = (
            _PLATFORM_CONTRACT_TOOL_NAMES
            if mcp_client is None
            else _PLATFORM_CONTRACT_TOOL_NAMES & excluded_from_mcp
        )
        # excluded_tool_names removes custom_tools too, but not the tools of a plugin.
        custom_names = {getattr(t, "tool_name", None) for t in custom_tools} - excluded
        plugin_names = {t.tool_name for plugin in caller_plugins for t in plugin.tools}
        missing = sorted(not_from_mcp - custom_names - plugin_names)
        if missing:
            if mcp_client is None:
                reason = "no mcp_client was given"
            elif excluded.isdisjoint(missing):
                reason = "excluded_mcp_tool_names removes them"
            elif excluded.issuperset(missing):
                reason = "excluded_tool_names removes them"
            else:
                reason = "excluded_tool_names and excluded_mcp_tool_names remove them"
            logger.warning(
                "enable_platform_skills appends a contract that tells the model the job plan, "
                "job status, worklog, HITL and artifact tools are always available, but this "
                f"agent has no {missing}: {reason} and no other custom tool or plugin provides them."
            )
        contract_prompt = get_platform_skills_contract_prompt()
        if contract_prompt:
            system_prompt += "\n\n" + contract_prompt
    # retry_strategy=None turns Strands' retries off; leave it out to keep Strands' default.
    retry_kwargs: dict[str, Any] = (
        {"retry_strategy": TransientRetryStrategy()} if enable_transient_retry else {}
    )

    # Create orchestrator with explicit hooks
    orchestrator = agent_class(
        system_prompt=system_prompt,
        hooks=hooks,
        mcp_clients=[mcp_client] if mcp_client is not None else None,
        region_name=os.getenv("AWS_REGION") or "us-east-1",
        custom_tools=custom_tools,
        model_id=model_id,
        model=model,
        boto_client_config=boto_client_config,
        trace_attributes=trace_attributes,
        excluded_tool_names=excluded_tool_names,
        excluded_mcp_tool_names=excluded_mcp_tool_names,
        metrics_config=metrics_config,
        plugins=agent_plugins or None,
        locale=locale,
        enable_prompt_caching=enable_prompt_caching,
        **retry_kwargs,
    )

    logger.info("Default orchestrator created successfully with memory and conversation support")
    return orchestrator


def create_default_orchestrator(
    mcp_client: Optional[MCPClient] = None,
    storage_dir: str = "/tmp/orchestrator_agent",
    system_prompt: Optional[str] = None,
    custom_tools: Optional[list[Any]] = None,
    model_id: str = "anthropic.claude-sonnet-5-5",
    model: Union[Model, str, None] = None,
    with_base_guardrails: bool = False,
    trace_attributes: Optional[dict[str, Any]] = None,
    metrics_config: Optional[MetricsConfig] = None,
    locale: Optional[str] = None,
    conversation_repository: Optional[FileMultiSourceConversationRepository] = None,
    memory_manager: Optional[MemoryManager] = None,
    boto_client_config: Optional[BotocoreConfig] = None,
    enable_transient_retry: bool = True,
) -> BaseOrchestrator:
    """
    Create a BaseOrchestrator instance with full memory and conversation support.

    This function creates a fully-featured orchestrator with:
    - Episodic memory for storing agent experiences
    - Conversation tracking across multiple sources
    - Memory tools for agent self-reflection
    - Lifecycle hooks for conversation and memory events

    If your application has a running asyncio event loop, then use create_default_async_orchestrator
    instead. See BaseOrchestrators's documentation.

    Args:
        mcp_client: Optional MCP client for tool integration
        storage_dir: Directory for agent data storage
        system_prompt: Custom system prompt, defaults to test_orchestrator_prompt
        custom_tools: Optional list of additional custom tools to add to the orchestrator
        model_id: Optional model ID for Bedrock inference
        model: Optional Strands Model instance or model ID string (takes precedence over model_id)
        metrics_config: Optional MetricsConfig for CloudWatch metrics (default: disabled)
        enable_transient_retry: Retry transient model failures (read timeouts, dropped
            connections, Bedrock 5xx) and end a user turn that still fails with a note and a
            Continue chip, through TransientRetryStrategy. On by default; False keeps Strands'
            default retry, which retries throttling only.
        boto_client_config: Optional botocore Config for the Bedrock Runtime client (ignored if
            model is provided), for example Config(retries=dict(mode="adaptive")). A config that
            does not set read_timeout keeps the Strands default (120 seconds), not botocore's 60.

    Returns:
        Configured BaseOrchestrator instance with memory, hooks, and tools
    """
    # Use default disabled config if none provided
    if metrics_config is None:
        metrics_config = MetricsConfig()

    return _create_default_orchestrator(
        BaseOrchestrator,
        mcp_client,
        storage_dir,
        system_prompt,
        additional_custom_tools=custom_tools,
        model_id=model_id,
        model=model,
        boto_client_config=boto_client_config,
        with_base_guardrails=with_base_guardrails,
        trace_attributes=trace_attributes,
        metrics_config=metrics_config,
        locale=locale,
        conversation_repository=conversation_repository,
        memory_manager=memory_manager,
        enable_transient_retry=enable_transient_retry,
    )


def create_default_async_orchestrator(
    mcp_client: Optional[MCPClient] = None,
    storage_dir: str = "/tmp/orchestrator_agent",
    system_prompt: Optional[str] = None,
    custom_tools: Optional[list[Any]] = None,
    model_id: str = "anthropic.claude-sonnet-5-5",
    model: Union[Model, str, None] = None,
    with_base_guardrails: bool = False,
    metrics_config: Optional[MetricsConfig] = None,
    locale: Optional[str] = None,
    conversation_repository: Optional[FileMultiSourceConversationRepository] = None,
    memory_manager: Optional[MemoryManager] = None,
    boto_client_config: Optional[BotocoreConfig] = None,
    enable_transient_retry: bool = True,
    plugins: Optional[Iterable[Plugin]] = None,
    excluded_tool_names: Optional[Set[str]] = None,
) -> AsyncBaseOrchestrator:
    """Create a AsyncBaseOrchestrator instance with full memory and conversation support.

    This function creates a fully-featured orchestrator with:
    - Episodic memory for storing agent experiences
    - Conversation tracking across multiple sources
    - Memory tools for agent self-reflection
    - Lifecycle hooks for conversation and memory events

    Args:
        mcp_client: Optional MCP client for tool integration
        storage_dir: Directory for agent data storage
        system_prompt: Custom system prompt, defaults to test_orchestrator_prompt
        custom_tools: Optional list of additional custom tools to add to the orchestrator
        model_id: Optional model ID for Bedrock inference
        model: Optional Strands Model instance or model ID string (takes precedence over model_id)
        metrics_config: Optional MetricsConfig for CloudWatch metrics (default: disabled)
        enable_transient_retry: Retry transient model failures (read timeouts, dropped
            connections, Bedrock 5xx) and end a user turn that still fails with a note and a
            Continue chip, through TransientRetryStrategy. On by default; False keeps Strands'
            default retry, which retries throttling only.
        boto_client_config: Optional botocore Config for the Bedrock Runtime client (ignored if
            model is provided), for example Config(retries=dict(mode="adaptive")). A config that
            does not set read_timeout keeps the Strands default (120 seconds), not botocore's 60.
        plugins: Strands plugins to attach to the agent, in the given order. Raises TypeError
            when an element is not a strands Plugin instance. A plugin's @tool method replaces a
            factory, custom or MCP tool of the same name without an error.
        excluded_tool_names: Names of tools to leave off the agent. Applies to the factory's own
            tools (for example "memory"), custom_tools and MCP tools. Tools that a plugin
            registers are not filtered. Raises TypeError for a bare str.

    Returns:
        Configured AsyncBaseOrchestrator instance with memory, hooks, and tools
    """
    # Use default disabled config if none provided
    if metrics_config is None:
        metrics_config = MetricsConfig()

    return _create_default_orchestrator(
        AsyncBaseOrchestrator,
        mcp_client,
        storage_dir,
        system_prompt,
        additional_custom_tools=custom_tools,
        model_id=model_id,
        model=model,
        boto_client_config=boto_client_config,
        with_base_guardrails=with_base_guardrails,
        metrics_config=metrics_config,
        locale=locale,
        conversation_repository=conversation_repository,
        memory_manager=memory_manager,
        enable_transient_retry=enable_transient_retry,
        plugins=plugins,
        excluded_tool_names=excluded_tool_names,
    )


def create_default_orchestrator_with_subagent(
    system_prompt: str,
    mcp_client: Optional[MCPClient] = None,
    storage_dir: str = "/tmp/orchestrator_agent",
    custom_tools: Optional[list[Any]] = None,
    model_id: str = "anthropic.claude-sonnet-5-5",
    model: Union[Model, str, None] = None,
    with_base_guardrails: bool = False,
    metrics_config: Optional[MetricsConfig] = None,
    locale: Optional[str] = None,
    conversation_repository: Optional[FileMultiSourceConversationRepository] = None,
    memory_manager: Optional[MemoryManager] = None,
    boto_client_config: Optional[BotocoreConfig] = None,
    enable_transient_retry: bool = True,
) -> BaseOrchestrator:
    """Create a BaseOrchestrator instance with full memory and conversation support and subagent tools.

    This function creates a fully-featured orchestrator with:
    - Episodic memory for storing agent experiences
    - Conversation tracking across multiple sources
    - Memory tools for agent self-reflection
    - Lifecycle hooks for conversation and memory events
    - Subagent tools for communication and discovery (mocked)

    If your application has a running asyncio event loop, then use
    create_default_async_orchestrator_with_subagent instead. See BaseOrchestrator's documentation.

    Args:
        mcp_client: Optional MCP client for tool integration
        storage_dir: Directory for agent data storage
        system_prompt: Custom system prompt, defaults to test_orchestrator_prompt
        custom_tools: Optional list of additional custom tools to add to the orchestrator
        model_id: Optional model ID for Bedrock inference
        model: Optional Strands Model instance or model ID string (takes precedence over model_id)
        metrics_config: Optional MetricsConfig for CloudWatch metrics (default: disabled)
        enable_transient_retry: Retry transient model failures (read timeouts, dropped
            connections, Bedrock 5xx) and end a user turn that still fails with a note and a
            Continue chip, through TransientRetryStrategy. On by default; False keeps Strands'
            default retry, which retries throttling only.
        boto_client_config: Optional botocore Config for the Bedrock Runtime client (ignored if
            model is provided), for example Config(retries=dict(mode="adaptive")). A config that
            does not set read_timeout keeps the Strands default (120 seconds), not botocore's 60.

    Returns:
        Configured BaseOrchestrator instance with memory, hooks, and tools
    """
    # Use default disabled config if none provided
    if metrics_config is None:
        metrics_config = MetricsConfig()

    return _create_default_orchestrator(
        BaseOrchestrator,
        mcp_client,
        storage_dir,
        system_prompt,
        with_subagent=True,
        additional_custom_tools=custom_tools,
        model_id=model_id,
        model=model,
        boto_client_config=boto_client_config,
        with_base_guardrails=with_base_guardrails,
        metrics_config=metrics_config,
        locale=locale,
        conversation_repository=conversation_repository,
        memory_manager=memory_manager,
        enable_transient_retry=enable_transient_retry,
    )


def create_default_async_orchestrator_with_subagent(
    system_prompt: str,
    mcp_client: Optional[MCPClient] = None,
    storage_dir: str = "/tmp/orchestrator_agent",
    custom_tools: Optional[list[Any]] = None,
    model_id: str = "anthropic.claude-sonnet-5-5",
    model: Union[Model, str, None] = None,
    with_base_guardrails: bool = False,
    trace_attributes: Optional[dict[str, Any]] = None,
    excluded_mcp_tool_names: Optional[Set[str]] = None,
    metrics_config: Optional[MetricsConfig] = None,
    enable_skills: bool = False,
    skills_dir: Optional[str] = None,
    enable_code_execution: bool = False,
    locale: Optional[str] = None,
    conversation_repository: Optional[FileMultiSourceConversationRepository] = None,
    memory_manager: Optional[MemoryManager] = None,
    enable_blank_reply_continuation: bool = False,
    enable_prompt_caching: bool = False,
    boto_client_config: Optional[BotocoreConfig] = None,
    enable_platform_skills: bool = False,
    enable_transient_retry: bool = True,
    plugins: Optional[Iterable[Plugin]] = None,
    excluded_tool_names: Optional[Set[str]] = None,
) -> AsyncBaseOrchestrator:
    """Create a AsyncBaseOrchestrator instance with full memory and conversation support and subagent tools.

    This function creates a fully-featured orchestrator with:
    - Episodic memory for storing agent experiences
    - Conversation tracking across multiple sources
    - Memory tools for agent self-reflection
    - Lifecycle hooks for conversation and memory events
    - Subagent tools for communication and discovery (mocked)
    - Agent skills support via Strands AgentSkills plugin (when enable_skills=True)
    - Experimental code execution support (when enable_code_execution=True)

    Args:
        system_prompt: Custom system prompt for the orchestrator
        mcp_client: Optional MCP client for tool integration
        storage_dir: Directory for agent data storage
        custom_tools: Optional list of additional custom tools to add to the orchestrator
        model_id: Optional model ID for Bedrock inference
        model: Optional Strands Model instance or model ID string (takes precedence over model_id)
        with_base_guardrails: Whether to add base guardrail prompts
        trace_attributes: Optional trace attributes for observability
        excluded_mcp_tool_names: Set of MCP tool names to exclude
        metrics_config: Optional MetricsConfig for CloudWatch metrics (default: disabled)
        enable_skills: Enable agent skills via the Strands AgentSkills plugin.
            When True, creates an AgentSkills plugin that registers a skills tool
            and auto-injects skill metadata into the system prompt.
        skills_dir: Directory containing skills. If None, uses STRANDS_SKILLS_DIR env var
            or defaults to ./skills
        enable_code_execution: Enable experimental local Python code execution tool.
            WARNING: Code executes locally without sandboxing. Use with caution.
            For sandboxed execution, AgentCore Code Interpreter integration is planned.
        enable_blank_reply_continuation: Ask the model once more for its reply when a turn ends
            empty right after tool results (see BlankReplyHookProvider).
        enable_prompt_caching: Turn on Bedrock prompt caching for the orchestrator's model (see
            AsyncBaseOrchestrator). Off by default.
        boto_client_config: Optional botocore Config for the Bedrock Runtime client (ignored if
            model is provided), for example Config(retries=dict(mode="adaptive")). A config that
            does not set read_timeout keeps the Strands default (120 seconds), not botocore's 60.
        enable_platform_skills: Load the packaged platform-knowledge skills, add the
            read_platform_skill_file tool for their reference files, and append the
            platform-skills contract to the system prompt. For agents running inside an
            AWS Transform job; off by default.
            USE WITH CAUTION: this also rewrites the system prompt (the contract is appended to
            whatever system_prompt you pass). The contract tells the model that the job plan,
            job status, worklog, HITL and artifact tools are available, so pass an mcp_client
            that serves them. A warning is logged, and the contract is still appended, when a
            tool that the contract's rules need is in excluded_mcp_tool_names or
            excluded_tool_names or no mcp_client is given, unless a plugin has a tool of the
            same name, or custom_tools has one that excluded_tool_names does not remove. The
            tools that the mcp_client itself serves are not checked.
            The mcp_client is not enough for uploads: the artifact tools take the path of a
            local file and the base64 SHA-256 digest of its bytes, and no tool of this agent
            writes a file or computes a digest. The contract makes an upload mandatory for
            each result the user receives and for each approval summary, so also set
            enable_code_execution=True (not sandboxed) or pass a tool in custom_tools that
            does both. This is not checked and gives no warning.
            With enable_skills also set, a skill in skills_dir replaces the packaged skill of
            the same name. read_platform_skill_file never reads skills_dir: for a replaced
            skill it still returns the packaged skill's reference files, so put the reference
            text of a replacing skill in its SKILL.md.
        enable_transient_retry: Retry transient model failures (read timeouts, dropped
            connections, Bedrock 5xx) and end a user turn that still fails with a note and a
            Continue chip, through TransientRetryStrategy. On by default; False keeps Strands'
            default retry, which retries throttling only.
        plugins: Strands plugins to attach to the agent, in the given order, after the
            AgentSkills plugin that enable_skills or enable_platform_skills adds (one plugin,
            also when both are set). Raises TypeError when an element is not a strands Plugin
            instance. Strands rejects two plugins with the same name, so do not pass an
            AgentSkills plugin together with either flag. A plugin's @tool method replaces a
            factory, custom or MCP tool of the same name without an error.
        excluded_tool_names: Names of tools to leave off the agent. Applies to the factory's own
            tools (for example "discover_subagents"), custom_tools and MCP tools, where
            excluded_mcp_tool_names applies to MCP tools only; an MCP tool named in either set
            is left off. It also applies to the tools that enable_platform_skills adds
            (read_platform_skill_file, render_a2ui_surface and suggest_replies); the packaged
            skills still tell the model to use them. Tools that a plugin registers are not
            filtered; that includes the "skills" tool, which the AgentSkills plugin registers.
            Raises TypeError for a bare str.

    Returns:
        Configured AsyncBaseOrchestrator instance with memory, hooks, and tools

    Example:
        # Enable skills and code execution
        agent = create_default_async_orchestrator_with_subagent(
            system_prompt="You are a helpful assistant.",
            enable_skills=True,
            skills_dir="./my_skills",
            enable_code_execution=True,
        )
    """
    # Use default disabled config if none provided
    if metrics_config is None:
        metrics_config = MetricsConfig()

    return _create_default_orchestrator(
        AsyncBaseOrchestrator,
        mcp_client,
        storage_dir,
        system_prompt,
        with_subagent=True,
        additional_custom_tools=custom_tools,
        model_id=model_id,
        model=model,
        boto_client_config=boto_client_config,
        with_base_guardrails=with_base_guardrails,
        trace_attributes=trace_attributes,
        excluded_mcp_tool_names=excluded_mcp_tool_names,
        metrics_config=metrics_config,
        enable_skills=enable_skills,
        skills_dir=skills_dir,
        enable_platform_skills=enable_platform_skills,
        enable_code_execution=enable_code_execution,
        enable_blank_reply_continuation=enable_blank_reply_continuation,
        enable_prompt_caching=enable_prompt_caching,
        locale=locale,
        conversation_repository=conversation_repository,
        memory_manager=memory_manager,
        enable_transient_retry=enable_transient_retry,
        plugins=plugins,
        excluded_tool_names=excluded_tool_names,
    )


def _create_default_subagent(
    agent_class: type[SubagentT],
    system_prompt: str,
    mcp_client: Optional[MCPClient] = None,
    model: Union[Model, str, None] = None,
    additional_custom_tools: Optional[list[Any]] = None,
    metrics_config: Optional[MetricsConfig] = None,
) -> SubagentT:
    logger.info("Creating default subagent with minimal configuration")

    # Create subagent with minimal configuration
    subagent = agent_class(
        system_prompt=system_prompt,
        mcp_clients=[mcp_client] if mcp_client is not None else None,
        region_name=os.getenv("AWS_REGION") or "us-east-1",
        model=model,
        custom_tools=additional_custom_tools,
        metrics_config=metrics_config,
    )

    logger.info("Default subagent created successfully")
    return subagent


def create_default_subagent(
    system_prompt: str,
    mcp_client: Optional[MCPClient] = None,
    model: Union[Model, str, None] = None,
    custom_tools: Optional[list[Any]] = None,
    metrics_config: Optional[MetricsConfig] = None,
    **kwargs: Any,
) -> BaseSubagent:
    """Create a BaseSubagent instance with minimal configuration.

    This function creates a lightweight subagent without memory or conversation tracking.

    If your application has a running asyncio event loop, then use create_default_async_subagent
    instead. See BaseSubagent's documentation.

    Args:
        mcp_client: Optional MCP client for tool integration
        system_prompt: Custom system prompt, defaults to simple assistant prompt
        model: Optional Strands Model instance or model ID string
        custom_tools: Optional list of additional custom tools to add to the subagent
        metrics_config: Optional MetricsConfig for CloudWatch metrics (default: disabled)
        **kwargs: Compatibility shim — accepted and ignored. A runtime server calls every agent
            factory with the *same* keyword arguments, and with streaming enabled that set includes
            ``conversation_repository`` / ``memory_manager`` (the shared stores an orchestrator
            needs). A sub-agent is stateless and uses neither, but the factory must still accept
            them or the server's call would raise ``TypeError``; ``**kwargs`` absorbs them so one
            call signature works for both agent types.

    Returns:
        Configured BaseSubagent instance
    """

    return _create_default_subagent(
        BaseSubagent,
        system_prompt,
        mcp_client,
        model,
        additional_custom_tools=custom_tools,
        metrics_config=metrics_config,
    )


def create_default_async_subagent(
    system_prompt: str,
    mcp_client: Optional[MCPClient] = None,
    model: Union[Model, str, None] = None,
    custom_tools: Optional[list[Any]] = None,
    metrics_config: Optional[MetricsConfig] = None,
    **kwargs: Any,
) -> AsyncBaseSubagent:
    """Create an AsyncBaseSubagent instance with minimal configuration.

    This function creates a lightweight subagent without memory or conversation tracking.

    Args:
        mcp_client: Optional MCP client for tool integration
        system_prompt: Custom system prompt, defaults to simple assistant prompt
        model: Optional Strands Model instance or model ID string
        custom_tools: Optional list of additional custom tools to add to the subagent
        metrics_config: Optional MetricsConfig for CloudWatch metrics (default: disabled)
        **kwargs: Compatibility shim — accepted and ignored. A runtime server calls every agent
            factory with the *same* keyword arguments, and with streaming enabled that set includes
            ``conversation_repository`` / ``memory_manager`` (the shared stores an orchestrator
            needs). A sub-agent is stateless and uses neither, but the factory must still accept
            them or the server's call would raise ``TypeError``; ``**kwargs`` absorbs them so one
            call signature works for both agent types.

    Returns:
        Configured AsyncBaseSubagent instance
    """

    return _create_default_subagent(
        AsyncBaseSubagent,
        system_prompt,
        mcp_client,
        model,
        additional_custom_tools=custom_tools,
        metrics_config=metrics_config,
    )
