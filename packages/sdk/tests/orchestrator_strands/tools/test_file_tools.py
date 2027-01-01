# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The file tools, with the real ArtifactStore on a stub client and stub HTTP."""

import asyncio
import json
import os
import runpy
from io import BytesIO
from pathlib import Path
from typing import Any, Iterator, Optional
from unittest import mock

import pytest
import requests
from botocore.exceptions import ClientError
from strands import Agent
from strands.models.model import Model
from urllib3 import HTTPResponse

from agent_builder_sdk.agentic_framework.common import calculate_digest
from agent_builder_sdk.orchestrator_strands.conversation.file_repository import (
    FileMultiSourceConversationRepository,
)
from agent_builder_sdk.orchestrator_strands.tools import file_tools
from agent_builder_sdk.orchestrator_strands.tools.file_tools import (
    download_artifact_to_file,
    upload_file_as_artifact,
)
from agent_builder_sdk.server.agent_runtime_server import AgentRuntimeServer
from agent_builder_sdk.util import paths

ACCESS_DENIED = "<Error><Code>AccessDenied</Code><Message>no</Message></Error>"


class FakeStore:
    """The service client and the bucket behind its presigned URLs."""

    def __init__(self) -> None:
        self.client = mock.Mock()
        self.client.create_artifact_upload_url.return_value = {
            "artifactId": "art-1",
            "s3preSignedUrl": "https://bucket/put?X-Amz-Signature=abc",
            "requestHeaders": {},
        }
        self.metadata: dict[str, Any] = {
            "artifactId": "art-1",
            "fileMetadata": {"path": "in/data.csv"},
        }
        self.client.get_artifact_metadata.side_effect = lambda **_: {"artifact": self.metadata}
        self.client.create_artifact_download_url.side_effect = lambda **_: {
            "s3preSignedUrl": "https://bucket/get",
            "requestHeaders": {},
            "artifact": self.metadata,
        }
        self.status, self.reply = 200, b""
        self.uploaded: list[bytes] = []
        self.before_get = lambda: None

    def put(self, _session: Any, _url: str, data: Any, **_: Any) -> requests.Response:
        self.uploaded.append(data if isinstance(data, bytes) else data.read())
        return self._response()

    def get(self, _session: Any, _url: str, **_: Any) -> requests.Response:
        self.before_get()
        return self._response()

    def _response(self) -> requests.Response:
        response = requests.Response()
        response.status_code = self.status
        response.raw = HTTPResponse(
            BytesIO(self.reply),
            headers={"Content-Length": str(len(self.reply))},
            preload_content=False,
        )
        return response


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(file_tools, "_ROOT", str(root))
    monkeypatch.setattr(paths, "_protected", set())
    return root


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeStore]:
    fake = FakeStore()
    context = mock.Mock(workspace_id="w", job_id="j", agent_instance_id="a")
    monkeypatch.setattr(file_tools, "get_agentic_api_client", lambda: fake.client)
    monkeypatch.setattr(file_tools, "get_agent_context_from_env", lambda: context)
    monkeypatch.setattr(requests.Session, "put", lambda *a, **k: fake.put(*a, **k))
    monkeypatch.setattr(requests.Session, "get", lambda *a, **k: fake.get(*a, **k))
    with mock.patch(
        "agent_builder_sdk.agentic_framework.agentic_api_helper.retrieve_auth_token",
        return_value="token",
    ):
        yield fake


def write_file(**kwargs: Any) -> str:
    return asyncio.run(file_tools.write_file(**kwargs))


def upload(path: Any, **kwargs: Any) -> dict[str, Any]:
    return upload_file_as_artifact(
        file_path=str(path), category_type="AGENT_OUTPUT", file_type="TXT", **kwargs
    )


def download(output_dir: Any, **kwargs: Any) -> dict[str, Any]:
    return download_artifact_to_file(artifact_id="art-1", output_dir=str(output_dir), **kwargs)


# write_file


def test_write_append_and_replace(root: Path) -> None:
    target = root / "a" / "b" / "report.txt"

    assert write_file(path=str(target), content="one'\"$\n") == (
        f"Wrote 7 bytes to {target} (file is now 7 bytes)."
    )
    assert write_file(path=str(target), content="é", append=True) == (
        f"Appended 2 bytes to {target} (file is now 9 bytes)."
    )
    assert target.read_text(encoding="utf-8") == "one'\"$\né"

    write_file(path=str(target), content="new")
    assert target.read_text() == "new"


def test_append_creates_a_missing_file(root: Path) -> None:
    write_file(path=str(root / "new.txt"), content="x", append=True)
    assert (root / "new.txt").read_text() == "x"


def test_write_limit_counts_utf8_bytes(root: Path) -> None:
    limit = file_tools._MAX_WRITE_BYTES
    result = write_file(path=str(root / "big"), content="é" * (limit // 2) + "a")

    assert result.startswith("Error:") and "append=True" in result
    assert not (root / "big").exists()
    assert write_file(path=str(root / "big"), content="a" * limit).startswith("Wrote")


def test_invalid_unicode_is_an_error(root: Path) -> None:
    assert "not valid Unicode" in write_file(path=str(root / "f"), content="a\ud83d")
    assert os.listdir(root) == []


class OneTurn(Model):
    """A model that makes all ``calls`` to write_file in its first turn."""

    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.calls = calls

    def update_config(self, **_: Any) -> None: ...

    def get_config(self) -> dict[str, Any]:
        return {}

    async def structured_output(self, *_: Any, **__: Any) -> Any:
        yield {}

    async def stream(self, messages: Any, *_: Any, **__: Any) -> Any:
        calls, self.calls = self.calls, []
        yield {"messageStart": {"role": "assistant"}}
        for i, call in enumerate(calls):
            use = {"name": "write_file", "toolUseId": f"t{i}"}
            yield {"contentBlockStart": {"start": {"toolUse": use}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(call)}}}}
            yield {"contentBlockStop": {}}
        if not calls:
            yield {"contentBlockDelta": {"delta": {"text": "done"}}}
            yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use" if calls else "end_turn"}}


def test_sections_written_in_one_turn_stay_in_order(root: Path) -> None:
    target = root / "f"
    for _ in range(20):
        calls = [
            {"path": str(target), "content": letter * 2000, "append": letter != "A"}
            for letter in "ABCD"
        ]
        Agent(model=OneTurn(calls), tools=[file_tools.write_file], callback_handler=None)("go")
        assert target.read_text() == "".join(letter * 2000 for letter in "ABCD")


# the path guard, through every tool


REFUSED = [
    ("/etc/hostname", "not an absolute path under"),
    ("relative.txt", "not an absolute path under"),
    ("", "not an absolute path under"),
    ("{root}-sibling/f", "not an absolute path under"),
    ("{root}/../escape.txt", "'..' part"),
    ("{root}/a/../b.txt", "'..' part"),
    ("{root}/a\0b", "NUL byte"),
    ("{root}", "is a directory"),
    ("{root}/sub/", "is a directory"),
]


@pytest.mark.parametrize(("path", "reason"), REFUSED)
def test_refused_paths(root: Path, store: FakeStore, path: str, reason: str) -> None:
    path = path.format(root=root)

    written = write_file(path=path, content="x")
    assert written.startswith("Error:") and reason in written
    uploaded = upload(path)
    assert uploaded["success"] is False and reason in uploaded["error"]
    assert os.listdir(root) == [] and os.listdir(root.parent) == ["root"]
    store.client.create_artifact_upload_url.assert_not_called()


@pytest.mark.parametrize("output_dir", ["/etc", "out", "{root}/../out", "{root}/a\0b"])
def test_refused_output_dirs(root: Path, store: FakeStore, output_dir: str) -> None:
    result = download(output_dir.format(root=root))

    assert result["success"] is False
    assert os.listdir(root) == [] and os.listdir(root.parent) == ["root"]
    store.client.create_artifact_download_url.assert_not_called()


def test_symlinks_are_refused(root: Path, store: FakeStore) -> None:
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "data.csv").write_text("keep")
    (root / "dir").symlink_to(outside)
    (root / "file").symlink_to(outside / "data.csv")

    for path in (root / "dir" / "data.csv", root / "file"):
        assert "symlink" in write_file(path=str(path), content="x")
        assert "symlink" in write_file(path=str(path), content="x", append=True)
        assert "symlink" in upload(path)["error"]
    assert "symlink" in download(root / "dir")["error"]
    assert (outside / "data.csv").read_text() == "keep"
    assert os.listdir(outside) == ["data.csv"]
    assert store.uploaded == []


def test_a_directory_swapped_for_a_symlink_after_the_check(
    root: Path, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "f.txt").write_text("secret")
    (root / "dir").mkdir()
    (root / "dir" / "f.txt").write_text("mine")
    real_open = os.open

    def swap_then_open(path: Any, *args: Any, **kwargs: Any) -> int:
        if path == "dir" and not (root / "dir").is_symlink():
            (root / "dir").rename(root / "moved")
            (root / "dir").symlink_to(outside)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(paths.os, "open", swap_then_open)
    result = upload(root / "dir" / "f.txt")

    assert (root / "dir").is_symlink()
    assert "symlink" in result["error"] and store.uploaded == []


def test_a_file_swapped_after_the_open_is_not_uploaded(root: Path, store: FakeStore) -> None:
    source = root / "f.txt"
    source.write_text("mine")
    (root.parent / "secret").write_text("secret")
    digest = file_tools.calculate_file_digest

    def swap_then_digest(path: str) -> str:
        source.unlink()
        source.symlink_to(root.parent / "secret")
        return digest(path)

    with mock.patch.object(file_tools, "calculate_file_digest", swap_then_digest):
        assert upload(source)["success"] is True
    assert store.uploaded == [b"mine"]


def test_a_directory_swapped_during_a_download(root: Path, store: FakeStore) -> None:
    outside = root.parent / "outside"
    outside.mkdir()

    def swap() -> None:
        (root / "out").rename(root / "moved")
        (root / "out").symlink_to(outside)

    store.reply, store.before_get = b"data", swap
    download(root / "out")

    assert os.listdir(outside) == []
    assert (root / "moved" / "data.csv").read_bytes() == b"data"


def test_fifo_and_directory_are_refused_without_blocking(
    root: Path, store: FakeStore
) -> None:
    os.mkfifo(root / "fifo")
    (root / "dir").mkdir()
    reader = os.open(root / "fifo", os.O_RDONLY | os.O_NONBLOCK)
    try:
        for name in ("fifo", "dir"):
            assert write_file(path=str(root / name), content="x").startswith("Error:")
            assert upload(root / name)["success"] is False
        assert "not a regular file" in write_file(path=str(root / "fifo"), content="x")
    finally:
        os.close(reader)
    assert store.uploaded == []


def test_runtime_state_is_refused(root: Path, store: FakeStore) -> None:
    repository = FileMultiSourceConversationRepository(storage_dir=str(root / "agent"))
    state = Path(repository.storage_dir) / "conversations.json"
    state.write_text("{}")

    assert "runtime state" in write_file(path=str(state), content="x")
    assert "runtime state" in upload(state)["error"]
    assert "runtime state" in download(root / "agent")["error"]
    assert state.read_text() == "{}"
    assert write_file(path=str(root / "agent-report.txt"), content="x").startswith("Wrote")


def test_default_runtime_state() -> None:
    fresh = runpy.run_path(paths.__file__)
    for path in (
        "/tmp/agent_runtime/agent/x.json",
        "/tmp/orchestrator_agent/conversations.json",
        "/tmp/sub_agent/x",
        "/tmp/agent_state/x",
        "/tmp/agent_queue/x",
        "/tmp/agent_responses/x",
        "/tmp/atx-mcp-server.log",
        "/tmp/qt-mcp-server.log",
    ):
        with pytest.raises(ValueError, match="runtime state"):
            with fresh["open_parent"](path, "/tmp"):
                pass
    assert os.path.realpath(os.path.expanduser("~/.aws")) in fresh["_protected"]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize("queue_dir", [None, "old-queue"])
def test_server_storage_is_refused(root: Path, queue_dir: Optional[str]) -> None:
    server = AgentRuntimeServer(
        agent_factory=mock.Mock(),
        storage_dir=str(root / "runtime"),
        queue_storage_path=str(root / queue_dir) if queue_dir else None,
    )
    for folder in (server.storage_dir, server.queue_storage_path):
        assert "runtime state" in write_file(path=os.path.join(folder, "f"), content="x")


# upload_file_as_artifact


@pytest.mark.parametrize("name", ["report.txt", "a b'\"$;&\n ü.txt", "-rf", ".hidden", "x" * 255])
def test_upload(root: Path, store: FakeStore, name: str) -> None:
    (root / name).write_bytes(b"content")

    assert upload(root / name) == {"success": True, "artifact_id": "art-1", "file_size": 7}

    assert store.uploaded == [b"content"]
    request = store.client.create_artifact_upload_url.call_args.kwargs
    assert request["contentDigest"] == {"sha256": calculate_digest(b"content")}
    assert request["fileMetadata"] == {"path": name}
    assert request["visibility"] == "INTERNAL"
    assert store.client.complete_artifact_upload.call_args.kwargs["artifactId"] == "art-1"


def test_upload_passes_the_options_on(root: Path, store: FakeStore) -> None:
    (root / "r.html").write_text("")
    result = upload_file_as_artifact(
        file_path=str(root / "r.html"),
        category_type="CUSTOMER_OUTPUT",
        file_type="HTML",
        visibility="EXTERNAL",
        label="Report",
        description="All tables",
        plan_step_id="step-1",
    )

    assert result["success"] is True and store.uploaded == [b""]
    request = store.client.create_artifact_upload_url.call_args.kwargs
    assert request["artifactReference"] == {
        "artifactType": {"categoryType": "CUSTOMER_OUTPUT", "fileType": "HTML"}
    }
    assert request["visibility"] == "EXTERNAL"
    assert request["label"] == "Report"
    assert request["fileMetadata"] == {"path": "r.html", "description": "All tables"}
    assert request["planStepId"] == "step-1"


def test_upload_of_a_file_over_the_limit(root: Path, store: FakeStore) -> None:
    with open(root / "big", "wb") as big:
        big.truncate(file_tools._MAX_UPLOAD_BYTES + 1)  # sparse: takes no space

    assert "over the 5368709120 bytes" in upload(root / "big")["error"]
    store.client.create_artifact_upload_url.assert_not_called()


def test_upload_of_a_missing_file(root: Path, store: FakeStore) -> None:
    assert "No such file" in upload(root / "none" / "f")["error"]
    assert not (root / "none").exists()


def test_a_failed_upload_hides_the_raw_reply(root: Path, store: FakeStore) -> None:
    (root / "f").write_text("x")
    store.status, store.reply = 403, b"<html>X-Amz-Security-Token=secret</html>"

    result = upload(root / "f")

    assert result["success"] is False
    assert "403" in result["error"] and "secret" not in result["error"]
    store.client.complete_artifact_upload.assert_not_called()


def test_a_customer_bucket_failure_has_a_message_for_the_customer(
    root: Path, store: FakeStore
) -> None:
    (root / "f").write_text("x")
    store.metadata["storedInAtxBucket"] = False
    store.status, store.reply = 403, ACCESS_DENIED.encode()

    for result in (upload(root / "f"), download(root / "out")):
        assert result["success"] is False and result["is_user_error"] is True
        assert result["customer_facing_message"].startswith("Access was denied")


# download_artifact_to_file


def test_download(root: Path, store: FakeStore) -> None:
    store.reply = b"a,b\n"
    target = root / "in" / "1" / "data.csv"

    assert download(root / "in" / "1") == {
        "success": True,
        "artifact_id": "art-1",
        "file_path": str(target),
        "file_size": 4,
    }
    assert target.read_bytes() == b"a,b\n"
    assert os.listdir(root) == ["in"]  # no staging directory is left
    request = store.client.create_artifact_download_url.call_args.kwargs
    assert request["visibility"] == "INTERNAL"

    store.reply = b"new"
    assert download(root / "in" / "1", visibility="EXTERNAL")["file_size"] == 3
    assert target.read_bytes() == b"new"
    request = store.client.create_artifact_download_url.call_args.kwargs
    assert request["visibility"] == "EXTERNAL"


@pytest.mark.parametrize(
    ("stored", "name"),
    [("../../etc/passwd", "passwd"), ("a b'\"$;\n ü.csv", "a b'\"$;\n ü.csv"), ("x/..", "art-1")],
)
def test_download_keeps_odd_names_in_the_directory(
    root: Path, store: FakeStore, stored: str, name: str
) -> None:
    store.metadata["fileMetadata"] = {"path": stored}
    assert download(root / "in")["file_path"] == str(root / "in" / name)
    assert os.listdir(root / "in") == [name]


def test_download_replaces_a_symlink_and_keeps_its_target(root: Path, store: FakeStore) -> None:
    (root.parent / "victim").write_text("keep")
    (root / "data.csv").symlink_to(root.parent / "victim")
    store.reply = b"data"

    assert download(root)["success"] is True
    assert (root.parent / "victim").read_text() == "keep"
    assert (root / "data.csv").read_bytes() == b"data" and not (root / "data.csv").is_symlink()


def test_a_failed_download_leaves_no_file(root: Path, store: FakeStore) -> None:
    store.status, store.reply = 404, b"gone"

    assert download(root / "in")["success"] is False
    assert os.listdir(root / "in") == [] and os.listdir(root) == ["in"]


def test_a_service_error_is_a_result(store: FakeStore, root: Path) -> None:
    store.client.get_artifact_metadata.side_effect = ClientError(
        {"Error": {"Code": "ResourceNotFoundException", "Message": "no artifact"}}, "Get"
    )
    assert "ResourceNotFoundException" in download(root)["error"]


# the tools as the model sees them


def test_specs_and_a_call_through_strands(root: Path, store: FakeStore) -> None:
    schema = upload_file_as_artifact.tool_spec["inputSchema"]["json"]
    assert set(schema["required"]) == {"file_path", "category_type", "file_type"}
    assert "CUSTOMER_OUTPUT" in json.dumps(schema["properties"]["category_type"])
    assert file_tools.write_file.tool_name == "write_file"

    (root / "f").write_text("x")
    call = {
        "toolUseId": "t",
        "name": "upload_file_as_artifact",
        "input": {"file_path": str(root / "f"), "category_type": "STATE", "file_type": "TXT"},
    }

    async def run() -> Any:
        return [event async for event in upload_file_as_artifact.stream(call, {})][-1]

    (block,) = asyncio.run(run())["tool_result"]["content"]
    assert json.loads(block["text"])["artifact_id"] == "art-1"
