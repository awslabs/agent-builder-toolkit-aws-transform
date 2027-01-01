# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the `run` command: summary.json, --baseline, --clean and the exit code.

Only the agent is fake. Scenario loading, scoring and the comparison are real.
"""

from __future__ import annotations

import json
from pathlib import Path

import cli
import pytest
from eval_runner.config import EvalConfig, ExecutionConfig
from eval_runner.models import ExecutionResult
from eval_runner.test_case import TestCase

SUMMARY = Path("eval-results/summary.json")  # relative to the test's working directory


class FakeAgent:
    """Answers "ok", which passes the assertion, except for the ids in ``failing``."""

    failing: set[str] = set()
    ran: list[str] = []

    def __init__(self, **kwargs: object) -> None:
        self.last_results: dict[str, object] = {}

    def execute(self, test_case: TestCase) -> ExecutionResult:
        FakeAgent.ran.append(test_case.id)
        text = "bad" if test_case.id in FakeAgent.failing else "ok"
        return ExecutionResult(transcript=text, output=text, tool_calls=[], duration_ms=1)


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    evals_dir = tmp_path / "evals"
    evals_dir.mkdir()
    for scenario_id, complexity, tag in [("a", "easy", "auth"), ("b", "hard", "deploy")]:
        scenario = {
            "id": scenario_id,
            "name": f"Scenario {scenario_id}",
            "prompt": "hello",
            "description": "greets",
            "complexity": complexity,
            "tags": [tag],
            "assertions": [
                {
                    "name": "says_ok",
                    "type": "transcript_contains",
                    "description": "says ok",
                    "check": "ok",
                }
            ],
        }
        (evals_dir / f"{scenario_id}.json").write_text(json.dumps(scenario))
    config = EvalConfig(
        test_dir=evals_dir,
        metrics=["assertion_pass_rate"],
        execution_config=ExecutionConfig(
            agent_name="fake", agent_dir=tmp_path, evals_dir=evals_dir, cli_binary_name="fake"
        ),
    )
    monkeypatch.setattr(cli, "_repo_config", lambda args=None: config)
    monkeypatch.setattr("eval_runner.agents.acp_agent.ACPAgent", FakeAgent)
    monkeypatch.setattr(FakeAgent, "failing", set())
    monkeypatch.setattr(FakeAgent, "ran", [])
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*argv: str) -> int:
    return cli.main(["run", *argv])


def test_run_writes_the_summary_and_exits_0() -> None:
    assert run() == 0

    summary = json.loads(SUMMARY.read_text())
    assert summary["pass_rate"] == 1.0
    assert set(summary["per_complexity"]) == {"easy", "hard"}
    assert set(summary["per_tag"]) == {"auth", "deploy"}


@pytest.mark.parametrize("clean", [[], ["--clean"]], ids=["keep", "clean"])
def test_the_previous_summary_as_baseline_shows_the_regression(
    clean: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    """--clean deletes the previous summary and the run replaces it: it is read before both."""
    assert run() == 0
    FakeAgent.failing = {"b"}

    assert run(*clean, "--baseline", str(SUMMARY)) == 1

    assert "regressed bucket: per_tag/deploy" in caplog.text
    assert "regressed bucket: per_tag/auth" not in caplog.text
    assert json.loads(SUMMARY.read_text())["pass_rate"] == 0.5


def test_a_regression_alone_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exit code comes from the comparison, not from a failed scenario."""
    assert run() == 0
    monkeypatch.setattr(
        "eval_runner.regression_report.compare_summaries",
        lambda current, baseline: {
            "has_regression": True,
            "overall": {"current": 0.5, "baseline": 1.0, "delta": -0.5},
            "regressions": [],
        },
    )

    assert run() == 0
    assert run("--baseline", str(SUMMARY)) == 1


def test_no_regression_exits_0(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    assert run() == 0

    assert run("--baseline", str(SUMMARY)) == 0

    assert "No regression vs baseline" in caplog.text


@pytest.mark.parametrize(
    "content",
    [
        None,
        "not json",
        "[]",
        "{}",
        '{"pass_rate": null}',
        '{"pass_rate": NaN}',
        '{"pass_rate": 1.0, "per_tag": []}',
        '{"pass_rate": 1.0, "per_tag": {"auth": {}}}',
        '{"pass_rate": 1.0, "per_tag": {"auth": {"pass_rate": 1.0, "average_score": null}}}',
    ],
)
def test_an_unusable_baseline_exits_1_before_anything_runs(
    workspace: Path, content: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    assert run() == 0
    previous = SUMMARY.read_text()
    FakeAgent.ran.clear()
    baseline = workspace / "baseline.json"
    if content is not None:
        baseline.write_text(content)

    assert run("--clean", "--baseline", str(baseline)) == 1

    assert f"Cannot use baseline {baseline}" in caplog.text
    assert FakeAgent.ran == []
    assert SUMMARY.read_text() == previous


def test_an_empty_baseline_argument_exits_1() -> None:
    """`--baseline "$UNSET"` must not turn the gate off."""
    assert run("--baseline", "") == 1
    assert FakeAgent.ran == []


def test_a_null_complexity_counts_as_medium(workspace: Path) -> None:
    path = workspace / "evals" / "a.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "complexity": None}))

    assert run() == 0

    assert set(json.loads(SUMMARY.read_text())["per_complexity"]) == {"medium", "hard"}


def test_a_numeric_complexity_compares_with_its_own_summary(workspace: Path) -> None:
    """A JSON file turns the number into a string key, and "hard" cannot sort with a number."""
    path = workspace / "evals" / "a.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "complexity": 3}))

    assert run() == 0
    assert run("--baseline", str(SUMMARY)) == 0

    assert set(json.loads(SUMMARY.read_text())["per_complexity"]) == {"3", "hard"}
