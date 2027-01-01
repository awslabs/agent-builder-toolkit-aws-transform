# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Recover a turn whose model call stops at the model's output limit (``max_tokens``)."""

import logging
import re
import time
from typing import Any, Optional

from strands.hooks import (
    AfterInvocationEvent,
    AfterModelCallEvent,
    BeforeModelCallEvent,
    HookOrder,
    HookProvider,
    HookRegistry,
)
from strands.types.content import ContentBlock, Message
from strands.types.exceptions import MaxTokensReachedException

from agent_builder_sdk.orchestrator_strands.hooks.transient_retry_strategy import (
    _DEADLINE_MARGIN_SECONDS,
    RESUME_SUGGESTION,
    _seconds_left_in_turn,
    _user_turn_note,
)

logger = logging.getLogger(__name__)

SMALLER_STEPS_NOTICE = (
    "Your last response reached the output limit inside a tool call, so that tool did not run. "
    "Do the same work in smaller steps: split long content over several shorter tool calls."
)
CUT_OFF_MARK = "[This reply reached the output limit here and is not complete.]"
OUTPUT_LIMIT_NOTE = (
    "I reached my output limit here, so this answer is not complete. Reply \"Continue\" and I'll "
    "pick up from this point."
)

_NOTICE_BLOCK: ContentBlock = {"text": SMALLER_STEPS_NOTICE}
# A line that opens or closes a Markdown code block, also as the first line of a list item.
_CODE_FENCE = re.compile(r"^([ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)*)(`{3,}|~{3,})([^`\n]*)$", re.M)


class OutputLimitRecoveryHookProvider(HookProvider):
    """Retry a tool call that was cut off at the output limit, and mark a reply that was.

    Strands ends such a turn with ``MaxTokensReachedException`` and keeps the partial message in
    the history.

    **Tool call.** The tool did not run, so the model is called again, once per turn, with a notice
    to work in smaller steps. Not when text of the cut-off call is on a streaming client's screen
    (known only for an orchestrator's stream, not for a subagent's), nor when a call as long as the
    cut-off one would not end 5 s before the turn's deadline. The
    client of a streamed turn sees the cut-off tool call and then the retried one. The notice is
    on a copy of the last user message, which takes its place in ``agent.messages`` until the turn
    ends: the conversation store keeps the original, and the thinking that the model signs after
    the notice stays valid for the turn.

    **Reply**, or a tool call that is not retried. The exception still propagates. A cut-off reply
    gets ``CUT_OFF_MARK`` in the history (Strands replaces a cut-off tool call with a text that
    says so). The turn's ``TurnErrorNote``, for a user turn whose reply is delivered, gets
    ``OUTPUT_LIMIT_NOTE`` and a ``RESUME_SUGGESTION`` chip, after the partial reply when the turn
    is not streamed.

    Runs after the retry strategy, which resets its attempt count only when no retry is asked for
    yet, and after ``StreamingResponsePersistHook``, which stores the reply without the mark.

    The state is per turn, so each agent needs its own instance.
    """

    def __init__(self) -> None:
        self._call_started = 0.0
        # The last user message and its copy with the notice, once the turn's retry is used.
        self._noticed: Optional[tuple[Message, Message]] = None

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeModelCallEvent, self._on_before_model_call)
        registry.add_callback(
            AfterModelCallEvent, self._on_after_model_call, order=HookOrder.DEFAULT + 50
        )
        # First, so that a hook that saves the messages when the turn ends saves the original.
        registry.add_callback(
            AfterInvocationEvent, self._remove_notice, order=HookOrder.SDK_FIRST
        )

    def _on_before_model_call(self, event: BeforeModelCallEvent) -> None:
        self._call_started = time.monotonic()

    def _on_after_model_call(self, event: AfterModelCallEvent) -> None:
        response = event.stop_response
        if response is None or event.retry or response.stop_reason != "max_tokens":
            return
        content = response.message["content"]
        text = "\n".join(block["text"].strip() for block in content if "text" in block).strip()
        streamed = event.invocation_state.get("stream_state") is not None

        if not any("toolUse" in block for block in content):
            content.append({"text": CUT_OFF_MARK})
            reason = "no tool call to retry"
        elif self._noticed is not None:
            reason = "already retried in this turn"
        elif streamed and text:
            reason = "its text reached the client"
        elif not self._retry_fits(event):
            reason = "too little time left in the turn"
        else:
            messages = event.agent.messages
            self._noticed = (messages[-1], _with_notice(messages[-1]))
            messages[-1] = self._noticed[1]
            event.retry = True
            logger.warning("Tool call cut off at the output limit; retrying it in smaller steps")
            return

        logger.warning("Model call cut off at the output limit (%s); ending the turn", reason)
        note = _user_turn_note(event.invocation_state)
        if note is not None:
            if streamed or not text:
                note.text = OUTPUT_LIMIT_NOTE
            else:
                note.text = f"{_with_code_closed(text)}\n\n{OUTPUT_LIMIT_NOTE}"
            note.suggestions = [RESUME_SUGGESTION]
            note.exception = MaxTokensReachedException

    def _retry_fits(self, event: AfterModelCallEvent) -> bool:
        left = _seconds_left_in_turn(event.invocation_state)
        call_seconds = time.monotonic() - self._call_started
        return left is None or call_seconds + _DEADLINE_MARGIN_SECONDS <= left

    def _remove_notice(self, event: AfterInvocationEvent) -> None:
        if self._noticed is None:
            return
        (original, noticed), self._noticed = self._noticed, None
        # Strands edits the agent's message in place, for example to redact it for a guardrail.
        original["content"] = _without_notice(noticed["content"])
        messages = event.agent.messages
        messages[:] = [original if message is noticed else message for message in messages]


def _with_code_closed(text: str) -> str:
    """``text``, with an end for the code block it stops in, so that what follows is not code."""
    indent = fence = ""
    for prefix, marks, rest in _CODE_FENCE.findall(text):
        if not fence:
            indent, fence = re.sub(r"\S", " ", prefix), marks
        elif marks.startswith(fence) and not rest.strip():
            fence = ""
    return f"{text}\n{indent}{fence}" if fence else text


def _with_notice(message: Message) -> Message:
    """A copy of ``message`` with the notice at its end: inside a tool result when that is its last
    block, because some Bedrock models refuse a message that holds tool results and text."""
    *content, last = message["content"]
    if "toolResult" in last:
        result = last["toolResult"]
        content.append({"toolResult": {**result, "content": [*result["content"], _NOTICE_BLOCK]}})
    else:
        content += [last, _NOTICE_BLOCK]
    return {**message, "content": content}


def _without_notice(content: list[ContentBlock]) -> list[ContentBlock]:
    kept: list[ContentBlock] = []
    for block in content:
        if "toolResult" in block:
            result = block["toolResult"]
            inner = [item for item in result["content"] if item != _NOTICE_BLOCK]
            kept.append({"toolResult": {**result, "content": inner}})
        elif block != _NOTICE_BLOCK:
            kept.append(block)
    return kept
