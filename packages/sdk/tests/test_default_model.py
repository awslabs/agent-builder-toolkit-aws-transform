# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The model that an agent gets when its builder names none, and what can replace it."""

import logging
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

from agent_builder_sdk.agent_factory import (
    create_default_async_orchestrator,
    create_default_async_orchestrator_with_subagent,
    create_default_async_subagent,
    create_default_orchestrator,
    create_default_orchestrator_with_subagent,
    create_default_subagent,
)
from agent_builder_sdk.base_subagent.base_subagent import BaseSubagent
from agent_builder_sdk.bedrock_model_factory import BedrockModelFactory, resolve_model_id
from agent_builder_sdk.orchestrator_strands.base_orchestrator import BaseOrchestrator

MODEL = "anthropic.claude-sonnet-5-5"
PROFILE_ARN = "arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/abc123"

ORCHESTRATOR_FACTORIES = [
    create_default_orchestrator,
    create_default_async_orchestrator,
    create_default_orchestrator_with_subagent,
    create_default_async_orchestrator_with_subagent,
]
SUBAGENT_FACTORIES = [create_default_subagent, create_default_async_subagent]


@pytest.mark.parametrize(
    "region, prefix",
    [
        ("us-east-1", "us."),
        ("us-east-2", "us."),
        ("us-west-1", "us."),
        ("us-west-2", "us."),
        ("us-gov-east-1", "us-gov."),
        ("us-gov-west-1", "us-gov."),
        ("ca-central-1", "ca."),
        ("ca-west-1", "ca."),
        ("eu-central-1", "eu."),
        ("eu-central-2", "eu."),
        ("eu-north-1", "eu."),
        ("eu-south-1", "eu."),
        ("eu-south-2", "eu."),
        ("eu-west-1", "eu."),
        ("eu-west-2", ""),  # the only Region that serves the bare ID
        ("eu-west-3", "eu."),
        ("ap-northeast-1", "jp."),
        ("ap-northeast-3", "jp."),
        ("ap-southeast-2", "au."),
        ("ap-southeast-4", "au."),
        ("ap-southeast-1", "global."),
        ("sa-east-1", "global."),
        (None, "global."),
    ],
)
def test_default_follows_the_region(region: Optional[str], prefix: str) -> None:
    assert resolve_model_id(None, region) == prefix + MODEL


@pytest.mark.parametrize("given", [MODEL, f"global.{MODEL}", PROFILE_ARN])
def test_argument_wins_and_is_used_as_given(given: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATX_MODEL_ID", "from-env")
    assert resolve_model_id(given, "eu-central-1") == given


def test_environment_replaces_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATX_MODEL_ID", f" {PROFILE_ARN} ")
    assert resolve_model_id(None, "eu-central-1") == PROFILE_ARN
    monkeypatch.setenv("ATX_MODEL_ID", " ")
    assert resolve_model_id(None, "eu-central-1") == f"eu.{MODEL}"


@pytest.mark.parametrize("factory", ORCHESTRATOR_FACTORIES + SUBAGENT_FACTORIES)
def test_every_factory_uses_the_profile_of_its_region(
    factory: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AWS_REGION", "ap-southeast-2")
    kwargs = {"storage_dir": str(tmp_path)} if factory in ORCHESTRATOR_FACTORIES else {}
    agent = factory(system_prompt="Test", **kwargs)
    assert agent.model.get_config()["model_id"] == f"au.{MODEL}"
    assert agent.model_id == f"au.{MODEL}"


@pytest.mark.parametrize("agent_class", [BaseOrchestrator, BaseSubagent])
def test_profile_follows_the_client_region_not_aws_region(
    agent_class: type, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    agent = agent_class(system_prompt="Test", region_name="eu-west-1")
    assert agent.model.client.meta.region_name == "eu-west-1"
    assert agent.model.get_config()["model_id"] == f"eu.{MODEL}"


def test_max_tokens_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    def max_tokens(**kwargs: Any) -> Any:
        model = BedrockModelFactory.create_with_shared_capacity_role(
            model_id=MODEL, region_name="us-east-1", **kwargs
        )
        return model.get_config().get("max_tokens")

    unset = max_tokens()
    monkeypatch.setenv("ATX_MAX_TOKENS", "9000")
    assert max_tokens() == 9000
    assert max_tokens(max_tokens=500) == 500
    monkeypatch.setenv("ATX_MAX_TOKENS", "")
    assert max_tokens() == unset


@pytest.mark.parametrize("bad", ["lots", "0", "-5", "1.5"])
def test_bad_max_tokens_is_ignored_with_a_warning(
    bad: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    unset = create_default_subagent(system_prompt="Test").model.get_config().get("max_tokens")
    monkeypatch.setenv("ATX_MAX_TOKENS", bad)
    with caplog.at_level(logging.WARNING):
        agent = create_default_subagent(system_prompt="Test")
    assert agent.model.get_config().get("max_tokens") == unset
    assert "ATX_MAX_TOKENS" in caplog.text
