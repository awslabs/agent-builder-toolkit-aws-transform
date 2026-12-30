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
    "strands.tools.executors",
    "mcp.client",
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

_TRANSFER_ERROR_FILTER = TransferErrorFilter()


def configure_logging():
    """Configure logging based on stage, then LOG_LEVEL when it is set.

    Under a DEBUG root, the loggers that write whole requests, responses or messages stay at INFO,
    even if you set them to DEBUG before this call: botocore, boto3, urllib3, s3transfer,
    strands.models, strands.tools.executors, mcp.client and the SDK's own server, queue, message
    handler and job manager. Their DEBUG lines can hold prompts, chat text and credentials. To see
    them, set the level of that logger after this call:
    ``logging.getLogger("agent_builder_sdk.messages.message_handler").setLevel(logging.DEBUG)``.

    Botocore credential logs are redacted. The handlers that
    the root logger has at the time of the call write no raw S3 reply and no signature or token of a
    presigned URL in its usual query form (not percent-encoded in another URL, not as a dict or a
    header), whichever logger the record comes from. A handler added to the root later runs after
    these and gets the record they redacted, unless their level skipped it: call this again to cover
    it. A handler on another logger is not covered.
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
    # Pinned at INFO only under a DEBUG root; under a quieter root they inherit it, unless an
    # earlier call pinned them.
    # ponytail: a root lowered to DEBUG after this call reaches them; call configure_logging again.
    if logging.getLogger().getEffectiveLevel() < logging.INFO:
        for name in _BODY_LOGGERS:
            body_logger = logging.getLogger(name)
            if body_logger.level < logging.INFO:
                body_logger.setLevel(logging.INFO)
    redact_botocore_credential_logs()
    # On the handlers, because a filter on a logger does not see the records of its children.
    for handler in logging.getLogger().handlers:
        handler.addFilter(_TRANSFER_ERROR_FILTER)
    logger.info(f"Logging configured for stage: {stage}, log level: {log_level}")
