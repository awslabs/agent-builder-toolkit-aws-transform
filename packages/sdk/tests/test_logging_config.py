# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for logging setup."""

import logging
from unittest import mock

import pytest
from urllib3.util.retry import Retry

from agent_builder_sdk import logging_config
from agent_builder_sdk.agentic_framework import common
from agent_builder_sdk.agentic_framework.agent_registry import AgentRegistry
from agent_builder_sdk.agentic_framework.artifact_store import ArtifactStore
from agent_builder_sdk.checkpoint.checkpoint_manager import CheckpointManager
from agent_builder_sdk.checkpoint.checkpoint_repository import CheckpointRepository
from agent_builder_sdk.errors import InternalBaseAgentError
from agent_builder_sdk.util.redact import TransferErrorFilter

# Port 1 refuses the connection. The signature and the token are made up.
PRESIGNED_URL = "https://127.0.0.1:1/key?X-Amz-Security-Token=FAKETOKEN&X-Amz-Signature=FAKESIG"


@pytest.fixture(autouse=True)
def _restore_levels():
    names = ("", *logging_config._BODY_LOGGERS)
    saved = {name: logging.getLogger(name).level for name in names}
    # pytest reuses its root handlers, so the filters must come off again.
    filters = {handler: list(handler.filters) for handler in logging.getLogger().handlers}
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)
    for handler, saved_filters in filters.items():
        handler.filters[:] = saved_filters


@pytest.fixture
def log_output(monkeypatch, capsys):
    """Set logging up as an agent process does, with no handler yet; return all it wrote."""
    handlers = []
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(common, "_PRESIGNED_URL_RETRY", Retry(total=1, backoff_factor=0))

    def configure(log_level=None):
        # Here, not above: pytest adds its own root handlers just before the test runs.
        monkeypatch.setattr(logging.getLogger(), "handlers", handlers)
        monkeypatch.setenv("STAGE", "prod")
        monkeypatch.delenv("LOG_LEVEL", raising=False)
        if log_level:
            monkeypatch.setenv("LOG_LEVEL", log_level)
        logging_config.configure_logging()

    configure.read = lambda: capsys.readouterr().err
    return configure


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


def test_root_handlers_are_filtered_once(log_output):
    log_output()
    log_output()
    (handler,) = logging.getLogger().handlers
    assert [type(f) for f in handler.filters] == [TransferErrorFilter]


def test_failed_checkpoint_transfer_logs_no_presigned_values(log_output, tmp_path):
    client = mock.Mock()
    client.create_artifact_download_url.return_value = {
        "s3preSignedUrl": PRESIGNED_URL,
        "requestHeaders": {},
        "artifact": {},
    }
    repository = CheckpointRepository("ws", "job", "agent", str(tmp_path), client=client)
    log_output()
    with (
        mock.patch.object(repository.artifact_store, "_create_request_context", return_value={}),
        mock.patch.object(repository, "list_restorable_checkpoints", return_value=[{"artifactId": "a1"}]),
    ):
        assert CheckpointManager(repository, mock.Mock()).restore_checkpoint("a1") is False
    text = log_output.read()
    for name in ("urllib3.connectionpool", "artifact_store", "checkpoint_manager"):
        assert name in text
    assert "FAKETOKEN" not in text and "FAKESIG" not in text
    assert "/key?X-Amz-Security-Token=<redacted>&X-Amz-Signature=<redacted>" in text
    assert "MaxRetryError" in text and "checkpoint_manager.py" in text


def test_download_url_is_not_logged_and_is_scrubbed_when_a_caller_logs_it(log_output):
    client = mock.Mock()
    client.create_artifact_download_url.return_value = {"s3preSignedUrl": PRESIGNED_URL, "requestHeaders": {}}
    store = ArtifactStore(workspace_id="ws", job_id="job", agent_instance_id="agent", client=client)
    log_output("DEBUG")
    with mock.patch.object(store, "_create_request_context", return_value={}):
        response = store.create_download_url("a1")
        assert "127.0.0.1" not in log_output.read()
        logging.getLogger("any.agent").info("got %s", response)
        text = log_output.read()
        assert "127.0.0.1" in text and "FAKETOKEN" not in text and "FAKESIG" not in text
        client.create_artifact_upload_url.return_value = {"artifactId": "a1", **response}
        client.get_artifact_metadata.return_value = {"artifact": {}}
        with pytest.raises(InternalBaseAgentError) as e:
            store.upload_artifact(b"x", "digest", category_type="STATE", file_type="ZIP")
    assert e.value.artifact_id == "a1"
    assert "127.0.0.1" not in str(e.value)
    text = log_output.read()
    assert "MaxRetryError" in text and "FAKETOKEN" not in text and "FAKESIG" not in text


@pytest.mark.parametrize("reply", ["not xml FAKETOKEN", "<Error><Token-0>FAKETOKEN</Token-0></Error>\ntrailing"])
def test_failed_skill_download_logs_no_raw_reply(log_output, tmp_path, reply):
    registry = AgentRegistry(workspace_id="ws", job_id="job", agent_instance_id="agent", client=mock.Mock())
    response = {"s3PreSignedUrl": PRESIGNED_URL, "requestHeaders": {}}
    log_output()
    with (
        mock.patch.object(registry, "create_download_skill_url", return_value=response),
        mock.patch.object(common.requests.Session, "get", return_value=mock.Mock(status_code=400, text=reply)),
        pytest.raises(Exception, match="S3 error"),
    ):
        registry.download_skill("s1", str(tmp_path))
    text = log_output.read()
    assert "Failed to download skill s1: Unexpected 400 S3 error: (reply removed)" in text
    assert "FAKETOKEN" not in text


def test_ordinary_urls_and_text_are_logged_unchanged(log_output):
    log_output()
    message = "GET https://example.com/a?page=2 failed, S3 error: no bucket, password: hunter2hunter2"
    logging.getLogger("any.agent").warning(message)
    assert message in log_output.read()


def test_handler_added_to_the_root_later_gets_the_scrubbed_record(log_output):
    log_output()
    late = mock.Mock(level=logging.DEBUG)
    logging.getLogger().addHandler(late)
    logging.getLogger("any.agent").error("GET %s", PRESIGNED_URL)
    assert "FAKESIG" not in late.handle.call_args[0][0].getMessage()


def test_debug_log_has_no_tool_input_from_strands_or_mcp(log_output):
    from strands.tools.executors import _executor

    log_output("DEBUG")
    _executor.logger.debug("tool_use=<%s> | streaming", {"input": {"code": "FAKECODE"}})
    for name in ("mcp.client.streamable_http", "mcp.client.sse"):
        logging.getLogger(name).debug("Sending client message: FAKECODE")
    assert "FAKECODE" not in log_output.read()
