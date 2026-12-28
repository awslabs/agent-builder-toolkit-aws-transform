# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
import logging
import os

from agent_builder_sdk.util.redact import TransferErrorFilter, redact_botocore_credential_logs

# Loggers that write whole request or response bodies at DEBUG: AWS credentials, the job's
# authorization token, model prompts, tool results and chat messages. They stay at INFO or above
# whatever the root level.
_BODY_LOGGERS = (
    "botocore",
    "boto3",
    "urllib3",
    "s3transfer",
    "strands.models",
    "agent_builder_sdk.agent",
    "agent_builder_sdk.fastapi_server",
    "agent_builder_sdk.subagent_server",
    "agent_builder_sdk.messages.a2a_message_helper",
    "agent_builder_sdk.server.base_server",
    "agent_builder_sdk.message_queue.service",
    "agent_builder_sdk.messages.message_handler",
    "agent_builder_sdk.request_handler.queue_handler",
    "agent_builder_sdk.agentic_framework.job_manager",
)

# Loggers that log failed artifact transfers, whose exception text can hold a presigned URL or a
# raw S3 reply.
_TRANSFER_LOGGERS = (
    "agent_builder_sdk.agentic_framework.artifact_store",
    "agent_builder_sdk.agentic_framework.common",
    "agent_builder_sdk.checkpoint.checkpoint_repository",
)
_TRANSFER_ERROR_FILTER = TransferErrorFilter()


def configure_logging():
    """Configure logging based on stage, then LOG_LEVEL when it is set.

    Body loggers stay at INFO or above, botocore credential logs are redacted and failed artifact
    transfers are logged with no presigned URL or raw S3 reply.
    """
    stage = os.getenv("STAGE", "prod").lower()
    log_level = "INFO" if stage == "prod" else "DEBUG"

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    logger = logging.getLogger(__name__)
    override = os.getenv("LOG_LEVEL", "").strip().upper()
    if override:
        try:
            logging.getLogger().setLevel(override)
            log_level = override
        except ValueError:
            logger.warning(f"Ignoring LOG_LEVEL={override!r}: not a logging level")
    # Pinned at INFO only under a DEBUG root; under a quieter root they keep inheriting it.
    # ponytail: a root lowered to DEBUG after this call reaches them; call configure_logging again.
    if logging.getLogger().getEffectiveLevel() < logging.INFO:
        for name in _BODY_LOGGERS:
            body_logger = logging.getLogger(name)
            if body_logger.level < logging.INFO:
                body_logger.setLevel(logging.INFO)
    redact_botocore_credential_logs()
    for name in _TRANSFER_LOGGERS:
        transfer_logger = logging.getLogger(name)
        if _TRANSFER_ERROR_FILTER not in transfer_logger.filters:
            transfer_logger.addFilter(_TRANSFER_ERROR_FILTER)
    logger.info(f"Logging configured for stage: {stage}, log level: {log_level}")
