# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A stand-in for the service, behind the real boto client and the packaged service model."""

from typing import Any, Callable, Dict, Iterator, List, Optional
from unittest.mock import Mock

import pytest

from agent_builder_sdk.agentic_framework import a2a_manager, agent_lifecycle
from agent_builder_sdk.agentic_framework.client_factory import create_agentic_api_client
from agent_builder_sdk.subagent_dispatch import dispatcher as dispatcher_module
from agent_builder_sdk.subagent_dispatch import progress as progress_module


class FakePlatform:
    """Answers the calls that the tests need. The client still checks each request."""

    def __init__(self) -> None:
        self.calls: List[tuple[str, Dict[str, Any]]] = []
        self.instances: Dict[str, Dict[str, Any]] = {}
        self.artifacts: Dict[str, Dict[str, bool]] = {}
        # Operation name -> called with the request; its result replaces the default answer.
        self.on: Dict[str, Callable[[Dict[str, Any]], Optional[Dict[str, Any]]]] = {}
        self.start_status = "RUNNING"

    def end(self, instance_id: str, status: str, report: Optional[str] = None) -> None:
        self.instances[instance_id]["agentInstanceStatus"] = status
        if report is not None:
            self.instances[instance_id]["agentOutput"] = {"serializedPayload": report}

    def named(self, operation: str) -> List[Dict[str, Any]]:
        return [request for name, request in self.calls if name == operation]

    def answer(self, operation: str, request: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append((operation, request))
        if operation in self.on and (answer := self.on[operation](request)) is not None:
            return answer
        if operation == "InvokeAgent":
            instance_id = f"00000000-0000-4000-8000-{len(self.instances) + 1:012d}"
            self.instances[instance_id] = {
                "agentInstanceId": instance_id,
                "agentType": "SUB_AGENT",
                "agentInstanceStatus": self.start_status,
                "agentInput": request.get("inputPayload"),
            }
            return {"agentInstanceId": instance_id}
        if operation == "GetAgentInstance":
            return self.instances[request["agentInstanceId"]]
        if operation == "StopAgent":
            self.end(request["agentInstanceId"], "STOPPED")
        if operation == "GetArtifactMetadata":
            if request["artifactId"] not in self.artifacts:
                return error("ResourceNotFoundException")
            return {"artifact": {}, "isS3ObjectPresent": self.artifacts[request["artifactId"]]}
        return {}


def error(code: str) -> Dict[str, Any]:
    return {"Error": {"Code": code, "Message": f"{code} from the service"}}


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: Any) -> Iterator[FakePlatform]:
    token_file = tmp_path_factory.mktemp("token") / "token"
    token_file.write_text("ATX_AUTHZ_TOKEN=token\n")
    monkeypatch.setenv("AUTH_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("WORKSPACE_ID", "00000000-0000-4000-8000-00000000000a")
    monkeypatch.setenv("JOB_ID", "00000000-0000-4000-8000-00000000000b")
    monkeypatch.setenv("AGENT_INSTANCE_ID", "00000000-0000-4000-8000-00000000000c")
    client = create_agentic_api_client(endpoint_url="https://example.invalid", region="us-east-1")
    fake = FakePlatform()

    def before_parameter_build(params: Dict[str, Any], context: Dict[str, Any], **_: Any) -> None:
        context["request"] = params

    def before_call(model: Any, context: Dict[str, Any], **_: Any) -> tuple[Mock, Dict[str, Any]]:
        answer = fake.answer(model.name, context["request"])
        return Mock(status_code=400 if "Error" in answer else 200), answer

    client.meta.events.register("before-parameter-build", before_parameter_build)
    client.meta.events.register("before-call", before_call)
    caches = (agent_lifecycle.get_agent_instance_manager, a2a_manager.get_a2a_manager)
    for cache in caches:
        cache.cache_clear()
    for module in (agent_lifecycle, a2a_manager, dispatcher_module, progress_module):
        monkeypatch.setattr(module, "get_agentic_api_client", lambda: client)
    monkeypatch.setattr(dispatcher_module, "READY_POLL_SECONDS", 0.01)
    yield fake
    for cache in caches:
        cache.cache_clear()
