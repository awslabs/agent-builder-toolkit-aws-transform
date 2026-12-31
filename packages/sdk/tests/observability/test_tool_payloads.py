# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for strip_tool_payloads against the installed ADOT MCP instrumentation."""

import json

import pytest

_wrappers = pytest.importorskip("amazon.opentelemetry.distro.instrumentation.mcp._wrappers")

from mcp import types  # noqa: E402
from mcp.shared.exceptions import McpError  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402
from opentelemetry.trace import StatusCode  # noqa: E402

from agent_builder_sdk.observability.tool_payloads import (  # noqa: E402
    ENV_KEY_STRIP_TOOL_PAYLOADS,
    TOOL_CALL_ARGUMENTS,
    TOOL_CALL_RESULT,
    strip_tool_payloads,
)

McpWrapper = _wrappers.McpWrapper
HELPERS = ("_set_mcp_attributes", "_set_tool_result", "_set_error_attrs")
SECRET = "customer-secret-123"


@pytest.fixture(autouse=True)
def restore_wrapper():
    saved = {name: McpWrapper.__dict__[name] for name in HELPERS}
    yield
    for name, helper in saved.items():
        setattr(McpWrapper, name, helper)


@pytest.fixture
def exporter():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    exporter.tracer = provider.get_tracer("test")
    return exporter


def _tool_call(tool, arguments):
    return types.ClientRequest(
        types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=tool, arguments=arguments))
    )


def _run_call(exporter, message, result=None, exc=None):
    with exporter.tracer.start_as_current_span("mcp") as span:
        McpWrapper._set_mcp_attributes(span, message, 1)
        if exc is None:
            McpWrapper._set_tool_result(span, message, result)
        else:
            McpWrapper._set_error_attrs(span, exc)
    (finished,) = exporter.get_finished_spans()
    return finished


def _result(text, is_error=False):
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=is_error)


def test_flag_off_leaves_payloads(exporter, monkeypatch):
    monkeypatch.delenv(ENV_KEY_STRIP_TOOL_PAYLOADS, raising=False)
    assert strip_tool_payloads() is False

    span = _run_call(exporter, _tool_call("search", {"query": SECRET}), _result(SECRET))

    assert SECRET in span.attributes[TOOL_CALL_ARGUMENTS]
    assert SECRET in span.attributes[TOOL_CALL_RESULT]


def test_drops_arguments_and_result(exporter, monkeypatch):
    monkeypatch.setenv(ENV_KEY_STRIP_TOOL_PAYLOADS, "True")
    assert strip_tool_payloads() is True

    span = _run_call(exporter, _tool_call("search", {"query": SECRET}), _result(SECRET))

    assert TOOL_CALL_ARGUMENTS not in span.attributes
    assert TOOL_CALL_RESULT not in span.attributes
    assert span.attributes["gen_ai.tool.name"] == "search"
    assert span.status.status_code == StatusCode.OK


def test_keeps_listed_argument_fields_only(exporter, monkeypatch):
    monkeypatch.setenv(ENV_KEY_STRIP_TOOL_PAYLOADS, "true")
    strip_tool_payloads(kept_arguments={"update_status": ["status"], "search": ["missing"]})

    span = _run_call(exporter, _tool_call("update_status", {"status": "FAILED", "note": SECRET}), _result("ok"))
    assert json.loads(span.attributes[TOOL_CALL_ARGUMENTS]) == {"status": "FAILED"}

    exporter.clear()
    span = _run_call(exporter, _tool_call("search", {"query": SECRET}), _result("ok"))
    assert TOOL_CALL_ARGUMENTS not in span.attributes


def test_tool_error_keeps_status_without_result(exporter, monkeypatch):
    monkeypatch.setenv(ENV_KEY_STRIP_TOOL_PAYLOADS, "true")
    strip_tool_payloads()

    span = _run_call(exporter, _tool_call("search", {"query": SECRET}), _result(SECRET, is_error=True))

    assert TOOL_CALL_RESULT not in span.attributes
    assert span.attributes["error.type"] == "tool_error"
    assert span.status.status_code == StatusCode.ERROR


def test_exception_keeps_type_without_message(exporter, monkeypatch):
    monkeypatch.setenv(ENV_KEY_STRIP_TOOL_PAYLOADS, "true")
    strip_tool_payloads()
    exc = McpError(types.ErrorData(code=-32602, message=f"bad query {SECRET}"))

    span = _run_call(exporter, _tool_call("search", {"query": SECRET}), exc=exc)

    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["error.type"] == "McpError"
    assert span.attributes["rpc.response.status_code"] == "-32602"
    (event,) = span.events
    assert event.attributes["exception.type"] == "mcp.shared.exceptions.McpError"
    exported = json.dumps(
        {"attributes": dict(span.attributes), "status": span.status.description, "events": [dict(event.attributes)]}
    )
    assert SECRET not in exported


def test_second_call_does_not_wrap_twice(monkeypatch):
    monkeypatch.setenv(ENV_KEY_STRIP_TOOL_PAYLOADS, "true")
    strip_tool_payloads()
    patched = McpWrapper.__dict__["_set_mcp_attributes"]

    assert strip_tool_payloads() is True
    assert McpWrapper.__dict__["_set_mcp_attributes"] is patched


def test_changed_helper_signature_raises(monkeypatch):
    monkeypatch.setenv(ENV_KEY_STRIP_TOOL_PAYLOADS, "true")
    monkeypatch.setattr(McpWrapper, "_set_tool_result", staticmethod(lambda result, span: None))

    with pytest.raises(TypeError, match="_set_tool_result"):
        strip_tool_payloads()
