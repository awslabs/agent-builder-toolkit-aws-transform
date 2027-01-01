# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for credential redaction."""

import hashlib
import json
import logging
import random
import string
import sys
import time

import pytest

from agent_builder_sdk.util.redact import (
    REDACTED,
    TransferErrorFilter,
    env_secrets,
    log_conversation_id,
    log_id,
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
            f'{{"x-api-key": "{SECRET}"}}',
            f"{{'password': b'{SECRET}'}}",
            f'{{"Token": "{SECRET}"}}',
            f"{{'access_key': '{KEY_ID}', 'secret_key': '{SECRET}', 'token': '{SECRET}'}}",
            f"TOKEN={SECRET}",
            f"token: {SECRET}",
            f'{{"access_token": "{SECRET}", "refreshToken": "{SECRET}", "id_token": "{SECRET}"}}',
            f'{{"private_key": "-----BEGIN PRIVATE KEY-----\\n{SECRET}\\n-----END PRIVATE KEY-----\\n"}}',
            f"Authorization: Bearer {SECRET}",
            f'{{"Authorization": "Bearer {SECRET}=="}}',
            "authorization: bearer " + SECRET,
            f'API_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\n{SECRET}\n-----END PRIVATE KEY-----"\nX=1',
            f"private_key: |\n  -----BEGIN RSA PRIVATE KEY-----\n  {SECRET}\n  -----END RSA PRIVATE KEY-----",
            f"-----BEGIN PRIVATE KEY-----\n{SECRET}\n",
            f'{{"openIdToken": "{SECRET}"}}',
        ],
    )
    def test_redacts_credential(self, text):
        result = scrub(text)
        assert SECRET not in result
        assert KEY_ID not in result and TEMP_KEY_ID not in result
        assert REDACTED in result

    @pytest.mark.parametrize("value", ["Sup3r$ecretPass", "Sup3rSecr$etPass", "Sup3rSecr(etPass", "Sup3rSecr#etPass"])
    @pytest.mark.parametrize(
        "form",
        [
            "PASSWORD={}",
            "password = {}",
            "  password = {}",
            'password = "{}"',
            "  password = '{}'",
            "password = {} ; comment",
            "password = {}\r",
            "password: {}",
            "  - password: {}",
            "- password: '{}'",
            "password: {} # comment",
        ],
    )
    def test_removes_the_whole_value(self, form, value):
        assert scrub(f"a\n{form.format(value)}\nb") == f"a\n{form.format(REDACTED)}\nb"

    @pytest.mark.parametrize("name, value", [("PASSWORD=", "Sup3rSecr\"etPass"), ("password = ", "Sup3rSecr'etPass")])
    def test_quote_inside_an_unquoted_value_does_not_end_it(self, name, value):
        assert scrub(name + value) == name + REDACTED

    @pytest.mark.parametrize("as_repr", [False, True])
    @pytest.mark.parametrize("depth", [1, 2, 3, 4])
    @pytest.mark.parametrize("value", ["Zq9x7Kp4m3Tw", "Zq9x\"7Kp4'm3Tw", "Zq9x\\7Kp4\\m3Tw", "Zq9x7Kp4m3Tw\\"])
    def test_nested_json(self, value, depth, as_repr):
        text = json.dumps({"password": value})
        for _ in range(depth - 1):
            text = json.dumps({"a": text})
        result = scrub(repr(text) if as_repr else text)
        assert REDACTED in result
        assert not [part for part in ("Zq9x", "7Kp4", "m3Tw") if part in result]

    @pytest.mark.parametrize("form", ["password: {}", "a: 1\n  - password: {}\n", "PASSWORD={}\n", "password = {}"])
    @pytest.mark.parametrize("depth", [1, 2, 3])
    def test_value_on_the_last_line_of_a_text_in_json(self, form, depth):
        text = form.format(SECRET)
        for _ in range(depth):
            text = json.dumps({"config": text})
        assert SECRET not in scrub(text) and SECRET not in scrub(repr(text))

    @pytest.mark.parametrize("form", ["PASSWORD={}", "  password = {}", "- password: {}"])
    def test_no_half_of_a_random_value_is_left(self, form):
        rng = random.Random(140)
        alphabet = string.ascii_letters + string.digits + string.punctuation
        for _ in range(20_000):
            text = form.format("".join(rng.choices(alphabet, k=20)))
            # Whole or not at all: a value that looks like code or a reference is kept.
            assert scrub(text) in [text, *(form.format(f"{quote}{REDACTED}{quote}") for quote in ("", "'", '"', "\\'", '\\"'))]

    @pytest.mark.parametrize("form", ["PASSWORD={}", "password = {}", "password: {}"])
    @pytest.mark.parametrize("mark", list(",;:)\"'"))
    def test_quote_before_a_delimiter_does_not_end_a_value_at_a_line_start(self, form, mark):
        assert scrub(form.format(f"Zq9x7Kp4'{mark}m3Tw8Rv6")) == form.format(REDACTED)

    @pytest.mark.parametrize("text", ["password: 'Zq9x7Kp4''m3Tw 8Rv6'", "password: 'Zq''9x7Kp4 m3Tw'"])
    def test_yaml_doubled_quote_does_not_end_the_value(self, text):
        assert scrub(text) == f"password: '{REDACTED}'"
        assert scrub(json.dumps(text)) == f'"password: \'{REDACTED}\'"'

    def test_value_in_a_repr_ends_at_the_closing_quote(self):
        assert scrub(f"['API_KEY={SECRET}', 'x=1']") == f"['API_KEY={REDACTED}', 'x=1']"

    def test_keeps_surrounding_text(self):
        text = f'{{"user": "alice", "password": "{SECRET}", "region": "us-west-2"}}'
        assert scrub(text) == f'{{"user": "alice", "password": "{REDACTED}", "region": "us-west-2"}}'

    def test_lines_around_env_value_are_kept(self):
        assert scrub(f"a\nAPI_KEY={SECRET}\nb") == f"a\nAPI_KEY={REDACTED}\nb"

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
            "password=form.get('password')",
            "PASSWORD=${DB_PASSWORD}",
            "PASSWORD=$(get-the-secret)",
            "PASSWORD=`get-the-secret`",
            "password: ${DB_PASSWORD}",
            "    api_key: Optional[str]",
            '{"nextToken": "abcdefgh12345", "token_type": "Bearer", "max_token": 4096}',
            "NEXT_TOKEN=abcdefgh12345",
            "Use bearer authentication for this API.",
            'headers = {"Authorization": f"Bearer {access_token}"}',
            "token_type: Bearer\n2026-12-30 10:00:01 INFO done",
            "bearer authentication/authorization is required",
            "token = response.next_token",
            "token = conversation_source_type.set(value)",
            '{"token": "international", "logprob": -0.12}',
            "invalid_token: expired_signature",
            '{"valid_token": "yes-it-is-valid"}',
        ],
    )
    def test_keeps_ordinary_text(self, text):
        assert scrub(text) == text

    @pytest.mark.parametrize(
        "token", ["abcdefgh12345678", "12345678|fakesecret", "abcdefgh1=fakerest99", "abcdefghij12%2Bfake%3D", "abcdefgh12\\/fake"]
    )
    def test_bearer_token_goes_whole(self, token):
        assert scrub(f'"Authorization": "Bearer {token}"') == f'"Authorization": "{REDACTED}"'

    def test_text_after_a_private_key_is_kept(self):
        key = f"-----BEGIN PRIVATE KEY-----\n{SECRET}\n"
        assert scrub(f"{key}-----END PRIVATE KEY-----\ndone") == f"{REDACTED}\ndone"
        assert scrub(f"{key}cut here") == f"{REDACTED}cut here"

    @pytest.mark.parametrize(
        "value, expected",
        [
            ({"password": SECRET, "user": "alice"}, {"password": REDACTED, "user": "alice"}),
            ({"db": [{"auth": {"api_key": SECRET}}, 1]}, {"db": [{"auth": {"api_key": REDACTED}}, 1]}),
            ({"password": 1234567890, "port": 1234567890}, {"password": REDACTED, "port": 1234567890}),
            ({"password": -12345.678, "max_token": 4096}, {"password": REDACTED, "max_token": 4096}),
            ({"api_key": ["a", SECRET, 1], "tags": ["a", "b"]}, {"api_key": REDACTED, "tags": ["a", "b"]}),
            ({"password": [1, None, 1234567890]}, {"password": REDACTED}),
            ({"password": ["too_short", "required"], "token": 15339024}, {"password": ["too_short", "required"], "token": 15339024}),
            ({"user's_password": SECRET, "b": "it's"}, {"user's_password": REDACTED, "b": "it's"}),
            ({"password": f'{SECRET}"tail"', "a": '"'}, {"password": REDACTED, "a": '"'}),
            ({"password": SECRET + "\\", "user": "alice"}, {"password": REDACTED, "user": "alice"}),
            ({"a": f"password: '{SECRET}", "b": "it's"}, {"a": f"password: '{REDACTED}'", "b": "it's"}),
            ({"log": f"PASSWORD={SECRET}\\", "b": 1}, {"log": f"PASSWORD={REDACTED}", "b": 1}),
            ({"log": f"PASSWORD={SECRET}\r\nX=1"}, {"log": f"PASSWORD={REDACTED}\r\nX=1"}),
            ({"log": f'password: "{SECRET}\nline two"'}, {"log": f'password: "{REDACTED}"'}),
            (["é", {"note": f"é password: {SECRET}\npassword: {SECRET}"}], ["é", {"note": f"é password: {SECRET}\npassword: {REDACTED}"}]),
            ({"password": "short", "token": None, "secret_key": {}}, {"password": "short", "token": None, "secret_key": {}}),
        ],
    )
    def test_json_keeps_its_names_and_stays_json(self, value, expected):
        text = json.dumps(value)
        assert json.loads(scrub(text)) == expected
        # JSON in a string in JSON.
        for _ in range(2):
            text, expected = json.dumps({"a": text}), {"a": json.dumps(expected)}
        inner = json.loads(json.loads(scrub(text))["a"])["a"]
        assert json.loads(inner) == json.loads(json.loads(expected["a"])["a"])

    @pytest.mark.parametrize(
        "part, expected",
        [
            ('password": 1234567890, "a": 1}', f'password": "{REDACTED}", "a": 1}}'),
            ("password': 1234567890}", f"password': '{REDACTED}'}}"),
            (f'api_key": ["{SECRET}"]}}', f'api_key": "{REDACTED}"}}'),
        ],
    )
    def test_json_string_that_starts_inside_a_key(self, part, expected):
        assert json.loads(scrub(json.dumps({"delta": part}))) == {"delta": expected}

    @pytest.mark.parametrize("end", ["", "\\", "\\\""])
    def test_value_that_is_cut_off(self, end):
        text = f'{{"user": "demo", "password": "{SECRET}{end}'
        assert scrub(text) == f'{{"user": "demo", "password": "{REDACTED}"'
        assert json.loads(scrub(json.dumps({"delta": text, "b": '"'}))) == {"delta": scrub(text), "b": '"'}

    def test_exact_secrets_in_json(self):
        secrets = ["12345678", 'pass"word1']
        text = json.dumps({"n": 12345678, "s": 'x pass"word1', "in": json.dumps({"n": 123456789}), "ok": 1})
        result = json.loads(scrub(text, secrets))
        assert json.loads(result.pop("in")) == {"n": REDACTED}
        assert result == {"n": REDACTED, "s": f"x {REDACTED}", "ok": 1}
        assert json.loads(scrub('{"n": 12345678}', secrets)) == {"n": REDACTED}

    def test_exact_secret_that_is_json_goes_whole(self):
        secret = '{"user": "demo", "pin": 1}'
        assert scrub(secret, [secret]) == REDACTED
        assert scrub(f'{{"config": {secret}}}', [secret]) == f'{{"config": {REDACTED}}}'

    def test_json_layout_is_kept(self):
        text = f'{{\n  "user" : "\\u00e9",\n  "password" : "{SECRET}",\n  "n": 1.50\n}}\n'
        assert scrub(text) == text.replace(SECRET, REDACTED)

    @pytest.mark.parametrize("value", [f'"{SECRET}"', "1234567890", f'["{SECRET}", "b"]'])
    @pytest.mark.parametrize("depth", [0, 1, 2])
    def test_json_inside_other_text_stays_json(self, value, depth):
        text, expected = f'{{"password": {value}, "log": "PASSWORD={SECRET}"}}', {"password": REDACTED, "log": f"PASSWORD={REDACTED}"}
        for _ in range(depth):
            text = json.dumps({"a": text})
        result = scrub(f"Result: {text}")
        for _ in range(depth):
            result = json.loads(result.removeprefix("Result: "))["a"]
        assert json.loads(result.removeprefix("Result: ")) == expected

    @pytest.mark.parametrize("form", ["a: 1\r\npassword: {}\r\nb: 2\r\n", "[x]\r\npassword = {}\r\ny = 2\r\n", "A=1\r\nPASSWORD={}\r\n"])
    def test_crlf_lines(self, form):
        text, expected = form.format(SECRET), form.format(REDACTED)
        for _ in range(3):
            assert scrub(text) == expected
            assert scrub(f"Result: {text}") == f"Result: {expected}"
            text, expected = json.dumps([text]), json.dumps([expected])

    def test_second_pass_changes_nothing(self):
        text = scrub(json.dumps({"password": SECRET, "log": f"API_KEY={SECRET}\npassword: '{SECRET}'", "token": 1234567890}))
        assert scrub(text) == text

    def test_json_too_deep_to_parse_is_still_redacted(self):
        text = "[" * 200_000 + f'{{"password": "{SECRET}"}}' + "]" * 200_000
        assert scrub(text) == text.replace(SECRET, REDACTED)

    @pytest.mark.parametrize("unit", ["'", "'password': 'x", '"password": "', "password: 'x\n", '"', "\\"])
    def test_long_json_is_fast(self, unit):
        long = unit * (100_000 // len(unit))
        start = time.process_time()
        scrub(json.dumps({long: 1, "password": SECRET, "text": long}))
        assert time.process_time() - start < 3

    def test_exact_secrets_longest_first(self):
        inner = "abcdefgh"
        outer = f"xx{inner}yy"
        assert scrub(f"{outer} {inner}", [inner, outer]) == f"{REDACTED} {REDACTED}"

    def test_short_and_empty_exact_secrets_are_ignored(self):
        assert scrub("a short pw", ["pw", "", "short"]) == "a short pw"

    @pytest.mark.parametrize("unit", ["a\\", "\\", "\\\\\"", '"', "''", "'password: '"])
    def test_long_unclosed_value_is_fast(self, unit):
        text = '"password": \\"' + unit * 50_000
        start = time.process_time()
        scrub(text)
        assert time.process_time() - start < 1

    @pytest.mark.parametrize("unit", ["-----BEGIN PRIVATE KEY-----\n", "Bearer ", "bearer/", "token=", '"token": ', '"password": [', '"password": ["a",', '"password": 1'])
    def test_long_repeated_start_is_fast(self, unit):
        start = time.process_time()
        scrub(unit * 10_000)
        scrub("Bearer " + unit.strip() * 10_000)
        assert time.process_time() - start < 1


class TestEnvSecrets:
    def test_picks_secret_named_variables(self):
        environ = {
            "AWS_SECRET_ACCESS_KEY": SECRET,
            "AWS_SESSION_TOKEN": "token-value",
            "SERVICE_API_KEY": "api-key-value",
            "AUTHORIZATION_TOKEN": "bearer-value",
            "TOKEN": "plain-token-value",
            "GITHUB_TOKEN": "github-value",
            "SLACK_BOT_TOKEN": "slack-value",
            "hf_token": "hf-value",
            "AUTH_TOKEN_FILE": "/tmp/token",
            "TOKENIZERS_PARALLELISM": "false",
            "AWS_REGION": "us-east-1",
            "HOME": "/home/user",
        }
        assert env_secrets(environ) == {
            SECRET,
            "token-value",
            "api-key-value",
            "bearer-value",
            "plain-token-value",
            "github-value",
            "slack-value",
            "hf-value",
        }


class TestLogId:
    def test_is_the_start_of_the_sha256(self):
        assert log_id("user-1") == hashlib.sha256(b"user-1").hexdigest()[:12]
        assert log_id("user-1") != log_id("user-2")

    def test_conversation_id_keeps_workspace_and_job(self):
        for user in ("user-1", "a_example.com#EXT#@b.example"):
            assert "#" not in log_id(user)
            assert log_conversation_id(f"{user}#ws-1#job-1") == f"{log_id(user)}#ws-1#job-1"

    def test_no_user(self):
        assert log_id(None) == log_id("") == log_conversation_id(None) == "-"
        assert log_conversation_id("#ws-1#job-1") == "-#ws-1#job-1"

    def test_lone_surrogate_does_not_raise(self):
        assert len(log_id("user-\udcff")) == 12


class TestScrubTransferError:
    @pytest.mark.parametrize(
        "text, expected",
        [
            (
                "GET https://b.s3.amazonaws.com/k?a=1&X-Amz-Signature=abc&X-Amz-Security-Token=t%2Fk, retrying",
                f"GET https://b.s3.amazonaws.com/k?a=1&X-Amz-Signature={REDACTED}"
                f"&X-Amz-Security-Token={REDACTED}, retrying",
            ),
            ("(/k?x-amz-credential=abc/123) failed", f"(/k?x-amz-credential={REDACTED}) failed"),
            (
                "https://b.s3.amazonaws.com/k?AWSAccessKeyId=id&Signature=a%2Bb&Expires=1",
                f"https://b.s3.amazonaws.com/k?AWSAccessKeyId=id&Signature={REDACTED}&Expires=1",
            ),
            (
                "/k?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=20261230T000000Z&X-Amz-Expires=900"
                "&X-Amz-SignedHeaders=host&X-Amz-S3session-Token=abc",
                "/k?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=20261230T000000Z&X-Amz-Expires=900"
                f"&X-Amz-SignedHeaders=host&X-Amz-S3session-Token={REDACTED}",
            ),
            ("Unexpected 400 S3 error: <Error>\n<Token>tok</Token></Error>", "Unexpected 400 S3 error: (reply removed)"),
        ],
    )
    def test_removes_only_the_secret_and_only_once(self, text, expected):
        assert scrub_transfer_error(text) == expected
        assert scrub_transfer_error(expected) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "GET https://example.com/a?page=2&sort=x",
            "S3 error: no such bucket",
            "X-Amz-Date header is missing",
            "Signature=(a: int) of f",
            "password: hunter2hunter2",
        ],
    )
    def test_keeps_ordinary_text(self, text):
        assert scrub_transfer_error(text) == text

    def test_repeated_name_is_fast(self):
        start = time.process_time()
        scrub_transfer_error("X-Amz-A" * 30_000)
        assert time.process_time() - start < 1


def _record(msg, args=(), exc_info=None):
    return logging.LogRecord("t", logging.ERROR, __file__, 1, msg, args, exc_info)


class TestTransferErrorFilter:
    def test_scrubs_message_and_traceback(self):
        try:
            try:
                raise ValueError("GET https://host/key?X-Amz-Signature=sig1")
            except ValueError as cause:
                raise RuntimeError("Unexpected 403 S3 error: <Error>raw</Error>") from cause
        except RuntimeError:
            record = _record("Error at %s", ("https://host/x?X-Amz-Signature=sig2",), sys.exc_info())
        assert TransferErrorFilter().filter(record)
        text = logging.Formatter().format(record)
        assert "sig1" not in text and "sig2" not in text
        assert f"Error at https://host/x?X-Amz-Signature={REDACTED}" in text
        assert f"ValueError: GET https://host/key?X-Amz-Signature={REDACTED}" in text
        assert "RuntimeError: Unexpected 403 S3 error: (reply removed)" in text
        assert "test_redact.py" in text  # frame lines are kept
        assert "The above exception was the direct cause" in text
        assert record.exc_info is None  # no later handler can print the exception

    def test_scrubs_traceback_text_that_another_handler_cached(self):
        try:
            raise ValueError("X-Amz-Signature=sig1")
        except ValueError:
            record = _record("failed", (), sys.exc_info())
        logging.Formatter().format(record)
        assert TransferErrorFilter().filter(record)
        assert "sig1" not in logging.Formatter().format(record)

    def test_keeps_exc_info_when_nothing_is_removed(self):
        try:
            raise ZeroDivisionError("x")
        except ZeroDivisionError:
            exc_info = sys.exc_info()
        record = _record("failed", (), exc_info)
        assert TransferErrorFilter().filter(record)
        assert record.exc_info is exc_info and record.exc_text is None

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
        assert scrub(text) == f"aws_access_key_id = {REDACTED}\naws_session_token = {REDACTED}"

    def test_other_body_is_kept(self):
        record = _record("Response body:\n%r", (b"<Ok/>",))
        assert self._filter("botocore.parsers", record)
        assert record.args == (b"<Ok/>",)
