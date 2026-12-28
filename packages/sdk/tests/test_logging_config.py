# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for logging setup."""

import logging

import pytest

from agent_builder_sdk import logging_config
from agent_builder_sdk.util.redact import TransferErrorFilter


@pytest.fixture(autouse=True)
def _restore_levels():
    names = ("", *logging_config._BODY_LOGGERS, *logging_config._TRANSFER_LOGGERS)
    saved = {name: (logging.getLogger(name).level, list(logging.getLogger(name).filters)) for name in names}
    yield
    for name, (level, filters) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.filters[:] = filters


def test_body_loggers_stay_at_info_in_debug_stage(monkeypatch):
    monkeypatch.setenv("STAGE", "dev")
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    logging.getLogger("botocore").setLevel(logging.NOTSET)
    logging.getLogger().setLevel(logging.DEBUG)
    logging_config.configure_logging()
    for name in logging_config._BODY_LOGGERS:
        assert logging.getLogger(name).getEffectiveLevel() >= logging.INFO
    assert logging.getLogger("botocore.endpoint").getEffectiveLevel() >= logging.INFO


def test_message_body_loggers_are_pinned():
    assert {
        "agent_builder_sdk.agent",
        "agent_builder_sdk.fastapi_server",
        "agent_builder_sdk.subagent_server",
        "agent_builder_sdk.messages.a2a_message_helper",
    } <= set(logging_config._BODY_LOGGERS)


def test_body_loggers_never_louder_than_root(monkeypatch):
    monkeypatch.setenv("STAGE", "prod")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    logging.getLogger("botocore").setLevel(logging.NOTSET)
    logging_config.configure_logging()
    assert logging.getLogger("botocore").getEffectiveLevel() == logging.ERROR


def test_log_level_overrides_stage(monkeypatch):
    monkeypatch.setenv("STAGE", "prod")
    monkeypatch.setenv("LOG_LEVEL", "warning")
    logging_config.configure_logging()
    assert logging.getLogger().level == logging.WARNING


def test_bad_log_level_is_ignored(monkeypatch):
    monkeypatch.setenv("STAGE", "prod")
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    logging.getLogger().setLevel(logging.INFO)
    logging_config.configure_logging()
    assert logging.getLogger().level == logging.INFO


def test_transfer_loggers_are_filtered_once(monkeypatch):
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    logging_config.configure_logging()
    logging_config.configure_logging()
    for name in logging_config._TRANSFER_LOGGERS:
        filters = [f for f in logging.getLogger(name).filters if isinstance(f, TransferErrorFilter)]
        assert len(filters) == 1


def test_transfer_error_log_has_no_url(monkeypatch, caplog):
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    logging_config.configure_logging()
    logger = logging.getLogger("agent_builder_sdk.agentic_framework.artifact_store")
    with caplog.at_level(logging.ERROR):
        logger.error("Error downloading https://bucket/key?X-Amz-Signature=sig")
    assert "sig" not in caplog.text
    assert "(url removed)" in caplog.text
