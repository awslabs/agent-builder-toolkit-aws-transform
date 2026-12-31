# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for SubagentRegistryTools: the real boto3 client and packaged service model, no network."""

import json
from unittest.mock import patch

import pytest
from botocore.awsrequest import AWSResponse
from botocore.stub import Stubber

from agent_builder_sdk.agentic_framework.client_factory import create_agentic_api_client
from agent_builder_sdk.custom_types.agent_registry_types import (
    AgentType,
    AgentVisibility,
    GetAgentVersionOutput,
    MonitoringType,
    VersionStatus,
)
from agent_builder_sdk.orchestrator_strands.tools import subagent_registry_tools
from agent_builder_sdk.orchestrator_strands.tools.subagent_registry_tools import (
    SubagentRegistryTools,
)

CONTEXT = {
    "jobMetadata": {
        "jobId": "11111111-1111-1111-1111-111111111111",
        "workspaceId": "22222222-2222-2222-2222-222222222222",
    },
    "agentInstanceId": "33333333-3333-3333-3333-333333333333",
    "authorizationToken": "test-token",
}
LIST_REQUEST = {
    "requestContext": CONTEXT,
    "agentFilter": {"agentTypeFilter": {"agentType": "SUB_AGENT"}},
    "maxResults": 10,
}


@pytest.fixture
def client(monkeypatch, tmp_path):
    """The client that the tool uses, built by the SDK's own factory from the packaged model."""
    token_file = tmp_path / "token"
    token_file.write_text("ATX_AUTHZ_TOKEN=test-token\n")
    for name, value in {
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AUTH_TOKEN_FILE": str(token_file),
        "JOB_ID": CONTEXT["jobMetadata"]["jobId"],
        "WORKSPACE_ID": CONTEXT["jobMetadata"]["workspaceId"],
        "AGENT_INSTANCE_ID": CONTEXT["agentInstanceId"],
    }.items():
        monkeypatch.setenv(name, value)
    client = create_agentic_api_client(endpoint_url="https://agentic.example.com")
    with patch(
        "agent_builder_sdk.orchestrator_strands.tools.subagent_registry_tools"
        ".get_agentic_api_client",
        return_value=client,
    ):
        yield client


@pytest.fixture
def stub(client):
    """Checks every request and response against the service model, in the order they are added."""
    with Stubber(client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


def summary(name, **fields):
    return {"name": name, "type": "SUB_AGENT", "accountAccess": "ENABLED", **fields}


def version(name, status="ACTIVE", **card):
    return {
        "version": "2.1.0",
        "metadata": {
            "type": "SUB_AGENT",
            "description": f"About {name}",
            "ownerName": "Example Partner",
            "ownerAccountId": "111122223333",
            "ownerContactInfo": "owner@example.com",
            "ownerType": "DIRECT_AGENT",
            "customerConfigurationRequired": False,
        },
        "visibility": "RESTRICTED",
        "configuration": {
            "shortDescription": f"Short text of {name}",
            "agentCard": {
                "name": f"{name} card",
                "description": "Converts reports",
                "capabilities": {"streaming": True, "extensions": [{"name": "Agent Provider"}]},
                "skills": [{"id": "s1", "name": "convert", "description": "Converts a report"}],
                **card,
            },
            "monitoringType": "HEALTHCHECK",
        },
        "status": status,
    }


def add_list(stub, *items, token=None, next_token=None):
    response = {"items": list(items), **({"nextToken": next_token} if next_token else {})}
    stub.add_response(
        "list_agents", response, {**LIST_REQUEST, **({"nextToken": token} if token else {})}
    )


def add_version(stub, name, **kwargs):
    stub.add_response(
        "get_agent_version", version(name, **kwargs), {"requestContext": CONTEXT, "name": name}
    )


async def discover():
    return await SubagentRegistryTools().discover_subagents()


async def model_text():
    """The text that the model gets when it calls the tool."""
    tool = SubagentRegistryTools().discover_subagents
    events = [e async for e in tool.stream({"toolUseId": "t", "name": tool.tool_name, "input": {}}, {})]
    result = events[-1].tool_result
    assert result["status"] == "success"
    return result["content"][0]["text"]


async def test_returns_registered_subagent(stub):
    add_list(stub, summary("report-converter"))
    add_version(stub, "report-converter")

    (agent,) = await discover()

    assert isinstance(agent, GetAgentVersionOutput)
    assert agent.agent_id == "report-converter"
    assert agent.version == "2.1.0"
    assert agent.status is VersionStatus.ACTIVE
    assert agent.visibility is AgentVisibility.RESTRICTED
    assert agent.metadata.type is AgentType.SUB_AGENT
    assert agent.metadata.owner_name == "Example Partner"
    assert agent.configuration.monitoring_type is MonitoringType.HEALTHCHECK
    card = agent.configuration.agent_card
    assert card.name == "report-converter card"
    assert card.capabilities.streaming is True
    assert [(s.name, s.description) for s in card.skills] == [("convert", "Converts a report")]


async def test_no_agents(stub):
    add_list(stub)
    assert await discover() == []


async def test_reads_every_page(stub):
    add_list(stub, summary("agent-a"), next_token="page-2")
    add_list(stub, token="page-2", next_token="page-3")  # an empty page is not the last one
    add_list(stub, summary("agent-b"), token="page-3")
    add_version(stub, "agent-a")
    add_version(stub, "agent-b")

    assert [a.agent_id for a in await discover()] == ["agent-a", "agent-b"]


async def test_skips_agents_that_cannot_be_used(stub):
    add_list(
        stub,
        summary("unpublished"),
        summary("in-review"),
        summary("no-access", accountAccess="DISABLED"),
        {"type": "SUB_AGENT", "accountAccess": "ENABLED"},  # the name is optional in the model
        summary("not-configured"),
        summary("terminal"),
        summary("invalid"),
        summary("bad-card"),
        summary("good"),
    )
    stub.add_client_error("get_agent_version", "ResourceNotFoundException", "No active version")
    add_version(stub, "in-review", status="IN_VERIFICATION")
    for code in (
        "CustomerConfigurationException",
        "TerminalResourceException",
        "ValidationException",
    ):
        stub.add_client_error("get_agent_version", code, "service message")
    add_version(stub, "bad-card", skills=["not an object"])
    add_version(stub, "good")

    assert [a.agent_id for a in await discover()] == ["good"]


async def test_stops_on_a_repeated_page_token(stub):
    add_list(stub, summary("agent-a"), next_token="same")
    add_list(stub, summary("agent-a"), token="same", next_token="same")
    add_version(stub, "agent-a")

    assert [a.agent_id for a in await discover()] == ["agent-a"]


async def test_stops_after_the_largest_number_of_pages(stub):
    with patch.object(subagent_registry_tools, "_MAX_PAGES", 2):
        add_list(stub, next_token="page-2")
        add_list(stub, token="page-2", next_token="page-3")
        assert await discover() == []


async def test_returns_at_most_50_subagents(stub):
    names = [f"agent-{i}" for i in range(51)]
    add_list(stub, *map(summary, names))
    for name in names[:50]:
        add_version(stub, name)

    assert [a.agent_id for a in await discover()] == names[:50]


async def test_the_limit_cuts_public_subagents_first(stub):
    public = [f"public-{i}" for i in range(50)]
    add_list(stub, *(summary(n, visibility="PUBLIC") for n in public), next_token="page-2")
    add_list(stub, summary("own", visibility="RESTRICTED"), token="page-2")
    expected = ["own", *public[:49]]
    for name in expected:
        add_version(stub, name)

    assert [a.agent_id for a in await discover()] == expected


async def test_expired_token_can_be_retried(stub):
    stub.add_client_error(
        "list_agents",
        "AccessDeniedException",
        "token expired",
        modeled_fields={"message": "token expired", "reasonCode": "EXPIRED_TOKEN"},
    )
    text = await model_text()
    assert "Call this tool once more" in text and "Do not retry" not in text


@pytest.mark.parametrize("operation", ["list_agents", "get_agent_version"])
@pytest.mark.parametrize(
    "code, hint",
    [
        ("AccessDeniedException", "Do not retry"),
        ("ThrottlingException", "Wait a minute"),
        ("InternalServerException", "does not mean that no subagents"),
    ],
)
async def test_service_error_is_text_for_the_model(stub, operation, code, hint):
    if operation == "get_agent_version":
        add_list(stub, summary("agent-a"))
    stub.add_client_error(operation, code, "service message")

    text = await model_text()

    assert text.startswith("Error: could not list the registered subagents.")
    assert hint in text and code in text and "service message" in text


async def test_missing_job_context_is_text_for_the_model(client, monkeypatch):
    monkeypatch.delenv("JOB_ID")
    text = await model_text()
    assert text.startswith("Error:") and "JOB_ID" in text


class _Body:
    def __init__(self, body):
        self._body = body

    def stream(self, **kwargs):
        yield self._body


async def test_reads_the_http_replies(client):
    """Stubber replaces the parser too, so parse real reply bodies once, after a throttled try."""
    replies = [
        (400, {"__type": "ThrottlingException", "message": "slow down"}),
        (200, {"items": [summary("report-converter")]}),
        (200, version("report-converter")),
    ]
    sent = []

    def respond(request, **kwargs):
        sent.append((request.headers["X-Amz-Target"].decode(), json.loads(request.body)))
        status, body = replies.pop(0)
        return AWSResponse(request.url, status, {}, _Body(json.dumps(body).encode()))

    client.meta.events.register("before-send", respond)

    text = await model_text()

    assert "agent_id='report-converter'" in text and "name='convert'" in text
    listing = ("TransformAgenticService.ListAgents", LIST_REQUEST)
    read = {"requestContext": CONTEXT, "name": "report-converter"}
    assert sent == [listing, listing, ("TransformAgenticService.GetAgentVersion", read)]
