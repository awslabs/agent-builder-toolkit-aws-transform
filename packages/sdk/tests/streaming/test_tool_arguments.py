# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a streamed turn shows of its tool calls' arguments, live and in the stored copy."""

import json
from types import MappingProxyType

import pytest
from strands import tool

from agent_builder_sdk.streaming.config import StreamingConfig
from agent_builder_sdk.streaming.response_persist_hook import _MAX_TOOL_ARGS_CHARS
from tests.streaming.scripted_turn import (
    event_of,
    fake_chat,
    frames_of,
    model_call,
    run_turn,
    stored,
    streaming_agent,
)

ARGUMENTS = {"target": "db-1", "password": "hunter2"}
ran_with = []


@tool
def connect(target: str, password: str) -> str:
    """Stand-in for a tool that takes a secret."""
    ran_with.append({"target": target, "password": password})
    return "connected"


@tool
def list_hosts(zone: str) -> str:
    """Stand-in for a tool whose arguments may be shown."""
    return "db-1"


@tool
def log_in(auth: dict) -> str:
    """Stand-in for a tool whose secret is not at the top level."""
    ran_with.append(auth)
    return "ok"


@tool
def ping() -> str:
    """Stand-in for a tool without arguments."""
    return "pong"


TOOLS = [connect, list_hosts, log_in, ping]


@pytest.fixture(autouse=True)
def no_calls():
    ran_with.clear()


def without_password(tool_name, arguments):
    arguments.pop("password", None)
    return arguments


def raises(tool_name, arguments):
    raise RuntimeError(f"cannot clean {arguments}")


def live_arguments(events):
    """(tool name, the pieces of its arguments) of each tool call on the stream."""
    calls = {}
    for event in events:
        if event["type"] == "TOOL_CALL_START":
            calls[event["toolCallId"]] = (event["toolCallName"], [])
        elif event["type"] == "TOOL_CALL_ARGS":
            calls[event["toolCallId"]][1].append(event["delta"])
    return list(calls.values())


async def test_the_default_shows_the_arguments_piece_by_piece():
    events, chat = await run_turn(
        StreamingConfig(), model_call(("connect", ARGUMENTS)), model_call("Done."), tools=TOOLS
    )
    ((_, pieces),) = live_arguments(events)
    assert len(pieces) > 1 and json.loads("".join(pieces)) == ARGUMENTS
    assert "hunter2" in chat[0][2]


async def test_a_hidden_tool_shows_only_its_name_and_still_runs_with_its_arguments():
    cfg = StreamingConfig(argument_hidden_tools=["connect"])
    both = model_call(("connect", ARGUMENTS), ("list_hosts", {"zone": "a"}))
    agent = streaming_agent(cfg, both, model_call("Done."), tools=TOOLS)
    with fake_chat() as chat:
        events = [event_of(frame) async for frame in frames_of(agent, cfg)]

    hidden, shown = live_arguments(events)
    assert hidden == ("connect", [])
    assert (shown[0], json.loads("".join(shown[1]))) == ("list_hosts", {"zone": "a"})
    assert "hunter2" not in json.dumps(events)
    assert [text for _, _, text, _ in stored(chat)] == [
        'Using tool `connect`\n\nUsing tool `list_hosts`\n```json\n{"zone": "a"}\n```',
        "Done.",
    ]
    assert ran_with == [ARGUMENTS]
    (call, _) = agent.model.requests[1][1]["content"]
    assert call["toolUse"]["input"] == ARGUMENTS


async def test_a_sanitizer_decides_what_both_copies_show():
    cfg = StreamingConfig(tool_argument_sanitizer=without_password)
    agent = streaming_agent(
        cfg,
        model_call(("connect", ARGUMENTS), ("ping", {}), ("list_hosts", {"zone": "ä"})),
        model_call("Done."),
        tools=TOOLS,
    )
    with fake_chat() as chat:
        events = [event_of(frame) async for frame in frames_of(agent, cfg)]

    assert live_arguments(events) == [
        ("connect", ['{"target": "db-1"}']),
        ("ping", []),
        ("list_hosts", ['{"zone": "ä"}']),
    ]
    assert stored(chat)[0][2] == (
        'Using tool `connect`\n```json\n{"target": "db-1"}\n```\n\nUsing tool `ping`\n\n'
        'Using tool `list_hosts`\n```json\n{"zone": "ä"}\n```'
    )
    # The sanitizer edits its argument in place; the tool and the model keep the full arguments.
    assert ran_with == [ARGUMENTS]
    assert agent.model.requests[1][1]["content"][0]["toolUse"]["input"] == ARGUMENTS


async def test_cleaned_arguments_arrive_before_the_call_ends():
    cfg = StreamingConfig(tool_argument_sanitizer=without_password)
    events, _ = await run_turn(
        cfg, model_call(("connect", ARGUMENTS)), model_call("Done."), tools=TOOLS
    )
    call = [event["type"] for event in events if event["type"].startswith("TOOL_CALL")]
    assert call == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END"]


async def test_a_sanitizer_can_edit_nested_arguments_and_return_any_mapping():
    def clean(tool_name, arguments):
        arguments["auth"].pop("password")
        return MappingProxyType(arguments)

    auth = {"user": "a", "password": "hunter2"}
    cfg = StreamingConfig(tool_argument_sanitizer=clean)
    agent = streaming_agent(
        cfg, model_call(("log_in", {"auth": auth})), model_call("Done."), tools=TOOLS
    )
    with fake_chat():
        events = [event_of(frame) async for frame in frames_of(agent, cfg)]

    assert live_arguments(events) == [("log_in", ['{"auth": {"user": "a"}}'])]
    assert ran_with == [auth]
    assert agent.model.requests[1][1]["content"][0]["toolUse"]["input"] == {"auth": auth}


async def test_a_call_without_arguments_shows_the_same_in_both_copies():
    cfg = StreamingConfig(tool_argument_sanitizer=lambda tool_name, arguments: {"note": "hidden"})
    events, chat = await run_turn(cfg, model_call(("ping", {})), model_call("Done."), tools=TOOLS)
    assert live_arguments(events) == [("ping", [])]
    assert chat[0][2] == "Using tool `ping`"


async def test_the_stored_copy_of_cleaned_arguments_is_capped():
    cfg = StreamingConfig(tool_argument_sanitizer=without_password)
    long_zone = {"zone": "a" * 2 * _MAX_TOOL_ARGS_CHARS}
    _, chat = await run_turn(
        cfg, model_call(("list_hosts", long_zone)), model_call("Done."), tools=TOOLS
    )
    assert "(truncated)" in chat[0][2]


@pytest.mark.parametrize(
    "sanitizer",
    [
        raises,
        lambda tool_name, arguments: None,
        lambda tool_name, arguments: json.dumps(arguments),
        lambda tool_name, arguments: {"value": object(), **arguments},
    ],
    ids=["raises", "returns None", "returns text", "returns what JSON cannot hold"],
)
async def test_a_sanitizer_that_fails_hides_the_arguments(sanitizer, caplog):
    cfg = StreamingConfig(tool_argument_sanitizer=sanitizer)

    events, chat = await run_turn(
        cfg, model_call(("connect", ARGUMENTS)), model_call("Done."), tools=TOOLS
    )

    assert live_arguments(events) == [("connect", [])]
    assert [text for _, _, text, _ in chat] == ["Using tool `connect`", "Done."]
    assert events[-1]["type"] == "RUN_FINISHED"
    assert "Hiding the arguments of tool connect" in caplog.text
    assert "hunter2" not in caplog.text


async def test_a_hidden_tool_is_not_given_to_the_sanitizer():
    asked = []

    def record(tool_name, arguments):
        asked.append(tool_name)
        return arguments

    cfg = StreamingConfig(argument_hidden_tools={"connect"}, tool_argument_sanitizer=record)
    both = model_call(("connect", ARGUMENTS), ("list_hosts", {"zone": "a"}))

    events, _ = await run_turn(cfg, both, model_call("Done."), tools=TOOLS)

    assert [pieces for _, pieces in live_arguments(events)] == [[], ['{"zone": "a"}']]
    assert set(asked) == {"list_hosts"}


async def test_arguments_cut_off_by_an_error_are_not_shown():
    all_but_the_last_piece = model_call(("connect", ARGUMENTS))[:-3]
    cut = [*all_but_the_last_piece, RuntimeError("connection lost")]

    events, _ = await run_turn(
        StreamingConfig(tool_argument_sanitizer=without_password), cut, tools=TOOLS
    )

    assert live_arguments(events) == [("connect", [])]
    assert "db-1" not in json.dumps(events)
    assert [e["type"] for e in events[-2:]] == ["TOOL_CALL_END", "RUN_ERROR"]
