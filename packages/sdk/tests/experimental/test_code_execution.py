# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for experimental code execution support."""

import os
import warnings
from unittest import mock

import botocore.session
import pytest
from botocore.credentials import Credentials, RefreshableCredentials

# Import once at module level and filter warnings
warnings.filterwarnings(
    "ignore", category=FutureWarning, module="agent_builder_sdk.experimental"
)

from agent_builder_sdk.experimental.code_execution import code_execution_tool, python_repl  # noqa: E402


@pytest.fixture(autouse=True)
def aws_lookup(monkeypatch):
    """No lookup of the real credentials of this machine."""
    lookup = mock.Mock(return_value=None)
    monkeypatch.setattr(botocore.session.Session, "get_credentials", lookup)
    monkeypatch.setattr(botocore.session.Session, "get_scoped_config", lambda self: {})
    monkeypatch.setattr(code_execution_tool, "_refreshable_credentials", None)
    monkeypatch.setattr(code_execution_tool, "_no_lookup_before", 0.0)
    return lookup


class TestPythonReplTool:
    """Tests for the python_repl tool."""

    def test_simple_print(self):
        """Test simple print statement execution."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code="print('hello world')")
        assert "hello world" in result

    def test_math_calculation(self):
        """Test mathematical calculation."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code="print(2 + 2)")
        assert "4" in result

    def test_multiline_code(self):
        """Test multiline code execution."""
        code = """
x = 10
y = 20
print(x + y)
"""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code=code)
        assert "30" in result

    def test_import_and_use_stdlib(self):
        """Test importing and using standard library."""
        code = """
import math
print(math.sqrt(16))
"""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code=code)
        assert "4.0" in result

    def test_syntax_error(self):
        """Test handling of syntax errors."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code="print('unclosed")
        assert "SyntaxError" in result

    def test_runtime_error(self):
        """Test handling of runtime errors."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code="print(undefined_variable)")
        assert "Error" in result

    def test_empty_code(self):
        """Test handling of empty code."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code="")
        assert "No code provided" in result

    def test_no_output(self):
        """Test code that produces no output."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code="x = 42")
        assert "(no output)" in result

    def test_data_analysis_example(self):
        """Test a realistic data analysis example."""
        code = """
data = [150, 230, 180, 310, 275, 195, 420]
mean = sum(data) / len(data)
print(f"Mean: {mean:.2f}")
print(f"Max: {max(data)}")
print(f"Min: {min(data)}")
"""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(code=code)
        assert "Mean: 251.43" in result
        assert "Max: 420" in result
        assert "Min: 150" in result


    @mock.patch.dict(os.environ, {"AWS_SECRET_ACCESS_KEY": "env-secret-value-123"})
    def test_output_has_no_credentials(self):
        """Test that printed credentials are redacted from the output."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(
                code="import os\n"
                "print(os.environ['AWS_SECRET_ACCESS_KEY'])\n"
                "print('AKIA' + 'Q' * 16)\n"
                "print('{\"password\": \"hunter2hunter2\"}')"
            )
        assert "env-secret-value-123" not in result
        assert "AKIA" not in result
        assert "hunter2hunter2" not in result
        assert result.count("<redacted>") == 3

    @staticmethod
    def _run(code):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            return python_repl(code=code)

    def test_output_has_no_job_token_or_provider_credentials(self, tmp_path, monkeypatch, aws_lookup):
        """Values that are in no environment variable are redacted when printed bare."""
        token_file = tmp_path / "token"
        token_file.write_text("ATX_AUTHZ_TOKEN=first-job-token\n")
        monkeypatch.setenv("AUTH_TOKEN_FILE", str(token_file))
        aws_lookup.return_value = Credentials("id", "provider-secret", "provider-token")
        assert self._run("print('provider-' + 'secret')\nprint('provider-' + 'token')") == "<redacted>\n<redacted>\n"
        # Refreshed while the code runs: both the old and the new value go.
        code = (
            f"open({str(token_file)!r}, 'w').write('ATX_AUTHZ_TOKEN=' + 'second-job-token')\n"
            "print('first-' + 'job-token')\nprint('second-' + 'job-token')"
        )
        assert self._run(code) == "<redacted>\n<redacted>\n"

    def test_static_credentials_are_read_again(self, aws_lookup):
        """A rewritten credentials file is seen by the next call."""
        aws_lookup.side_effect = lambda: Credentials("id", f"provider-secret-{aws_lookup.call_count}")
        self._run("print(1)")
        n = aws_lookup.call_count
        assert self._run(f"print('provider-' + 'secret-{n + 1}')") == "<redacted>\n"

    def test_refreshable_credentials_are_looked_up_once(self, aws_lookup):
        """They get new values themselves."""
        credentials = mock.Mock(spec=RefreshableCredentials)
        frozen = credentials.get_frozen_credentials
        frozen.side_effect = lambda: Credentials("id", f"provider-secret-{frozen.call_count}")
        aws_lookup.return_value = credentials
        self._run("print(1)")
        assert self._run("print('provider-' + 'secret-3')") == "<redacted>\n"
        assert aws_lookup.call_count == 1

    @pytest.mark.parametrize("failure", [{"return_value": None}, {"side_effect": RuntimeError("no provider")}])
    def test_failed_lookup_pauses_and_is_tried_again(self, monkeypatch, aws_lookup, failure):
        """No credentials: the tool runs, does not wait for them on each call, and finds them later."""
        monkeypatch.delenv("AUTH_TOKEN_FILE", raising=False)
        aws_lookup.configure_mock(**failure)
        assert self._run("print(2 + 2)") == "4\n"
        assert self._run("print(2 + 2)") == "4\n"
        assert aws_lookup.call_count == 1
        monkeypatch.setattr(code_execution_tool, "_no_lookup_before", 0.0)
        aws_lookup.configure_mock(side_effect=None, return_value=Credentials("id", "provider-secret"))
        assert self._run("print('provider-' + 'secret')") == "<redacted>\n"

    def test_mfa_profile_is_not_looked_up(self, monkeypatch, aws_lookup):
        """It would ask for a code on the terminal."""
        monkeypatch.setattr(botocore.session.Session, "get_scoped_config", lambda self: {"mfa_serial": "arn"})
        assert self._run("print(2 + 2)") == "4\n"
        aws_lookup.assert_not_called()

    @mock.patch.dict(os.environ, {"SERVICE_API_KEY": "env-secret-value-456"})
    @pytest.mark.parametrize("error", ["ValueError", "SyntaxError"])
    def test_error_has_no_credentials(self, error):
        """Test that credentials in an error message are redacted."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            result = python_repl(
                code=f"import os\nraise {error}(os.environ['SERVICE_API_KEY'])"
            )
        assert "Error:" in result
        assert "env-secret-value-456" not in result
        assert "<redacted>" in result

class TestAgentFactoryCodeExecution:
    """Tests for code execution integration in agent factory."""

    @mock.patch.dict(os.environ, {"AWS_REGION": "us-west-2"}, clear=True)
    def test_enable_code_execution_adds_tool(self):
        """Test that enable_code_execution=True adds python_repl tool."""
        from agent_builder_sdk.agent_factory import (
            create_default_async_orchestrator_with_subagent,
        )

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            agent = create_default_async_orchestrator_with_subagent(
                system_prompt="Test prompt",
                enable_code_execution=True,
            )

        # Check that python_repl tool was added
        tool_names = [t.tool_name for t in agent.tool_registry.registry.values()]
        assert "python_repl" in tool_names

    @mock.patch.dict(os.environ, {"AWS_REGION": "us-west-2"}, clear=True)
    def test_code_execution_disabled_by_default(self):
        """Test that code execution is not added by default."""
        from agent_builder_sdk.agent_factory import (
            create_default_async_orchestrator_with_subagent,
        )

        agent = create_default_async_orchestrator_with_subagent(
            system_prompt="Test prompt",
        )

        # Check that python_repl tool was NOT added
        tool_names = [t.tool_name for t in agent.tool_registry.registry.values()]
        assert "python_repl" not in tool_names

    @mock.patch.dict(os.environ, {"AWS_REGION": "us-west-2"}, clear=True)
    def test_skills_and_code_execution_together(self):
        """Test enabling both skills and code execution."""
        from agent_builder_sdk.agent_factory import (
            create_default_async_orchestrator_with_subagent,
        )

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            agent = create_default_async_orchestrator_with_subagent(
                system_prompt="Test prompt",
                enable_skills=True,
                enable_code_execution=True,
            )

        tool_names = [t.tool_name for t in agent.tool_registry.registry.values()]
        assert "skills" in tool_names
        assert "python_repl" in tool_names
