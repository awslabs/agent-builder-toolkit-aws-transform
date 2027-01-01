# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A model that calls side-effect tools next to its answer: what the stream and the chat hold."""

import pytest
from strands import tool

from agent_builder_sdk.streaming.config import StreamingConfig
from agent_builder_sdk.ui_chat.a2ui import build_a2ui_block, render_a2ui_surface, suggest_replies
from agent_builder_sdk.ui_chat.artifact_delivery import _DELIVERED_ARTIFACTS_STATE_KEY
from agent_builder_sdk.util.suggestions_manager import clear_suggestions
from tests.streaming.scripted_turn import (
    event_of,
    fake_chat,
    frames_of,
    model_call,
    run_turn,
    stored,
    streaming_agent,
)

CFG = StreamingConfig(trailing_tools={"suggest_replies", "write_log"})
ANSWER = "The inventory has 3 apps."
CHIPS = ["Show only Java apps"]
SUGGEST = ("suggest_replies", {"suggestions": CHIPS})
BLANK = model_call()


@tool
def write_log(line: str) -> str:
    """Stand-in for a tool with a side effect only."""
    return "OK"


@tool
def count_apps() -> str:
    """Stand-in for a tool whose result the model needs."""
    return "3"


TOOLS = [suggest_replies, write_log, count_apps, render_a2ui_surface]


@pytest.fixture(autouse=True)
def no_pending_suggestions():
    clear_suggestions()
    yield
    clear_suggestions()


def messages(events):
    """The text of each assistant message on the stream, by id."""
    texts = {}
    for event in events:
        if event["type"] == "TEXT_MESSAGE_START":
            texts[event["messageId"]] = ""
        elif event["type"] == "TEXT_MESSAGE_CONTENT":
            texts[event["messageId"]] += event["delta"]
    return texts


def tools_shown(events):
    return [event["toolCallName"] for event in events if event["type"] == "TOOL_CALL_START"]


async def test_by_default_the_answer_next_to_a_tool_is_not_the_final_response():
    events, chat = await run_turn(
        StreamingConfig(), model_call(ANSWER, SUGGEST), BLANK, tools=TOOLS
    )
    assert tools_shown(events) == ["suggest_replies"]
    assert [kind for _, kind, _, _ in chat] == ["partial_update", "partial_update"]


@pytest.mark.parametrize(
    "last_call",
    [BLANK, model_call("\n\n"), model_call("\n[blank", " text]")],
    ids=["empty", "whitespace", "placeholder"],
)
@pytest.mark.parametrize("emit_tool_calls", [True, False])
async def test_a_blank_end_makes_the_answer_the_final_response(last_call, emit_tool_calls):
    cfg = StreamingConfig(trailing_tools=CFG.trailing_tools, emit_tool_calls=emit_tool_calls)

    events, chat = await run_turn(cfg, model_call(ANSWER, SUGGEST), last_call, tools=TOOLS)

    ((message_id, text),) = messages(events).items()
    assert text == ANSWER
    assert tools_shown(events) == []
    assert chat == [
        (message_id, "partial_update", ANSWER, None),
        (message_id, "final", ANSWER, CHIPS),
    ]
    (chips,) = [event for event in events if event["type"] == "INTERACTION"]
    assert chips["messageId"] == message_id


async def test_a_second_trailing_call_without_text_keeps_the_answer():
    log = model_call(("write_log", {"line": "answered"}))
    _, chat = await run_turn(CFG, model_call(ANSWER, SUGGEST), log, BLANK, tools=TOOLS)
    assert [(kind, text) for _, kind, text, _ in chat] == [
        ("partial_update", ANSWER),
        ("final", ANSWER),
    ]


async def test_an_end_with_text_is_the_final_response():
    events, chat = await run_turn(
        CFG, model_call("Let me note that.", SUGGEST), model_call(ANSWER), tools=TOOLS
    )
    assert list(messages(events).values()) == ["Let me note that.", ANSWER]
    assert [(kind, text, chips) for _, kind, text, chips in chat] == [
        ("partial_update", "Let me note that.", None),
        ("final", ANSWER, CHIPS),
    ]


@pytest.mark.parametrize(
    "calls",
    [
        [model_call("Counting.", ("write_log", {"line": "x"})), model_call(("count_apps", {}))],
        [model_call("Counting.", ("write_log", {"line": "x"}), ("count_apps", {}))],
    ],
    ids=["in the next call", "in the same call"],
)
async def test_text_before_a_tool_with_a_result_is_not_an_answer(calls):
    events, chat = await run_turn(CFG, *calls, BLANK, tools=TOOLS)

    assert tools_shown(events) == ["count_apps"]
    assert [(kind, text) for _, kind, text, _ in chat] == [
        ("partial_update", "Counting."),
        ("partial_update", "Using tool `count_apps`\n```json\n{}\n```"),
    ]


async def test_a_blank_refusal_does_not_become_the_answer():
    refusal = model_call(stop_reason="guardrail_intervened")
    _, chat = await run_turn(CFG, model_call(ANSWER, SUGGEST), refusal, tools=TOOLS)
    assert [kind for _, kind, _, _ in chat] == ["partial_update"]


async def test_whitespace_waits_for_the_text_of_the_same_model_call():
    blank_note = model_call("\n\n", ("write_log", {"line": "x"}))
    answer = model_call("\n\n", "The inventory ", "has 3 apps.")
    events, chat = await run_turn(CFG, blank_note, answer, tools=TOOLS)
    assert list(messages(events).values()) == [f"\n\n{ANSWER}"]
    assert [(kind, text) for _, kind, text, _ in chat] == [("final", ANSWER)]


async def test_by_default_whitespace_is_streamed_as_it_comes():
    events, _ = await run_turn(
        StreamingConfig(), model_call("\n\n", ("count_apps", {})), model_call(ANSWER), tools=TOOLS
    )
    assert list(messages(events).values()) == ["\n\n", ANSWER]


async def test_a_bracket_at_the_start_of_an_answer_is_streamed():
    events, _ = await run_turn(CFG, model_call("[", "blank", "et order] 3"), tools=TOOLS)
    assert list(messages(events).values()) == ["[blanket order] 3"]


async def test_the_last_of_two_texts_next_to_trailing_tools_is_the_answer():
    note = model_call("Let me note that.", ("write_log", {"line": "x"}))
    _, chat = await run_turn(CFG, note, model_call(ANSWER, SUGGEST), BLANK, tools=TOOLS)
    assert [text for _, kind, text, _ in chat if kind == "final"] == [ANSWER]


async def test_an_earlier_text_does_not_replace_an_answer_with_citations():
    start, text, *rest = model_call("The report lists 3 apps.")
    source = {"title": "Report", "location": {"documentChar": {"documentIndex": 0}}}
    citation = {"contentBlockDelta": {"delta": {"citation": source}}}
    note = model_call("Let me note that.", ("write_log", {"line": "x"}))

    events, chat = await run_turn(CFG, note, [start, text, citation, *rest], tools=TOOLS)

    assert list(messages(events).values()) == ["Let me note that.", "The report lists 3 apps."]
    assert [kind for _, kind, _, _ in chat] == ["partial_update"]


async def test_a_surface_that_no_text_holds_stays_the_final_response():
    table = {
        "component": "Table",
        "columnDefinitions": [{"id": "name", "header": "Name", "field": "name"}],
        "items": {"path": "/apps"},
    }
    data = {"apps": [{"name": "payments-api"}]}
    surface = {"surface_id": "inventory", "component_tree": table, "data_model": data}
    events, chat = await run_turn(
        CFG,
        model_call(("render_a2ui_surface", surface)),
        model_call(ANSWER, SUGGEST),
        BLANK,
        tools=TOOLS,
    )

    final_id, kind, text, chips = chat[-1]
    assert (kind, chips) == ("final", CHIPS)
    assert text == build_a2ui_block("inventory", table, data)
    assert messages(events) == {chat[-2][0]: ANSWER, final_id: text}


async def test_the_answer_gets_the_artifact_links_of_a_final_response(monkeypatch):
    agent = streaming_agent(CFG, model_call(ANSWER, SUGGEST), BLANK, tools=TOOLS)
    agent.state.set(_DELIVERED_ARTIFACTS_STATE_KEY, [{"id": "a-1", "title": "Report"}])
    monkeypatch.setattr(
        "agent_builder_sdk.ui_chat.artifact_delivery._append_artifact_deeplinks",
        lambda text, delivered: f"{text} [{delivered[0]['title']}]",
    )
    with fake_chat() as chat:
        events = [event_of(frame) async for frame in frames_of(agent, CFG)]
    assert list(messages(events).values()) == [ANSWER]
    assert [text for _, _, text, _ in stored(chat)] == [ANSWER, f"{ANSWER} [Report]"]
