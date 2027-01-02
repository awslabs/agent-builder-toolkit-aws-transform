# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for checkpoint manager.
"""

import contextlib
import errno
import os
import shutil
import tempfile
import time
import tracemalloc
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Iterator
from unittest.mock import Mock, patch

import pytest

from agent_builder_sdk.agent_state.agent_state import IAgentState
from agent_builder_sdk.checkpoint.checkpoint_manager import CheckpointManager
from agent_builder_sdk.checkpoint.checkpoint_repository import (
    _CHECKPOINT_LABEL_PREFIX,
    _MAX_LIST_CHECKPOINT_PAGES,
    CheckpointRepository,
    create_checkpoint_repository,
)
from agent_builder_sdk.env_var import MAX_ALLOWED_CHECKPOINTS
from agent_builder_sdk.message_queue.local_queue import LocalRequestQueue, LocalResponseStore
from agent_builder_sdk.server.server_models import AgentRuntimeContext


@pytest.fixture
def mock_artifact_store():
    """Mock ArtifactStore for testing."""
    return Mock()


@pytest.fixture
def checkpoint_repository(mock_artifact_store):
    """Create CheckpointRepository with mocked dependencies."""
    with patch(
        "agent_builder_sdk.checkpoint.checkpoint_repository.ArtifactStore",
        return_value=mock_artifact_store,
    ):
        return CheckpointRepository("ws1", "job1", "agent1")


def _refuse_swap(code: int = errno.EXDEV, on_rename: Any = lambda src, dst: None) -> Any:
    """Refuse to move live entries to the backup, so the restore replaces files in place.

    on_rename is called before every other rename.
    """
    real_replace = os.replace

    def replace(src: Any, dst: Any) -> None:
        if Path(dst).parent.name == "backup":
            raise OSError(code, os.strerror(code))
        on_rename(Path(src), Path(dst))
        real_replace(src, dst)

    return patch("agent_builder_sdk.checkpoint.checkpoint_repository.os.replace", replace)


def _write_zip(path: Path, files: Dict[str, str]) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return str(path)


def _files(root: Path) -> Dict[str, str]:
    """The files of a folder, without those that a restore kept aside."""
    return {
        str(p.relative_to(root)): p.read_text()
        for p in root.rglob("*")
        if p.is_file() and ".checkpoint-kept-" not in str(p)
    }


def _kept(root: Path) -> Dict[str, str]:
    """The files that restores kept aside, by their path before the restore."""
    return {
        str(folder.parent.relative_to(root) / p.relative_to(folder)): p.read_text()
        for folder in root.rglob(".checkpoint-kept-*")
        for p in folder.rglob("*")
        if p.is_file()
    }


class DummyState(IAgentState):
    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "IAgentState":
        return DummyState()

    def to_dict(self) -> Dict[str, Any]:
        return {}

    dummy_field: str


@pytest.fixture
def agent_state():
    return DummyState()


@pytest.fixture
def checkpoint_repository_with_object_state_data_type(mock_artifact_store):
    """Create CheckpointRepository with mocked dependencies."""
    with patch(
        "agent_builder_sdk.checkpoint.checkpoint_repository.ArtifactStore",
        return_value=mock_artifact_store,
    ):
        return CheckpointRepository("ws1", "job1", "agent1", auto_check_state_object=True)


@pytest.fixture
def multi_checkpoint_repository(mock_artifact_store):
    """Create CheckpointRepository with multi-checkpoint retention enabled."""
    with patch(
        "agent_builder_sdk.checkpoint.checkpoint_repository.ArtifactStore",
        return_value=mock_artifact_store,
    ):
        return CheckpointRepository("ws1", "job1", "agent1", max_checkpoints=3)


@pytest.fixture
def temp_checkpoint_dir():
    """Create temporary directory with test files."""
    with tempfile.TemporaryDirectory() as temp_dir:
        test_file = Path(temp_dir) / "test.txt"
        test_file.write_text("test content")
        yield temp_dir


class TestCheckpointRepository:
    """Test CheckpointRepository functionality."""

    def test_init(self, checkpoint_repository):
        """Test initialization."""
        assert checkpoint_repository.workspace_id == "ws1"
        assert checkpoint_repository.job_id == "job1"
        assert checkpoint_repository.agent_instance_id == "agent1"
        assert checkpoint_repository.checkpoint_location == "/tmp/agent_state"


class TestCreateCheckpointRepository:
    """Test create_checkpoint_repository function."""

    @patch("agent_builder_sdk.checkpoint.checkpoint_repository.ArtifactStore")
    @patch("agent_builder_sdk.checkpoint.checkpoint_repository.get_agentic_api_client")
    def test_create_with_context(self, mock_get_client, mock_artifact_store_class):
        """Test create_checkpoint_repository with provided context."""
        mock_client = Mock()
        mock_get_client.return_value = mock_client

        context = AgentRuntimeContext(
            workspace_id="test-workspace",
            job_id="test-job",
            agent_instance_id="test-agent",
            initial_auth_token="test-token",
        )

        result = create_checkpoint_repository("/test/path", context)

        assert isinstance(result, CheckpointRepository)
        assert result.workspace_id == "test-workspace"
        assert result.job_id == "test-job"
        assert result.agent_instance_id == "test-agent"
        assert result.checkpoint_location == "/test/path"

    @patch("agent_builder_sdk.checkpoint.checkpoint_repository.ArtifactStore")
    @patch("agent_builder_sdk.checkpoint.checkpoint_repository.get_agentic_api_client")
    @patch("agent_builder_sdk.checkpoint.checkpoint_repository.get_agent_context_from_env")
    def test_create_without_context(
        self, mock_get_env_context, mock_get_client, mock_artifact_store_class
    ):
        """Test create_checkpoint_repository without context (uses env)."""
        mock_client = Mock()
        mock_get_client.return_value = mock_client

        # Mock environment context
        mock_env_context = Mock()
        mock_env_context.workspace_id = "env-workspace"
        mock_env_context.job_id = "env-job"
        mock_env_context.agent_instance_id = "env-agent"
        mock_env_context.authorization_token = "env-token"
        mock_get_env_context.return_value = mock_env_context

        result = create_checkpoint_repository("/test/path", None)

        assert isinstance(result, CheckpointRepository)
        assert result.workspace_id == "env-workspace"
        assert result.job_id == "env-job"
        assert result.agent_instance_id == "env-agent"
        assert result.checkpoint_location == "/test/path"

        # Verify env context was called
        mock_get_env_context.assert_called_once()

    @patch("agent_builder_sdk.checkpoint.checkpoint_repository.ArtifactStore")
    @patch("agent_builder_sdk.checkpoint.checkpoint_repository.get_agentic_api_client")
    def test_create_reads_max_checkpoints_from_env(
        self, mock_get_client, mock_artifact_store_class
    ):
        """Factory wires ATX_MAX_CHECKPOINTS into the repository."""
        mock_get_client.return_value = Mock()
        context = AgentRuntimeContext(
            workspace_id="ws",
            job_id="job",
            agent_instance_id="agent",
            initial_auth_token="token",
        )

        with patch.dict(os.environ, {"ATX_MAX_CHECKPOINTS": "4"}, clear=True):
            result = create_checkpoint_repository("/test/path", context)

        assert result.max_checkpoints == 4
        assert result.multi_checkpoint_enabled is True

    def test_create_checkpoint_success_state_data_type_object(
        self,
        checkpoint_repository_with_object_state_data_type,
        mock_artifact_store,
        temp_checkpoint_dir,
        agent_state,
    ):
        """Test successful checkpoint creation."""
        mock_artifact_store.upload_artifact.return_value = "artifact123"

        artifact_id = checkpoint_repository_with_object_state_data_type.create_checkpoint(
            temp_checkpoint_dir, agent_state=DummyState()
        )

        assert artifact_id == "artifact123"
        mock_artifact_store.upload_artifact.assert_called_once()

    def test_create_checkpoint_success(
        self, checkpoint_repository, mock_artifact_store, temp_checkpoint_dir
    ):
        """Test successful checkpoint creation."""
        mock_artifact_store.upload_artifact.return_value = "artifact123"

        artifact_id = checkpoint_repository.create_checkpoint(temp_checkpoint_dir)

        assert artifact_id == "artifact123"
        mock_artifact_store.upload_artifact.assert_called_once()

    def test_update_checkpoint_success_with_existing_checkpoint(
        self, checkpoint_repository, mock_artifact_store, temp_checkpoint_dir
    ):
        """Test successful checkpoint update with existing checkpoint provided."""
        existing_checkpoint = {"artifactId": "existing123"}
        mock_artifact_store.upload_artifact.return_value = "existing123"

        success = checkpoint_repository.update_checkpoint(
            existing_checkpoint=existing_checkpoint, location=temp_checkpoint_dir
        )

        assert success is True
        mock_artifact_store.upload_artifact.assert_called_once()
        # Should not call list_artifacts when existing_checkpoint is provided
        mock_artifact_store.list_artifacts.assert_not_called()

    def test_update_checkpoint_success_fallback(
        self, checkpoint_repository, mock_artifact_store, temp_checkpoint_dir
    ):
        """Test successful checkpoint update with fallback to list_checkpoint."""
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [{"artifactId": "existing123"}]
        }
        mock_artifact_store.upload_artifact.return_value = "existing123"

        success = checkpoint_repository.update_checkpoint(location=temp_checkpoint_dir)

        assert success is True
        mock_artifact_store.list_artifacts.assert_called_once()
        mock_artifact_store.upload_artifact.assert_called_once()

    def test_update_checkpoint_no_existing(self, checkpoint_repository, mock_artifact_store):
        """Test update fails when no existing checkpoint."""
        mock_artifact_store.list_artifacts.return_value = {"artifacts": []}

        success = checkpoint_repository.update_checkpoint()

        assert success is False
        mock_artifact_store.list_artifacts.assert_called_once()
        mock_artifact_store.upload_artifact.assert_not_called()

    def test_retrieve_checkpoint_workflow(self, checkpoint_repository, mock_artifact_store):
        """Test checkpoint retrieval workflow."""
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [{"artifactId": "artifact123"}]
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            # Mock the download_artifact to create a test ZIP file
            def mock_download(artifact_id, temp_path):
                with zipfile.ZipFile(temp_path, "w") as zf:
                    zf.writestr("test.txt", "test content")
                    zf.writestr("subdir/nested.txt", "nested content")

            mock_artifact_store.download_artifact.side_effect = mock_download

            checkpoint_repository.retrieve_checkpoint(temp_dir)

            # Verify download_artifact was called with artifact123 and some temp path
            mock_artifact_store.download_artifact.assert_called_once()
            call_args = mock_artifact_store.download_artifact.call_args[0]
            assert call_args[0] == "artifact123"
            assert call_args[1].endswith(".zip")  # Verify temp file has .zip suffix

            # Verify extraction worked correctly - check extracted files exist and have correct content
            extracted_file = os.path.join(temp_dir, "test.txt")
            assert os.path.exists(extracted_file)
            with open(extracted_file, "r") as f:
                assert f.read() == "test content"

            nested_file = os.path.join(temp_dir, "subdir", "nested.txt")
            assert os.path.exists(nested_file)
            with open(nested_file, "r") as f:
                assert f.read() == "nested content"

    def test_retrieve_checkpoint_replaces_existing_contents(
        self, checkpoint_repository, mock_artifact_store
    ):
        """Restore replaces the destination: files not in the checkpoint are removed."""
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [{"artifactId": "artifact123"}]
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            # pre-existing live state that is NOT in the checkpoint
            stale_file = os.path.join(temp_dir, "stale.txt")
            with open(stale_file, "w") as f:
                f.write("stale")
            stale_dir = os.path.join(temp_dir, "stale_dir")
            os.mkdir(stale_dir)

            def mock_download(artifact_id, temp_path):
                with zipfile.ZipFile(temp_path, "w") as zf:
                    zf.writestr("kept.txt", "new content")

            mock_artifact_store.download_artifact.side_effect = mock_download

            checkpoint_repository.retrieve_checkpoint(temp_dir)

            # stale entries are gone and no restore scratch dir is left behind
            assert _files(Path(temp_dir)) == {"kept.txt": "new content"}
            assert _kept(Path(temp_dir)) == {"stale.txt": "stale"}
            assert not list(Path(temp_dir).glob(".checkpoint-restore-*"))

    def test_extract_zip_rolls_back_on_mid_swap_failure(self, checkpoint_repository):
        """A failure while moving staged entries in restores the previous contents."""
        real_replace = os.replace

        with tempfile.TemporaryDirectory() as dest:
            with open(os.path.join(dest, "orig.txt"), "w") as f:
                f.write("orig")

            zip_fd, zip_path = tempfile.mkstemp(suffix=".zip")
            os.close(zip_fd)
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("a.txt", "a")
                zf.writestr("b.txt", "b")

            def flaky_replace(src, dst):
                if str(src).endswith("b.txt"):
                    raise OSError("disk full")
                return real_replace(src, dst)

            try:
                with patch(
                    "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
                    side_effect=flaky_replace,
                ):
                    with pytest.raises(OSError):
                        checkpoint_repository._extract_zip_to_path(zip_path, dest)

                assert os.listdir(dest) == ["orig.txt"]
            finally:
                os.unlink(zip_path)

    def test_extract_zip_does_not_nest_on_concurrent_dir_recreate(self, checkpoint_repository):
        """A dir recreated during the swap makes the move raise, not nest into it."""
        real_replace = os.replace

        with tempfile.TemporaryDirectory() as dest:
            with open(os.path.join(dest, "keep.txt"), "w") as f:
                f.write("keep")

            zip_fd, zip_path = tempfile.mkstemp(suffix=".zip")
            os.close(zip_fd)
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("memories/m.json", "{}")

            injected = []

            def racing_replace(src, dst):
                # simulate a concurrent writer recreating memories/ after it was emptied,
                # right as the backed-up entry is moved aside (fires once)
                if str(src).endswith("keep.txt") and not injected:
                    injected.append(True)
                    recreated = os.path.join(dest, "memories")
                    os.makedirs(recreated)
                    with open(os.path.join(recreated, "concurrent.txt"), "w") as f:
                        f.write("racing")
                return real_replace(src, dst)

            try:
                with patch(
                    "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
                    side_effect=racing_replace,
                ):
                    with pytest.raises(OSError):
                        checkpoint_repository._extract_zip_to_path(zip_path, dest)

                assert not os.path.exists(os.path.join(dest, "memories", "memories"))
                assert os.path.exists(os.path.join(dest, "keep.txt"))
            finally:
                os.unlink(zip_path)

    @pytest.mark.parametrize("code", [errno.EXDEV, errno.EACCES, errno.EPERM, errno.EBUSY])
    def test_restore_falls_back_in_place_when_rename_is_refused(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
        code: int,
    ) -> None:
        """Cross-device, permission or mount-point error on rename: restore lands, is verified."""
        mock_artifact_store.list_artifacts.return_value = {"artifacts": [{"artifactId": "cp"}]}

        def mock_download(artifact_id: str, temp_path: str) -> None:
            with zipfile.ZipFile(temp_path, "w") as zf:
                zf.writestr("state.json", "restored")

        mock_artifact_store.download_artifact.side_effect = mock_download
        (tmp_path / "live.txt").write_text("live")
        (tmp_path / "state.json").write_text("old")
        checkpoint_repository.checkpoint_location = str(tmp_path)

        with (
            _refuse_swap(code),
            patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger,
        ):
            assert checkpoint_repository.restore_if_available() is True

        assert checkpoint_repository.is_restore_verified is True
        assert (tmp_path / "state.json").read_text() == "restored"
        # replaced in place: nothing lost, no scratch dir left
        assert _files(tmp_path) == {"live.txt": "live", "state.json": "restored"}
        assert _kept(tmp_path) == {"state.json": "old"}
        assert not list(tmp_path.glob(".checkpoint-in-place-*"))
        # the first warning is the only signal that stale files were left in place
        warning, _ = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert str(tmp_path) in warning and os.strerror(code) in warning
        assert "extracting over existing files" in warning

    def test_in_place_restore_that_cannot_finish_changes_nothing(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A directory where the checkpoint has a file raises before the first live file changes."""
        live = {"aaa.json": "old", "blocker/kept.txt": "old", "state.json": "old"}
        dest = tmp_path / "dest"
        (dest / "blocker").mkdir(parents=True)
        for name, text in live.items():
            (dest / name).write_text(text)
        names = ["aaa.json", "blocker", "state.json"]
        zip_path = _write_zip(tmp_path / "cp.zip", dict.fromkeys(names, "restored"))

        with _refuse_swap(), pytest.raises(IsADirectoryError):
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        assert _files(dest) == live
        assert sorted(os.listdir(dest)) == names

    def test_refused_rename_with_failed_put_back_does_not_extract_in_place(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """An entry stranded in the backup stops the in-place fallback; the error is raised."""
        dest = tmp_path / "dest"
        dest.mkdir()
        live = {"a.txt": "a", "b.txt": "b"}
        for name, text in live.items():
            (dest / name).write_text(text)
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("new.txt", "new")

        real_replace = os.replace
        moved_aside = []

        def only_first_move_aside_works(src: Path, dst: Path) -> None:
            if Path(src).parent == dest and not moved_aside:
                moved_aside.append(Path(src).name)
                return real_replace(src, dst)
            raise OSError(errno.EACCES, os.strerror(errno.EACCES))

        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
            side_effect=only_first_move_aside_works,
        ), patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger:
            with pytest.raises(PermissionError):
                checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        (stranded,) = dest.glob(".checkpoint-restore-*/backup/*")
        assert stranded.name == moved_aside[0]
        stranded_content = live.pop(stranded.name)
        assert stranded.read_text() == stranded_content
        in_place = {p.name: p.read_text() for p in dest.iterdir() if p.is_file()}
        assert in_place == live
        mock_logger.warning.assert_not_called()

    def test_undo_puts_back_entry_recreated_during_swap(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A writer recreating a backed-up directory mid-swap does not strand the original."""
        dest = tmp_path / "dest"
        (dest / "memories").mkdir(parents=True)
        (dest / "memories" / "old1.json").write_text("1")
        (dest / "memories" / "old2.json").write_text("2")
        (dest / "keep.txt").write_text("keep")
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("memories/m.json", "{}")

        real_replace = os.replace
        recreated = []

        def replace_after_writer_recreates(src: Path, dst: Path) -> None:
            if not recreated and not (dest / "memories").exists():
                recreated.append(True)
                (dest / "memories").mkdir()
                (dest / "memories" / "concurrent.json").write_text("racing")
            return real_replace(src, dst)

        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
            side_effect=replace_after_writer_recreates,
        ):
            with pytest.raises(OSError) as raised:
                checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        assert raised.value.errno == errno.ENOTEMPTY
        restored = {str(p.relative_to(dest)): p.read_text() for p in dest.rglob("*") if p.is_file()}
        assert restored == {"keep.txt": "keep", "memories/old1.json": "1", "memories/old2.json": "2"}

    def test_completed_restore_removes_backup_with_read_only_directory(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A read-only directory inside a replaced entry does not strand the backup."""
        dest = tmp_path / "dest"
        (dest / "cache" / "sub").mkdir(parents=True)
        (dest / "cache" / "sub" / "module.bin").write_text("x")
        (dest / "cache" / "sub").chmod(0o555)
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("cache/sub/module.bin", "x")

        checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        assert os.listdir(dest) == ["cache"]

    def test_work_dir_that_cannot_be_removed_is_logged(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """The restore still completes; the leftover path and its cause are in a warning."""
        dest = tmp_path / "dest"
        dest.mkdir()
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("new.txt", "new")

        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.shutil.rmtree",
            side_effect=OSError(errno.EBUSY, os.strerror(errno.EBUSY)),
        ), patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger:
            checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        (work_dir,) = dest.glob(".checkpoint-restore-*")
        assert (dest / "new.txt").read_text() == "new"
        (warning,) = [call.args[0] for call in mock_logger.warning.call_args_list]
        assert str(work_dir) in warning and os.strerror(errno.EBUSY) in warning

    def test_restore_into_read_only_dir_with_writable_subdirs(
        self, checkpoint_repository: CheckpointRepository, mock_artifact_store: Mock, tmp_path: Path
    ) -> None:
        """No room to stage in a read-only checkpoint dir: extract in place, restore verified."""
        mock_artifact_store.list_artifacts.return_value = {"artifacts": [{"artifactId": "cp"}]}

        def mock_download(artifact_id: str, temp_path: str) -> None:
            with zipfile.ZipFile(temp_path, "w") as zf:
                zf.writestr("agent/conv.json", "restored")
                zf.writestr("queue/requests.json", "[]")

        mock_artifact_store.download_artifact.side_effect = mock_download
        (tmp_path / "agent").mkdir()
        (tmp_path / "queue").mkdir()
        (tmp_path / "agent" / "conv.json").write_text("live")
        checkpoint_repository.checkpoint_location = str(tmp_path)

        tmp_path.chmod(0o555)
        try:
            assert checkpoint_repository.restore_if_available() is True
        finally:
            tmp_path.chmod(0o755)

        assert checkpoint_repository.is_restore_verified is True
        assert (tmp_path / "agent" / "conv.json").read_text() == "restored"
        assert (tmp_path / "queue" / "requests.json").read_text() == "[]"
        assert sorted(os.listdir(tmp_path)) == ["agent", "queue"]

    def test_restore_under_read_only_parent_replaces_contents(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """The swap stages inside the destination, so it needs no write access to the parent."""
        parent = tmp_path / "parent"
        dest = parent / "state"
        dest.mkdir(parents=True)
        (dest / "live.txt").write_text("live")
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("state.json", "restored")

        parent.chmod(0o555)
        try:
            checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))
        finally:
            parent.chmod(0o755)

        assert _files(dest) == {"state.json": "restored"}

    def test_extract_zip_failure_mid_backup_keeps_every_live_file(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A rename failing partway through moving live entries aside loses none of them."""
        dest = tmp_path / "dest"
        dest.mkdir()
        live = {f"live{i}.txt": f"live {i}" for i in range(5)}
        for name, text in live.items():
            (dest / name).write_text(text)
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("new.txt", "new")

        real_replace = os.replace
        calls = []

        def fail_third_move(src: Path, dst: Path) -> None:
            calls.append(src)
            if len(calls) == 3:
                raise OSError(errno.EIO, "I/O error")
            return real_replace(src, dst)

        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
            side_effect=fail_third_move,
        ):
            with pytest.raises(OSError):
                checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        assert {p.name: p.read_text() for p in dest.iterdir()} == live

    def test_extract_zip_keeps_backup_when_put_back_fails(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """If live entries can't be moved back either, they stay in the backup dir, path logged."""
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "live.txt").write_text("live")
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("new.txt", "new")

        real_replace = os.replace

        def only_moves_aside(src: Path, dst: Path) -> None:
            if Path(src).parent == dest:
                return real_replace(src, dst)
            raise OSError(errno.EIO, "I/O error")

        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
            side_effect=only_moves_aside,
        ), patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger:
            with pytest.raises(OSError):
                checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        kept = list(dest.glob(".checkpoint-restore-*/backup/live.txt"))
        assert [p.read_text() for p in kept] == ["live"]
        assert str(kept[0].parent) in mock_logger.error.call_args[0][0]
        # the extracted copy can be downloaded again, so only the backup is kept
        assert os.listdir(kept[0].parent.parent) == ["backup"]

    def test_failed_undo_logs_each_entry_and_cause(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """Each entry the undo could not remove or put back is logged with its error."""
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "live.txt").write_text("live")
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("a.txt", "a")
            zf.writestr("b.txt", "b")

        real_replace = os.replace
        placed = []

        def second_placement_and_put_back_fail(src: Path, dst: Path) -> None:
            step = Path(src).parent.name
            if step == "backup":
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            if step == "staged":
                placed.append(Path(src).name)
                if len(placed) == 2:
                    raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_replace(src, dst)

        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
            side_effect=second_placement_and_put_back_fail,
        ), patch.object(
            Path, "unlink", side_effect=OSError(errno.EBUSY, os.strerror(errno.EBUSY))
        ), patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger:
            with pytest.raises(OSError):
                checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        errors = [call.args[0] for call in mock_logger.error.call_args_list]
        assert any(
            str(dest / placed[0]) in line and os.strerror(errno.EBUSY) in line for line in errors
        )
        assert any("live.txt" in line and os.strerror(errno.ENOSPC) in line for line in errors)

    def test_completed_restore_keeps_what_a_failed_restore_stranded(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """The backup of an earlier restore holds the only copy: it moves to a kept folder."""
        dest = tmp_path / "dest"
        stranded = dest / ".checkpoint-restore-earlier" / "backup" / "stranded.txt"
        stranded.parent.mkdir(parents=True)
        stranded.write_text("stranded")
        (dest / "live.txt").write_text("live")
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("new.txt", "new")

        checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        assert _files(dest) == {"new.txt": "new"}
        assert _kept(dest) == {"live.txt": "live", "stranded.txt": "stranded"}
        assert not list(dest.glob(".checkpoint-restore-*"))

    def test_in_place_restore_keeps_backup_kept_by_failed_restore(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """Extracting over existing files replaces nothing, so a stranded file is still needed."""
        dest = tmp_path / "dest"
        stranded = dest / ".checkpoint-restore-earlier" / "backup" / "stranded.txt"
        stranded.parent.mkdir(parents=True)
        stranded.write_text("stranded")
        (dest / "live.txt").write_text("live")
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("new.txt", "new")

        with _refuse_swap():
            checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        assert stranded.read_text() == "stranded"
        assert sorted(os.listdir(dest)) == [".checkpoint-restore-earlier", "live.txt", "new.txt"]

    def test_corrupt_zip_is_not_extracted_over_live_files(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """The in-place fallback reads every changed entry before a live file changes."""
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "a.txt").write_text("live")
        zip_path = tmp_path / "ckpt.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("a.txt", "checkpoint")
            zf.writestr("b.txt", "damaged-entry")
        zip_path.write_bytes(zip_path.read_bytes().replace(b"damaged-entry", b"DAMAGED-entry"))

        def refuse_extractall(*args: Any) -> None:
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))  # before the swap reads the ZIP

        with (
            patch("zipfile.ZipFile.extractall", refuse_extractall),
            pytest.raises(zipfile.BadZipFile),
        ):
            checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))

        assert {p.name: p.read_text() for p in dest.iterdir()} == {"a.txt": "live"}

    @pytest.mark.skipif(os.geteuid() == 0, reason="file permissions do not stop uid 0")
    @pytest.mark.parametrize("read_only", ["sub", "."])
    def test_in_place_restore_changes_nothing_if_a_directory_accepts_no_file(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path, read_only: str
    ) -> None:
        """Changed content in a read-only directory fails; a hard link to it is not written."""
        live = {"a.txt": "live a", "b.txt": "live b", "sub/s.txt": "live s"}
        dest = tmp_path / "dest"
        (dest / "sub").mkdir(parents=True)
        for name, text in live.items():
            (dest / name).write_text(text)
            os.link(dest / name, tmp_path / Path(name).name)
        zip_path = _write_zip(tmp_path / "cp.zip", dict.fromkeys(live, "checkpoint"))

        (dest / read_only).chmod(0o555)
        try:
            with pytest.raises(PermissionError):
                checkpoint_repository._extract_zip_to_path(zip_path, str(dest))
        finally:
            (dest / read_only).chmod(0o755)

        assert _files(dest) == live
        assert {name: (tmp_path / Path(name).name).read_text() for name in live} == live
        assert not list(dest.rglob(".checkpoint-*"))

    @pytest.mark.skipif(os.geteuid() == 0, reason="file permissions do not stop uid 0")
    def test_in_place_restore_skips_read_only_file_with_same_content(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """An unchanged read-only file does not stop the restore; a replaced one keeps its mode."""
        dest = tmp_path / "dest"
        (dest / "sub").mkdir(parents=True)
        (dest / "a.txt").write_text("live")
        (dest / "a.txt").chmod(0o400)
        (dest / "sub/s.txt").write_text("same")
        (dest / "sub/s.txt").chmod(0o444)
        restored = {"a.txt": "checkpoint", "sub/s.txt": "same"}
        zip_path = _write_zip(tmp_path / "cp.zip", restored)

        (dest / "sub").chmod(0o555)
        try:
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))
        finally:
            (dest / "sub").chmod(0o755)

        assert _files(dest) == restored
        assert (dest / "a.txt").stat().st_mode & 0o777 == 0o400

    @pytest.mark.parametrize("mode", [0o444, 0o644])
    @pytest.mark.parametrize("renames_before_failure", range(6))
    def test_failed_rename_in_place_puts_every_file_back(
        self,
        checkpoint_repository: CheckpointRepository,
        tmp_path: Path,
        renames_before_failure: int,
        mode: int,
    ) -> None:
        """Three files, two renames each: a mounted file (EBUSY) at any of them undoes the rest."""
        live = {"a.txt": "live a", "b.txt": "live b", "sub/c.txt": "live c"}
        dest = tmp_path / "dest"
        (dest / "sub").mkdir(parents=True)
        for name, text in live.items():
            (dest / name).write_text(text)
            (dest / name).chmod(mode)
        zip_path = _write_zip(tmp_path / "cp.zip", dict.fromkeys(live, "checkpoint"))
        renames: list[Path] = []

        def fail_once(src: Path, dst: Path) -> None:
            renames.append(src)
            if len(renames) == renames_before_failure + 1:
                raise OSError(errno.EBUSY, os.strerror(errno.EBUSY))

        with _refuse_swap(on_rename=fail_once), pytest.raises(OSError) as error:
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        assert error.value.errno == errno.EBUSY
        assert _files(dest) == live
        assert not list(dest.rglob(".checkpoint-*"))

    def test_failed_rename_in_place_keeps_a_symlink(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A link that a directory should replace is still there when the rename fails."""
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "link").symlink_to(tmp_path)
        zip_path = _write_zip(tmp_path / "cp.zip", {"link/new.txt": "checkpoint"})

        def refuse(src: Path, dst: Path) -> None:
            if dst == dest / "link" and src.is_dir() and not src.is_symlink():
                raise OSError(errno.EIO, os.strerror(errno.EIO))

        with _refuse_swap(on_rename=refuse), pytest.raises(OSError, match=os.strerror(errno.EIO)):
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        assert os.readlink(dest / "link") == str(tmp_path)
        assert os.listdir(dest) == ["link"]

    def test_failed_put_back_in_place_is_kept_for_the_next_start(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
    ) -> None:
        """The only copy of a live file stays in the work dir until a start can put it back."""
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "a.txt").write_text("live")
        zip_path = _write_zip(tmp_path / "cp.zip", {"a.txt": "checkpoint"})

        def refuse(src: Path, dst: Path) -> None:
            if dst == dest / "a.txt":
                raise OSError(errno.EIO, os.strerror(errno.EIO))

        checkpoint_repository.checkpoint_location = str(dest)
        mock_artifact_store.list_artifacts.side_effect = RuntimeError("no credentials yet")
        with patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger:
            with _refuse_swap(on_rename=refuse):
                with pytest.raises(OSError, match=os.strerror(errno.EIO)):
                    checkpoint_repository._extract_zip_to_path(zip_path, str(dest))
                checkpoint_repository.restore_if_available()
        (kept,) = dest.glob(".checkpoint-in-place-*/old/a.txt")
        assert kept.read_text() == "live"
        errors = [call.args[0] for call in mock_logger.error.call_args_list]
        assert len(errors) == 2 and all(str(kept.parent) in error for error in errors)

        checkpoint_repository.restore_if_available()

        assert _files(dest) == {"a.txt": "live"}
        assert os.listdir(dest) == ["a.txt"]

    @pytest.mark.parametrize("renames_before_kill", range(7))
    def test_in_place_restore_killed_loses_no_file(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
        renames_before_kill: int,
    ) -> None:
        """The next start puts back a file that was moved out and removes the work dirs.

        The checkpoint has entries named like the work dirs of the swap: the killed restore is
        not taken for an interrupted swap, which would put backup/a.txt over the live file.
        """
        live = {"a.txt": "live a", "sub/b.txt": "live b"}
        dest = tmp_path / "dest"
        (dest / "sub").mkdir(parents=True)
        for name, text in live.items():
            (dest / name).write_text(text)
        planted = {"staged/x": "x", "backup/a.txt": "wrong", "backup/b.txt": "wrong"}
        zip_path = _write_zip(
            tmp_path / "cp.zip", {**dict.fromkeys(live, "checkpoint"), **planted}
        )
        renames: list[Path] = []
        real_rmtree = shutil.rmtree

        def kill_in_place_cleanup(path: Any) -> None:
            if (Path(path) / "backup/a.txt").exists() or "in-place" in str(path):
                raise KeyboardInterrupt
            real_rmtree(path)

        def kill(src: Path, dst: Path) -> None:
            if len(renames) == renames_before_kill:
                raise KeyboardInterrupt  # like a kill, it skips the undo
            renames.append(src)

        checkpoint_repository.checkpoint_location = str(dest)
        with (
            _refuse_swap(on_rename=kill),
            patch("shutil.rmtree", kill_in_place_cleanup),
            pytest.raises(KeyboardInterrupt),
        ):
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))
        mock_artifact_store.list_artifacts.side_effect = RuntimeError("no credentials yet")

        assert checkpoint_repository.restore_if_available() is False

        for name, text in live.items():
            assert (dest / name).read_text() == text or _kept(dest)[name] == text
        assert not list(dest.rglob(".checkpoint-in-place-*"))

    def test_in_place_restore_holds_no_whole_file_in_memory(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """One file is equal and one differs, 32 MB each: both are read in blocks."""
        size = 32 * 1024 * 1024
        dest = tmp_path / "dest"
        dest.mkdir()
        zip_path = tmp_path / "cp.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in ("differs", "equal"):
                (dest / name).write_bytes(b"\0" * size)
                zf.write(dest / name, name)
        with open(dest / "differs", "r+b") as file:
            file.write(b"live")

        tracemalloc.start()
        try:
            with _refuse_swap():
                checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

        assert (dest / "differs").read_bytes() == b"\0" * size
        assert peak < size / 4

    @pytest.mark.parametrize("name", ["link", "link/new.txt", "link/deep/new.txt"])
    def test_in_place_restore_replaces_symlink(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path, name: str
    ) -> None:
        """A live symlink is replaced as the swap does; nothing outside the folder changes."""
        dest = tmp_path / "dest"
        dest.mkdir()
        outside = tmp_path / "outside"
        if name == "link":
            outside.write_text("outside")
        else:
            outside.mkdir()
        (dest / "link").symlink_to(outside)
        zip_path = _write_zip(tmp_path / "cp.zip", {name: "checkpoint"})

        with _refuse_swap():
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        assert not (dest / "link").is_symlink()
        assert _files(dest) == {name: "checkpoint"}
        assert outside.read_text() == "outside" if name == "link" else not os.listdir(outside)

    @pytest.mark.parametrize("in_place", [False, True])
    def test_restore_places_no_entry_with_work_dir_prefix(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path, in_place: bool
    ) -> None:
        """A checkpoint cannot plant a work dir that a later start would put back."""
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "a.txt").write_text("live")
        planted = {
            ".checkpoint-restore-x/staged/a.txt": "planted",
            "./.checkpoint-restore-x/backup/a.txt": "planted",
            "sub/.checkpoint-in-place-x/old/b.txt": "planted",
            ".checkpoint-kept-x/a.txt": "planted",
        }
        zip_path = _write_zip(tmp_path / "cp.zip", {"a.txt": "checkpoint", **planted})

        with _refuse_swap() if in_place else contextlib.nullcontext():
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        assert _files(dest) == {"a.txt": "checkpoint"}
        assert _kept(dest) == {"a.txt": "live"}

    def test_failed_put_back_is_not_repeated_over_newer_files(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
    ) -> None:
        """Start 1 cannot put a file back and the agent writes a new one: start 2 keeps that."""
        work_dir = tmp_path / ".checkpoint-restore-killed"
        backup = work_dir / "backup"
        backup.mkdir(parents=True)
        (work_dir / "staged").mkdir()
        (backup / "a.txt").write_text("old")
        checkpoint_repository.checkpoint_location = str(tmp_path)
        mock_artifact_store.list_artifacts.side_effect = RuntimeError("no credentials yet")

        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
            side_effect=OSError(errno.EIO, os.strerror(errno.EIO)),
        ), patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger:
            assert checkpoint_repository.restore_if_available() is False
        (tmp_path / "a.txt").write_text("newer")
        assert checkpoint_repository.restore_if_available() is False

        assert (tmp_path / "a.txt").read_text() == "newer"
        assert (backup / "a.txt").read_text() == "old"
        assert str(backup) in mock_logger.error.call_args[0][0]

    @pytest.mark.parametrize("renames_before_kill", range(6))
    def test_restore_killed_during_swap_is_undone_at_next_start(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
        renames_before_kill: int,
    ) -> None:
        """A kill skips the undo; the next start puts the files back even if its list call fails.

        Renames 1-3 move the live entries out, 4-6 move the checkpoint in.
        """
        live = {"a.txt": "live a", "b.txt": "live b", "sub/c.txt": "live c"}
        restored = {name: "checkpoint" for name in live}
        dest = tmp_path / "dest"
        (dest / "sub").mkdir(parents=True)
        for name, text in live.items():
            (dest / name).write_text(text)
        zip_path = tmp_path / "ckpt.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            for name, text in restored.items():
                zf.writestr(name, text)
        real_replace = os.replace
        renames: list[Any] = []

        def replace_until_killed(src: Any, dst: Any) -> None:
            if len(renames) == renames_before_kill:
                raise KeyboardInterrupt  # like a kill, it skips the undo
            renames.append(src)
            real_replace(src, dst)

        checkpoint_repository.checkpoint_location = str(dest)
        with (
            patch(
                "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace",
                replace_until_killed,
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))
        mock_artifact_store.list_artifacts.side_effect = RuntimeError("no credentials yet")

        assert checkpoint_repository.restore_if_available() is False

        assert {
            str(p.relative_to(dest)): p.read_text() for p in dest.rglob("*") if p.is_file()
        } == live

    @pytest.mark.parametrize("killed_in", ["_retire_work_dir", "_remove_restore_work_dir"])
    def test_restore_killed_after_the_swap_is_not_undone(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
        killed_in: str,
    ) -> None:
        """A put-back would delete what the agent writes later; the old file is kept aside."""
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "a.txt").write_text("live")
        zip_path = tmp_path / "ckpt.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("a.txt", "checkpoint")
        checkpoint_repository.checkpoint_location = str(dest)
        with (
            patch.object(checkpoint_repository, killed_in, side_effect=KeyboardInterrupt),
            pytest.raises(KeyboardInterrupt),
        ):
            checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))
        assert (dest / "a.txt").read_text() == "checkpoint"
        (dest / "a.txt").write_text("written later")
        mock_artifact_store.list_artifacts.side_effect = RuntimeError("no credentials yet")

        assert checkpoint_repository.restore_if_available() is False

        assert (dest / "a.txt").read_text() == "written later"
        checkpoint_repository._extract_zip_to_path(str(zip_path), str(dest))
        kept = [p.read_text() for p in dest.glob(".checkpoint-kept-*/a.txt")]
        assert sorted(kept) == ["live", "written later"]

    def test_restore_in_a_new_container_keeps_no_empty_queue_file(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """The server creates the queue before it restores: that is no data to keep."""
        dest = tmp_path / "dest"
        LocalRequestQueue(str(dest / "queue/requests"))
        LocalResponseStore(str(dest / "queue/responses"))
        checkpoint = {"queue/requests/requests.json": "used", "queue/responses/responses.json": "u"}
        zip_path = _write_zip(tmp_path / "cp.zip", checkpoint)

        checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        assert _files(dest) == checkpoint
        assert not list(dest.glob(".checkpoint-*"))

    def test_restore_when_the_zip_is_in_the_destination(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """TMPDIR can be storage_dir or a folder in it: the swap then moves the download too."""
        (tmp_path / "tmp").mkdir()
        (tmp_path / "a.txt").write_text("live")
        zip_path = _write_zip(tmp_path / "tmp/download.zip", {"a.txt": "checkpoint"})

        checkpoint_repository._extract_zip_to_path(zip_path, str(tmp_path))

        assert _files(tmp_path) == {"a.txt": "checkpoint"}
        assert _kept(tmp_path) == {"a.txt": "live"}

    @pytest.mark.parametrize("in_place", [False, True])
    def test_restore_keeps_the_files_that_the_checkpoint_lacks(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
        in_place: bool,
    ) -> None:
        """The checkpoint wins; the newer data is in a folder that the next checkpoint omits."""
        checkpoint = {"chat.json": "day 1", "sub/same.txt": "same", "sub/edit.txt": "day 1"}
        newer = {"chat.json": "day 2!", "sub/edit.txt": "day 2", "sub/new/day2.txt": "only here"}
        for name, text in {**checkpoint, **newer}.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(text)
        os.utime(tmp_path / "sub/edit.txt", (0, 0))  # a copy can preserve an old time
        mock_artifact_store.list_artifacts.return_value = {"artifacts": [{"artifactId": "cp"}]}
        mock_artifact_store.download_artifact.side_effect = lambda _, path: _write_zip(
            path, checkpoint
        )
        checkpoint_repository.checkpoint_location = str(tmp_path)

        with (
            _refuse_swap() if in_place else contextlib.nullcontext(),
            patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger,
        ):
            assert checkpoint_repository.restore_if_available() is True

        if in_place:  # it replaces the changed files only
            checkpoint["sub/new/day2.txt"] = newer.pop("sub/new/day2.txt")
        assert _files(tmp_path) == checkpoint
        assert _kept(tmp_path) == newer
        warnings = [call.args[0] for call in mock_logger.warning.call_args_list]
        for folder in tmp_path.rglob(".checkpoint-kept-*"):
            count = sum(path.is_file() for path in folder.rglob("*"))
            (warning,) = [line for line in warnings if str(folder) in line]
            assert f"replaced {count} file(s)" in warning and "never removes this folder" in warning
        assert CheckpointManager(checkpoint_repository, Mock()).force_checkpoint() is True
        content = mock_artifact_store.upload_artifact.call_args.kwargs["content"]
        assert sorted(zipfile.ZipFile(BytesIO(content)).namelist()) == sorted(checkpoint)

    @pytest.mark.parametrize("in_place", [False, True])
    def test_restore_of_unchanged_files_keeps_nothing(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path, in_place: bool
    ) -> None:
        """A start after a clean stop leaves no folder and logs no warning about one."""
        files = {"a.txt": "a", "sub/b.txt": "b", "empty": ""}
        dest = tmp_path / "dest"
        (dest / "sub").mkdir(parents=True)
        for name, text in files.items():
            (dest / name).write_text(text)
        zip_path = _write_zip(tmp_path / "cp.zip", files)

        with (
            _refuse_swap() if in_place else contextlib.nullcontext(),
            patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger,
        ):
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        assert _files(dest) == files
        assert sorted(os.listdir(dest)) == ["a.txt", "empty", "sub"]
        assert mock_logger.warning.call_count == in_place  # only "Cannot swap"

    def test_later_restore_does_not_remove_a_kept_folder(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A container that is killed again still has what the first start kept."""
        dest = tmp_path / "dest"
        dest.mkdir()
        zip_path = _write_zip(tmp_path / "cp.zip", {"chat.json": "day 1"})
        for text in ("day 30", "day 31"):
            (dest / "chat.json").write_text(text)
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        kept = [p.read_text() for p in dest.glob(".checkpoint-kept-*/chat.json")]
        assert sorted(kept) == ["day 30", "day 31"]
        assert _files(dest) == {"chat.json": "day 1"}

    @pytest.mark.parametrize("in_place", [False, True])
    @pytest.mark.parametrize("steps_before_kill", range(24))
    def test_no_content_is_lost_when_a_restore_is_killed_and_repeated(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
        steps_before_kill: int,
        in_place: bool,
    ) -> None:
        """A kill at any rename or removal, then a complete restore: all live content exists."""
        live = {"a.txt": "live a", "b.txt": "live b", "sub/c.txt": "live c", "sub/same": "same"}
        checkpoint = {**dict.fromkeys(live, "checkpoint"), "sub/same": "same"}
        (tmp_path / "sub").mkdir()
        for name, text in live.items():
            (tmp_path / name).write_text(text)
        mock_artifact_store.list_artifacts.return_value = {"artifacts": [{"artifactId": "cp"}]}
        mock_artifact_store.download_artifact.side_effect = lambda _, path: _write_zip(
            path, checkpoint
        )
        checkpoint_repository.checkpoint_location = str(tmp_path)
        steps: list[Any] = []

        def killed(real: Any) -> Any:
            def step(*args: Any, **kwargs: Any) -> Any:
                if len(steps) == steps_before_kill:
                    raise KeyboardInterrupt  # like a kill, it skips the undo
                steps.append(args)
                return real(*args, **kwargs)

            return step

        refuse = _refuse_swap() if in_place else contextlib.nullcontext()
        with refuse, patch("os.rmdir", killed(os.rmdir)), patch("os.unlink", killed(os.unlink)):
            with patch(
                "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace", killed(os.replace)
            ), contextlib.suppress(KeyboardInterrupt):
                checkpoint_repository.restore_if_available()
        with _refuse_swap() if in_place else contextlib.nullcontext():
            assert checkpoint_repository.restore_if_available() is True

        # the fallback can leave the work dir of a killed swap, with checkpoint content only
        assert in_place or not list(tmp_path.glob(".checkpoint-restore-*"))
        restored = {n: t for n, t in _files(tmp_path).items() if ".checkpoint-restore-" not in n}
        assert restored == checkpoint
        assert set(live.values()) <= {*restored.values(), *_kept(tmp_path).values()}
        assert not list(tmp_path.rglob(".checkpoint-in-place-*"))

    def test_replaced_files_that_cannot_be_moved_stay_until_the_next_restore(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """The restore is complete, the error names the files, and the next one keeps them."""
        dest = tmp_path / "dest"
        dest.mkdir()
        (dest / "a.txt").write_text("live")
        zip_path = _write_zip(tmp_path / "cp.zip", {"a.txt": "checkpoint"})
        real_replace = os.replace

        def no_kept_folder(src: Path, dst: Path) -> None:
            if Path(dst).name.startswith(".checkpoint-kept-"):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            real_replace(src, dst)

        checkpoint_repository.checkpoint_location = str(dest)
        with (
            patch(
                "agent_builder_sdk.checkpoint.checkpoint_repository.os.replace", no_kept_folder
            ),
            patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger,
        ):
            checkpoint_repository._extract_zip_to_path(zip_path, str(dest))
        (replaced,) = dest.glob(".checkpoint-restore-*/backup/a.txt")
        assert replaced.read_text() == "live"
        assert str(replaced.parent) in mock_logger.error.call_args[0][0]
        (dest / "a.txt").write_text("written after the restore")
        checkpoint_repository._undo_interrupted_restore()
        assert _files(dest)["a.txt"] == "written after the restore"

        checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        kept = [p.read_text() for p in dest.glob(".checkpoint-kept-*/a.txt")]
        assert sorted(kept) == ["live", "written after the restore"]
        assert _files(dest) == {"a.txt": "checkpoint"}

    @pytest.mark.skipif(os.geteuid() == 0, reason="file permissions do not stop uid 0")
    @pytest.mark.parametrize(
        ("closed", "mode", "file"),
        [("a.txt", 0, "a.txt"), ("dir", 0o300, "dir/b.txt"), ("dir", 0o600, "dir/b.txt")],
    )
    def test_replaced_files_that_cannot_be_read_are_kept(
        self,
        checkpoint_repository: CheckpointRepository,
        tmp_path: Path,
        closed: str,
        mode: int,
        file: str,
    ) -> None:
        """A file or a directory without read permission can hold newer data."""
        checkpoint = {"a.txt": "same", "dir/b.txt": "same"}
        dest = tmp_path / "dest"
        (dest / "dir").mkdir(parents=True)
        for name, text in checkpoint.items():
            (dest / name).write_text(text)
        (dest / closed).chmod(mode)
        zip_path = _write_zip(tmp_path / "cp.zip", checkpoint)

        checkpoint_repository._extract_zip_to_path(zip_path, str(dest))

        (kept,) = dest.glob(".checkpoint-kept-*")
        (kept / closed).chmod(0o700)
        assert _kept(dest) == {file: "same"}
        assert _files(dest) == checkpoint

    def test_create_zip_skips_restore_scratch_dir(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A backup kept by a failed restore is never uploaded as agent state."""
        (tmp_path / "state.json").write_text("{}")
        kept = tmp_path / ".checkpoint-restore-abc" / "backup"
        kept.mkdir(parents=True)
        (kept / "old.json").write_text("{}")
        # left by an in-place restore that was killed
        nested = tmp_path / "sub" / ".checkpoint-in-place-def"
        nested.mkdir(parents=True)
        (nested / "new.json").write_text("{}")
        replaced = tmp_path / ".checkpoint-kept-ghi"
        replaced.mkdir()
        (replaced / "state.json").write_text("newer")

        zip_content = checkpoint_repository._create_zip_from_path(str(tmp_path))

        assert zipfile.ZipFile(BytesIO(zip_content)).namelist() == ["state.json"]

    def test_create_zip_skips_file_removed_mid_checkpoint(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A file renamed away between the walk and its read is skipped, not fatal."""
        (tmp_path / "requests.json").write_text("[]")
        (tmp_path / "requests.tmp").write_text("[1]")
        real_write = zipfile.ZipFile.write

        def write_after_writer_renames(
            self: zipfile.ZipFile, filename: Path, *args: Any, **kwargs: Any
        ) -> None:
            if Path(filename).name == "requests.tmp":
                os.replace(filename, tmp_path / "requests.json")  # the writer's tmp + rename
            return real_write(self, filename, *args, **kwargs)

        with patch.object(zipfile.ZipFile, "write", write_after_writer_renames):
            zip_content = checkpoint_repository._create_zip_from_path(str(tmp_path))

        assert zipfile.ZipFile(BytesIO(zip_content)).namelist() == ["requests.json"]

    def test_create_zip_returns_none_when_every_file_is_removed_mid_checkpoint(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """No file left to write means no checkpoint, not an empty ZIP that a restore applies."""
        (tmp_path / "requests.tmp").write_text("[1]")
        real_write = zipfile.ZipFile.write

        def write_after_writer_removes(
            self: zipfile.ZipFile, filename: Path, *args: Any, **kwargs: Any
        ) -> None:
            os.unlink(filename)
            return real_write(self, filename, *args, **kwargs)

        with patch.object(zipfile.ZipFile, "write", write_after_writer_removes):
            assert checkpoint_repository._create_zip_from_path(str(tmp_path)) is None

    def test_create_zip_skips_directory_removed_during_walk(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """Directories removed after their parent was listed are skipped, not fatal."""
        for name in ("a", "b", "c"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "file.txt").write_text(name)
        real_is_file = Path.is_file

        def is_file_while_writer_removes_other_dirs(self: Path) -> bool:
            if self.parent.parent == tmp_path:
                for other in tmp_path.iterdir():
                    if other != self.parent:
                        shutil.rmtree(other)
            return real_is_file(self)

        with patch.object(Path, "is_file", is_file_while_writer_removes_other_dirs):
            zip_content = checkpoint_repository._create_zip_from_path(str(tmp_path))

        (survivor,) = tmp_path.iterdir()
        assert zipfile.ZipFile(BytesIO(zip_content)).namelist() == [f"{survivor.name}/file.txt"]

    def test_create_zip_raises_when_directory_listing_fails(
        self, checkpoint_repository: CheckpointRepository, tmp_path: Path
    ) -> None:
        """A directory that exists but cannot be listed fails the checkpoint.

        Skipping it would produce a ZIP without that subtree.
        """
        for name in ("agent", "queue"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "file.txt").write_text(name)
        real_iterdir = Path.iterdir
        real_scandir = os.scandir
        probed: list[Path] = []

        def iterdir_then_record(self: Path) -> Iterator[Path]:
            entries = list(real_iterdir(self))
            probed.append(self)
            return iter(entries)

        def scandir_fails_once_probed(path: Any) -> Any:
            if Path(path) in probed:
                raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))
            return real_scandir(path)

        with (
            patch.object(Path, "iterdir", iterdir_then_record),
            patch("os.scandir", scandir_fails_once_probed),
            pytest.raises(OSError) as raised,
        ):
            checkpoint_repository._create_zip_from_path(str(tmp_path))

        assert raised.value.errno == errno.EIO

    def test_retrieve_checkpoint_preserves_empty_directories(
        self, checkpoint_repository, mock_artifact_store
    ):
        """Test checkpoint retrieval preserves empty directories."""
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [{"artifactId": "artifact123"}]
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            # Mock the download_artifact to create a ZIP with empty directories
            def mock_download(artifact_id, temp_path):
                with zipfile.ZipFile(temp_path, "w") as zf:
                    zf.writestr("test.txt", "test content")
                    zf.writestr("empty_folder/", "")  # Empty directory
                    zf.writestr("parent/empty_nested/", "")  # Nested empty directory

            mock_artifact_store.download_artifact.side_effect = mock_download

            checkpoint_repository.retrieve_checkpoint(temp_dir)

            # Verify empty directories were created
            assert os.path.exists(os.path.join(temp_dir, "test.txt"))
            assert os.path.isdir(os.path.join(temp_dir, "empty_folder"))
            assert os.path.isdir(os.path.join(temp_dir, "parent"))
            assert os.path.isdir(os.path.join(temp_dir, "parent", "empty_nested"))

    def test_list_checkpoint(self, checkpoint_repository, mock_artifact_store):
        """Test listing checkpoints."""
        expected_artifacts = [{"artifactId": "artifact123"}]
        mock_artifact_store.list_artifacts.return_value = {"artifacts": expected_artifacts}

        result = checkpoint_repository.list_checkpoint()

        assert result == expected_artifacts

    def test_create_zip_from_file(self, checkpoint_repository):
        """Test ZIP creation from single file."""
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as temp_file:
            temp_file.write("test content")
            temp_file_path = temp_file.name

        try:
            zip_content = checkpoint_repository._create_zip_from_path(temp_file_path)

            # Verify ZIP content
            with zipfile.ZipFile(BytesIO(zip_content), "r") as zf:
                assert len(zf.namelist()) == 1
                assert zf.read(zf.namelist()[0]) == b"test content"
        finally:
            os.unlink(temp_file_path)

    def test_create_zip_from_directory(self, checkpoint_repository, temp_checkpoint_dir):
        """Test ZIP creation from directory."""
        zip_content = checkpoint_repository._create_zip_from_path(temp_checkpoint_dir)

        # Verify ZIP content
        with zipfile.ZipFile(BytesIO(zip_content), "r") as zf:
            assert "test.txt" in zf.namelist()
            assert zf.read("test.txt") == b"test content"

    def test_create_zip_includes_empty_directories(self, checkpoint_repository):
        """Test ZIP creation includes empty directories."""
        with tempfile.TemporaryDirectory() as temp_dir:
            # Create directory structure with empty folders
            test_file = Path(temp_dir) / "test.txt"
            test_file.write_text("test content")

            empty_dir = Path(temp_dir) / "empty_folder"
            empty_dir.mkdir()

            # Create nested empty directories
            nested_empty_dir = Path(temp_dir) / "empty_parent" / "empty_nested"
            nested_empty_dir.mkdir(parents=True)

            # Create a non-empty directory (should not have explicit entry)
            non_empty_dir = Path(temp_dir) / "non_empty"
            non_empty_dir.mkdir()
            non_empty_file = non_empty_dir / "file.txt"
            non_empty_file.write_text("content")

            zip_content = checkpoint_repository._create_zip_from_path(temp_dir)

            # Verify ZIP content includes only empty directories explicitly
            with zipfile.ZipFile(BytesIO(zip_content), "r") as zf:
                namelist = zf.namelist()
                assert "test.txt" in namelist
                assert "empty_folder/" in namelist  # Empty directory with trailing slash
                assert "empty_parent/empty_nested/" in namelist  # Nested empty directory
                assert "non_empty/file.txt" in namelist  # File in non-empty directory
                assert (
                    "non_empty/" not in namelist
                )  # Non-empty directory should not have explicit entry

                # Verify file content
                assert zf.read("test.txt") == b"test content"
                assert zf.read("non_empty/file.txt") == b"content"

    def test_create_zip_skips_file_removed_during_walk(self, checkpoint_repository, tmp_path):
        """A file removed between the type check and the size read is left out."""
        (tmp_path / "keep.txt").write_text("keep")
        gone = tmp_path / "gone.txt"
        gone.write_text("gone")
        real_is_file = Path.is_file

        def is_file_then_remove(path: Path) -> bool:
            result = real_is_file(path)
            if path == gone:
                path.unlink()
            return result

        with patch.object(Path, "is_file", is_file_then_remove):
            zip_content = checkpoint_repository._create_zip_from_path(str(tmp_path))

        with zipfile.ZipFile(BytesIO(zip_content), "r") as zf:
            assert zf.namelist() == ["keep.txt"]

    def test_create_zip_skips_file_removed_before_write(self, checkpoint_repository, tmp_path):
        """A file removed after the walk and before it is zipped is left out."""
        (tmp_path / "keep.txt").write_text("keep")
        gone = tmp_path / "gone.txt"
        gone.write_text("gone")
        real_write = zipfile.ZipFile.write

        def remove_then_write(zf: zipfile.ZipFile, filename: Any, *args: Any, **kwargs: Any):
            if Path(filename) == gone:
                gone.unlink()
            return real_write(zf, filename, *args, **kwargs)

        with patch.object(zipfile.ZipFile, "write", remove_then_write):
            zip_content = checkpoint_repository._create_zip_from_path(str(tmp_path))

        with zipfile.ZipFile(BytesIO(zip_content), "r") as zf:
            assert zf.namelist() == ["keep.txt"]

    @pytest.mark.parametrize("save", ["update_checkpoint", "create_checkpoint"])
    def test_no_upload_when_every_file_is_removed_before_write(
        self, checkpoint_repository, mock_artifact_store, tmp_path, caplog, save
    ):
        """An empty zip must not replace the last good checkpoint."""
        (tmp_path / "empty_dir").mkdir()
        state = tmp_path / "state.json"
        state.write_text("{}")
        mock_artifact_store.list_artifacts.return_value = {"artifacts": [{"artifactId": "old"}]}
        real_write = zipfile.ZipFile.write

        def remove_then_write(zf: zipfile.ZipFile, filename: Any, *args: Any, **kwargs: Any):
            state.unlink()
            return real_write(zf, filename, *args, **kwargs)

        with patch.object(zipfile.ZipFile, "write", remove_then_write):
            assert not getattr(checkpoint_repository, save)(location=str(tmp_path))

        mock_artifact_store.upload_artifact.assert_not_called()
        assert "gone before they were zipped" in caplog.text

    def test_create_zip_skips_directory_replaced_by_file(self, checkpoint_repository, tmp_path):
        """A directory that becomes a file between the type check and the listing is left out."""
        (tmp_path / "keep.txt").write_text("keep")
        swapped = tmp_path / "swapped"
        swapped.mkdir()
        real_iterdir = Path.iterdir

        def replace_then_iterdir(path: Path):
            if path == swapped:
                path.rmdir()
                path.write_text("now a file")
            return real_iterdir(path)

        with patch.object(Path, "iterdir", replace_then_iterdir):
            zip_content = checkpoint_repository._create_zip_from_path(str(tmp_path))

        with zipfile.ZipFile(BytesIO(zip_content), "r") as zf:
            assert zf.namelist() == ["keep.txt"]

    def test_create_zip_skips_file_whose_parent_is_replaced(
        self, checkpoint_repository, tmp_path, caplog
    ):
        """A file whose parent becomes a file before the write is left out and counted."""
        (tmp_path / "keep.txt").write_text("keep")
        parent = tmp_path / "parent"
        parent.mkdir()
        gone = parent / "gone.txt"
        gone.write_text("gone")
        real_write = zipfile.ZipFile.write

        def replace_then_write(zf: zipfile.ZipFile, filename: Any, *args: Any, **kwargs: Any):
            if Path(filename) == gone:
                gone.unlink()
                parent.rmdir()
                parent.write_text("now a file")
            return real_write(zf, filename, *args, **kwargs)

        with (
            caplog.at_level("INFO"),
            patch.object(zipfile.ZipFile, "write", replace_then_write),
        ):
            zip_content = checkpoint_repository._create_zip_from_path(str(tmp_path))

        with zipfile.ZipFile(BytesIO(zip_content), "r") as zf:
            assert zf.namelist() == ["keep.txt"]
        assert "1 files, 1 skipped" in caplog.text

    def test_create_zip_from_nonexistent_path(self, checkpoint_repository):
        """Test ZIP creation from non-existent path returns None."""
        nonexistent_path = "/path/that/does/not/exist"

        # Should return None instead of creating empty zip
        zip_content = checkpoint_repository._create_zip_from_path(nonexistent_path)

        assert zip_content is None

    def test_create_zip_from_empty_directory(self, checkpoint_repository):
        """Test ZIP creation from empty directory returns None."""
        import tempfile

        with tempfile.TemporaryDirectory() as temp_dir:
            # Empty directory
            zip_content = checkpoint_repository._create_zip_from_path(temp_dir)

            assert zip_content is None

    def test_restore_if_available_success(self, checkpoint_repository, mock_artifact_store):
        """Test successful checkpoint restoration."""
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [{"artifactId": "artifact123"}]
        }

        with patch.object(checkpoint_repository, "retrieve_checkpoint") as mock_retrieve:
            result = checkpoint_repository.restore_if_available()

            assert result is True
            mock_retrieve.assert_called_once_with(
                checkpoint_repository.checkpoint_location, artifact_id="artifact123"
            )
            # single paginated pass, not two
            assert mock_artifact_store.list_artifacts.call_count == 1

    def test_restore_if_available_no_checkpoint(self, checkpoint_repository, mock_artifact_store):
        """Test restoration when no checkpoint exists."""
        mock_artifact_store.list_artifacts.return_value = {"artifacts": []}

        result = checkpoint_repository.restore_if_available()

        assert result is False

    def test_restore_if_available_failure(self, checkpoint_repository, mock_artifact_store):
        """Test restoration handles failures gracefully."""
        mock_artifact_store.list_artifacts.side_effect = Exception("Test error")

        result = checkpoint_repository.restore_if_available()

        assert result is False


class TestRestoreVerification:
    """Test restore verification tracking."""

    def test_restore_verified_false_on_init(self, checkpoint_repository):
        """_restore_verified is False on init."""
        assert checkpoint_repository.is_restore_verified is False

    def test_restore_verified_true_after_successful_restore(
        self, checkpoint_repository, mock_artifact_store
    ):
        """Successful restore sets is_restore_verified to True."""
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [{"artifactId": "artifact123"}]
        }

        with patch.object(checkpoint_repository, "retrieve_checkpoint"):
            checkpoint_repository.restore_if_available()

        assert checkpoint_repository.is_restore_verified is True

    def test_restore_verified_true_when_no_checkpoint_exists(
        self, checkpoint_repository, mock_artifact_store
    ):
        """Empty checkpoint list sets is_restore_verified to True."""
        mock_artifact_store.list_artifacts.return_value = {"artifacts": []}

        checkpoint_repository.restore_if_available()

        assert checkpoint_repository.is_restore_verified is True

    def test_restore_verified_false_on_list_checkpoint_exception(
        self, checkpoint_repository, mock_artifact_store
    ):
        """list_checkpoint() exception leaves is_restore_verified False."""
        mock_artifact_store.list_artifacts.side_effect = Exception("Auth failed")

        checkpoint_repository.restore_if_available()

        assert checkpoint_repository.is_restore_verified is False

    def test_restore_verified_false_on_retrieve_checkpoint_exception(
        self, checkpoint_repository, mock_artifact_store
    ):
        """retrieve_checkpoint() exception leaves is_restore_verified False."""
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [{"artifactId": "artifact123"}]
        }

        with patch.object(
            checkpoint_repository, "retrieve_checkpoint", side_effect=Exception("Download failed")
        ):
            checkpoint_repository.restore_if_available()

        assert checkpoint_repository.is_restore_verified is False


def _ts(artifact_id: str, epoch: int) -> dict:
    return {
        "artifactId": artifact_id,
        "artifactCreatedTimestamp": datetime.fromtimestamp(epoch, tz=timezone.utc),
    }


def _stamped(artifact_id: str, epoch: int, written_ns: int) -> dict:
    return {**_ts(artifact_id, epoch), "artifactLabel": f"{_CHECKPOINT_LABEL_PREFIX}{written_ns}"}


class TestMultiCheckpoint:
    """Test opt-in multi-checkpoint retention."""

    def test_single_mode_disabled_by_default(self, checkpoint_repository):
        assert checkpoint_repository.multi_checkpoint_enabled is False
        assert checkpoint_repository.max_checkpoints is None

    def test_multi_mode_enabled(self, multi_checkpoint_repository):
        assert multi_checkpoint_repository.multi_checkpoint_enabled is True
        assert multi_checkpoint_repository.max_checkpoints == 3

    def test_max_checkpoints_one_stays_single_mode(self, mock_artifact_store):
        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.ArtifactStore",
            return_value=mock_artifact_store,
        ):
            repo = CheckpointRepository("ws1", "job1", "agent1", max_checkpoints=1)
        assert repo.multi_checkpoint_enabled is False

    def test_save_multi_checkpoint_appends(self, multi_checkpoint_repository):
        with patch.object(
            multi_checkpoint_repository, "create_checkpoint", return_value="artifact123"
        ) as mock_create:
            result = multi_checkpoint_repository.save_multi_checkpoint()

        assert result is True
        mock_create.assert_called_once_with()

    def test_save_multi_checkpoint_returns_false_when_create_fails(
        self, multi_checkpoint_repository
    ):
        with patch.object(multi_checkpoint_repository, "create_checkpoint", return_value=None):
            assert multi_checkpoint_repository.save_multi_checkpoint() is False

    def test_select_checkpoint_newest_in_multi_mode(self, multi_checkpoint_repository):
        checkpoints = [_ts("old", 1), _ts("new", 3), _ts("mid", 2)]

        selected = multi_checkpoint_repository._select_checkpoint(checkpoints)

        assert selected["artifactId"] == "new"

    def test_select_checkpoint_same_second_picks_later_write(
        self, multi_checkpoint_repository: CheckpointRepository
    ) -> None:
        # Same created timestamp; artifactId order is the reverse of write order.
        earlier, later = _stamped("z-earlier", 5, 100), _stamped("a-later", 5, 200)

        for listed in ([earlier, later], [later, earlier]):
            assert multi_checkpoint_repository._select_checkpoint(listed)["artifactId"] == "a-later"

    def test_create_checkpoint_stamps_write_time_in_multi_mode(
        self,
        multi_checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        temp_checkpoint_dir: str,
    ) -> None:
        before = time.time_ns()

        multi_checkpoint_repository.create_checkpoint(temp_checkpoint_dir)

        label = mock_artifact_store.upload_artifact.call_args.kwargs["label"]
        assert label.startswith("checkpoint-time-ns-")
        assert int(label.removeprefix("checkpoint-time-ns-")) >= before

    def test_create_checkpoint_sends_no_label_in_single_mode(
        self,
        checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        temp_checkpoint_dir: str,
    ) -> None:
        checkpoint_repository.create_checkpoint(temp_checkpoint_dir)

        assert mock_artifact_store.upload_artifact.call_args.kwargs["label"] is None

    def test_select_checkpoint_same_second_tiebreak_by_artifact_id(
        self, multi_checkpoint_repository
    ):
        checkpoints = [_ts("a", 5), _ts("z", 5), _ts("m", 5)]

        selected = multi_checkpoint_repository._select_checkpoint(checkpoints)

        assert selected["artifactId"] == "z"

    def test_select_checkpoint_newest_in_single_mode(self, checkpoint_repository):
        # single mode also selects by recency now, so a downgrade cannot pick a stale artifact
        checkpoints = [_ts("first", 1), _ts("second", 3)]

        selected = checkpoint_repository._select_checkpoint(checkpoints)

        assert selected["artifactId"] == "second"

    def test_list_restorable_checkpoints_sorted_and_capped(
        self, multi_checkpoint_repository, mock_artifact_store
    ):
        # Store returns newest first.
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [_ts("c4", 4), _ts("c3", 3), _ts("c2", 2), _ts("c1", 1)]
        }

        result = multi_checkpoint_repository.list_restorable_checkpoints()

        assert [c["artifactId"] for c in result] == ["c4", "c3", "c2"]
        assert mock_artifact_store.list_artifacts.call_args.kwargs["max_results"] == 3

    def test_restore_checkpoint_by_id(self, multi_checkpoint_repository, mock_artifact_store):
        mock_artifact_store.list_artifacts.return_value = {"artifacts": [_ts("artifact123", 1)]}
        with patch.object(multi_checkpoint_repository, "retrieve_checkpoint") as mock_retrieve:
            multi_checkpoint_repository.restore_checkpoint("artifact123", "/dest")

        mock_retrieve.assert_called_once_with("/dest", "artifact123")
        assert multi_checkpoint_repository.is_restore_verified is True

    def test_restore_checkpoint_rejects_unknown_id(
        self, multi_checkpoint_repository, mock_artifact_store
    ):
        mock_artifact_store.list_artifacts.return_value = {"artifacts": [_ts("known", 1)]}
        with patch.object(multi_checkpoint_repository, "retrieve_checkpoint") as mock_retrieve:
            with pytest.raises(ValueError):
                multi_checkpoint_repository.restore_checkpoint("unknown")

        mock_retrieve.assert_not_called()
        assert multi_checkpoint_repository.is_restore_verified is False

    def test_retrieve_checkpoint_with_explicit_id_skips_list(
        self, multi_checkpoint_repository, mock_artifact_store
    ):
        with tempfile.TemporaryDirectory() as temp_dir:

            def mock_download(artifact_id, temp_path):
                with zipfile.ZipFile(temp_path, "w") as zf:
                    zf.writestr("test.txt", "content")

            mock_artifact_store.download_artifact.side_effect = mock_download

            multi_checkpoint_repository.retrieve_checkpoint(temp_dir, artifact_id="explicit-id")

        mock_artifact_store.list_artifacts.assert_not_called()
        assert mock_artifact_store.download_artifact.call_args[0][0] == "explicit-id"

    def test_restore_if_available_picks_newest_in_multi_mode(
        self, multi_checkpoint_repository, mock_artifact_store
    ):
        # Store returns newest first.
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [_ts("new", 5), _ts("old", 1)]
        }

        with tempfile.TemporaryDirectory() as temp_dir:

            def mock_download(artifact_id, temp_path):
                with zipfile.ZipFile(temp_path, "w") as zf:
                    zf.writestr("test.txt", "content")

            mock_artifact_store.download_artifact.side_effect = mock_download
            multi_checkpoint_repository.checkpoint_location = temp_dir

            assert multi_checkpoint_repository.restore_if_available() is True

        assert mock_artifact_store.download_artifact.call_args[0][0] == "new"

    def test_restore_if_available_same_second_restores_later_write(
        self,
        multi_checkpoint_repository: CheckpointRepository,
        mock_artifact_store: Mock,
        tmp_path: Path,
    ) -> None:
        # A same-second pair can come back in either order, so restore ranks the retained
        # window rather than trusting the first item.
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [_stamped("z-earlier", 5, 100), _stamped("a-later", 5, 200)]
        }

        def mock_download(artifact_id: str, temp_path: str) -> None:
            with zipfile.ZipFile(temp_path, "w") as zf:
                zf.writestr("test.txt", artifact_id)

        mock_artifact_store.download_artifact.side_effect = mock_download
        multi_checkpoint_repository.checkpoint_location = str(tmp_path)

        assert multi_checkpoint_repository.restore_if_available() is True

        assert mock_artifact_store.list_artifacts.call_args.kwargs["max_results"] == 3
        assert (tmp_path / "test.txt").read_text() == "a-later"

    def test_list_checkpoint_paginates_all_pages(
        self, multi_checkpoint_repository, mock_artifact_store
    ):
        mock_artifact_store.list_artifacts.side_effect = [
            {"artifacts": [_ts("a", 1), _ts("b", 2)], "nextToken": "tok"},
            {"artifacts": [_ts("c", 3)]},
        ]

        result = multi_checkpoint_repository.list_checkpoint()

        assert [c["artifactId"] for c in result] == ["a", "b", "c"]
        assert mock_artifact_store.list_artifacts.call_count == 2
        assert mock_artifact_store.list_artifacts.call_args_list[1].kwargs["next_token"] == "tok"

    def test_select_newest_across_pages(self, multi_checkpoint_repository, mock_artifact_store):
        mock_artifact_store.list_artifacts.side_effect = [
            {"artifacts": [_ts("p1", 1)], "nextToken": "t"},
            {"artifacts": [_ts("p2", 9)]},
        ]

        result = multi_checkpoint_repository.list_restorable_checkpoints()

        assert result[0]["artifactId"] == "p2"

    def test_list_checkpoint_stops_at_absolute_page_cap(
        self, multi_checkpoint_repository, mock_artifact_store
    ):
        # nextToken never clears; loop must stop at the absolute cap and log an error
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [_ts("a", 1)],
            "nextToken": "t",
        }

        with patch("agent_builder_sdk.checkpoint.checkpoint_repository.logger") as mock_logger:
            result = multi_checkpoint_repository.list_checkpoint()

        assert mock_artifact_store.list_artifacts.call_count == _MAX_LIST_CHECKPOINT_PAGES
        assert len(result) == _MAX_LIST_CHECKPOINT_PAGES
        mock_logger.error.assert_called_once()

    def test_list_checkpoint_stops_early_when_limit_reached(
        self, multi_checkpoint_repository, mock_artifact_store
    ):
        # nextToken present but limit met, so no further calls.
        mock_artifact_store.list_artifacts.return_value = {
            "artifacts": [_ts("n1", 5), _ts("n2", 4), _ts("n3", 3), _ts("n4", 2)],
            "nextToken": "more",
        }

        result = multi_checkpoint_repository.list_checkpoint(limit=3)

        assert [c["artifactId"] for c in result] == ["n1", "n2", "n3"]
        assert mock_artifact_store.list_artifacts.call_count == 1
        assert mock_artifact_store.list_artifacts.call_args.kwargs["max_results"] == 3

    def test_list_checkpoint_pages_until_limit_filled(
        self, multi_checkpoint_repository, mock_artifact_store
    ):
        # A page can be short even when more exist, so page until limit met.
        mock_artifact_store.list_artifacts.side_effect = [
            {"artifacts": [_ts("n1", 5)], "nextToken": "t"},
            {"artifacts": [_ts("n2", 4)], "nextToken": "t2"},
        ]

        result = multi_checkpoint_repository.list_checkpoint(limit=2)

        assert [c["artifactId"] for c in result] == ["n1", "n2"]
        assert mock_artifact_store.list_artifacts.call_count == 2

    def test_list_checkpoint_requests_pages_of_at_most_100(
        self, multi_checkpoint_repository: CheckpointRepository, mock_artifact_store: Mock
    ) -> None:
        # ListArtifacts accepts maxResults up to 100, so a larger limit is filled across pages.
        mock_artifact_store.list_artifacts.side_effect = [
            {"artifacts": [_ts(f"p{page}-{i}", 1) for i in range(100)], "nextToken": "more"}
            for page in range(3)
        ]

        result = multi_checkpoint_repository.list_checkpoint(limit=250)

        assert len(result) == 250
        page_sizes = [
            call.kwargs["max_results"] for call in mock_artifact_store.list_artifacts.call_args_list
        ]
        assert page_sizes == [100, 100, 100]

    def test_max_checkpoints_above_cap_is_clamped(self, mock_artifact_store: Mock) -> None:
        with patch(
            "agent_builder_sdk.checkpoint.checkpoint_repository.ArtifactStore",
            return_value=mock_artifact_store,
        ):
            repo = CheckpointRepository("ws1", "job1", "agent1", max_checkpoints=500)

        assert repo.max_checkpoints == MAX_ALLOWED_CHECKPOINTS
        assert repo.multi_checkpoint_enabled is True
