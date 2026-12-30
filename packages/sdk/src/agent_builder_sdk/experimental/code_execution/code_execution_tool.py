# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Local Python code execution tool.

This tool allows agents to execute Python code locally.
WARNING: Code executes in the same process without sandboxing.
For production use cases requiring isolation, use AgentCore Code Interpreter.
"""

import io
import logging
import os
import time
import traceback
from contextlib import redirect_stderr, redirect_stdout
from typing import Optional, Set

import botocore.session
from botocore.credentials import RefreshableCredentials
from strands.tools import tool

from agent_builder_sdk.env_var import ENV_KEY_AUTH_TOKEN_FILE, _read_auth_token_from_file
from agent_builder_sdk.util.decorators import experimental
from agent_builder_sdk.util.redact import env_secrets, scrub

logger = logging.getLogger(__name__)


# After a lookup that finds no AWS credentials, the next one waits this long: it can block for seconds
# on a metadata endpoint that does not answer.
_LOOKUP_PAUSE_SECONDS = 60
_refreshable_credentials: Optional[RefreshableCredentials] = None
_no_lookup_before = 0.0


def _aws_secrets() -> Set[str]:
    """The secret key and session token that boto3 finds by default, from any provider."""
    global _refreshable_credentials, _no_lookup_before
    if time.monotonic() < _no_lookup_before:
        return set()
    try:
        credentials = _refreshable_credentials
        if credentials is None:
            session = botocore.session.get_session()
            # A profile with MFA would ask for a code on the terminal.
            if not session.get_scoped_config().get("mfa_serial"):
                credentials = session.get_credentials()
        if credentials is not None:
            frozen = credentials.get_frozen_credentials()
            # Others are read again each time: a rewritten credentials file changes them.
            if isinstance(credentials, RefreshableCredentials):
                _refreshable_credentials = credentials
            return {value for value in (frozen.secret_key, frozen.token) if value}
    except Exception as e:
        logger.debug("No AWS credentials to redact: %s", type(e).__name__)
    _no_lookup_before = time.monotonic() + _LOOKUP_PAUSE_SECONDS
    return set()


def _process_secrets() -> Set[str]:
    """The secret values this process holds, best effort: secret-named environment variables, the
    current job token (it is refreshed in a file) and the AWS credentials."""
    secrets = env_secrets() | _aws_secrets()
    token_file = os.getenv(ENV_KEY_AUTH_TOKEN_FILE)
    if token_file:
        try:
            # Not retrieve_auth_token(): it sleeps between its reads.
            secrets.add(_read_auth_token_from_file(token_file) or "")
        except Exception as e:
            logger.debug("No job token to redact: %s", type(e).__name__)
    return secrets


@tool
@experimental("Code executes locally without sandboxing. Use with caution.")
def python_repl(
    code: str,
    timeout_seconds: Optional[int] = 30,
) -> str:
    """
    Execute Python code and return the output.

    This tool executes Python code locally and captures stdout/stderr.
    Use this for calculations, data analysis, or any task requiring code execution.

    WARNING: Code executes locally without sandboxing. Only use with trusted input.

    Args:
        code: Python code to execute. Can be multiple lines.
        timeout_seconds: Maximum execution time in seconds. Default 30.

    Returns:
        The captured stdout/stderr output, or error message if execution fails, with
        credentials (access key ids, bearer tokens, private keys, secret-named values, secret
        environment values, the job token, the process's AWS credentials) redacted, best effort.
        Only this tool's output is redacted, not the results of other tools.

    Example:
        python_repl(code="print(2 + 2)")  # Returns: "4"
        python_repl(code="import math; print(math.sqrt(16))")  # Returns: "4.0"
    """
    if not code or not code.strip():
        return "Error: No code provided"

    # The code runs in this process, so it can print the process's own credentials.
    secrets = _process_secrets()

    def clean(text: str) -> str:
        # Read again after the run: a token can be refreshed while the code runs.
        return scrub(text, secrets | _process_secrets())

    logger.debug("=" * 50)
    logger.debug("PYTHON_REPL - CODE:")
    logger.debug("-" * 50)
    for line in scrub(code, secrets).split("\n"):
        logger.debug("  %s", line)
    logger.debug("-" * 50)

    # Capture stdout and stderr
    stdout_capture = io.StringIO()
    stderr_capture = io.StringIO()

    # Create a namespace for execution
    exec_globals = {
        "__builtins__": __builtins__,
        "__name__": "__main__",
    }

    try:
        with redirect_stdout(stdout_capture), redirect_stderr(stderr_capture):
            # Execute the code
            exec(code, exec_globals)

        stdout_output = stdout_capture.getvalue()
        stderr_output = stderr_capture.getvalue()

        # Combine outputs
        result = ""
        if stdout_output:
            result += stdout_output
        if stderr_output:
            if result:
                result += "\n"
            result += f"stderr: {stderr_output}"

        output = clean(result) if result else "(no output)"
        logger.debug("PYTHON_REPL - RESULT:")
        logger.debug("-" * 50)
        for line in output.split("\n"):
            logger.debug("  %s", line)
        logger.debug("=" * 50)
        return output

    except SyntaxError as e:
        return clean(f"SyntaxError: {e.msg} at line {e.lineno}")
    except Exception as e:
        # Get the traceback but filter out the exec internals
        tb_lines = traceback.format_exception(type(e), e, e.__traceback__)
        # Filter to show only relevant parts
        filtered_tb = []
        for line in tb_lines:
            if "code_execution_tool.py" not in line and "exec(code" not in line:
                filtered_tb.append(line)

        error_msg = "".join(filtered_tb).strip()
        if not error_msg:
            error_msg = f"{type(e).__name__}: {e}"

        return clean(f"Error: {error_msg}")
