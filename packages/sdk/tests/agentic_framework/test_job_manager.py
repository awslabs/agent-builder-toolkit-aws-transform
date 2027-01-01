# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for JobManager.
"""

import logging
from unittest import mock

import pytest

from agent_builder_sdk.agentic_framework.job_manager import JobManager, JobStatus


@pytest.fixture
def mock_client():
    """Mock agentic API client."""
    return mock.Mock()


@pytest.fixture
def job_manager(mock_client):
    """Create JobManager instance for testing."""
    with mock.patch(
        "agent_builder_sdk.agentic_framework.agentic_api_helper.retrieve_auth_token",
        return_value="test-token",
    ):
        manager = JobManager(
            workspace_id="test-workspace",
            job_id="test-job",
            agent_instance_id="test-agent",
            client=mock_client,
        )
        yield manager


class TestJobManager:
    """Test JobManager class."""

    def test_update_job_status_success(self, job_manager, mock_client):
        """Test successful job status update."""
        mock_client.get_job.return_value = {"job": {"statusDetails": {"status": "EXECUTING"}}}
        mock_client.update_job_status.return_value = {"status": "success"}

        result = job_manager.update_job_status(JobStatus.EXECUTING)

        assert result == {"status": "success"}
        mock_client.update_job_status.assert_called_once()
        call_args = mock_client.update_job_status.call_args[1]
        assert call_args["status"] == "EXECUTING"

    def test_update_job_status_with_info(self, job_manager, mock_client):
        """Test job status update with status info."""
        mock_client.get_job.return_value = {"job": {"statusDetails": {"status": "EXECUTING"}}}
        mock_client.update_job_status.return_value = {"status": "success"}
        status_info = {"message": "Test message"}

        result = job_manager.update_job_status(JobStatus.FAILED, status_info)

        assert result == {"status": "success"}
        call_args = mock_client.update_job_status.call_args[1]
        assert call_args["status"] == "FAILED"
        assert call_args["statusInfo"] == status_info

    def test_update_job_status_error(self, job_manager, mock_client):
        """Test job status update error handling."""
        mock_client.get_job.return_value = {"job": {"statusDetails": {"status": "EXECUTING"}}}
        mock_client.update_job_status.side_effect = Exception("API error")

        with pytest.raises(Exception, match="API error"):
            job_manager.update_job_status(JobStatus.EXECUTING)

    def test_create_worklog_adds_a_row_to_the_step(self, job_manager, mock_client):
        job_manager.create_worklog("0001-step", "Read 3 files")

        request = mock_client.create_worklog.call_args[1]
        assert request["worklog"]["description"] == "Read 3 files"
        assert request["worklog"]["attributeMap"] == {"STEP_ID": "0001-step"}
        assert request["worklog"]["timestamp"].tzinfo is not None
        assert request["requestContext"]["agentInstanceId"] == job_manager.agent_instance_id

    def test_create_worklog_raises_the_error_of_the_service(self, job_manager, mock_client):
        mock_client.create_worklog.side_effect = Exception("API error")

        with pytest.raises(Exception, match="API error"):
            job_manager.create_worklog("0001-step", "Read 3 files")

    def test_update_job_status_skipped_when_terminal(self, job_manager, mock_client):
        """Test UpdateJobStatus is skipped when the job is already in a terminal state."""
        for terminal_status in ("COMPLETED", "FAILED", "STOPPED"):
            mock_client.reset_mock()
            mock_client.get_job.return_value = {
                "job": {"statusDetails": {"status": terminal_status}}
            }

            result = job_manager.update_job_status(JobStatus.COMPLETED)

            assert result == {}
            mock_client.get_job.assert_called_once()
            mock_client.update_job_status.assert_not_called()

    def test_update_job_status_allows_transition_into_terminal(self, job_manager, mock_client):
        """Test transition from a non-terminal state into a terminal state still calls the API."""
        mock_client.get_job.return_value = {"job": {"statusDetails": {"status": "EXECUTING"}}}
        mock_client.update_job_status.return_value = {"status": "success"}

        result = job_manager.update_job_status(JobStatus.COMPLETED)

        assert result == {"status": "success"}
        mock_client.update_job_status.assert_called_once()
        call_args = mock_client.update_job_status.call_args[1]
        assert call_args["status"] == "COMPLETED"

    def test_update_job_status_proceeds_when_status_check_fails(
        self, job_manager: JobManager, mock_client: mock.Mock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A failed terminal-state check does not hold back the update."""
        mock_client.get_job.side_effect = RuntimeError("GetJob throttled")
        mock_client.update_job_status.return_value = {"status": "success"}

        with caplog.at_level(logging.WARNING):
            result = job_manager.update_job_status(JobStatus.FAILED, {"message": "boom"})

        assert result == {"status": "success"}
        mock_client.get_job.assert_called_once()
        mock_client.update_job_status.assert_called_once()
        call_args = mock_client.update_job_status.call_args[1]
        assert call_args["status"] == "FAILED"
        assert call_args["statusInfo"] == {"message": "boom"}
        assert "without the terminal-state check: GetJob throttled" in caplog.text

    def test_get_job_status_success(self, job_manager, mock_client):
        """Test successful job status retrieval."""
        mock_client.get_job.return_value = {"job": {"statusDetails": {"status": "EXECUTING"}}}

        status = job_manager.get_job_status()

        assert status == "EXECUTING"
        mock_client.get_job.assert_called_once()
        call_args = mock_client.get_job.call_args[1]
        assert call_args["includeObjective"] is False

    def test_get_job_status_error(self, job_manager, mock_client):
        """Test job status retrieval error handling."""
        mock_client.get_job.side_effect = Exception("API error")

        with pytest.raises(Exception, match="API error"):
            job_manager.get_job_status()

    def test_transition_to_executing_when_assessing(self, job_manager, mock_client):
        """Test transition from ASSESSING to EXECUTING."""
        mock_client.get_job.return_value = {"job": {"statusDetails": {"status": "ASSESSING"}}}
        mock_client.update_job_status.return_value = {"status": "success"}

        job_manager.transition_to_executing_if_assessing()

        # get_job is called twice: once by transition_to_executing_if_assessing itself,
        # and once by the terminal-state guard inside update_job_status.
        assert mock_client.get_job.call_count == 2
        mock_client.update_job_status.assert_called_once()
        call_args = mock_client.update_job_status.call_args[1]
        assert call_args["status"] == "EXECUTING"

    def test_transition_goes_through_update_job_status(
        self, job_manager: JobManager, mock_client: mock.Mock
    ) -> None:
        """A subclass that overrides update_job_status also gets the automatic transition."""
        mock_client.get_job.return_value = {"job": {"statusDetails": {"status": "ASSESSING"}}}

        with mock.patch.object(job_manager, "update_job_status") as update_job_status:
            job_manager.transition_to_executing_if_assessing()

        update_job_status.assert_called_once_with(JobStatus.EXECUTING)
        mock_client.update_job_status.assert_not_called()

    def test_transition_to_executing_when_not_assessing(self, job_manager, mock_client):
        """Test no transition when not in ASSESSING status."""
        mock_client.get_job.return_value = {"job": {"statusDetails": {"status": "EXECUTING"}}}

        job_manager.transition_to_executing_if_assessing()

        mock_client.get_job.assert_called_once()
        mock_client.update_job_status.assert_not_called()

    def test_transition_to_executing_handles_get_error(self, job_manager, mock_client):
        """Test transition handles get_job_status error."""
        mock_client.get_job.side_effect = Exception("API error")

        with pytest.raises(Exception, match="API error"):
            job_manager.transition_to_executing_if_assessing()

        mock_client.update_job_status.assert_not_called()
