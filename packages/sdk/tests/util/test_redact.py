# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for credential redaction."""

import logging
import time

import pytest

from agent_builder_sdk.util.redact import (
    REDACTED,
    TransferErrorFilter,
    env_secrets,
    redact_botocore_credential_logs,
    scrub,
    scrub_transfer_error,
)

# Built at run time so secret scanners do not flag the test file.
KEY_ID = "AKIA" + "Q" * 16
TEMP_KEY_ID = "ASIA" + "7" * 16
SECRET = "wJalr" + "XUtnFEMI" * 4


class TestScrub:
    @pytest.mark.parametrize(
        "text",
        [
            f"key={KEY_ID}",
            f"{TEMP_KEY_ID} in the middle",
            f'{{"client_secret": "{SECRET}"}}',
            f"{{'SecretAccessKey': '{SECRET}'}}",
            f'{{\\"password\\": \\"{SECRET}\\"}}',
            f'"SessionToken":"{SECRET}"',
            f"AWS_SECRET_ACCESS_KEY={SECRET}",
            f"export API_KEY={SECRET}",
            f'API_SECRET="{SECRET}"',
            f"db_password: {SECRET}",
            f"  password: '{SECRET}'",
            f"first line\\nAPI_KEY={SECRET}\\nlast line",
            f"'API_KEY={SECRET}'",
            f"[default]\naws_secret_access_key = {SECRET}\n",
            f"Credentials(access_key='{KEY_ID}', secret_key='{SECRET}', token='{SECRET}')",
            f'{{"SecretKey": "{SECRET}"}}',
            f"AUTHORIZATION_TOKEN={SECRET}",
            f"ATX_AUTHZ_TOKEN={SECRET}",
            f"password = Pa({SECRET}",
            f"password = $[{SECRET}",
        ],
    )
    def test_redacts_credential(self, text):
        result = scrub(text)
        assert SECRET not in result
        assert KEY_ID not in result and TEMP_KEY_ID not in result
        assert REDACTED in result

    def test_keeps_surrounding_text(self):
        text = f'{{"user": "alice", "password": "{SECRET}", "region": "us-west-2"}}'
        assert scrub(text) == f'{{"user": "alice", {REDACTED}, "region": "us-west-2"}}'

    def test_lines_around_env_value_are_kept(self):
        assert scrub(f"a\nAPI_KEY={SECRET}\nb") == f"a\n{REDACTED}\nb"

    def test_escaped_quote_inside_value_does_not_end_it(self):
        text = f'{{"password": "{SECRET}\\"tail{SECRET}"}}'
        assert SECRET not in scrub(text)

    @pytest.mark.parametrize(
        "text",
        [
            "password: is required for this step",
            "password: {secret}",
            'password: "short"',
            '{"password": "short"}',
            "    password=form.get('password')",
            "API_KEY=$API_KEY_FROM_ENV",
            "akia" + "q" * 16,
            "The password field was empty.",
            "    password = form.get('password')",
            "max_token=4096 token='abc'",
            "password = form.get('password')",
            'password = os.environ["DB_PASSWORD"]',
            "password = get_password()",
        ],
    )
    def test_keeps_ordinary_text(self, text):
        assert scrub(text) == text

    def test_exact_secrets_longest_first(self):
        inner = "abcdefgh"
        outer = f"xx{inner}yy"
        assert scrub(f"{outer} {inner}", [inner, outer]) == f"{REDACTED} {REDACTED}"

    def test_short_and_empty_exact_secrets_are_ignored(self):
        assert scrub("a short pw", ["pw", "", "short"]) == "a short pw"

    def test_long_unclosed_value_is_fast(self):
        text = '"password": "' + "a\\" * 50_000
        start = time.monotonic()
        scrub(text)
        assert time.monotonic() - start < 1


class TestEnvSecrets:
    def test_picks_secret_named_variables(self):
        environ = {
            "AWS_SECRET_ACCESS_KEY": SECRET,
            "AWS_SESSION_TOKEN": "token-value",
            "SERVICE_API_KEY": "api-key-value",
            "AUTHORIZATION_TOKEN": "bearer-value",
            "AWS_REGION": "us-east-1",
            "HOME": "/home/user",
        }
        assert env_secrets(environ) == {SECRET, "token-value", "api-key-value", "bearer-value"}


class TestScrubTransferError:
    def test_removes_url_amz_params_and_raw_reply(self):
        url = "https://bucket.s3.amazonaws.com/key?X-Amz-Signature=abc&X-Amz-Security-Token=tok"
        text = f"Artifact upload failed for {url}: Unexpected 400 S3 error: <Error><Token>tok</Token></Error>"
        result = scrub_transfer_error(text)
        assert result == "Artifact upload failed for (url removed): Unexpected 400 S3 error: (reply removed)"

    def test_removes_amz_param_without_url(self):
        assert scrub_transfer_error("X-Amz-Credential=abc/123 failed") == "X-Amz-Credential=(removed) failed"

    def test_scrubs_credentials(self):
        assert KEY_ID not in scrub_transfer_error(f"denied for {KEY_ID}")


def _record(msg, args=(), exc_info=None):
    return logging.LogRecord("t", logging.ERROR, __file__, 1, msg, args, exc_info)


class TestTransferErrorFilter:
    def test_scrubs_message_and_traceback(self):
        try:
            try:
                url = "https://host/key?X-Amz-Signature=" + "sig"
                raise ValueError(f"GET {url}")
            except ValueError as cause:
                raise RuntimeError("Unexpected 403 S3 error: <Error>raw</Error>") from cause
        except RuntimeError:
            import sys

            record = _record("Error downloading %s", ("https://host/x?X-Amz-Signature=s",), sys.exc_info())
        assert TransferErrorFilter().filter(record)
        text = logging.Formatter().format(record)
        # Frame lines show this test's source code, so check the message and exception lines.
        values = "\n".join(line for line in text.splitlines() if not line.startswith("  "))
        assert "X-Amz-Signature=s" not in values and "sig" not in values and "raw" not in values
        assert "ValueError: GET (url removed)" in values
        assert "RuntimeError: Unexpected 403 S3 error: (reply removed)" in values
        assert "Error downloading (url removed)" in text
        assert "test_redact.py" in text  # frame lines are kept
        assert "The above exception was the direct cause" in text

    def test_bad_format_args_do_not_raise(self):
        record = _record("upload %s failed for %s", ("x",))
        assert TransferErrorFilter().filter(record)

    def test_leaves_clean_record_alone(self):
        record = _record("Uploaded %s", ("artifact-1",))
        assert TransferErrorFilter().filter(record)
        assert record.args == ("artifact-1",)


class TestBotocoreFilters:
    @pytest.fixture(autouse=True)
    def _filters(self):
        redact_botocore_credential_logs()
        redact_botocore_credential_logs()

    def _filter(self, logger_name, record):
        logger = logging.getLogger(logger_name)
        return all(f.filter(record) for f in logger.filters)

    def test_idempotent(self):
        for name in ("botocore.endpoint", "botocore.auth", "botocore.parsers"):
            filters = logging.getLogger(name).filters
            assert len(filters) == len({id(f) for f in filters})

    def test_signing_secrets_are_blanked(self):
        record = _record(
            "Sending %s",
            (
                "{'X-Amz-Security-Token': 'tok123', 'Authorization': 'AWS4-HMAC-SHA256 "
                "Credential=" + KEY_ID + "/20260101/us-east-1/sts/aws4_request', "
                "'body': {'authorizationToken': 'bearer456'}}",
            ),
        )
        assert self._filter("botocore.endpoint", record)
        text = record.getMessage()
        for value in ("tok123", KEY_ID, "bearer456"):
            assert value not in text
        assert "/20260101/us-east-1" in text

    def test_credential_body_is_blanked(self):
        body = b"<Credentials><SecretAccessKey>s</SecretAccessKey></Credentials>"
        record = _record("Response body:\n%r", (body,))
        assert self._filter("botocore.parsers", record)
        assert record.getMessage() == "Response body:\n'<redacted: holds credentials>'"

    def test_ini_with_two_secrets_keeps_names(self):
        text = f"aws_access_key_id = {KEY_ID}\naws_session_token = {SECRET}"
        assert scrub(text) == f"aws_access_key_id = {REDACTED}\n{REDACTED}"

    def test_other_body_is_kept(self):
        record = _record("Response body:\n%r", (b"<Ok/>",))
        assert self._filter("botocore.parsers", record)
        assert record.args == (b"<Ok/>",)
