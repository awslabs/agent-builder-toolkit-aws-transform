# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from unittest import mock

import pytest

from agent_builder_sdk.agentic_framework.client_factory import (
    create_agentic_api_client,
    create_streaming_agentic_api_client,
    get_agentic_api_client,
    get_streaming_agentic_api_client,
)

STAGE = "test-stage"


@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_agentic_api_client_with_endpoint_url(mock_boto_client):
    """Test client creation with explicit endpoint URL."""
    mock_client = mock.Mock()
    mock_boto_client.return_value = mock_client

    result = create_agentic_api_client(endpoint_url="https://test-endpoint.com", region="us-west-2")

    assert result == mock_client
    mock_boto_client.assert_called_once()
    call_args = mock_boto_client.call_args
    assert call_args[1]["service_name"] == "transformagenticservice"
    assert call_args[1]["endpoint_url"] == "https://test-endpoint.com"
    assert call_args[1]["region_name"] == "us-west-2"


def _timeouts(mock_boto_client: mock.Mock) -> tuple[int, int]:
    config = mock_boto_client.call_args[1]["config"]
    return config.connect_timeout, config.read_timeout


@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_agentic_api_client_timeouts(mock_boto_client: mock.Mock) -> None:
    """Timeouts default to 5 s connect and 30 s read, and are positional after max_retries."""
    create_agentic_api_client(endpoint_url="https://test-endpoint.com")
    assert _timeouts(mock_boto_client) == (5, 30)

    create_agentic_api_client(None, "us-west-2", "https://test-endpoint.com", 3, 2, 90)
    assert _timeouts(mock_boto_client) == (2, 90)

    create_agentic_api_client(endpoint_url="https://test-endpoint.com", read_timeout=90)
    assert _timeouts(mock_boto_client) == (5, 90)


@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_agentic_api_client_deprecated_timeout(mock_boto_client: mock.Mock) -> None:
    """The deprecated keyword timeout still sets both timeouts, with a warning."""
    with pytest.warns(DeprecationWarning, match="timeout is deprecated") as warned:
        create_agentic_api_client(endpoint_url="https://test-endpoint.com", timeout=60)

    assert _timeouts(mock_boto_client) == (60, 60)
    assert warned[0].filename == __file__


@pytest.mark.parametrize("explicit", [{"connect_timeout": 5}, {"read_timeout": 30}])
@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_agentic_api_client_rejects_timeout_with_new_timeouts(
    mock_boto_client: mock.Mock, explicit: dict[str, int]
) -> None:
    """The deprecated timeout cannot silently override a timeout the caller also passed."""
    with pytest.raises(ValueError, match="cannot be combined"):
        create_agentic_api_client(endpoint_url="https://test-endpoint.com", timeout=60, **explicit)

    mock_boto_client.assert_not_called()


@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_agentic_api_client_with_stage_region(mock_boto_client):
    """Test client creation with stage and region."""
    mock_client = mock.Mock()
    mock_boto_client.return_value = mock_client

    result = create_agentic_api_client(stage=STAGE, region="us-west-2")

    assert result == mock_client
    mock_boto_client.assert_called_once()
    call_args = mock_boto_client.call_args
    assert (
        call_args[1]["endpoint_url"] == f"https://pdx.{STAGE}.agenticapi.elastic-gumby.ai.aws.dev"
    )


@mock.patch.dict("os.environ", {"STAGE": STAGE, "AWS_REGION": "us-east-1"}, clear=True)
@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_agentic_api_client_from_env(mock_boto_client):
    """Test client creation using environment variables."""
    mock_client = mock.Mock()
    mock_boto_client.return_value = mock_client

    result = create_agentic_api_client()

    assert result == mock_client
    mock_boto_client.assert_called_once()
    call_args = mock_boto_client.call_args
    assert call_args[1]["endpoint_url"] == f"https://iad.{STAGE}.agenticapi.elastic-gumby.ai.aws.dev"


@mock.patch.dict("os.environ", {"QT_AGENTIC_API_ENDPOINT": "https://env-endpoint.com"})
@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_agentic_api_client_env_endpoint(mock_boto_client):
    """Test client creation with endpoint from environment."""
    mock_client = mock.Mock()
    mock_boto_client.return_value = mock_client

    result = create_agentic_api_client()

    assert result == mock_client
    call_args = mock_boto_client.call_args
    assert call_args[1]["endpoint_url"] == "https://env-endpoint.com"


@mock.patch.dict("os.environ", {}, clear=True)
def test_create_agentic_api_client_missing_params():
    """Test client creation with missing required parameters."""
    with pytest.raises(
        ValueError, match="Either endpoint_url or both stage and region must be provided"
    ):
        create_agentic_api_client()


@mock.patch("agent_builder_sdk.agentic_framework.client_factory.create_agentic_api_client")
def test_get_agentic_api_client_cached(mock_create_client):
    """Test that get_agentic_api_client uses caching."""
    mock_client = mock.Mock()
    mock_create_client.return_value = mock_client

    # Clear cache first
    get_agentic_api_client.cache_clear()

    # First call
    result1 = get_agentic_api_client()
    # Second call
    result2 = get_agentic_api_client()

    assert result1 == mock_client
    assert result2 == mock_client
    # Should only create client once due to caching
    mock_create_client.assert_called_once()


@mock.patch.dict("os.environ", {"USE_EXTERNAL_AGENTIC_API": "true"}, clear=False)
@mock.patch.dict("os.environ", {"QT_AGENTIC_API_ENDPOINT": ""}, clear=False)
@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_agentic_api_client_external_api(mock_boto_client):
    """Test client creation with external agentic API enabled."""
    mock_client = mock.Mock()
    mock_boto_client.return_value = mock_client

    result = create_agentic_api_client(stage="prod", region="us-east-1")

    assert result == mock_client
    mock_boto_client.assert_called_once()
    call_args = mock_boto_client.call_args
    assert call_args[1]["service_name"] == "transformagenticservice"
    assert call_args[1]["endpoint_url"] == "https://transform-agents.us-east-1.api.aws"


@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_streaming_agentic_api_client_with_endpoint_url(mock_boto_client):
    """Streaming client targets the streaming service with a large read timeout."""
    mock_client = mock.Mock()
    mock_boto_client.return_value = mock_client

    result = create_streaming_agentic_api_client(
        endpoint_url="https://test-endpoint.com", region="us-west-2"
    )

    assert result == mock_client
    mock_boto_client.assert_called_once()
    call_args = mock_boto_client.call_args
    assert call_args[1]["service_name"] == "transformagentsstreamingservice"
    assert call_args[1]["endpoint_url"] == "https://test-endpoint.com"
    assert call_args[1]["region_name"] == "us-west-2"
    # Idle read timeout must outlast the 9-min stream cap, not the sync client's 30s default.
    assert call_args[1]["config"].read_timeout == 10 * 60
    assert call_args[1]["config"].read_timeout > 9 * 60


@mock.patch("agent_builder_sdk.agentic_framework.client_factory.boto3.client")
def test_create_streaming_agentic_api_client_with_stage_region(mock_boto_client):
    """Streaming client reuses the same host resolution as the sync client."""
    mock_client = mock.Mock()
    mock_boto_client.return_value = mock_client

    result = create_streaming_agentic_api_client(stage=STAGE, region="us-west-2")

    assert result == mock_client
    call_args = mock_boto_client.call_args
    assert call_args[1]["service_name"] == "transformagentsstreamingservice"
    assert (
        call_args[1]["endpoint_url"] == f"https://pdx.{STAGE}.agenticapi.elastic-gumby.ai.aws.dev"
    )


@mock.patch.dict("os.environ", {}, clear=True)
def test_create_streaming_agentic_api_client_missing_params():
    """Streaming client requires endpoint_url or stage+region, like the sync client."""
    with pytest.raises(
        ValueError, match="Either endpoint_url or both stage and region must be provided"
    ):
        create_streaming_agentic_api_client()


@mock.patch(
    "agent_builder_sdk.agentic_framework.client_factory.create_streaming_agentic_api_client"
)
def test_get_streaming_agentic_api_client_cached(mock_create_client):
    """Test that get_streaming_agentic_api_client uses caching."""
    mock_client = mock.Mock()
    mock_create_client.return_value = mock_client

    get_streaming_agentic_api_client.cache_clear()

    result1 = get_streaming_agentic_api_client()
    result2 = get_streaming_agentic_api_client()

    assert result1 == mock_client
    assert result2 == mock_client
    mock_create_client.assert_called_once()


def test_packaged_models_let_clients_build_without_registered_models(monkeypatch, tmp_path):
    """With no models registered by the user, both services still resolve from package data."""
    import boto3

    from agent_builder_sdk.agentic_framework import client_factory

    monkeypatch.setenv("AWS_DATA_PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")

    client_factory._register_packaged_models()
    for service in (
        client_factory.ATX_AGENTIC_API_SERVICE_NAME,
        client_factory.ATX_STREAMING_AGENTIC_API_SERVICE_NAME,
    ):
        client = boto3.client(service, region_name="us-west-2", endpoint_url="https://example.invalid")
        assert client.meta.service_model.service_name == service


def test_packaged_models_load_after_another_default_session_client(monkeypatch, tmp_path):
    """A default-session client built first caches the service list; the packaged models must
    still resolve afterwards (for example after the STS client the shared-capacity session builds)."""
    import boto3

    from agent_builder_sdk.agentic_framework import client_factory

    monkeypatch.setenv("AWS_DATA_PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")

    boto3.client("s3", region_name="us-west-2")
    agentic = client_factory.create_agentic_api_client(endpoint_url="https://example.invalid", region="us-west-2")
    streaming = client_factory.create_streaming_agentic_api_client(
        endpoint_url="https://example.invalid", region="us-west-2"
    )

    assert agentic.meta.service_model.service_name == client_factory.ATX_AGENTIC_API_SERVICE_NAME
    assert streaming.meta.service_model.service_name == client_factory.ATX_STREAMING_AGENTIC_API_SERVICE_NAME
