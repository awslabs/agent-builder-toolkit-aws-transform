# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Keep MCP tool arguments and results off the exported ADOT MCP spans.

The MCP instrumentation of the AWS Distro for OpenTelemetry (ADOT) writes the arguments and the
result of every tool call onto its span, and has no setting to turn that off. Tool payloads can
hold customer data, and anyone who can read the traces can read them. Set
``ATX_OTEL_STRIP_TOOL_PAYLOADS=true`` to leave them out: the SDK servers call
:func:`strip_tool_payloads` when they start.
"""

import json
import logging
import os
from typing import Any, Callable, Collection, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

ENV_KEY_STRIP_TOOL_PAYLOADS = "ATX_OTEL_STRIP_TOOL_PAYLOADS"
TOOL_CALL_ARGUMENTS = "gen_ai.tool.call.arguments"
TOOL_CALL_RESULT = "gen_ai.tool.call.result"
_PATCHED_MARK = "_strips_tool_payloads"

AttributeFilter = Callable[[Any], Optional[Any]]


class _FilteringSpan:
    """Span proxy: passes each filtered attribute through its filter and skips it on ``None``."""

    def __init__(self, span: Any, filters: Mapping[str, AttributeFilter]) -> None:
        self._span = span
        self._filters = filters

    def set_attribute(self, key: str, value: Any) -> None:
        if key in self._filters:
            value = self._filters[key](value)
            if value is None:
                return
        self._span.set_attribute(key, value)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._span, name)


class _NoErrorTextSpan(_FilteringSpan):
    """Span proxy that keeps an error's status code and exception type, but not its message: the
    message of a tool error can repeat the tool arguments."""

    def set_status(self, status: Any, description: Optional[str] = None) -> None:
        self._span.set_status(getattr(status, "status_code", status))

    def record_exception(
        self,
        exception: BaseException,
        attributes: Any = None,
        timestamp: Any = None,
        escaped: bool = False,
    ) -> None:
        # No exception.message and no exception.stacktrace: the stacktrace ends with the message.
        kind = type(exception)
        module = kind.__module__
        name = kind.__qualname__ if module in (None, "builtins") else f"{module}.{kind.__qualname__}"
        self._span.add_event(
            "exception",
            {"exception.type": name, "exception.escaped": str(escaped)},
            timestamp=timestamp,
        )


def _drop(_value: Any) -> None:
    return None


def _keep_fields(fields: Collection[str]) -> AttributeFilter:
    """Return a filter that keeps only the named top-level fields of the JSON tool arguments."""

    def _filter(value: Any) -> Optional[str]:
        try:
            arguments = json.loads(value)
        except (TypeError, ValueError):
            return None
        if not isinstance(arguments, dict):
            return None
        kept = {k: v for k, v in arguments.items() if k in fields}
        return json.dumps(kept, separators=(",", ":")) if kept else None

    return _filter


def _tool_name(message: Any) -> Any:
    params = getattr(getattr(message, "root", message), "params", None)
    return getattr(params, "name", None)


def strip_tool_payloads(kept_arguments: Optional[Mapping[str, Collection[str]]] = None) -> bool:
    """Leave MCP tool arguments, results and error text off spans when
    ``ATX_OTEL_STRIP_TOOL_PAYLOADS`` is ``true``.

    Patches the ADOT MCP instrumentation. A tool span then has no ``gen_ai.tool.call.result``
    and no ``gen_ai.tool.call.arguments``. An error span keeps its status code, ``error.type``
    and the exception type, but not the exception message.

    The SDK servers call it when they start, so an agent on one of them only sets the variable.
    Call it yourself, before the server starts and before the first MCP call, to pass
    ``kept_arguments`` or in a process with no SDK server. A second call does nothing. It covers
    its own process only: an instrumented Python MCP server that the agent starts as a subprocess
    exports its payloads until it calls this function too. ``opentelemetry-instrument`` instruments
    those servers as well, also ``agent-builder-agentic-mcp``, which does not call it: instrument
    MCP in the code of the agent instead.

    One case is not covered: an MCP server run with ``raise_exceptions=True`` (a test setting of the
    ``mcp`` package) lets a handler exception leave the span, and OpenTelemetry then records it
    again, with its message and stack trace.

    Covers the ADOT MCP spans only. Strands records the same tool input and output on its own
    spans (tool, model and event loop). To redact those, set
    ``OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_unredacted_attributes=`` before the process starts, on a
    Strands version that supports it.

    Args:
        kept_arguments: Tool name to the top-level argument names kept on that tool's span, for
            arguments that a trace dashboard needs, for example ``{"update_status": ["status"]}``.
            Every other argument is dropped. Default: drop all arguments.

    Returns:
        True when the patch is in place, False when the flag is off.

    Raises:
        ImportError, AttributeError, TypeError: the flag is on but the installed ADOT has no MCP
            helpers of the expected names and parameters. Do not start the process then: the
            payloads would be exported.
    """
    if os.environ.get(ENV_KEY_STRIP_TOOL_PAYLOADS, "").strip().lower() != "true":
        return False

    import inspect

    from amazon.opentelemetry.distro.instrumentation.mcp._wrappers import McpWrapper

    set_mcp_attributes = McpWrapper._set_mcp_attributes
    set_tool_result = McpWrapper._set_tool_result
    set_error_attrs = McpWrapper._set_error_attrs
    if getattr(set_mcp_attributes, _PATCHED_MARK, False):
        return True
    for name, helper, expected in (
        ("_set_mcp_attributes", set_mcp_attributes, ("span", "message")),
        ("_set_tool_result", set_tool_result, ("span", "message")),
        ("_set_error_attrs", set_error_attrs, ("span", "exc")),
    ):
        leading = tuple(inspect.signature(helper).parameters)[: len(expected)]
        if leading != expected:
            raise TypeError(f"ADOT McpWrapper.{name} takes {leading} first, expected {expected}")

    argument_filters: Dict[str, AttributeFilter] = {
        name: _keep_fields(frozenset(fields)) for name, fields in (kept_arguments or {}).items()
    }

    # Newer ADOT passes more arguments after (span, message), so forward the rest unchanged.
    def _set_mcp_attributes(span: Any, message: Any, *args: Any, **kwargs: Any) -> None:
        arguments_filter = argument_filters.get(_tool_name(message), _drop)
        set_mcp_attributes(_FilteringSpan(span, {TOOL_CALL_ARGUMENTS: arguments_filter}), message, *args, **kwargs)

    def _set_tool_result(span: Any, *args: Any, **kwargs: Any) -> None:
        set_tool_result(_FilteringSpan(span, {TOOL_CALL_RESULT: _drop}), *args, **kwargs)

    def _set_error_attrs(span: Any, *args: Any, **kwargs: Any) -> None:
        set_error_attrs(_NoErrorTextSpan(span, {}), *args, **kwargs)

    setattr(_set_mcp_attributes, _PATCHED_MARK, True)
    McpWrapper._set_mcp_attributes = staticmethod(_set_mcp_attributes)
    McpWrapper._set_tool_result = staticmethod(_set_tool_result)
    McpWrapper._set_error_attrs = staticmethod(_set_error_attrs)
    logger.info("MCP tool arguments and results are left off spans")
    return True
