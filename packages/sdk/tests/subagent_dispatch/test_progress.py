# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a subagent says before its tool calls becomes rows of its plan step."""

import json
import logging
import time
from pathlib import Path
from typing import Any, List, Optional

import pytest
from strands.tools import tool

from agent_builder_sdk.base_subagent.base_subagent import AsyncBaseSubagent, BaseSubagent
from agent_builder_sdk.custom_types.orchestrator_agent_types import (
    ConversationContext,
    ProcessMessageRequest,
)
from agent_builder_sdk.message_queue import QueueService
from agent_builder_sdk.subagent_dispatch import StepProgressHook, SubagentDispatcher
from agent_builder_sdk.subagent_dispatch import progress as progress_module

from .conftest import FakePlatform, error
from .test_orchestrator_turns import STEP, _ScriptedModel

INSTANCE = "00000000-0000-4000-8000-00000000000c"  # AGENT_INSTANCE_ID of the platform fixture
INPUT = json.dumps({"planStepId": STEP})


@tool
def read_files() -> str:
    """Read the files."""
    return "3 files"


def _subagent(
    *responses: Any,
    agent_class: type = AsyncBaseSubagent,
    hook: Optional[StepProgressHook] = None,
) -> Any:
    subagent = agent_class(
        system_prompt="You convert files.",
        custom_tools=[read_files],
        model=_ScriptedModel(*responses),
        callback_handler=None,
    )
    subagent.hooks.add_hook(hook or StepProgressHook())
    return subagent


async def _run(subagent: Any) -> Any:
    if isinstance(subagent, BaseSubagent):
        return subagent.process_message("Convert the files")
    return await subagent.process_message_async("Convert the files")


def _invoked_with(platform: FakePlatform, agent_input: Optional[str]) -> None:
    payload = None if agent_input is None else {"serializedPayload": agent_input}
    platform.instances[INSTANCE] = {"agentInstanceStatus": "RUNNING", "agentInput": payload}


def _rows(platform: FakePlatform) -> List[tuple[str, str]]:
    worklogs = [request["worklog"] for request in platform.named("CreateWorklog")]
    return [(w["attributeMap"]["STEP_ID"], w["description"]) for w in worklogs]


@pytest.mark.parametrize("agent_class", [AsyncBaseSubagent, BaseSubagent])
async def test_a_dispatched_subagent_writes_rows_of_its_step(
    agent_class: type,
    platform: FakePlatform,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    dispatcher = SubagentDispatcher(str(tmp_path))
    dispatcher.queue = QueueService(storage_path=str(tmp_path / "queue"))
    await dispatcher.dispatch_subagent(STEP, "converter", "Convert the files")
    [instance_id] = platform.instances
    monkeypatch.setenv("AGENT_INSTANCE_ID", instance_id)
    platform.calls.clear()
    subagent = _subagent(
        ("read_files", {}, "I read the files\nfirst."),
        ("read_files", {}),
        ("read_files", {}, "Now I convert", "them."),
        "All 3 files are converted.",
        agent_class=agent_class,
    )

    result = await _run(subagent)

    assert _rows(platform) == [(STEP, "I read the files first."), (STEP, "Now I convert them.")]
    assert result.message["content"] == [{"text": "All 3 files are converted."}]
    writers = [r["requestContext"]["agentInstanceId"] for r in platform.named("CreateWorklog")]
    assert writers == [instance_id, instance_id]
    assert len(platform.named("GetAgentInstance")) == 1, "the step is read once"
    assert "progress row" not in caplog.text, "a tool call without a text is no row"


async def test_a_streamed_turn_gives_rows(platform: FakePlatform) -> None:
    _invoked_with(platform, INPUT)
    subagent = _subagent(("read_files", {}, "I read the files."), "Done.")

    request = ProcessMessageRequest("Convert the files", ConversationContext())

    assert [frame async for frame in subagent.process_message_stream(request, "c-1")]

    assert _rows(platform) == [(STEP, "I read the files.")]


@pytest.mark.parametrize("agent_input", [None, "", "Convert the files", "[1]", '{"path": "a"}'])
async def test_an_agent_that_got_no_plan_step_writes_no_row(
    agent_input: Optional[str], platform: FakePlatform, caplog: pytest.LogCaptureFixture
) -> None:
    _invoked_with(platform, agent_input)
    call = ("read_files", {}, "I read the files.")

    await _subagent(call, call, "Done.").process_message_async("Convert the files")

    assert platform.named("CreateWorklog") == []
    assert len(platform.named("GetAgentInstance")) == 1
    assert "progress row" not in caplog.text


async def test_a_failed_read_of_the_step_is_tried_again_for_the_next_row(
    platform: FakePlatform, caplog: pytest.LogCaptureFixture
) -> None:
    _invoked_with(platform, INPUT)

    def fail_once(_: Any) -> Any:
        del platform.on["GetAgentInstance"]
        return error("AccessDeniedException")

    platform.on["GetAgentInstance"] = fail_once
    subagent = _subagent(("read_files", {}, "First."), ("read_files", {}, "Second."), "Done.")

    await subagent.process_message_async("Convert the files")

    assert _rows(platform) == [(STEP, "Second.")]
    assert caplog.text.count("A progress row was not confirmed") == 1


async def test_a_long_text_is_cut_to_the_limit_of_a_row(platform: FakePlatform) -> None:
    _invoked_with(platform, INPUT)
    fits, too_long = "a" * 250, "b" * 251
    subagent = _subagent(("read_files", {}, fits), ("read_files", {}, too_long), "Done.")

    await subagent.process_message_async("Convert the files")

    assert _rows(platform) == [(STEP, fits), (STEP, "b" * 247 + "...")]


async def test_a_refused_row_does_not_end_the_turn(
    platform: FakePlatform, caplog: pytest.LogCaptureFixture
) -> None:
    _invoked_with(platform, INPUT)
    platform.on["CreateWorklog"] = lambda _: error("TerminalResourceException")
    subagent = _subagent(("read_files", {}, "I read the files."), "Done.")
    with caplog.at_level(logging.WARNING):
        result = await subagent.process_message_async("Convert the files")

    assert result.message["content"] == [{"text": "Done."}]
    assert "A progress row was not confirmed" in caplog.text


@pytest.mark.parametrize("agent_class", [AsyncBaseSubagent, BaseSubagent])
@pytest.mark.parametrize("slow", ["GetAgentInstance", "CreateWorklog"])
async def test_a_slow_service_holds_the_turn_for_a_short_time_only(
    platform: FakePlatform, monkeypatch: pytest.MonkeyPatch, slow: str, agent_class: type
) -> None:
    _invoked_with(platform, INPUT)
    monkeypatch.setattr(progress_module, "WRITE_TIMEOUT_SECONDS", 0.05)
    platform.on[slow] = lambda _: time.sleep(1)
    call = ("read_files", {}, "I read the files.")
    hook = StepProgressHook()
    subagent = _subagent(call, call, "Done.", agent_class=agent_class, hook=hook)
    start = time.monotonic()
    result = await _run(subagent)

    assert time.monotonic() - start < 0.9
    assert result.message["content"] == [{"text": "Done."}]
    hook._writer.shutdown()  # A late row must not go to the platform of the next test.


async def test_a_late_row_keeps_its_place(
    platform: FakePlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    _invoked_with(platform, INPUT)
    monkeypatch.setattr(progress_module, "WRITE_TIMEOUT_SECONDS", 0.1)
    stored: List[str] = []

    def store(request: Any) -> None:
        time.sleep(0 if stored or len(platform.named("CreateWorklog")) > 1 else 0.3)
        stored.append(request["worklog"]["description"])

    platform.on["CreateWorklog"] = store
    calls = [("read_files", {}, text) for text in ("First.", "Second.", "Third.")]
    hook = StepProgressHook()
    await _run(_subagent(*calls, "Done.", hook=hook))
    hook._writer.shutdown()

    assert stored[0] == "First."
