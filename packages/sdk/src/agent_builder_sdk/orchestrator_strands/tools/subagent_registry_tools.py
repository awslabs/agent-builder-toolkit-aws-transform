# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Subagent registry tools for Strands agents.

This module provides tools to interact with the ATX platform's subagent registry
to retrieve information about registered subagents.
"""

import asyncio
import json
import logging
from typing import Any, Iterator, List, Mapping, Union

from botocore.exceptions import ClientError
from strands.tools import tool

from agent_builder_sdk.agentic_framework.client_factory import get_agentic_api_client
from agent_builder_sdk.custom_types.agent_registry_types import (
    AgentCapabilities,
    AgentCard,
    AgentConfiguration,
    AgentMetadata,
    AgentProvider,
    AgentSkill,
    AgentType,
    AgentVisibility,
    GetAgentVersionOutput,
    MonitoringType,
    VersionStatus,
)
from agent_builder_sdk.env_var import get_agent_context_from_env

logger = logging.getLogger(__name__)

# The largest page that ListAgents allows.
_PAGE_SIZE = 10
# Bounds for the size of the tool result and for a listing that does not end.
_MAX_SUBAGENTS = 50
_MAX_PAGES = 50
# GetAgentVersion errors that are about one agent, not about the caller or the service.
_AGENT_ERRORS = {
    "CustomerConfigurationException",
    "ResourceNotFoundException",
    "TerminalResourceException",
    "ValidationException",
}


def _parse_agent_version(agent_id: str, response: Mapping[str, Any]) -> GetAgentVersionOutput:
    """Convert a GetAgentVersion response. The agent card is free-form JSON from the publisher."""
    metadata = response["metadata"]
    configuration = response["configuration"]
    card = configuration["agentCard"]
    if isinstance(card, str):
        card = json.loads(card)
    capabilities = card.get("capabilities") or {}
    provider = card.get("provider")
    status = VersionStatus(response["status"])
    monitoring_type = configuration.get("monitoringType")

    return GetAgentVersionOutput(
        agent_id=agent_id,
        version=response["version"],
        metadata=AgentMetadata(
            type=AgentType(metadata["type"]),
            description=metadata["description"],
            owner_name=metadata["ownerName"],
            owner_account_id=metadata["ownerAccountId"],
            owner_contact_info=metadata["ownerContactInfo"],
        ),
        visibility=AgentVisibility(response["visibility"]),
        configuration=AgentConfiguration(
            short_description=configuration["shortDescription"],
            status=status,
            agent_card=AgentCard(
                name=card.get("name", agent_id),
                description=card.get("description", ""),
                version=card.get("version", response["version"]),
                url=card.get("url", ""),
                skills=[
                    AgentSkill(
                        id=skill.get("id", ""),
                        name=skill.get("name", ""),
                        description=skill.get("description", ""),
                        tags=skill.get("tags") or [],
                        examples=skill.get("examples"),
                        input_modes=skill.get("inputModes"),
                        output_modes=skill.get("outputModes"),
                    )
                    for skill in card.get("skills") or []
                ],
                capabilities=AgentCapabilities(
                    push_notifications=capabilities.get("pushNotifications"),
                    state_transition_history=capabilities.get("stateTransitionHistory"),
                    streaming=capabilities.get("streaming"),
                ),
                protocol_version=card.get("protocolVersion"),
                default_input_modes=card.get("defaultInputModes"),
                default_output_modes=card.get("defaultOutputModes"),
                provider=(
                    AgentProvider(
                        organization=provider.get("organization", ""), url=provider.get("url", "")
                    )
                    if provider
                    else None
                ),
            ),
            monitoring_type=MonitoringType(monitoring_type) if monitoring_type else None,
        ),
        status=status,
        status_message=response.get("statusMessage"),
    )


def _list_subagents(client: Any, context: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Yield the ListAgents entry of each subagent this account can use, one page at a time."""
    page: dict[str, Any] = {}
    for _ in range(_MAX_PAGES):
        response = client.list_agents(
            requestContext=context,
            agentFilter={"agentTypeFilter": {"agentType": "SUB_AGENT"}},
            maxResults=_PAGE_SIZE,
            **page,
        )
        for agent in response.get("items", []):
            name = agent.get("name")
            if name and agent.get("accountAccess") != "DISABLED":
                yield agent
            else:
                logger.info(f"Skipping subagent {name}: no name or no access for this account")
        token = response.get("nextToken")
        if not token:
            return
        if token == page.get("nextToken"):
            break
        page = {"nextToken": token}
    logger.warning("Stopped listing subagents early: repeated page token or too many pages")


def _fetch_subagents() -> List[GetAgentVersionOutput]:
    """List the subagents this account can use and read the latest active version of each."""
    client = get_agentic_api_client()
    context = get_agent_context_from_env().to_dict()

    subagents: dict[str, GetAgentVersionOutput] = {}
    # ListAgents can return PUBLIC agents first, so the limit could cut the account's own subagents.
    listed = sorted(
        _list_subagents(client, context),
        key=lambda agent: agent.get("visibility") != AgentVisibility.RESTRICTED.value,
    )
    for name in (agent["name"] for agent in listed):
        if name in subagents:
            continue
        try:
            version = client.get_agent_version(requestContext=context, name=name)
        except ClientError as e:
            if e.response["Error"]["Code"] not in _AGENT_ERRORS:
                raise
            logger.warning(f"Skipping subagent {name}: cannot read its active version: {e}")
            continue
        try:
            if version["status"] != VersionStatus.ACTIVE.value:
                logger.info(f"Skipping subagent {name}: its version is {version['status']}")
                continue
            subagents[name] = _parse_agent_version(name, version)
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            # One publisher's malformed entry must not hide the other subagents.
            logger.warning(f"Skipping subagent {name}: cannot read its registry entry: {e!r}")
            continue
        if len(subagents) == _MAX_SUBAGENTS:
            logger.warning(f"Returning only the first {_MAX_SUBAGENTS} subagents")
            break
    return list(subagents.values())


def _error_text(error: Exception) -> str:
    """Tell the model why discovery failed and what it can do about it."""
    code = error.response["Error"]["Code"] if isinstance(error, ClientError) else ""
    if code == "AccessDeniedException" and error.response.get("reasonCode") == "EXPIRED_TOKEN":
        hint = "The access token expired. Call this tool once more; if it fails again, tell the user."
    elif code == "AccessDeniedException":
        hint = "Access was denied. Do not retry; tell the user that this agent cannot list subagents."
    elif code == "ThrottlingException":
        hint = "The request was throttled. Wait a minute, then call this tool again."
    else:
        hint = "This does not mean that no subagents are registered."
    return f"Error: could not list the registered subagents. {hint} Cause: {error}"


class SubagentRegistryTools:
    """Subagent registry tools for fetching subagents registered with ATX platform."""

    def __init__(self):
        """Initialize the subagent registry tools."""
        logger.info("Initialized SubagentRegistryTools")

    @tool
    async def discover_subagents(self) -> Union[List[GetAgentVersionOutput], str]:
        """Get the list of subagents registered with the ATX platform that this account can use.

        Each entry has the agent_id to pass to invoke_agent, the latest active version and the
        agent card. Subagents without an active version are left out.
        At most 50 subagents are returned, RESTRICTED ones (such as your own) before PUBLIC ones, so
        a list of 50 can be incomplete.

        Returns:
            Union[List[GetAgentVersionOutput], str]: Version information of the registered subagents
                (an empty list when there are none), or a text that starts with "Error:" when the
                registry cannot be read (this tool never raises)
        """
        try:
            return await asyncio.to_thread(_fetch_subagents)
        except Exception as e:
            logger.exception(f"Subagent registry operation error: {e}")
            return _error_text(e)
