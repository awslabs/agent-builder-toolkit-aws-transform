# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the code-interpreter tools, against a local stand-in for the AgentCore service."""

import asyncio
import base64
import hashlib
import json
import re
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import botocore.session
import pytest
import urllib3.exceptions
from botocore.awsrequest import AWSResponse
from botocore.eventstream import ChecksumMismatch, InvalidPayloadLength
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    EndpointConnectionError,
    ReadTimeoutError,
    UnknownServiceError,
)
from botocore.validate import validate_parameters
from strands.vended_plugins.skills import Skill

from agent_builder_sdk.custom_types.notification_types import (
    AgentInstanceStatus,
    JobStatusChangeDetail,
    Notification,
    NotificationType,
    OrchAgentStopEventDetail,
)
from agent_builder_sdk.experimental.code_interpreter import (
    SKILLS_DIR,
    code_interpreter_tool,
    create_code_interpreter_tools,
    stop_sandbox_sessions,
)
from agent_builder_sdk.notification import JobStatusProcessor, OrchAgentStopProcessor

pytestmark = pytest.mark.filterwarnings("ignore::FutureWarning")

MODEL = botocore.session.get_session().get_service_model("bedrock-agentcore")


def error(code):
    response = {"Error": {"Code": code, "Message": f"{code} message"}}
    return ClientError(response, "InvokeCodeInterpreter")


class FakeService:
    """Runs the code of each session in a folder of its own. Checks each request and result against
    the botocore model of the service."""

    def __init__(self, folder):
        self.folder = folder
        self.requests = []
        self.sessions = {}
        self.tasks = {}
        self.fail_with = {}

    def _request(self, operation, params):
        validate_parameters(params, MODEL.operation_model(operation).input_shape)
        self.requests.append((operation, params))
        if operation in self.fail_with:
            raise self.fail_with[operation]

    def start_code_interpreter_session(self, **params):
        self._request("StartCodeInterpreterSession", params)
        time.sleep(0.02)
        session_id = uuid.uuid4().hex
        (self.folder / session_id).mkdir()
        self.sessions[session_id] = "READY"
        return {"sessionId": session_id}

    def get_code_interpreter_session(self, **params):
        self._request("GetCodeInterpreterSession", params)
        return {"status": self.sessions[params["sessionId"]]}

    def stop_code_interpreter_session(self, **params):
        self._request("StopCodeInterpreterSession", params)
        self.sessions[params["sessionId"]] = "TERMINATED"

    def invoke_code_interpreter(self, **params):
        self._request("InvokeCodeInterpreter", params)
        if self.sessions[params["sessionId"]] != "READY":
            raise error("ValidationException")
        folder = self.folder / params["sessionId"]
        result = getattr(self, params["name"])(folder, **params["arguments"])
        members = MODEL.shape_for("CodeInterpreterResult").members
        assert result.keys() <= members.keys()
        task = members["structuredContent"].members
        assert result.get("structuredContent", {}).keys() <= task.keys()
        return {"stream": iter([{"result": result}])}

    def executeCode(self, folder, code, language):
        argv = [sys.executable, "-c", code]
        done = subprocess.run(argv, cwd=folder, capture_output=True, text=True)
        content = [{"type": "text", "text": done.stdout + done.stderr}]
        return {"content": content, "isError": bool(done.returncode)}

    def writeFiles(self, folder, content):
        for file in content:
            path = folder / file["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(file["blob"] if "blob" in file else file["text"].encode())
        return {"content": [{"type": "text", "text": "ok"}]}

    def readFiles(self, folder, paths):
        try:
            data = (folder / paths[0]).read_bytes()
        except FileNotFoundError:
            content = [{"type": "text", "text": f"{paths[0]}: no such file"}]
            return {"content": content, "isError": True}
        try:
            resource = {"type": "text", "text": data.decode()}
        except UnicodeDecodeError:
            resource = {"type": "blob", "blob": data}
        return {"content": [{"type": "resource", "resource": resource}]}

    def startCommandExecution(self, folder, command):
        assert command.startswith("python3 ")
        task_id = uuid.uuid4().hex
        self.tasks[task_id] = subprocess.Popen(
            [sys.executable, *command.split()[1:]], cwd=folder, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        return {"content": [], "structuredContent": {"taskId": task_id, "taskStatus": "submitted"}}

    def getTask(self, folder, taskId):
        if taskId not in self.tasks:
            return {"content": [{"type": "text", "text": f"no task {taskId}"}], "isError": True}
        task = self.tasks[taskId]
        if task.poll() is None:
            return {"content": [], "structuredContent": {"taskId": taskId, "taskStatus": "working"}}
        stdout, stderr = task.communicate()
        status = {"taskStatus": "completed", "exitCode": task.returncode}
        return {"content": [], "structuredContent": {**status, "stdout": stdout, "stderr": stderr}}

    def names(self):
        return [params.get("name", operation) for operation, params in self.requests]


@pytest.fixture
def service(tmp_path, monkeypatch):
    (tmp_path / "service").mkdir()
    fake = FakeService(tmp_path / "service")
    monkeypatch.setattr(code_interpreter_tool, "_client", lambda **_: fake)
    monkeypatch.setattr(code_interpreter_tool, "_open_sessions", {})
    monkeypatch.setattr(code_interpreter_tool, "_POLL_SECONDS", 0.05)
    for name in ("ATX_CODE_INTERPRETER_ID", "ATX_CODE_INTERPRETER_SESSION_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    return fake


@pytest.fixture
def work(tmp_path):
    return tmp_path / "work"


@pytest.fixture
def tools(service, work):
    return {t.tool_name: t for t in create_code_interpreter_tools(str(work))}


def wait_for(tools, **arguments):
    return asyncio.run(tools["check_code_status"](**arguments))


def text(result):
    return result["content"][0]["text"]


@pytest.mark.parametrize("data", [b"a,b\n1,2\n", b"\x00\xff\x89PNG", b""])
def test_a_file_goes_in_and_comes_out(tools, work, data):
    (work / "in.bin").write_bytes(data)
    tools["stage_file_to_sandbox"](local_path="in.bin", sandbox_path="data/in.bin")
    code = "open('out.bin', 'wb').write(open('data/in.bin', 'rb').read() * 2); print('done')"
    result = tools["code_interpreter"](code=code)
    assert result == {"status": "success", "content": [{"text": "done\n"}]}
    target = work / "new" / "out.bin"
    result = tools["stage_file_from_sandbox"](sandbox_path="out.bin", local_path=str(target))
    assert target.read_bytes() == data * 2
    digest = base64.b64encode(hashlib.sha256(data * 2).digest()).decode()
    assert f"({len(data) * 2} bytes, base64 SHA-256 {digest})" in result


def test_an_error_in_the_code_is_an_error_result(tools):
    result = tools["code_interpreter"](code="1 / 0")
    assert result["status"] == "error" and "ZeroDivisionError" in text(result)


def test_long_output_keeps_its_start_and_end(tools):
    output = text(tools["code_interpreter"](code="print('a' + 'x' * 50000 + 'b', end='')"))
    assert output.startswith("ax") and output.endswith("xb") and len(output) < 20_100
    assert "[30002 characters left out]" in output


def test_text_that_the_conversation_store_cannot_save_is_replaced(tools, service):
    answer = {"content": [{"type": "text", "text": "ok \ud83d"}]}
    service.executeCode = lambda folder, **_: answer
    assert text(tools["code_interpreter"](code="x")) == "ok ?"


def test_credentials_in_the_output_are_redacted(tools):
    result = tools["code_interpreter"](code="print('AWS_KEY=AKIA' + 'IOSFODNN7EXAMPLE')")
    assert text(result) == "AWS_KEY=<redacted>\n"


def test_a_secret_of_the_environment_is_redacted_without_its_name(tools, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "bare-value-123")
    assert text(tools["code_interpreter"](code="print('got bare-value-123')")) == "got <redacted>\n"


@pytest.mark.parametrize("before, after", [(9_980, 50_000), (50_000, 9_990)])
def test_a_credential_at_the_cut_is_redacted_whole(tools, before, after):
    line = '\\nPASSWORD="first-half second-half"\\n'
    output = text(tools["code_interpreter"](code=f"print('x' * {before} + '{line}' + 'x' * {after})"))
    assert "characters left out" in output
    assert "first" not in output and "half" not in output


def test_an_image_is_named(tools, service):
    answer = {"content": [{"type": "image", "data": b"PNG", "mimeType": "image/png"}]}
    service.executeCode = lambda folder, **_: answer
    assert "save it to a file" in text(tools["code_interpreter"](code="x"))


def test_an_answer_in_several_events(tools, service):
    parts = [
        {"content": [{"type": "text", "text": "a"}], "isError": True},
        {"content": [], "structuredContent": {"taskId": "t", "taskStatus": "canceled"}},
        {"content": [{"type": "text", "text": "b"}]},
    ]
    service.invoke_code_interpreter = lambda **_: {"stream": [{"result": r} for r in parts]}
    assert tools["code_interpreter"](code="x") == {"status": "error", "content": [{"text": "a\nb"}]}
    assert text(wait_for(tools, task_id="t")) == "a\nb\n[canceled, exit code: None]"


def test_a_print_loop_without_end_stops(tools, service, monkeypatch):
    def endless():
        while True:
            yield {"result": {"content": [{"type": "text", "text": "x" * 1_000_000}]}}

    service.invoke_code_interpreter = lambda **_: {"stream": endless()}
    with pytest.raises(RuntimeError, match="prints too much"):
        tools["code_interpreter"](code="x")
    monkeypatch.setattr(code_interpreter_tool, "_CALL_TIMEOUT_SECONDS", -1)
    with pytest.raises(RuntimeError, match="may still be running"):
        tools["code_interpreter"](code="x")


def test_no_output(tools):
    assert text(tools["code_interpreter"](code="pass")) == "(no output)"


@pytest.mark.parametrize("path", [
    "../secret", "link", "linkdir/secret", "/etc/passwd", "a/../../secret", "",
])
def test_only_files_of_the_work_folder_move(tools, service, tmp_path, work, path):
    (tmp_path / "secret").write_text("TOP-SECRET")
    (work / "link").symlink_to(tmp_path / "secret")
    (work / "linkdir").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        tools["stage_file_to_sandbox"](local_path=path, sandbox_path="x")
    assert service.requests == []
    if path:
        with pytest.raises(ValueError, match="outside the work folder"):
            tools["stage_file_from_sandbox"](sandbox_path="x", local_path=path)
        assert service.requests == [] and (tmp_path / "secret").read_text() == "TOP-SECRET"


@pytest.mark.parametrize("path", ["/tmp/x", "../x", "a/../../x", ""])
def test_sandbox_paths_are_relative(tools, service, work, path):
    (work / "a").write_text("a")
    with pytest.raises(ValueError, match="must be relative"):
        tools["stage_file_to_sandbox"](local_path="a", sandbox_path=path)
    with pytest.raises(ValueError, match="must be relative"):
        tools["stage_file_from_sandbox"](sandbox_path=path, local_path="b")
    assert service.requests == []


def test_file_size_limit(tools, service, work, monkeypatch):
    monkeypatch.setattr(code_interpreter_tool, "_MAX_FILE_BYTES", 4)
    (work / "ok").write_bytes(b"1234")
    (work / "big").write_bytes(b"12345")
    tools["stage_file_to_sandbox"](local_path="ok", sandbox_path="ok")
    with pytest.raises(ValueError, match="over 4 bytes"):
        tools["stage_file_to_sandbox"](local_path="big", sandbox_path="big")


def test_a_file_that_is_not_in_the_sandbox(tools, work):
    with pytest.raises(RuntimeError, match="nothing.csv: no such file"):
        tools["stage_file_from_sandbox"](sandbox_path="nothing.csv", local_path="x")
    assert not (work / "x").exists()


def test_an_answer_without_the_file(tools, service, work):
    service.readFiles = lambda folder, paths: {"content": [{"type": "text", "text": "x" * 50_000}]}
    with pytest.raises(RuntimeError, match="did not return a: x") as raised:
        tools["stage_file_from_sandbox"](sandbox_path="a", local_path="a")
    assert len(str(raised.value)) < 20_200 and not (work / "a").exists()


def test_a_write_that_the_sandbox_refuses(tools, service, work):
    (work / "a").write_text("a")
    refusal = {"content": [{"type": "text", "text": "disk full"}], "isError": True}
    write, service.writeFiles = service.writeFiles, lambda folder, content: refusal
    with pytest.raises(RuntimeError, match="disk full"):
        tools["stage_file_to_sandbox"](local_path="a", sandbox_path="a")
    with pytest.raises(RuntimeError, match="did not start: disk full"):
        tools["run_code_async"](code="print(1)")
    assert "startCommandExecution" not in service.names()
    service.writeFiles = write
    for answer in (refusal, {"content": []}):
        service.startCommandExecution = lambda folder, command, answer=answer: answer
        with pytest.raises(RuntimeError, match="did not start"):
            tools["run_code_async"](code="print(1)")


def test_code_in_the_background(tools, service):
    started = tools["run_code_async"](code="import time; time.sleep(0.5); print('result 42')")
    task_id = started.removeprefix("Started. task_id: ")
    assert text(wait_for(tools, task_id=task_id, wait_seconds=0)) == "RUNNING"
    result = wait_for(tools, task_id=task_id, wait_seconds=20)
    assert result["status"] == "success"
    assert text(result) == "result 42\n\n[completed, exit code: 0]"
    assert service.names().count("StartCodeInterpreterSession") == 1


def test_background_code_that_fails(tools):
    started = tools["run_code_async"](code="print('before'); raise SystemExit('boom')")
    result = wait_for(tools, task_id=started.split()[-1], wait_seconds=20)
    assert result["status"] == "error"
    assert text(result) == "before\n\n[stderr]\nboom\n\n[completed, exit code: 1]"


def test_background_code_that_waits_and_then_fails_without_an_exit_code(tools, service):
    states = iter(["submitted", "working", "failed"])
    service.getTask = lambda folder, taskId: {
        "content": [], "structuredContent": {"taskId": taskId, "taskStatus": next(states)},
    }
    tools["code_interpreter"](code="pass")
    result = wait_for(tools, task_id="t")
    assert result == {"status": "error", "content": [{"text": "[failed, exit code: None]"}]}


def test_an_unknown_task(tools):
    tools["code_interpreter"](code="pass")
    result = wait_for(tools, task_id="nope")
    assert result["status"] == "error" and "no task nope" in text(result)


def test_a_status_check_starts_no_session(tools, service):
    with pytest.raises(RuntimeError, match="no open sandbox session"):
        wait_for(tools, task_id="t")
    assert service.requests == []


def test_the_wait_has_a_maximum(tools, monkeypatch):
    clock = iter([0, 299, 300])
    monkeypatch.setattr(code_interpreter_tool, "time", mock.Mock(monotonic=lambda: next(clock)))
    with mock.patch.object(code_interpreter_tool._Sandbox, "call", return_value={
        "text": "", "failed": False, "task": {"taskStatus": "working"},
    }) as call:
        assert text(wait_for(tools, task_id="t", wait_seconds=9999)) == "RUNNING"
    assert call.call_count == 2


def test_parallel_first_calls_share_one_session(tools, service):
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: tools["code_interpreter"](code="pass"), range(8)))
    assert service.names().count("StartCodeInterpreterSession") == 1


def test_two_agents_do_not_share_a_session(tools, service, work):
    other = {t.tool_name: t for t in create_code_interpreter_tools(str(work))}
    tools["code_interpreter"](code="open('mine', 'w').write('x')")
    code = "import os; print(os.path.exists('mine'))"
    assert text(other["code_interpreter"](code=code)) == "False\n"


def test_an_ended_session_is_reported_and_then_replaced(tools, service):
    tools["code_interpreter"](code="pass")
    service.sessions = dict.fromkeys(service.sessions, "TERMINATED")
    before = service.names().count("executeCode")
    with pytest.raises(RuntimeError, match="session has ended.*stage your files again"):
        tools["code_interpreter"](code="print(1)")
    assert service.names().count("executeCode") == before + 1  # the code is not sent again
    assert text(tools["code_interpreter"](code="print(1)")) == "1\n"
    assert service.names().count("StartCodeInterpreterSession") == 2


def test_a_session_that_the_service_does_not_know_has_ended(tools, service):
    tools["code_interpreter"](code="pass")
    service.fail_with = dict.fromkeys(
        ("InvokeCodeInterpreter", "GetCodeInterpreterSession"), error("ResourceNotFoundException")
    )
    with pytest.raises(RuntimeError, match="session has ended"):
        tools["code_interpreter"](code="pass")


@pytest.mark.parametrize("code", ["ResourceNotFoundException", "resourceNotFoundException"])
def test_an_unknown_session_has_ended_also_without_the_get_action(tools, service, code):
    tools["code_interpreter"](code="pass")
    service.fail_with = {
        "InvokeCodeInterpreter": error(code),
        "GetCodeInterpreterSession": error("AccessDeniedException"),
    }
    with pytest.raises(RuntimeError, match="session has ended"):
        tools["code_interpreter"](code="pass")
    assert code_interpreter_tool._open_sessions == {}


def test_a_late_error_of_an_old_session_keeps_the_new_one(tools, service):
    tools["code_interpreter"](code="pass")
    old = service.sessions
    invoke = service.invoke_code_interpreter

    def replaced_meanwhile(**params):
        service.sessions = dict.fromkeys(old, "TERMINATED")
        service.invoke_code_interpreter = invoke
        for _ in range(2):  # the first call ends the old session, the second starts a new one
            try:
                tools["code_interpreter"](code="open('kept', 'w').write('x')")
            except RuntimeError:
                pass
        return invoke(**params)

    service.invoke_code_interpreter = replaced_meanwhile
    with pytest.raises(RuntimeError, match="session has ended"):
        tools["code_interpreter"](code="pass")
    assert text(tools["code_interpreter"](code="print(open('kept').read())")) == "x\n"


@pytest.mark.parametrize("status_error", [
    None, error("AccessDeniedException"), EndpointConnectionError(endpoint_url="x"),
])
def test_another_service_error_keeps_the_session(tools, service, status_error):
    tools["code_interpreter"](code="open('kept', 'w').write('x')")
    service.fail_with = {"InvokeCodeInterpreter": error("ThrottlingException")}
    if status_error:
        service.fail_with["GetCodeInterpreterSession"] = status_error
    with pytest.raises(ClientError, match="ThrottlingException"):
        tools["code_interpreter"](code="pass")
    service.fail_with = {}
    assert text(tools["code_interpreter"](code="print(open('kept').read())")) == "x\n"


@pytest.mark.parametrize("failure, match", [
    (ReadTimeoutError(endpoint_url="x"), "may still be running"),
    (ConnectionClosedError(endpoint_url="x"), "may still be running"),
    (urllib3.exceptions.ReadTimeoutError(None, "x", "y"), "may still be running"),
    (urllib3.exceptions.ProtocolError("x"), "may still be running"),
    (ChecksumMismatch(1, 2), "may still be running"),
    (InvalidPayloadLength(99), "too large"),
])
def test_an_answer_that_does_not_arrive(tools, service, failure, match):
    service.fail_with = {"InvokeCodeInterpreter": failure}
    with pytest.raises(RuntimeError, match=match):
        tools["code_interpreter"](code="pass")


def test_an_empty_stream(tools, service):
    service.invoke_code_interpreter = lambda **params: {"stream": [{"other": {}}]}
    with pytest.raises(RuntimeError, match="may still be running"):
        tools["code_interpreter"](code="pass")


async def test_the_job_end_and_agent_stop_callbacks_stop_every_session(tools, service, work):
    others = {t.tool_name: t for t in create_code_interpreter_tools(str(work))}
    for agent in (tools, others):
        agent["code_interpreter"](code="pass")
    processor = JobStatusProcessor(on_job_end=stop_sandbox_sessions)
    detail = JobStatusChangeDetail(old_status="EXECUTING", new_status="COMPLETED")
    result = await processor.process(Notification(NotificationType.JOB_STATUS_CHANGE, detail))
    assert result == {"message": "Job COMPLETED: job end processed"}
    assert set(service.sessions.values()) == {"TERMINATED"} and len(service.sessions) == 2

    # A turn that still runs starts one more; the agent stop ends it, and only it.
    with pytest.raises(RuntimeError, match="session has ended"):
        tools["code_interpreter"](code="pass")
    tools["code_interpreter"](code="pass")
    assert "READY" in service.sessions.values()
    stop = OrchAgentStopProcessor(on_stop=stop_sandbox_sessions)
    detail = OrchAgentStopEventDetail("w", "j", "a", AgentInstanceStatus.STOPPED)
    with mock.patch.multiple(
        "agent_builder_sdk.notification.processors",
        get_subagent_instances=mock.Mock(return_value=[]),
        shutdown_base_orchestrator_agent_instance=mock.Mock(),
    ):
        await stop.process(Notification(NotificationType.ORCH_AGENT_STOP_EVENT, detail))
    assert set(service.sessions.values()) == {"TERMINATED"}
    assert service.names().count("StopCodeInterpreterSession") == 3


@pytest.mark.parametrize("failure, calls", [
    (error("ThrottlingException"), 2),
    (EndpointConnectionError(endpoint_url="x"), 2),
    (RuntimeError("the credentials are expired"), 2),
    (error("ResourceNotFoundException"), 1),  # it has ended already
])
async def test_a_failed_stop_is_logged_and_tried_again(tools, service, caplog, failure, calls):
    tools["code_interpreter"](code="pass")
    service.fail_with = {"StopCodeInterpreterSession": failure}
    await stop_sandbox_sessions()
    assert ("Could not stop sandbox session" in caplog.text) == (calls == 2)
    service.fail_with = {}
    await stop_sandbox_sessions("FAILED")
    assert service.names().count("StopCodeInterpreterSession") == calls


async def test_the_stop_does_not_block_the_event_loop(tools, service):
    tools["code_interpreter"](code="pass")
    threads = []
    service.stop_code_interpreter_session = lambda **_: threads.append(threading.current_thread())
    await stop_sandbox_sessions()
    assert threads and threads[0] is not threading.current_thread()


async def test_tool_calls_that_fill_the_thread_pool_do_not_delay_the_stop(tools, service):
    tools["code_interpreter"](code="pass")
    release = threading.Event()
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
    busy = asyncio.create_task(asyncio.to_thread(release.wait, 10))
    await asyncio.sleep(0)
    try:
        await asyncio.wait_for(stop_sandbox_sessions(), timeout=5)
    finally:
        release.set()
        await busy
    assert set(service.sessions.values()) == {"TERMINATED"}


def test_the_wait_for_background_code_holds_no_thread(tools):
    """Strands runs a tool in the event loop only when it sees a coroutine function."""
    assert asyncio.iscoroutinefunction(tools["check_code_status"]._tool_func)


def test_settings_from_the_environment(service, work, monkeypatch):
    monkeypatch.setenv("ATX_CODE_INTERPRETER_ID", "my_interpreter-AbCdEf1234")
    monkeypatch.setenv("ATX_CODE_INTERPRETER_SESSION_TIMEOUT_SECONDS", "28800")
    tool = create_code_interpreter_tools(str(work))[0]
    assert "no internet access" not in tool.tool_spec["description"]
    assert "28800 seconds" in tool.tool_spec["description"]
    tool(code="pass")
    assert service.requests[0] == ("StartCodeInterpreterSession", {
        "codeInterpreterIdentifier": "my_interpreter-AbCdEf1234", "sessionTimeoutSeconds": 28800,
    })


def test_default_settings(tools, service, work):
    descriptions = {name: t.tool_spec["description"] for name, t in tools.items()}
    assert "no internet access and no AWS credentials" in descriptions["code_interpreter"]
    for name in ("stage_file_to_sandbox", "stage_file_from_sandbox"):
        assert str(work) in descriptions[name]
    tools["code_interpreter"](code="pass")
    assert service.requests[0][1] == {
        "codeInterpreterIdentifier": "aws.codeinterpreter.v1", "sessionTimeoutSeconds": 900,
    }


def test_an_old_boto3_fails_when_the_agent_is_built(service, work, monkeypatch):
    failure = UnknownServiceError(service_name="bedrock-agentcore", known_service_names="a, b")
    monkeypatch.setattr(code_interpreter_tool, "_client", mock.Mock(side_effect=failure))
    with pytest.raises(RuntimeError, match="need boto3 1.39.8 or later"):
        create_code_interpreter_tools(str(work))


@pytest.mark.parametrize("value", ["0", "28801", "15m", "-1", "1.5"])
def test_a_bad_session_timeout_fails_when_the_agent_is_built(service, work, monkeypatch, value):
    monkeypatch.setenv("ATX_CODE_INTERPRETER_SESSION_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError, match="must be 1 to 28800"):
        create_code_interpreter_tools(str(work))


@pytest.fixture
def send(monkeypatch):
    """The real client, with a service that answers each request with status 500."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setattr(code_interpreter_tool, "_open_sessions", {"s": "aws.codeinterpreter.v1"})
    monkeypatch.setattr("botocore.retries.standard.time.sleep", lambda _: None, raising=False)
    monkeypatch.setattr("botocore.endpoint.time.sleep", lambda _: None)
    code_interpreter_tool._client.cache_clear()
    reply = AWSResponse("https://x", 500, {}, mock.Mock(stream=lambda: iter([b"{}"])))
    with mock.patch("botocore.httpsession.URLLib3Session.send", return_value=reply) as send:
        yield send
    code_interpreter_tool._client.cache_clear()


def test_a_failed_run_is_not_sent_again(send, work):
    """A second InvokeCodeInterpreter request would run the code a second time."""
    sandbox = code_interpreter_tool._Sandbox("aws.codeinterpreter.v1", 900)
    sandbox._session_id = "s"
    with pytest.raises(ClientError):
        sandbox.call("executeCode", {"code": "1", "language": "python"})
    urls = [call.args[0].url for call in send.call_args_list]
    assert sum("/tools/invoke" in url for url in urls) == 1
    assert all(url.startswith("https://bedrock-agentcore.us-west-2.") for url in urls)


async def test_a_failed_stop_is_sent_again(send):
    await stop_sandbox_sessions()
    assert send.call_count == 3


def test_the_skill_names_only_tools_that_exist(tools):
    skill = Skill.from_file(SKILLS_DIR / "sandbox-compute", strict=True)
    assert skill.name == "sandbox-compute"
    called = set(re.findall(r"`(\w+)\(", skill.instructions))
    assert called and called <= tools.keys()
    assert tools.keys() <= set(re.findall(r"\w+", skill.instructions))


def test_tool_specs_describe_each_parameter(tools):
    for t in tools.values():
        for name, schema in t.tool_spec["inputSchema"]["json"]["properties"].items():
            assert not schema["description"].startswith("Parameter "), f"{t.tool_name}.{name}"
        json.dumps(t.tool_spec)
