# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Remove credentials from text before it reaches the model or a log.

- ``scrub``: AWS access key ids, secret-named values (JSON, env file and YAML forms) and any exact
  secret values the caller passes.
- ``scrub_transfer_error``: ``scrub`` plus presigned URLs, ``X-Amz-*`` query values and raw S3
  error replies, for the text of a failed artifact transfer.
- ``redact_botocore_credential_logs``: log filters that blank signing headers, request tokens and
  credential response bodies in botocore's DEBUG logs.
"""

import logging
import os
import re
import traceback
from typing import Any, Iterable, Optional, Set

REDACTED = "<redacted>"

# Shorter values are too likely to be ordinary words.
_MIN_SECRET_LEN = 8

# A key whose name says it holds a secret: client_secret, API_KEY, AWS_SECRET_ACCESS_KEY,
# SecretKey, SessionToken, db_password. ponytail: name-based, so a secret under another name gets through
# unless the caller passes its value to scrub().
_SECRET_NAME = (
    r"[a-z0-9_]*?(?:client[_-]?secret|api[_-]?secret|api[_-]?key"
    r"|secret[_-]?(?:access[_-]?)?key|session[_-]?token|auth(?:orization|z)[_-]?token|password)"
)

# A line starts at a real newline, after a literal "\n" (the repr of a multi-line output), or
# after a quote (the first line of a repr or a JSON string).
_LINE_START = r"(?:^|(?<=\\n)|(?<=[\"']))"


def _quoted(group: str) -> str:
    """A quoted value of at least 8 characters on one line, closed by the same quote. The quote may
    be escaped (JSON inside a repr), and an escaped character inside the value is read whole, so an
    escaped quote does not end it. ponytail: a value that holds its own quote inside an already
    escaped string ends at that quote; read escape depth if such values show up."""
    return (
        rf"(?P<{group}>\\?[\"'])"
        rf"(?:(?!(?P={group}))(?:\\[^\n]|[^\\\n])){{{_MIN_SECRET_LEN},}}"
        rf"(?P={group})"
    )


_CREDENTIAL_RE = re.compile(
    # An AWS access key id, upper case only.
    r"(?-i:\b(?:AKIA|ASIA)[0-9A-Z]{16}\b)"
    # JSON or a Python dict: "password": "value".
    rf"|\\?[\"']{_SECRET_NAME}\\?[\"']\s*:\s*{_quoted('json')}"
    # Env file: API_KEY=value at the start of a line, so an indented keyword argument
    # (password=form.get(...)) is kept.
    rf"|{_LINE_START}(?:export[ \t]+)?{_SECRET_NAME}=(?:{_quoted('env')}"
    rf"|(?:(?!\\n)[^\s$`\"'(]){{{_MIN_SECRET_LEN},}})"
    # INI (the AWS credentials file): aws_secret_access_key = value, one word that ends the line.
    # Code such as form.get('password') or get_password() is kept.
    rf"|{_LINE_START}{_SECRET_NAME}[ \t]+=[ \t]+(?![\w.]+(?:\(\)|[(\[]\\?[\"']))(?:(?!\\n)[^\s#;\"']){{{_MIN_SECRET_LEN},}}"
    rf"[ \t]*(?=$|\\n|[\"'])"
    # The repr of boto3 credentials: Credentials(access_key=..., secret_key='...', token='...').
    rf"|(?:(?<=\()|(?<=, ))(?:secret_key|token)={_quoted('repr')}"
    # YAML: password: value, where an unquoted value is one word that ends the line. Prose such as
    # "password: is required here" and structure such as "password: {secret}" are kept.
    rf"|{_LINE_START}[ \t]*{_SECRET_NAME}:[ \t]+(?:{_quoted('yaml')}"
    rf"|(?:(?!\\n)[^\s$#\"'{{}}\[\]]){{{_MIN_SECRET_LEN},}}[ \t]*(?=$|\\n|#|[\"']))",
    re.IGNORECASE | re.MULTILINE,
)


def scrub(text: str, secrets: Iterable[str] = ()) -> str:
    """Return ``text`` with each credential match and each exact ``secrets`` value of 8 or more
    characters replaced by ``<redacted>``. Longer secrets go first, so a secret that holds a
    shorter one is removed whole."""
    for secret in sorted((s for s in secrets if s and len(s) >= _MIN_SECRET_LEN), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return _CREDENTIAL_RE.sub(REDACTED, text)


def env_secrets(environ: Optional[Any] = None) -> Set[str]:
    """Return the values of environment variables whose names say they hold a secret
    (AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN, ..._API_KEY, ..._PASSWORD)."""
    environ = os.environ if environ is None else environ
    return {value for name, value in environ.items() if re.fullmatch(_SECRET_NAME, name, re.IGNORECASE)}


# A presigned URL is a bearer credential, and S3 can echo the signature details or the session
# token in an error reply.
# A URL ends before a closing quote, bracket or trailing punctuation.
_URL_RE = re.compile(r"https?://[^\s\"'<>]*[^\s\"'<>.,;:)\]]")
_AMZ_PARAM_RE = re.compile(r"(X-Amz-[A-Za-z-]+)=[^&\s\"'<>]*", re.IGNORECASE)
# The SDK keeps an S3 reply it cannot classify as "... S3 error: <reply>".
_RAW_S3_REPLY_RE = re.compile(r"(S3 error: ).*", re.DOTALL)


def scrub_transfer_error(text: str) -> str:
    """Return the text of a failed artifact transfer with no URL, ``X-Amz-*`` value, raw S3 reply
    or credential left in it."""
    text = _RAW_S3_REPLY_RE.sub(r"\1(reply removed)", text)
    text = _URL_RE.sub("(url removed)", text)
    return scrub(_AMZ_PARAM_RE.sub(r"\1=(removed)", text))


def _message(record: logging.LogRecord) -> Optional[str]:
    """The formatted message, or None when its arguments do not fit: the handler then reports the
    error as usual instead of the filter raising into the caller."""
    try:
        return record.getMessage()
    except Exception:
        return None


class TransferErrorFilter(logging.Filter):
    """Log filter that applies ``scrub_transfer_error`` to the message and the exception text."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = _message(record)
        if message is None:
            return True
        scrubbed = scrub_transfer_error(message)
        if scrubbed != message:
            record.msg, record.args = scrubbed, ()
        if record.exc_info:
            # Format the traceback here so the handler cannot print the unscrubbed exception. Frame
            # lines hold file names and code, never values; the rest is exception text.
            parts = traceback.format_exception(*record.exc_info)
            record.exc_text = "".join(
                part if part.startswith("  File ") else scrub_transfer_error(part) for part in parts
            ).rstrip("\n")
            record.exc_info = None
        return True


_SIGNING_SECRETS = (
    re.compile(r"(?i)(x-amz-security-token['\"]?\s*[:=]\s*b?['\"]?)[^'\"\s]+"),
    re.compile(r"(Credential=)[^/\s,'\"]+"),
    # The request context token that botocore.endpoint logs with the request params.
    re.compile(r"(?i)((?:authorization|authz)[-_]?token\\?['\"]?\s*[:=]\s*b?\\?['\"]?)[^'\"\\\s,}]+"),
)


class _SigningSecretsFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = _message(record)
        if message is None:
            return True
        redacted = message
        for pattern in _SIGNING_SECRETS:
            redacted = pattern.sub(rf"\1{REDACTED}", redacted)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


# Field names that only a credentials response holds (STS XML, token JSON), any case.
_CREDENTIAL_BODY_MARKERS = ("secretaccesskey", "sessiontoken", "secretkey", "accesstoken")


class _CredentialBodyFilter(logging.Filter):
    """Blanks a response body that holds credentials in botocore.parsers' DEBUG log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if str(record.msg).startswith("Response body") and isinstance(record.args, tuple):
            if any(_holds_credentials(arg) for arg in record.args):
                record.args = tuple("<redacted: holds credentials>" for _ in record.args)
        return True


def _holds_credentials(body: Any) -> bool:
    text = bytes(body).decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)
    return any(marker in text.lower() for marker in _CREDENTIAL_BODY_MARKERS)


_SIGNING_FILTER = _SigningSecretsFilter()
_CREDENTIAL_BODY_FILTER = _CredentialBodyFilter()


def redact_botocore_credential_logs() -> None:
    """Add the credential filters to the botocore loggers that write them. Safe to call again."""
    for name, log_filter in (
        ("botocore.endpoint", _SIGNING_FILTER),
        ("botocore.auth", _SIGNING_FILTER),
        ("botocore.parsers", _CREDENTIAL_BODY_FILTER),
    ):
        target = logging.getLogger(name)
        if log_filter not in target.filters:
            target.addFilter(log_filter)
