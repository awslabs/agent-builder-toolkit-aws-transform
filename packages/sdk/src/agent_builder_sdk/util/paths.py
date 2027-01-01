# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Path guard for tools that open a file at a path the model gives.

The guard opens each directory of the path by descriptor and follows no symlink below the tool's
root, so a symlink that appears after a check cannot lead the tool to another place. It needs
POSIX descriptors (Linux, macOS).
"""

import errno
import os
import stat
from contextlib import contextmanager, suppress
from pathlib import PurePosixPath
from typing import Iterator, Set, Tuple

# Where the SDK keeps an agent's state by default, the log files of the agentic MCP server, and the
# folder of the job's auth token. The server and the conversation repository add their own folders.
_protected: Set[str] = {
    os.path.realpath(os.path.expanduser(path))
    for path in (
        "/tmp/agent_runtime",
        "/tmp/orchestrator_agent",
        "/tmp/sub_agent",
        "/tmp/agent_state",
        "/tmp/agent_queue",
        "/tmp/agent_responses",
        "/tmp/atx-mcp-server.log",
        "/tmp/qt-mcp-server.log",
        "~/.aws",
    )
}


def protect(path: str) -> None:
    """Refuse the file or directory ``path``, and all below it, to the guarded tools of this
    process."""
    _protected.add(os.path.realpath(path))


@contextmanager
def open_parent(path: str, root: str, create: bool = False) -> Iterator[Tuple[int, str]]:
    """Open the directory that holds ``path``; yield its descriptor and the file's name in it.

    ``create`` makes missing directories. Raises ValueError, with a reason for the model, when
    ``path`` is not an absolute path below ``root``, has a ``..`` part or a NUL byte, names a
    directory, goes through a symlink, or is in a protected place (see ``protect``). The file
    itself is not checked: open it with ``open_regular_file``.
    """
    if "\0" in path:
        raise ValueError("the path has a NUL byte")
    pure = PurePosixPath(path)
    if ".." in pure.parts:
        raise ValueError(f"{path} has a '..' part")
    if not pure.is_relative_to(root):
        raise ValueError(f"{path} is not an absolute path under {root}")
    parts = pure.relative_to(root).parts
    if not parts or path.endswith("/"):
        raise ValueError(f"{path} is a directory, not a file")
    real = PurePosixPath(os.path.realpath(root), *parts)
    for place in tuple(_protected):
        if real.is_relative_to(place):
            raise ValueError(f"{path} is in the agent's own runtime state ({place})")

    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, dir_fd=directory)
            try:
                child = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory
                )
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(f"{part!r} in {path} is a symlink or not a directory") from e
                raise
            os.close(directory)
            directory = child
        yield directory, parts[-1]
    finally:
        os.close(directory)


def open_regular_file(name: str, flags: int, directory: int) -> int:
    """os.open of ``name`` in the open ``directory``. Raises ValueError for a symlink and for
    anything that is not a regular file, such as a FIFO, without blocking on it."""
    try:
        file = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666, dir_fd=directory)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise ValueError(f"{name} is a symlink") from e
        raise
    if not stat.S_ISREG(os.fstat(file).st_mode):
        os.close(file)
        raise ValueError(f"{name} is not a regular file")
    return file
