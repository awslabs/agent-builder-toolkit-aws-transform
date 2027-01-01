# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""File tools for an agent without a shell: write a text file, upload a file as an artifact,
download an artifact to a file. Opt-in: pass the ones you want in ``custom_tools``.

All three work under /tmp only and refuse symlinks and the agent's own runtime state (see
``agent_builder_sdk.util.paths``). Both transfers stream, so a file is never held in memory.
"""

import logging
import os
import tempfile
from typing import Any, Dict, Optional

from strands.tools import tool

from agent_builder_sdk.agentic_framework.artifact_store import ArtifactStore, artifact_file_name
from agent_builder_sdk.agentic_framework.client_factory import get_agentic_api_client
from agent_builder_sdk.agentic_framework.common import calculate_file_digest
from agent_builder_sdk.env_var import get_agent_context_from_env
from agent_builder_sdk.errors import UserBaseAgentError
from agent_builder_sdk.util.paths import open_parent, open_regular_file
from agent_builder_sdk.util.redact import scrub_transfer_error
from agent_builder_types.literals import CategoryTypeType, FileTypeType, VisibilityType

logger = logging.getLogger(__name__)

_ROOT = "/tmp"

_MAX_WRITE_BYTES = 256 * 1024
# An artifact is uploaded in a single PUT, and S3 takes at most 5 GiB in one.
_MAX_UPLOAD_BYTES = 5 << 30


def _artifact_store() -> ArtifactStore:
    context = get_agent_context_from_env()
    return ArtifactStore(
        workspace_id=context.workspace_id,
        job_id=context.job_id,
        agent_instance_id=context.agent_instance_id,
        client=get_agentic_api_client(),
    )


def _failure(error: Exception) -> Dict[str, Any]:
    """The failed result, in the form of the MCP artifact tools, with no presigned URL in it."""
    result = {"success": False, "error": scrub_transfer_error(str(error))}
    if isinstance(error, UserBaseAgentError):
        result["is_user_error"] = True
        result["customer_facing_message"] = error.user_facing_message
    return result


# Async without an await: Strands runs the calls of one model turn in parallel, each sync tool in its
# own thread, which would mix up or lose sections of a file. On the event loop they run in order.
@tool
async def write_file(path: str, content: str, append: bool = False) -> str:
    """Write text to a file under /tmp. The content is written as it is: escape nothing.

    Write a long document one section per call: the first call creates the file, and each later
    call passes append=True. Calls run in the order you make them. A very long content can time out while you generate it, and then
    nothing is written.

    Args:
        path: Absolute path of the file, under /tmp. Missing directories are created.
        content: The text to write, at most 256 KiB in UTF-8.
        append: Add to the end of the file instead of replacing its content.

    Returns:
        The bytes written and the new size of the file, or a message that starts with "Error:".
    """
    try:
        data = content.encode("utf-8")
    except UnicodeEncodeError as e:
        return f"Error: content is not valid Unicode: {e}"
    if len(data) > _MAX_WRITE_BYTES:
        return (
            f"Error: content is {len(data)} bytes, over the {_MAX_WRITE_BYTES} bytes of one call. "
            "Write it in sections with append=True."
        )
    try:
        with open_parent(path, _ROOT, create=True) as (directory, name):
            fd = open_regular_file(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND, directory)
        with os.fdopen(fd, "ab") as file:
            if not append:
                file.truncate(0)
            file.write(data)
            file.flush()
            size = os.fstat(fd).st_size
    except (OSError, ValueError) as e:
        return f"Error: cannot write the file: {e}"
    # Sizes only: the content can be sensitive.
    logger.info("write_file: %d bytes to %s, now %d bytes", len(data), path, size)
    return (
        f"{'Appended' if append else 'Wrote'} {len(data)} bytes to {path} "
        f"(file is now {size} bytes)."
    )


@tool
def upload_file_as_artifact(
    file_path: str,
    category_type: CategoryTypeType,
    file_type: FileTypeType,
    visibility: VisibilityType = "INTERNAL",
    label: Optional[str] = None,
    description: Optional[str] = None,
    plan_step_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Upload a file under /tmp as a new artifact, in one call: the digest, the upload URL, the
    transfer and the completion are all done here. Finish writing the file first.

    For a file that the user must receive, pass category_type="CUSTOMER_OUTPUT" and
    visibility="EXTERNAL".

    Args:
        file_path: Absolute path of the file, under /tmp. Its name is stored with the artifact.
        category_type: What the artifact is for.
        file_type: The format of the file. Use OTHER for an image.
        visibility: EXTERNAL when the user must be able to open it, else INTERNAL.
        label: Short title, at most 100 characters.
        description: What the file holds. None of the characters @ # $ % ^ & * < > is allowed.
        plan_step_id: The job plan step to attach the artifact to.

    Returns:
        {"success": true, "artifact_id", "file_size"}, or {"success": false, "error"} and, when
        the customer's own bucket is the cause, "customer_facing_message". Nothing raises.
    """
    try:
        with open_parent(file_path, _ROOT) as (directory, name):
            fd = open_regular_file(name, os.O_RDONLY, directory)
        with os.fdopen(fd, "rb") as file:
            size = os.fstat(fd).st_size
            if size > _MAX_UPLOAD_BYTES:
                raise ValueError(
                    f"{file_path} is {size} bytes, over the {_MAX_UPLOAD_BYTES} bytes of one upload"
                )
            # The open file, not its path, which could lead to another file by now.
            opened = f"/dev/fd/{fd}"
            digest = calculate_file_digest(opened)
            file.seek(0)  # macOS: a file opened through /dev/fd shares the offset.
            artifact_id = _artifact_store().upload_artifact(
                b"",
                digest,
                category_type=category_type,
                file_type=file_type,
                plan_step_id=plan_step_id,
                label=label,
                source_file_path=opened,
                file_name=name,
                description=description,
                visibility=visibility,
            )
    except Exception as e:
        return _failure(e)
    logger.info("upload_file_as_artifact: %s (%d bytes) is %s", file_path, size, artifact_id)
    return {"success": True, "artifact_id": artifact_id, "file_size": size}


@tool
def download_artifact_to_file(
    artifact_id: str, output_dir: str, visibility: VisibilityType = "INTERNAL"
) -> Dict[str, Any]:
    """Download an artifact to a file under /tmp, in one call.

    The file gets the name that is stored with the artifact and replaces a file of that name, so
    use a new output_dir for each artifact.

    Args:
        artifact_id: The artifact to download.
        output_dir: Absolute path of a directory under /tmp. It is created when missing.
        visibility: INTERNAL for the artifact store copy, EXTERNAL for the copy the user sees.

    Returns:
        {"success": true, "artifact_id", "file_path", "file_size"}, or {"success": false, "error"}
        and, when the customer's own bucket is the cause, "customer_facing_message". Nothing
        raises.
    """
    try:
        store = _artifact_store()
        file_name = artifact_file_name(store.get_artifact_metadata(artifact_id))
        file_path = os.path.join(output_dir, file_name)
        with (
            open_parent(file_path, _ROOT, create=True) as (directory, name),
            tempfile.TemporaryDirectory(dir=_ROOT) as staging,
        ):
            staged = os.path.join(staging, "artifact")
            store.download_artifact(artifact_id, staged, visibility=visibility)
            size = os.path.getsize(staged)
            # A rename replaces a symlink at the destination; it does not follow it.
            os.replace(staged, name, dst_dir_fd=directory)
    except Exception as e:
        return _failure(e)
    logger.info("download_artifact_to_file: %s to %s (%d bytes)", artifact_id, file_path, size)
    return {
        "success": True,
        "artifact_id": artifact_id,
        "file_path": file_path,
        "file_size": size,
    }
