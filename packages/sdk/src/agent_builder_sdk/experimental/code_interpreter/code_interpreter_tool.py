# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tools that run Python in an Amazon Bedrock AgentCore Code Interpreter sandbox.

The tools of one agent share one sandbox session. It starts at the first call and ends at its
timeout or when ``stop_sandbox_sessions`` runs. Its files and variables end with it.
"""

import asyncio
import base64
import functools
import hashlib
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional

import boto3
from botocore.config import Config
from botocore.eventstream import InvalidPayloadLength, ParserError
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ReadTimeoutError,
    UnknownServiceError,
)
from strands.tools import tool
from urllib3.exceptions import HTTPError

from agent_builder_sdk.experimental.work_dir import DEFAULT_WORK_DIR, path_in
from agent_builder_sdk.util.decorators import experimental
from agent_builder_sdk.util.redact import env_secrets, scrub

logger = logging.getLogger(__name__)

ENV_KEY_INTERPRETER_ID = "ATX_CODE_INTERPRETER_ID"
ENV_KEY_SESSION_TIMEOUT = "ATX_CODE_INTERPRETER_SESSION_TIMEOUT_SECONDS"
_DEFAULT_INTERPRETER_ID = "aws.codeinterpreter.v1"
_MAX_SESSION_SECONDS = 28800  # the limit of the service

_CALL_TIMEOUT_SECONDS = 120
_MAX_WAIT_SECONDS = 300
_POLL_SECONDS = 3
_MAX_OUTPUT_CHARS = 20_000
_MAX_PRINTED_CHARS = 10_000_000  # stops a print loop without end
# A file leaves the sandbox as base64 in one event, and botocore refuses an event over 24 MiB.
_MAX_FILE_BYTES = 16 * 1024 * 1024

_NO_ANSWER = (
    "No complete answer came from the sandbox. The code may have run, or may still be running: "
    "check what it did before you run it again. code_interpreter waits 2 minutes, so use "
    "run_code_async for code that takes longer."
)

# The sessions that this process started and that have not ended, with their interpreter.
_open_sessions: Dict[str, str] = {}


@functools.lru_cache(maxsize=None)
def _client(attempts: int = 3, read_timeout: int = 10) -> Any:
    config = Config(
        connect_timeout=5,
        read_timeout=read_timeout,
        retries={"mode": "standard", "total_max_attempts": attempts},
    )
    region = os.getenv("AWS_REGION") or "us-east-1"
    return boto3.client("bedrock-agentcore", region_name=region, config=config)


def _not_found(error: ClientError) -> bool:
    return str(error.response["Error"]["Code"]).lower() == "resourcenotfoundexception"


def _clip(text: str) -> str:
    """Redact credentials, cut the middle out of long text, and replace characters that cannot be
    stored as UTF-8."""
    text, secrets = text.encode("utf-8", "replace").decode("utf-8"), env_secrets()
    if len(text) <= _MAX_OUTPUT_CHARS:
        return scrub(text, secrets)
    half = _MAX_OUTPUT_CHARS // 2
    # Twice the part that stays, so that a credential at the cut is redacted whole.
    start, end = scrub(text[: 2 * half], secrets), scrub(text[-2 * half :], secrets)
    return f"{start[:half]}\n[{len(text) - 2 * half} characters left out]\n{end[-half:]}"


def _block_text(block: Dict[str, Any]) -> str:
    if block.get("type") == "image":
        return "[image left out: save it to a file and copy it with stage_file_from_sandbox]"
    return block.get("text") or ""


def _read(stream: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Read the whole answer of one InvokeCodeInterpreter request."""
    deadline = time.monotonic() + _CALL_TIMEOUT_SECONDS
    texts: List[str] = []
    resources: List[Dict[str, Any]] = []
    answer: Dict[str, Any] = {"resources": resources, "task": {}, "failed": False}
    received = False
    for event in stream:
        if time.monotonic() > deadline:
            raise RuntimeError(_NO_ANSWER)
        if "result" not in event:
            continue
        received = True
        result = event["result"]
        texts += [text for text in map(_block_text, result["content"]) if text]
        resources += [block["resource"] for block in result["content"] if "resource" in block]
        answer["task"] = result.get("structuredContent") or answer["task"]
        answer["failed"] = answer["failed"] or bool(result.get("isError"))
        if sum(map(len, texts)) > _MAX_PRINTED_CHARS:
            raise RuntimeError("The code prints too much. Write the data to a file instead.")
    if not received:
        raise RuntimeError(_NO_ANSWER)
    answer["text"] = _clip("\n".join(texts))
    return answer


class _Sandbox:
    """One session at a time. A call after its end fails, and the next one starts a new session."""

    def __init__(self, interpreter_id: str, session_seconds: int) -> None:
        self._interpreter_id = interpreter_id
        self._session_seconds = session_seconds
        self._session_id: Optional[str] = None
        self._lock = threading.Lock()

    def _start(self) -> str:
        with self._lock:
            if self._session_id is None:
                self._session_id = _client().start_code_interpreter_session(
                    codeInterpreterIdentifier=self._interpreter_id,
                    sessionTimeoutSeconds=self._session_seconds,
                )["sessionId"]
                _open_sessions[self._session_id] = self._interpreter_id
                logger.info("Started sandbox session %s", self._session_id)
            return self._session_id

    def call(self, name: str, arguments: Dict[str, Any], start: bool = True) -> Dict[str, Any]:
        """Call an InvokeCodeInterpreter tool and return its answer.

        Raises:
            RuntimeError: The session has ended, there is none and ``start`` is False, or no
                complete answer came. In the last case the code may have run.
        """
        session_id = self._start() if start else self._session_id
        if session_id is None:
            raise RuntimeError(
                "This agent has no open sandbox session. Its last one has ended or the agent was "
                "started again, so the files and the running code of that session are lost."
            )
        # One attempt: a second InvokeCodeInterpreter request would run the code a second time.
        client = _client(attempts=1, read_timeout=_CALL_TIMEOUT_SECONDS)
        try:
            response = client.invoke_code_interpreter(
                codeInterpreterIdentifier=self._interpreter_id,
                sessionId=session_id,
                name=name,
                arguments=arguments,
            )
            return _read(response["stream"])
        except ClientError as e:
            if not self._has_ended(session_id, e):
                raise
            with self._lock:
                if self._session_id == session_id:
                    self._session_id = None
            _open_sessions.pop(session_id, None)
            raise RuntimeError(
                "The sandbox session has ended, and its files, variables and running code with it. "
                "The next call starts an empty session: stage your files again first."
            ) from e
        except InvalidPayloadLength as e:
            raise RuntimeError(
                f"The answer of the sandbox is too large. A file can have {_MAX_FILE_BYTES} bytes."
            ) from e
        except (ReadTimeoutError, ConnectionClosedError, HTTPError, ParserError) as e:
            raise RuntimeError(_NO_ANSWER) from e

    def _has_ended(self, session_id: str, error: ClientError) -> bool:
        try:
            session = _client().get_code_interpreter_session(
                codeInterpreterIdentifier=self._interpreter_id, sessionId=session_id
            )
            return session.get("status") == "TERMINATED"
        except ClientError as e:
            return _not_found(e) or _not_found(error)
        except BotoCoreError:
            return False


def _stop(session_id: str, interpreter_id: str) -> None:
    try:
        _client().stop_code_interpreter_session(
            codeInterpreterIdentifier=interpreter_id, sessionId=session_id
        )
    except Exception as e:
        if not (isinstance(e, ClientError) and _not_found(e)):
            logger.warning("Could not stop sandbox session %s: %s", session_id, e)
            return
    _open_sessions.pop(session_id, None)
    logger.info("Stopped sandbox session %s", session_id)


async def stop_sandbox_sessions(job_status: Optional[str] = None) -> None:
    """Stop every open sandbox session of this process. A session costs money until it ends.

    Takes the arguments of both cleanup callbacks, so pass it to both::

        AgentRuntimeServer(
            agent_factory,
            notification_processors={
                NotificationType.JOB_STATUS_CHANGE: JobStatusProcessor(
                    on_job_end=stop_sandbox_sessions
                ),
                NotificationType.ORCH_AGENT_STOP_EVENT: OrchAgentStopProcessor(
                    on_stop=stop_sandbox_sessions
                ),
            },
        )

    It is safe to call more than once. A tool call that runs in a stopped session fails, and a later
    tool call starts a new session. A session that is just starting is not stopped. An error is
    logged. Each session that is not stopped ends at its timeout.

    Args:
        job_status: The status that ``on_job_end`` passes. Not used.
    """
    sessions = list(_open_sessions.items())
    if not sessions:
        return
    # Not the default thread pool: tool calls that take long can fill it, and the callback has 10 s.
    pool = ThreadPoolExecutor(len(sessions))
    try:
        loop = asyncio.get_running_loop()
        await asyncio.gather(*(loop.run_in_executor(pool, _stop, *item) for item in sessions))
    finally:
        pool.shutdown(wait=False)


def _session_seconds() -> int:
    value = os.getenv(ENV_KEY_SESSION_TIMEOUT) or "900"
    if not value.isdecimal() or not 1 <= int(value) <= _MAX_SESSION_SECONDS:
        raise ValueError(
            f"{ENV_KEY_SESSION_TIMEOUT} must be 1 to {_MAX_SESSION_SECONDS}, not {value!r}"
        )
    return int(value)


def _check_sandbox_path(path: str) -> None:
    if not path or path.startswith("/") or ".." in PurePosixPath(path).parts:
        raise ValueError(
            f"{path!r} must be relative to the current folder of the sandbox, without '..'"
        )


def _output(text: str, failed: bool) -> Dict[str, Any]:
    status = "error" if failed else "success"
    return {"status": status, "content": [{"text": text or "(no output)"}]}


def create_code_interpreter_tools(work_dir: str = DEFAULT_WORK_DIR) -> List[Any]:
    """Build the sandbox tools of one agent.

    ``code_interpreter`` runs Python, ``run_code_async`` and ``check_code_status`` run it in the
    background, and ``stage_file_to_sandbox`` and ``stage_file_from_sandbox`` copy files between the
    sandbox and one folder of the agent container.

    The default interpreter, ``aws.codeinterpreter.v1``, is in the Sandbox network mode: no internet
    access, no AWS credentials. To use your own interpreter, set ``ATX_CODE_INTERPRETER_ID``. Its
    network mode and execution role then decide what the code can reach.
    ``ATX_CODE_INTERPRETER_SESSION_TIMEOUT_SECONDS`` sets how long a session lives (default 900, at
    most 28800). Raise it for background code that runs longer.

    The agent's role needs ``bedrock-agentcore:StartCodeInterpreterSession``,
    ``InvokeCodeInterpreter``, ``GetCodeInterpreterSession`` and ``StopCodeInterpreterSession``.

    Args:
        work_dir: The folder whose files the model can copy to the sandbox and where it can write
            files from the sandbox. It is created if it is missing. Keep credentials and the agent's
            own storage out of it.

    Raises:
        ValueError: The session timeout variable is not a number from 1 to 28800.
        RuntimeError: boto3 is too old to know the service.
    """
    interpreter_id = os.getenv(ENV_KEY_INTERPRETER_ID) or _DEFAULT_INTERPRETER_ID
    session_seconds = _session_seconds()
    sandbox = _Sandbox(interpreter_id, session_seconds)
    try:
        _client()
    except UnknownServiceError as e:
        raise RuntimeError("The code-interpreter tools need boto3 1.39.8 or later") from e
    Path(work_dir).mkdir(parents=True, exist_ok=True)
    root = Path(work_dir).resolve()
    network = (
        "It has no internet access and no AWS credentials."
        if interpreter_id == _DEFAULT_INTERPRETER_ID
        else "Its internet access and AWS credentials depend on how this agent was set up."
    )

    @tool(
        description=(
            "Run Python in an isolated sandbox with pandas, numpy and pyarrow, and return what it "
            f"prints. {network} Variables and files stay for the next call, until the session ends "
            f"after {session_seconds} seconds. It sees only files that stage_file_to_sandbox "
            "copied or that it wrote itself. Use run_code_async for code that takes over 2 minutes."
        )
    )
    @experimental("Runs code in an AgentCore Code Interpreter sandbox.")
    def code_interpreter(code: str) -> Dict[str, Any]:
        """Run Python in the sandbox.

        Args:
            code: The Python code to run. Print what you need to see.
        """
        result = sandbox.call("executeCode", {"code": code, "language": "python"})
        return _output(result["text"], result["failed"])

    @tool
    @experimental("Runs code in an AgentCore Code Interpreter sandbox.")
    def run_code_async(code: str) -> str:
        """Start Python code in the sandbox that takes over 2 minutes, and return its task_id.

        Get the result with check_code_status. The code runs as a program of its own: it sees the
        files of the sandbox, but not the variables of code_interpreter.

        Args:
            code: The Python program to run. Print the result or write it to a file.
        """
        script = f"run_{uuid.uuid4().hex[:12]}.py"
        result = sandbox.call("writeFiles", {"content": [{"path": script, "text": code}]})
        if not result["failed"]:
            result = sandbox.call("startCommandExecution", {"command": f"python3 {script}"})
        if result["failed"] or not result["task"].get("taskId"):
            raise RuntimeError(f"The code did not start: {result['text']}")
        return f"Started. task_id: {result['task']['taskId']}"

    # Without @experimental: its wrapper hides from Strands that this is a coroutine. A wait in a
    # thread would take one of the few threads that all tool calls of the process share.
    @tool
    async def check_code_status(task_id: str, wait_seconds: int = 60) -> Dict[str, Any]:
        """Wait for code that run_code_async started, and return its output when it has ended.

        Nothing tells you when the code ends, so call this again while it says RUNNING.

        Args:
            task_id: The task_id that run_code_async returned.
            wait_seconds: How long to wait for the end, at most 300.
        """
        deadline = time.monotonic() + min(wait_seconds, _MAX_WAIT_SECONDS)
        while True:
            result = await asyncio.to_thread(
                sandbox.call, "getTask", {"taskId": task_id}, start=False
            )
            task = result["task"]
            if task.get("taskStatus") not in ("submitted", "working"):
                break
            left = deadline - time.monotonic()
            if left <= 0:
                return _output("RUNNING", failed=False)
            await asyncio.sleep(min(_POLL_SECONDS, left))
        status, exit_code = task.get("taskStatus", "failed"), task.get("exitCode")
        parts = [
            _clip(task.get("stdout") or result["text"]),
            f"[stderr]\n{_clip(task['stderr'])}" if task.get("stderr") else "",
            f"[{status}, exit code: {exit_code}]",
        ]
        failed = result["failed"] or status != "completed" or bool(exit_code)
        return _output("\n".join(part for part in parts if part), failed)

    @tool(
        description=(
            f"Copy a file from {root} in the agent container to the sandbox, so that code there "
            "can read it. Files outside that folder are refused. A file can have 16 MiB."
        )
    )
    @experimental("Copies a file to an AgentCore Code Interpreter sandbox.")
    def stage_file_to_sandbox(local_path: str, sandbox_path: str) -> str:
        """Copy a file to the sandbox.

        Args:
            local_path: The file in the agent container, absolute or relative to that folder.
            sandbox_path: The path for the sandbox code, relative, for example data/input.csv.
        """
        source = path_in(root, local_path)
        _check_sandbox_path(sandbox_path)
        if not source.is_file():
            raise ValueError(f"{source} is not a file")
        with open(source, "rb") as file:
            data = file.read(_MAX_FILE_BYTES + 1)
        if len(data) > _MAX_FILE_BYTES:
            raise ValueError(f"{source} has over {_MAX_FILE_BYTES} bytes. Copy a part of it")
        result = sandbox.call("writeFiles", {"content": [{"path": sandbox_path, "blob": data}]})
        if result["failed"]:
            raise RuntimeError(f"The sandbox did not write {sandbox_path}: {result['text']}")
        return f"Copied {source} to {sandbox_path} in the sandbox ({len(data)} bytes)"

    @tool(
        description=(
            f"Copy a file that sandbox code wrote to {root} in the agent container, for example to "
            "upload it as an artifact. Returns its size and its base64 SHA-256 digest. Do not "
            "print a file to move it. Paths outside that folder are refused. A file can have "
            "16 MiB."
        )
    )
    @experimental("Copies a file from an AgentCore Code Interpreter sandbox.")
    def stage_file_from_sandbox(sandbox_path: str, local_path: str) -> str:
        """Copy a file out of the sandbox.

        Args:
            sandbox_path: The file in the sandbox, relative, for example out/report.csv.
            local_path: Where to write it, absolute or relative to that folder. An existing file is
                replaced.
        """
        target = path_in(root, local_path)
        _check_sandbox_path(sandbox_path)
        result = sandbox.call("readFiles", {"paths": [sandbox_path]})
        if result["failed"] or len(result["resources"]) != 1:
            raise RuntimeError(f"The sandbox did not return {sandbox_path}: {result['text']}")
        resource = result["resources"][0]
        data = resource["blob"] if "blob" in resource else resource.get("text", "").encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        digest = base64.b64encode(hashlib.sha256(data).digest()).decode()
        return f"Wrote {target} ({len(data)} bytes, base64 SHA-256 {digest})"

    return [
        code_interpreter,
        run_code_async,
        check_code_status,
        stage_file_to_sandbox,
        stage_file_from_sandbox,
    ]
