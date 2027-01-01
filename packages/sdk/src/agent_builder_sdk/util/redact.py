# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Remove credentials from ``python_repl`` output and from logs. Results of other tools are not redacted:
a tool that can return a credential calls ``scrub`` itself.

- ``scrub``: AWS access key ids, bearer tokens, PEM private keys, secret-named values (JSON, env file, INI and YAML forms)
  and any exact secret values the caller passes. The name stays, and JSON stays valid JSON.
- ``scrub_transfer_error``: the signature and token of presigned URLs and raw S3 error replies.
  Other text is kept, so it is safe on every log record.
- ``log_id``: a short hash that stands for a user ID in the SDK's logs.
- ``redact_botocore_credential_logs``: log filters that blank signing headers, request tokens and
  credential response bodies in botocore's DEBUG logs.
"""

import hashlib
import json
import logging
import os
import re
import traceback
from typing import Any, Iterable, List, Optional, Set

REDACTED = "<redacted>"

# Shorter values are too likely to be ordinary words.
_MIN_SECRET_LEN = 8

# A key whose name says it holds a secret: client_secret, API_KEY, AWS_SECRET_ACCESS_KEY,
# SecretKey, SessionToken, db_password. ponytail: name-based, so a secret under another name gets through
# unless the caller passes its value to scrub().
_SECRET_NAME = (
    r"[a-z0-9_-]*?(?:client[_-]?secret|api[_-]?secret|api[_-]?key|private[_-]?key"
    r"|secret[_-]?(?:access[_-]?)?key|(?:session|access|refresh|auth(?:orization|z)|(?<![a-z0-9])id|(?-i:Id))[_-]?token|password)"
)
# "token" counts only as the whole name, so nextToken and max_token are kept, and in text only with a
# value that has a digit or is long: not a word, a call or an attribute (token = response.next_token).
_KEY = (
    rf"(?:{_SECRET_NAME}|token(?=\\*[\"']?\s*[:=]\s*b?\\*[\"']?"
    r"(?:[^\s\"'(\[]*[0-9]|[^\s\"'(\[.]{20,}+(?![(\[.]))))"
)
# One word of an Authorization header, with the escaped slash of JSON.
_BEARER_CHAR = r"(?:[^\s\"'\\,;<>(){}\[\]]|\\/)"


def _line_start(group: str) -> str:
    """A real line start, which sets ``group``, or the start of a line inside a string: after a
    literal "\\n" (the repr of a multi-line output) or a quote (the first line of a repr or a JSON
    string)."""
    return rf"(?:(?P<{group}>^)|(?<=\\n)|(?<=[\"']))"


def _quoted(group: str, doubled: bool = False) -> str:
    """A quoted value of at least 8 characters on one line. JSON in a string and a repr put
    backslashes before the quotes: the value ends at the first quote with as many of them as the
    opening quote. Else it ends at the last quote with more (a value that ends with a backslash), or
    at the end of the text (a value that is cut off).
    ``doubled``: a doubled quote stands for one inside the value (YAML)."""
    close = rf"(?P={group})"
    pair = rf"|{close}{close}" if doubled else ""
    # A run of backslashes is read whole with the character after it, so there is one way to match.
    char = rf"(?:(?!{close})\\*+[^\\\n]{pair})"
    short = rf"(?:(?!{close})[^\\\n]{pair}){{0,{_MIN_SECRET_LEN - 1}}}{close}" + (rf"(?!{close})" if doubled else "")
    return rf"b?(?P<{group}>\\*[\"'])(?!{short}){char}*(?:{close}|\\+{close}|\\*\Z)"


# An unquoted value inside a string: one word, read whole (possessive), so no part of it stays
# visible. A quote ends it only where a closing quote can stand: before a space, a delimiter or the end.
_WORD = (
    r"(?!\\*[\"'])(?:(?!\\n)[^\s\"']|[\"'](?![\s,;:)\]}\"'\\]|$))"
    rf"{{{_MIN_SECRET_LEN},}}+"
)
# At a real line start no string has to close, so the value goes on to the next space. A short
# quoted value is kept.
_LINE_WORD = rf"(?!b?\\*[\"'][^\s\"']{{0,{_MIN_SECRET_LEN - 1}}}[\"'][,;:)\]}}]*(?!\S))\S{{{_MIN_SECRET_LEN},}}+"
# Code such as form.get('password'), os.environ["X"] or get_password() is not a value.
_NOT_CODE = r"(?![\w.]+(?:\(\)|[(\[]\\?[\"']))"
# Nor is a shell reference: $NAME, ${NAME}, $(command) or `command`.
_NOT_SHELL_REF = r"(?!(?-i:\$[({]|(?:\$(?:[A-Z_][A-Z0-9_]*|[a-z_]+)|`[^`\n]*`)(?![^\s\"'\\])))"
# Nor is YAML structure or a type: {secret}, Optional[str]. A bracket after a quote or a backslash is
# not part of it: it can close the JSON that holds the text.
_NOT_STRUCTURE = r"(?![^\s{}\[\]\"'\\]*[{}\[\]])"
_LINE_END = r"(?=[ \t\r]*(?:$|\\n|[#;\"']))"


def _value(line: str, quoted: str, kept: str, end: str = "") -> str:
    """A quoted value, or one word that is not ``kept`` and stands before ``end``. ``line`` is the
    group that a real line start sets."""
    return rf"(?:{quoted}(?({line})\S*)|{kept}(?({line}){_LINE_WORD}|{_WORD}){end})"


_NUMBER = r"-?[0-9][0-9.eE+-]*+"
# JSON values with no quotes of their own: a number of at least 8 characters, or a list of plain values
# that holds one, or a string of at least 8 characters with no space that has a digit or is long. A
# list of words is kept: {"password": ["too_short", "required"]}.
_LONG_NUMBER = rf"(?=[0-9.eE+-]{{{_MIN_SECRET_LEN}}}){_NUMBER}(?![\w.])"
_ITEM_CHAR = r"[^\s\"'\\\[\]]"
_ITEM = rf"(?:\\*[\"']{_ITEM_CHAR}*+\\*[\"']|{_NUMBER}|null|none|true|false)"
_LONG_ITEM = (
    rf"(?:\\*[\"'](?=[^\s\"'\\\[\]0-9]*[0-9]|{_ITEM_CHAR}{{20}})"
    rf"{_ITEM_CHAR}{{{_MIN_SECRET_LEN},}}+\\*[\"']|{_LONG_NUMBER})"
)
_LIST = rf"\[\s*(?:(?!{_LONG_ITEM}){_ITEM}\s*,\s*)*+{_LONG_ITEM}(?:\s*,\s*{_ITEM})*+\s*\]"

# The forms of a named value. The group <form>_name holds the text that stays before the value, and
# the group <form> the quote to put around <redacted>.
_FORMS = ("json", "list", "env", "ini", "repr", "yaml")
_CREDENTIAL_RE = re.compile(
    # An AWS access key id, upper case only.
    r"(?-i:\b(?:AKIA|ASIA)[0-9A-Z]{16}\b)"
    # Authorization: Bearer <token>. A word with no digit is prose ("bearer authentication"), unless it
    # is long and in mixed case.
    rf"|\bBearer[ \t]+(?={_BEARER_CHAR}*[0-9]|(?-i:(?=\S{{20}})\S[^\sA-Z]*[A-Z]))"
    rf"{_BEARER_CHAR}{{{_MIN_SECRET_LEN},}}"
    # JSON or a Python dict: "password": "value", also in a JSON string or a repr.
    rf"|(?P<json_name>(?<!\\)\\*[\"']{_KEY}\\*[\"']\s*:\s*){_quoted('json')}"
    # A number or a list becomes a string, with the closing quote of its key. Not for "token": 1234.
    rf"|(?P<list_name>(?<!\\)\\*[\"']{_SECRET_NAME}(?P<list>\\*[\"'])\s*:\s*)(?:{_LONG_NUMBER}|{_LIST})"
    # Env file: API_KEY=value at the start of a line, so an indented keyword argument
    # (password=form.get(...)) is kept.
    rf"|(?P<env_name>{_line_start('env_line')}(?:export[ \t]+)?{_KEY}=)"
    rf"{_value('env_line', _quoted('env'), _NOT_CODE + _NOT_SHELL_REF)}"
    # INI (the AWS credentials file): aws_secret_access_key = value. An unquoted value is one word
    # that ends the line or stands before a comment.
    rf"|(?P<ini_name>{_line_start('ini_line')}[ \t]*{_KEY}[ \t]+=[ \t]+)"
    rf"{_value('ini_line', _quoted('ini'), _NOT_CODE, _LINE_END)}"
    # The repr of boto3 credentials: Credentials(access_key=..., secret_key='...', token='...').
    rf"|(?P<repr_name>(?:(?<=\()|(?<=, ))(?:secret_key|token)=){_quoted('repr')}"
    # YAML: password: value, also as a list item. An unquoted value is as in INI, so prose such as
    # "password: is required here" is kept. So is structure and typing: {secret}, Optional[str].
    rf"|(?P<yaml_name>{_line_start('yaml_line')}[ \t]*(?:-[ \t]+)?{_KEY}:[ \t]+)"
    rf"{_value('yaml_line', _quoted('yaml', doubled=True), _NOT_STRUCTURE + _NOT_CODE + _NOT_SHELL_REF, _LINE_END)}",
    re.IGNORECASE | re.MULTILINE,
)


def _redact(match: "re.Match[str]") -> str:
    """``<redacted>`` for a match, after the name and between the quotes of a named value."""
    form = next((form for form in _FORMS if match[f"{form}_name"] is not None), None)
    if form is None:
        return REDACTED
    name = match[f"{form}_name"]
    quote = match[form] or ""
    if quote or match[f"{form}_line"] is not None:
        return f"{name}{quote}{REDACTED}{quote}"
    # A word inside a string: the backslashes at its end belong to the quote or the "\\n" after it.
    word = match[0][len(name) :]
    kept = word.rstrip("\\")
    if match.string.startswith("\\n", match.end()) and kept.endswith("r"):
        before_cr = kept[:-1].rstrip("\\")
        kept = before_cr if len(before_cr) < len(kept) - 1 else kept
    return f"{name}{REDACTED}{word[len(kept) :]}"


_JSON_STRING = r'"(?:[^"\\]|\\.)*+"'
_JSON_STRING_RE = re.compile(_JSON_STRING)
_JSON_SCALAR = rf"(?:{_JSON_STRING}|{_NUMBER}|null|true|false)"
_JSON_SCALAR_RE = re.compile(_JSON_SCALAR)
_JSON_MEMBER_RE = re.compile(
    rf"(?P<key>{_JSON_STRING}\s*:\s*)(?:{_JSON_SCALAR}|\[\s*(?:{_JSON_SCALAR}\s*,\s*)*+{_JSON_SCALAR}\s*\])"
    rf"|{_JSON_STRING}"
)


def _is_json(text: str) -> bool:
    """Whether ``text`` is a JSON object, list or string."""
    if not text.lstrip().startswith(("{", "[", '"')):
        return False
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _redact_json_member(match: "re.Match[str]") -> str:
    """One member or string of a JSON text, redacted on its own: no match runs past its end, as it
    would for a value that ends with a backslash."""
    member, key = match[0], match["key"] or ""
    # At each quote, because the name can follow one in the key ("user's_password").
    for quote in re.finditer("[\"']", key):
        found = _CREDENTIAL_RE.match(member, quote.start())
        if found and len(key) in (found.end("json_name"), found.end("list_name")):
            return f'{key}"{REDACTED}"'
    return _JSON_STRING_RE.sub(_redact_json_string, member)


def _redact_json_string(match: "re.Match[str]") -> str:
    text = match[0]
    if len(text) < _MIN_SECRET_LEN + 2:
        return text
    value = json.loads(text)
    holds_json = _is_json(value)
    if holds_json:
        text = _dumps_if_changed(text, value, scrub(value))
    # Also as it is written, where an escaped line break does not end a quoted value. The closing
    # quote is left out, so that it cannot end a value inside the string.
    redacted = _CREDENTIAL_RE.sub(_redact, text[:-1]) + '"'
    value = json.loads(redacted)
    if holds_json:
        return redacted if _is_json(value) else text
    return _dumps_if_changed(redacted, value, scrub(value))


def _dumps_if_changed(text: str, old: str, new: str) -> str:
    return text if new == old else json.dumps(new)


def _replace_secrets(text: str, secrets: List[str]) -> str:
    """Replace each exact secret. In a JSON text first in each string and number, so that a number
    becomes a string, then in what is left (a secret that is JSON itself)."""
    if not any(secret in text for secret in secrets):
        return text
    if _is_json(text):
        text = _JSON_SCALAR_RE.sub(lambda match: _replace_in_scalar(match[0], secrets), text)
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return text


def _replace_in_scalar(scalar: str, secrets: List[str]) -> str:
    if scalar.startswith('"'):
        value = json.loads(scalar)
        return _dumps_if_changed(scalar, value, _replace_secrets(value, secrets))
    return f'"{REDACTED}"' if any(secret in scalar for secret in secrets) else scalar


# A private key, also with literal "\\n" line ends. With no END line, only its base64 lines go.
_PEM_LABEL = r"[A-Z ]{0,40}PRIVATE KEY-----"
_PEM_RE = re.compile(
    rf"-----BEGIN {_PEM_LABEL}(?:(?:(?!-----BEGIN)[\w+/=\s\\:,.-])*?-----END {_PEM_LABEL}"
    r"|(?:\s|\\[nr]|[A-Za-z0-9+/=]{16,}+)*)"
)


def scrub(text: str, secrets: Iterable[str] = ()) -> str:
    """Return ``text`` with each credential match and each exact ``secrets`` value of 8 or more
    characters replaced by ``<redacted>``. A named value keeps its name: ``{"password": "..."}``
    becomes ``{"password": "<redacted>"}``, and text that is valid JSON stays valid JSON. Longer
    secrets go first, so a secret that holds a shorter one is removed whole. To redact credentials in
    the result of your own tool, return ``scrub(text, env_secrets())``."""
    text = _replace_secrets(
        text, sorted((s for s in secrets if s and len(s) >= _MIN_SECRET_LEN), key=len, reverse=True)
    )
    # Before the named values: PRIVATE_KEY= takes only the first line.
    text = _PEM_RE.sub(REDACTED, text)
    if not _CREDENTIAL_RE.search(text):
        return text
    if _is_json(text):
        return _JSON_MEMBER_RE.sub(_redact_json_member, text)
    return _CREDENTIAL_RE.sub(_redact, text)


def env_secrets(environ: Optional[Any] = None) -> Set[str]:
    """Return the values of environment variables whose names say they hold a secret
    (AWS_SECRET_ACCESS_KEY, ..._API_KEY, ..._PASSWORD, any name that ends in TOKEN)."""
    environ = os.environ if environ is None else environ
    return {value for name, value in environ.items() if re.fullmatch(rf"{_SECRET_NAME}|.*token", name, re.IGNORECASE)}


def log_id(value: Optional[str]) -> str:
    """Return the form in which the SDK logs a user ID: the first 12 hex digits of its SHA-256, or
    ``-`` when there is none. To find the log lines of a user you know, search for
    ``log_id("<user id>")``.

    This keeps the ID out of the log text. It does not make the log anonymous: anyone who can guess
    an ID can compute its hash and compare."""
    if not value:
        return "-"
    # surrogatepass: a lone surrogate from JSON must not make a log call fail.
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def log_conversation_id(conversation_id: Optional[str]) -> str:
    """Return the log form of a streaming conversation ID (``<userId>#<workspaceId>#<jobId>``): the
    user ID goes through ``log_id``, workspace and job stay. Split from the right, because a user ID
    can hold a ``#``."""
    user_id, *rest = (conversation_id or "").rsplit("#", 2)
    return "#".join([log_id(user_id), *rest])


# A presigned URL is a bearer credential: its signature, tokens and key id go, and the Signature of the
# older S3 and CloudFront form. X-Amz-Date and X-Amz-Expires stay, to debug "Request has expired".
_SIGNED_PARAM_RE = re.compile(
    r"(X-Amz-(?:Signature|Credential|(?:Security|S3session)-Token)=|(?-i:[?&]Signature=))[^&\s\"'<>()\[\],\\]+", re.IGNORECASE
)
# The SDK keeps an S3 reply it cannot classify as "Unexpected <status> S3 error: <reply>". S3 can
# echo the signature details or the session token in it.
_RAW_S3_REPLY_RE = re.compile(r"(Unexpected \d{3} S3 error: ).*", re.DOTALL)


def scrub_transfer_error(text: str) -> str:
    """Return ``text`` with no signature or token of a presigned URL and no raw S3 reply. All other
    text is kept, ordinary URLs too."""
    # Almost every log record stops at this check.
    if "S3 error: " not in text and "Signature=" not in text and "x-amz-" not in text.lower():
        return text
    return _SIGNED_PARAM_RE.sub(rf"\1{REDACTED}", _RAW_S3_REPLY_RE.sub(r"\1(reply removed)", text))


def _message(record: logging.LogRecord) -> Optional[str]:
    """The formatted message, or None when its arguments do not fit: the handler then reports the
    error as usual instead of the filter raising into the caller."""
    try:
        return record.getMessage()
    except Exception:
        return None


class TransferErrorFilter(logging.Filter):
    """Log filter that applies ``scrub_transfer_error`` to the message and the exception text. A
    record with nothing to remove is not changed."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = _message(record)
        if message is None:
            return True
        scrubbed = scrub_transfer_error(message)
        if scrubbed != message:
            record.msg, record.args = scrubbed, ()
        if record.exc_info or record.exc_text:
            # exc_text is there when another handler formatted the exception first.
            parts = [record.exc_text] if record.exc_text else traceback.format_exception(*record.exc_info)
            # Part by part: a raw reply ends its own exception text, not the rest of the traceback.
            clean = [scrub_transfer_error(part) for part in parts]
            if clean != parts:
                # Drop exc_info, so that no handler can print the exception itself.
                record.exc_text, record.exc_info = "".join(clean).rstrip("\n"), None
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
