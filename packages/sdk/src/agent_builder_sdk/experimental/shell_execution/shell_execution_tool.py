# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The ``execute_shell`` tool: read-only programs in the agent container, without a shell.

The tool splits the command into programs and arguments itself and starts each program directly, so
no shell ever reads the text. Three rules keep it read-only and inside one folder:

- Only the programs in ``_PROGRAMS`` start, from the system folders in ``_PATH``. With the arguments
  that ``_ARGUMENT_RULES`` lets through, the caller cannot make them run another program or write a
  file. That is why awk, xargs, tee and python are not on the list. The temporary files that sort
  makes for large input go to a folder that is deleted after the call.
- An argument that names something outside the work folder is refused.
- The programs get a new environment with no variable of the agent, so no credentials.
"""

import logging
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, List, Tuple

from strands.tools import tool

from agent_builder_sdk.experimental.work_dir import DEFAULT_WORK_DIR, path_in
from agent_builder_sdk.util.decorators import experimental
from agent_builder_sdk.util.redact import scrub

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT_SECONDS = 30
_MAX_TIMEOUT_SECONDS = 120
_MAX_OUTPUT_BYTES = 20 * 1024  # for stdout, and the same again for stderr

# Not the PATH of the agent: it can name a folder that the agent writes to.
_PATH = "/usr/bin:/bin:/usr/local/bin"
_ENVIRONMENT = {"PATH": _PATH, "LANG": "C.UTF-8"}

_PROGRAMS = frozenset(
    "basename cat comm cut dirname du echo find grep head ls md5sum nl od paste printf pwd "
    "readlink realpath sed sha256sum sort stat tail tar tr uniq unzip wc zcat".split()
)
# Their arguments are text, not paths.
_TEXT_PROGRAMS = frozenset({"basename", "dirname", "echo", "printf", "tr"})

# Programs that can write a file, start a program, follow links or read a list of file names with
# some arguments. All arguments, each with a NUL in front, must match.
_FILES = r"(?:\0[^-\0][^\0]*)*"


def _all_but(options: str) -> str:
    return rf"(?:\0(?!{options})[^\0]*)*"


_ARGUMENT_RULES = {
    "du": (
        _all_but(r"-[^-\0]*L|--de|--f"),
        "du cannot follow links (-L) or read a list of names (--files0-from)",
    ),
    "find": (
        _all_but(
            r"-(?:L|follow|exec|execdir|ok|okdir|delete|fls|fprint|fprint0|fprintf|files0-from)"
            r"(?:\0|$)"
        ),
        "find cannot follow links (-L), run a program, delete or write (-exec, -ok, -delete, "
        "-fprint, -fls)",
    ),
    "grep": (
        _all_but(r"-[^-\0]*R|--de"),
        "use grep -r, not -R or --dereference-recursive: it does not follow links",
    ),
    "ls": (_all_but(r"-[^-\0]*L|--de"), "ls cannot follow links (-L)"),
    "md5sum": (_all_but(r"-[^-\0]*c|--c"), "md5sum cannot read a list of names (-c)"),
    "sha256sum": (_all_but(r"-[^-\0]*c|--c"), "sha256sum cannot read a list of names (-c)"),
    "sed": (
        rf"\0-n\0(?:\d+|\$)(?:,(?:\d+|\$))?p{_FILES}",
        "sed only prints lines by number: sed -n '10,20p' file. Use grep for a pattern",
    ),
    "sort": (
        r"(?:\0(?:[^-\0][^\0]*|-[bCcdfghiMmnRrsuVz]*(?:[kt][^\0]*)?))*",
        "sort takes short options only, and not -o, -S or -T",
    ),
    "tar": (
        r"\0-?(?:[vzjJ]*t[vzjJ]*|(?=[xvzjJ]*O)(?=[OvzjJ]*x)[xOvzjJ]+)f"
        rf"\0[^-:\0][^:\0]*{_FILES}",
        "tar only lists an archive (tar -tf a.tar) or prints a member (tar -xOf a.tar member)",
    ),
    "uniq": (
        r"(?:\0-[cdDiuz]*(?:[fsw]\d+)?)*",
        "uniq only reads from a pipe and takes short options: sort file | uniq -c",
    ),
    "unzip": (
        rf"\0-[lp]\0[^-\0][^\0]*{_FILES}",
        "unzip only lists an archive (unzip -l a.zip) or prints a member (unzip -p a.zip member)",
    ),
    "wc": (_all_but("--f"), "wc cannot read a list of names (--files0-from)"),
    "zcat": (_FILES, "zcat takes file names only"),
}

# Outside quotes a shell acts on the characters that no alternative takes, so they are an error.
# Inside double quotes that is $ and the backtick.
_TOKEN = re.compile(
    r"""(?P<space>[ \t]+)
    |(?P<pipe>\|)
    |(?P<stderr>2>(?:&1|/dev/null))(?=[ \t|]|\Z)
    |(?P<word>(?:[^\s|;&<>()$`*?\[\\'"]|\\[^\n]|'[^']*'|"(?:[^"\\$`]|\\[^\n])*")+)""",
    re.VERBOSE,
)
_QUOTED = re.compile(r"""'([^']*)'|"((?:[^"\\]|\\.)*)"|\\(.)""", re.DOTALL)

_Stage = Tuple[List[str], int]  # the program with its arguments, and where its stderr goes


def _installed() -> str:
    return " ".join(name for name in sorted(_PROGRAMS) if shutil.which(name, path=_PATH))


def _unquote(match: "re.Match[str]") -> str:
    single, double, escaped = match.groups()
    if double is not None:
        return re.sub(r'\\(["\\$`])', r"\1", double)
    return single if single is not None else escaped


def _split(command: str) -> List[_Stage]:
    """Split ``command`` at its pipes into programs with their arguments."""
    stages: List[_Stage] = [([], subprocess.PIPE)]
    position = 0
    while position < len(command):
        token = _TOKEN.match(command, position)
        if token is None:
            raise ValueError(
                f"cannot read {command[position : position + 20]!r}. This is not a shell: it runs "
                "programs joined by | and knows quotes, 2>&1 and 2>/dev/null. Put the characters "
                "; & < > ( ) $ ` * ? [ in single quotes, make one call for each command, and use "
                "find -name or grep --include for file name patterns"
            )
        position = token.end()
        if token["pipe"]:
            stages.append(([], subprocess.PIPE))
        elif token["stderr"]:
            target = subprocess.STDOUT if token["stderr"] == "2>&1" else subprocess.DEVNULL
            stages[-1] = (stages[-1][0], target)
        elif token["word"]:
            stages[-1][0].append(_QUOTED.sub(_unquote, token["word"]))
    return stages


def _check(argv: List[str], work_dir: Path) -> None:
    """Raise ValueError unless ``argv`` is a program of the list with arguments it may get."""
    if not argv:
        raise ValueError("a program name is missing. || does not work here")
    name, args = argv[0], argv[1:]
    if name not in _PROGRAMS:
        raise ValueError(f"{name!r} is not allowed. Allowed programs: {_installed()}")
    if any("\0" in arg for arg in args):
        raise ValueError("the command contains a NUL character")
    if name in _ARGUMENT_RULES:
        pattern, usage = _ARGUMENT_RULES[name]
        if not re.fullmatch(pattern, "".join(f"\0{arg}" for arg in args), re.DOTALL):
            raise ValueError(usage)
    if name in _TEXT_PROGRAMS:
        return
    for arg in args:
        if arg.startswith("-"):
            # -f/etc/x, --file=../x, and a link in -flink or --file=link (a name has at most 255
            # bytes). A delimiter such as -d/ stays allowed.
            names = (arg[start:] for start in range(max(2, len(arg) - 255), len(arg)))
            if re.search(r"/.|\.\.", arg, re.DOTALL) or any(
                os.path.islink(work_dir / name) for name in names
            ):
                raise ValueError(f"give the path in {arg!r} as an argument of its own")
        # An argument of find and grep can be a pattern such as /api/.
        if name not in ("find", "grep") or os.path.lexists(work_dir / arg):
            try:
                path_in(work_dir, arg)
            except ValueError as e:
                raise ValueError(
                    f"{e}. If it is a pattern, write [/] for its first /. If it is a delimiter, "
                    "write it behind the option: -d/"
                ) from None
    # They try the name of a missing file again with an ending such as .zip or .gz.
    for archive in {"unzip": args[1:2], "zcat": args}.get(name, []):
        if not (work_dir / archive).is_file():
            raise ValueError(f"{archive!r} is not a file")


def _run(stages: List[_Stage], work_dir: Path, timeout: float) -> Tuple[int, bytes, bytes]:
    """Run the stages as a pipeline and return the last exit code, stdout and stderr.

    Keeps one byte more than the limit of each output and drops the rest.

    Raises:
        TimeoutError: The pipeline did not end in time. Its processes are killed.
    """
    deadline = time.monotonic() + timeout
    too_late = f"the command did not end in {timeout:g} seconds and was killed"
    stdout, stderr = bytearray(), bytearray()
    processes: List["subprocess.Popen[bytes]"] = []
    # sort writes temporary files for large input, and a killed sort leaves them behind.
    with tempfile.TemporaryDirectory() as temp, selectors.DefaultSelector() as selector:
        try:
            source: Any = subprocess.DEVNULL
            for argv, stderr_target in stages:
                program = shutil.which(argv[0], path=_PATH)
                if program is None:
                    raise ValueError(f"{argv[0]!r} is not installed in this container")
                process = subprocess.Popen(
                    argv,
                    executable=program,
                    stdin=source,
                    stdout=subprocess.PIPE,
                    stderr=stderr_target,
                    cwd=work_dir,
                    env={**_ENVIRONMENT, "TMPDIR": temp},
                    start_new_session=True,
                )
                processes.append(process)
                if process.stderr:
                    selector.register(process.stderr, selectors.EVENT_READ, stderr)
                if source is not subprocess.DEVNULL:
                    source.close()  # so that a stage gets SIGPIPE when the next one ends
                source = process.stdout
            selector.register(source, selectors.EVENT_READ, stdout)
            while selector.get_map():
                events = selector.select(max(0.0, deadline - time.monotonic()))
                if time.monotonic() >= deadline:
                    raise TimeoutError(too_late)
                for key, _ in events:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    key.data.extend(chunk[: _MAX_OUTPUT_BYTES + 1 - len(key.data)])
            try:
                exit_code = processes[-1].wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise TimeoutError(too_late) from None
        finally:
            for process in processes:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):  # it ended; macOS says EPERM then
                    pass
                process.wait()
                for stream in (process.stdout, process.stderr):
                    if stream:
                        stream.close()
    return exit_code, bytes(stdout), bytes(stderr)


def _decode(output: bytes) -> str:
    text = scrub(output[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="replace"))
    return text + "\n[output truncated]" if len(output) > _MAX_OUTPUT_BYTES else text


def create_shell_tool(work_dir: str = DEFAULT_WORK_DIR) -> Any:
    """Build the ``execute_shell`` tool: read-only programs in the agent container.

    The model can list, search and print the files of one folder, also inside zip and tar archives.
    It cannot write, start another program or read outside the folder, and the programs get no
    credentials.

    Args:
        work_dir: The folder that the tool works in. It is created if it is missing. Every file in
            it can reach the model, so keep credentials and the agent's own storage out of it.
    """
    Path(work_dir).mkdir(parents=True, exist_ok=True)
    root = Path(work_dir).resolve()

    @tool(
        description=(
            f"Run read-only programs on the files in {root}, the current folder. Programs: "
            f"{_installed()}. Join programs with |. This is not a shell: there are no variables, "
            "file name patterns, redirections to a file, ;, &&, || or cd. Quote every pattern: "
            "find . -name '*.json'. sed only prints lines (sed -n '10,20p' file). tar and unzip "
            "only list an archive (tar -tf, unzip -l) or print a member (tar -xOf a.tar member, "
            "unzip -p a.zip member). Paths outside the folder are refused. Returns stdout, stderr "
            "and the exit code; each output is cut at 20 KB."
        )
    )
    @experimental("Runs read-only programs in the agent container.")
    def execute_shell(command: str, timeout_seconds: int = _DEFAULT_TIMEOUT_SECONDS) -> str:
        """Run read-only programs on the files in the work folder.

        Args:
            command: The programs to run, for example: grep -rn 'TODO' src | head -20
            timeout_seconds: Time limit in seconds, at most 120.
        """
        # The command can hold customer data, so the log has only its length.
        try:
            stages = _split(command.strip())
            for argv, _ in stages:
                _check(argv, root)
        except ValueError:
            logger.warning("execute_shell refused a command of %d characters", len(command))
            raise
        timeout = min(max(timeout_seconds, 1), _MAX_TIMEOUT_SECONDS)
        exit_code, stdout, stderr = _run(stages, root, timeout)
        logger.info(
            "execute_shell completed: exit_code=%d, command_length=%d", exit_code, len(command)
        )
        parts = [
            _decode(stdout),
            f"[stderr]\n{_decode(stderr)}" if stderr else "",
            f"[exit code: {exit_code}]",
        ]
        return "\n".join(part for part in parts if part)

    return execute_shell
