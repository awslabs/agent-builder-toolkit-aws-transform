# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The packaged agent registry model keeps the job orchestrator fields of an agent's metadata."""

import json
import os
from typing import Any, Dict

import boto3
import pytest
from botocore.awsrequest import AWSResponse

from agent_builder_sdk.agentic_framework.client_factory import PACKAGED_MODELS_DIR

(REGISTRY_SERVICE,) = [name for name in os.listdir(PACKAGED_MODELS_DIR) if "registry" in name]

ORCHESTRATOR_METADATA = {
    "chatUILabel": "Greeting Demo",
    "chatAgentIdentifier": "greeting-demo",
    "a2aSupported": True,
}
METADATA = {
    "type": "ORCHESTRATOR_AGENT",
    "description": "Greets the user",
    "ownerName": "greeting-demo",
    "ownerAccountId": "111122223333",
    "ownerContactInfo": "owner@example.com",
    "jobOrchestrator": True,
    "jobOrchestratorMetadata": ORCHESTRATOR_METADATA,
}


class _Raw:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def stream(self, **kwargs: Any) -> Any:
        yield self._body


def _call(operation: str, body: Dict[str, Any], **params: Any) -> Dict[str, Any]:
    session = boto3.Session(aws_access_key_id="x", aws_secret_access_key="x", region_name="us-east-1")
    session._session.get_component("data_loader").search_paths.insert(0, PACKAGED_MODELS_DIR)
    client = session.client(REGISTRY_SERVICE, endpoint_url="https://registry.example.com")
    raw = json.dumps(body).encode()

    def respond(request: Any, **kwargs: Any) -> AWSResponse:
        return AWSResponse(request.url, 200, {"Content-Type": "application/json"}, _Raw(raw))

    client.meta.events.register("before-send", respond)
    return dict(getattr(client, operation)(**params))


@pytest.mark.parametrize(
    "operation, body",
    [
        ("get_agent", {"metadata": METADATA, "visibility": "RESTRICTED"}),
        ("get_agent_version", {"version": "1.0.0", "metadata": METADATA, "status": "ACTIVE"}),
    ],
)
def test_get_returns_job_orchestrator_fields(operation: str, body: Dict[str, Any]) -> None:
    metadata = _call(operation, body, name="greeting-demo")["metadata"]

    assert metadata["jobOrchestrator"] is True
    assert metadata["jobOrchestratorMetadata"] == ORCHESTRATOR_METADATA
