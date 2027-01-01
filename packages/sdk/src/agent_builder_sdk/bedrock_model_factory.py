# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Bedrock model factory for creating and configuring Bedrock models.
"""

import logging
import os
from typing import Any, Optional

from strands.models import BedrockModel

from agent_builder_sdk.env_var import (
    ENV_KEY_BEDROCK_SHARED_CAPACITY_ROLE_ARN,
    ENV_KEY_MODEL_ID,
    get_max_tokens,
)
from agent_builder_sdk.session import RefreshableSession

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "anthropic.claude-sonnet-5-5"

# Where Bedrock serves _DEFAULT_MODEL; check it again when you change the model:
# https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-anthropic-claude-sonnet-5-5.html
# A geo profile works only from its own Regions. A Region that is not listed has only "global.",
# which can process a request in any commercial Region.
_PROFILE_PREFIX_BY_REGION = {
    "us-east-1": "us.",
    "us-east-2": "us.",
    "us-west-1": "us.",
    "us-west-2": "us.",
    "us-gov-east-1": "us-gov.",
    "us-gov-west-1": "us-gov.",
    "ca-central-1": "ca.",
    "ca-west-1": "ca.",
    "eu-central-1": "eu.",
    "eu-central-2": "eu.",
    "eu-north-1": "eu.",
    "eu-south-1": "eu.",
    "eu-south-2": "eu.",
    "eu-west-1": "eu.",
    "eu-west-2": "",  # serves the bare ID in the Region, so requests stay in London
    "eu-west-3": "eu.",
    "ap-northeast-1": "jp.",
    "ap-northeast-3": "jp.",
    "ap-southeast-2": "au.",
    "ap-southeast-4": "au.",
}


def resolve_model_id(model_id: Optional[str], region_name: Optional[str]) -> str:
    """Return the Bedrock model ID that an agent uses.

    Args:
        model_id: The caller's model ID, inference profile ID or ARN. It wins and is not changed.
        region_name: The Region of the Bedrock client.

    Returns:
        ``model_id`` if given, else the ``ATX_MODEL_ID`` environment variable, else the SDK's
        default model through the inference profile of ``region_name``.
    """
    return (
        model_id
        or os.getenv(ENV_KEY_MODEL_ID, "").strip()
        or _PROFILE_PREFIX_BY_REGION.get(region_name or "", "global.") + _DEFAULT_MODEL
    )


class BedrockModelFactory:
    """Factory for creating Bedrock model clients."""

    @staticmethod
    def create_with_shared_capacity_role(**kwargs: Any) -> BedrockModel:
        """
        Create a BedrockModel with shared capacity role assumption.

        This is useful for consuming Bedrock capacity from an account with higher
        Bedrock capacity by assuming a role that has access to shared capacity resources.

        Args:
            **kwargs: BedrockModel arguments (must include model_id and region_name). Without
                max_tokens, the ATX_MAX_TOKENS environment variable sets it.

        Returns:
            Initialized BedrockModel instance with shared capacity role configuration
        """
        max_tokens = get_max_tokens()
        if max_tokens is not None:
            kwargs.setdefault("max_tokens", max_tokens)
        region_name = kwargs["region_name"]
        role_arn = os.getenv(ENV_KEY_BEDROCK_SHARED_CAPACITY_ROLE_ARN)
        if role_arn:
            try:
                logger.info(f"Initializing BedrockModel with shared capacity role: {role_arn}")
                refreshable_session_obj = RefreshableSession(
                    role_arn=role_arn,
                    session_name="platform-base-agent",
                    region_name=region_name,
                )
                boto_session = refreshable_session_obj.refreshable_session()
                kwargs["boto_session"] = boto_session
                kwargs.pop("region_name")
            except Exception as e:
                logger.warning(
                    f"Failed to create BedrockModel with shared capacity role, falling back to default credential: {e}"
                )
                kwargs.pop("boto_session", None)
        else:
            logger.info(
                f"No BedrockSharedCapacityRole available for region {region_name}, using default credentials"
            )

        return BedrockModel(**kwargs)
