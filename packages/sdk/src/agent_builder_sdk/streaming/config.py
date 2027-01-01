# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Config for the agent's streaming behavior."""

from dataclasses import dataclass
from typing import Any, Callable, Collection, Mapping, Optional


@dataclass(frozen=True)
class StreamingConfig:
    """Configures the agent's streaming (message/stream) path.

    Passing a ``StreamingConfig`` to the server IS the opt-in to streaming — there is no
    separate enable flag. Absent (``None``) the server does not serve message/stream and
    behaves exactly as before; present, the streaming path is stood up with these settings.

    Fields:
    - ``agent_idle_ttl_seconds`` — evict a per-source streaming agent that hasn't streamed in
      this long (default 30 min), lazily on the next streaming turn, so a long-lived session
      serving many distinct sources stays memory-bounded. Nothing durable is lost: history and
      memory live in the shared stores and the agent is rebuilt on the next turn.
    - ``emit_reasoning`` / ``emit_tool_calls`` — whether to emit that event category. Both
      default on; turning one off applies to BOTH the live stream and persistence, so a
      category turned off does not reappear on refresh. The run lifecycle (RUN_STARTED /
      RUN_FINISHED / RUN_ERROR) and the assistant's text (narration + final answer) are always
      emitted — there is no toggle to suppress the answer itself.
    - ``turn_timeout_seconds`` — server-side total budget for one streaming turn (wall-clock from
      turn start). If the turn produces no terminal within this window (e.g. a hung MCP tool), the
      stream is closed with a clean terminal RUN_ERROR instead of hanging. The same budget also
      bounds a sub-agent's own streaming turn (see ``base_subagent``), which is the stream the
      ``send_message_to_subagent_and_relay`` tool consumes — so a sub-agent's turn stays capped even
      when relayed. This is one of only two true total-cap timeouts in the whole streaming path; the
      other is the client's own stream cap. Every intermediate platform hop has only an *idle*
      timeout (max gap between frames), not a total cap on the streaming connection, so none of
      them severs a healthy long stream.
    - ``keepalive_seconds`` — after this many seconds without a frame, an orchestrator's stream
      sends an AG-UI ``CUSTOM`` event named ``keepalive``, so that an idle timeout on the way does
      not cut a turn whose tool runs for minutes. It is not persisted and does not extend
      ``turn_timeout_seconds``. ``None`` (the default) sends none.
    - ``argument_hidden_tools`` — names of tools whose calls show only the tool's name, on the
      live stream and in the stored copy.
    - ``tool_argument_sanitizer`` — called as ``(tool_name, arguments)`` with a copy of the
      complete arguments of every other tool; what it returns is shown instead of them, on the
      live stream and in the stored copy (``{}`` shows only the name). It runs on the event loop,
      once for each of the two, so keep it fast and without side effects. When it raises or
      returns something that is not a mapping, only the name is shown. With it set, the arguments
      of a call arrive as one event when the call is complete, and not in pieces.
    - ``trailing_tools`` — names of side-effect tools that the model calls next to its answer, for
      example ``suggest_replies`` or ``create_worklog``. Their calls are neither streamed nor
      stored. When a message calls only such tools and the model then ends the turn without text,
      the text of that message becomes the final response, with the turn's suggestions.

    ``argument_hidden_tools``, ``tool_argument_sanitizer`` and ``trailing_tools`` shape the chat of
    an orchestrator. A subagent that streams to another agent ignores them.
    """

    agent_idle_ttl_seconds: float = 30 * 60
    emit_reasoning: bool = True
    emit_tool_calls: bool = True
    turn_timeout_seconds: float = 9 * 60
    keepalive_seconds: Optional[float] = None
    argument_hidden_tools: Collection[str] = frozenset()
    tool_argument_sanitizer: Optional[Callable[[str, dict[str, Any]], Mapping[str, Any]]] = None
    trailing_tools: Collection[str] = frozenset()

    def __post_init__(self) -> None:
        if self.keepalive_seconds is not None and not self.keepalive_seconds > 0:
            raise ValueError(f"keepalive_seconds must be positive, got {self.keepalive_seconds}")
        for name in ("argument_hidden_tools", "trailing_tools"):
            tools = getattr(self, name)
            if isinstance(tools, str):  # "in" would look for a part of the string
                raise ValueError(f"{name} must be a collection of tool names, not a string")
            object.__setattr__(self, name, frozenset(tools))


DEFAULT_STREAMING_CONFIG = StreamingConfig()
