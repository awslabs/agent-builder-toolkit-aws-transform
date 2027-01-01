# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The one folder of the agent container that the experimental file tools can reach."""

from pathlib import Path

DEFAULT_WORK_DIR = "/tmp/agent_files"


def path_in(work_dir: Path, path: str) -> Path:
    """Return ``path`` with its symbolic links resolved. A relative path starts at ``work_dir``.

    Raises:
        ValueError: The result is outside ``work_dir``.
    """
    root = work_dir.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"{path!r} is outside the work folder {root}")
    return target
