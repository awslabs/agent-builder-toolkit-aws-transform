# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for checkpoint manager.
"""

import os
import tempfile
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Dict
from unittest.mock import Mock, patch

import pytest

from agent_builder_sdk.agent_state.agent_state import IAgentState
from agent_builder_sdk.checkpoint.checkpoint_repository import (
    _MAX_LIST_CHECKPOINT_PAGES,
    CheckpointRepository,
    create_checkpoint_repository,
)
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

            assert os.path.exists(os.path.join(temp_dir, "kept.txt"))
            assert not os.path.exists(stale_file)
            assert not os.path.exists(stale_dir)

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

                assert os.path.exists(os.path.join(dest, "orig.txt"))
                assert not os.path.exists(os.path.join(dest, "a.txt"))
                assert not os.path.exists(os.path.join(dest, "b.txt"))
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
        # Short pages from server filtering, so page until limit met.
        mock_artifact_store.list_artifacts.side_effect = [
            {"artifacts": [_ts("n1", 5)], "nextToken": "t"},
            {"artifacts": [_ts("n2", 4)], "nextToken": "t2"},
        ]

        result = multi_checkpoint_repository.list_checkpoint(limit=2)

        assert [c["artifactId"] for c in result] == ["n1", "n2"]
        assert mock_artifact_store.list_artifacts.call_count == 2
