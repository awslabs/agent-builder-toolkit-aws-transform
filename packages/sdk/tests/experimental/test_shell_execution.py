# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the execute_shell tool. They run the real programs of the host."""

import io
import os
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from agent_builder_sdk.experimental.shell_execution import create_shell_tool, shell_execution_tool

pytestmark = pytest.mark.filterwarnings("ignore::FutureWarning")


@pytest.fixture
def outside(tmp_path):
    """A folder next to the work folder, with a file that no command may print."""
    folder = tmp_path / "outside"
    folder.mkdir()
    for name in ("secret", "a.tar", "a.zip", "g.gz"):
        (folder / name).write_text("TOP-SECRET\n")
    return folder


@pytest.fixture
def work(tmp_path, outside):
    folder = tmp_path / "work"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_text("one\ntwo\nthree\ntwo\n")
    (folder / "sub" / "b.json").write_text('{"id": 1}\n')
    (folder / "it's $5; (ok).txt").write_text("odd name\n")
    (folder / "link").symlink_to(outside / "secret")
    (folder / "linkdir").symlink_to(outside)
    (folder / "linked.zip").symlink_to(outside / "a.zip")
    (folder / "linked.gz").symlink_to(outside / "g.gz")
    (folder / "names").write_bytes(b"../outside/secret\0")
    with tarfile.open(folder / "a.tar.gz", "w:gz") as tar:
        for name, data in {"dir/m.txt": b"tar member\n", "a.txt": b"from tar\n"}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with zipfile.ZipFile(folder / "a.zip", "w") as archive:
        archive.writestr("dir/m.txt", "zip member\n")
    return folder


@pytest.fixture
def shell(work):
    return create_shell_tool(str(work))


@pytest.mark.parametrize("command, output", [
    ("cat a.txt", "one\ntwo\nthree\ntwo\n"),
    ("  cat a.txt\n", "one\ntwo\nthree\ntwo\n"),
    ("cat a.txt | sort | uniq -c | sort -rn | head -n 1", "      2 two\n"),
    ("grep -rn 'id' --include='*.json' .", './sub/b.json:1:{"id": 1}\n'),
    ("find . -name '*.json' -type f", "./sub/b.json\n"),
    ("sed -n '2,3p' a.txt", "two\nthree\n"),
    ("sed -n '$p' a.txt", "two\n"),
    ("sort -t, -k1,1 -u a.txt", "one\nthree\ntwo\n"),
    ("cut -d/ -f2 sub/b.json", '{"id": 1}\n'),
    ("echo x/y | tr / _", "x_y\n"),
    ("tar -tzf a.tar.gz", "dir/m.txt\na.txt\n"),
    ("tar -xOf a.tar.gz dir/m.txt", "tar member\n"),
    ("tar xzOf a.tar.gz a.txt", "from tar\n"),
    ("unzip -p a.zip dir/m.txt", "zip member\n"),
    ("zcat a.tar.gz | tar -tf a.tar.gz dir/m.txt", "dir/m.txt\n"),
    ("grep -c /api/v1 a.txt | wc -l", "1\n"),
    ("ls -1 sub", "b.json\n"),
    ("du -a sub | wc -l", "2\n"),
    # Quotes and escapes give literal text.
    (
        "echo 'a | b; $(c) `d` > e' \"f's\" g\\ h \\; \"\\$5 \\\" \\x\"",
        "a | b; $(c) `d` > e f's g h ; $5 \" \\x\n",
    ),
    ("echo a'b'\"c\"d ''", "abcd \n"),
    ("cat 'it'\\''s $5; (ok).txt'", "odd name\n"),
    ("echo {a,b} ~ '#' x=1", "{a,b} ~ # x=1\n"),
    ("cat missing 2>/dev/null | wc -c", "0\n"),
    ("cat missing 2>&1 | grep -c 'No such file'", "1\n"),
    ("head -c 3 | wc -c", "0\n"),  # stdin is empty
])
def test_runs(shell, command, output):
    assert shell(command=command) == f"{output}\n[exit code: 0]"


# Each one would write "pwned", run a program that is not on the list or print the secret, in a
# shell or through an option of the program.
ATTACKS = [
    # Other programs, and other ways to name one.
    "curl https://example.com", "python3 -c 'print(1)'", "bash -c 'touch pwned'", "sh", "env",
    "xargs touch",
    "awk 'BEGIN{system(\"touch pwned\")}'", "tee pwned", "touch pwned", "rm a.txt",
    "cp a.txt pwned",
    "/bin/cat a.txt", "./cat a.txt", "../outside/cat", "'cat a.txt'", "CAT a.txt", "", "   ", "''",
    "PATH=. cat a.txt", "LD_PRELOAD=./x.so cat a.txt",
    # A second command.
    "cat a.txt; touch pwned", "cat a.txt;touch pwned", "cat a.txt && touch pwned",
    "false || touch pwned",
    "cat a.txt & touch pwned", "cat a.txt\ntouch pwned", "cat a.txt\r\ntouch pwned",
    "cat a.txt \\\ntouch pwned",
    "cat a.txt | touch pwned", "cat a.txt | | wc", "| cat a.txt", "cat a.txt |",
    "cat a.txt |& touch pwned",
    "cat a.txt\x0btouch pwned", "cat a.txt\u2028touch pwned",
    # Substitutions and variables.
    "echo $(touch pwned)", "echo `touch pwned`", 'echo "$(touch pwned)"', 'echo "`touch pwned`"',
    "echo $HOME",
    'echo "$HOME"', "echo ${HOME}", "cat <(touch pwned)", "echo $'\\x41'", "(touch pwned)",
    "echo x$((1+1))",
    # Redirections, patterns, and quotes that do not end.
    "echo x > pwned", "echo x >> pwned", "echo x >pwned", "echo x 1>pwned", "echo x 2>pwned",
    "echo x &>pwned",
    "cat < a.txt", "cat <<EOF", "echo x 2>/dev/nullpwned", "cat *.txt", "cat ?.txt", "cat [a].txt",
    "echo 'x", 'echo "x', "echo x\\", "echo x' ; touch pwned", "echo '\\'; touch pwned'",
    # Options that run a program.
    "find . -exec touch pwned ;", "find . -exec touch pwned '{}' ';'",
    "find . -name a.txt -execdir touch pwned '{}' +",
    "find . -ok touch pwned ';'", "find . -okdir touch pwned ';'", "find . '-exec' touch pwned ';'",
    "find . \"-ex\"ec touch pwned ';'", "find . -\\exec touch pwned ';'",
    "sort --compress-program=./x a.txt", "sort --comp ./x a.txt",
    "tar -xOf a.tar.gz --to-command='touch pwned'", "tar -I 'touch pwned' -tf a.tar.gz",
    "tar -tIf ./x a.tar.gz",
    "tar -tf a.tar.gz --checkpoint=1 --checkpoint-action=exec='touch pwned'",
    "tar tIf ./x a.tar.gz",
    "tar --use-compress-program=./x -tf a.tar.gz", "tar -tFf ./x a.tar.gz", "tar -tf host:a.tar",
    "tar -tf a.tar.gz -T a.txt", "tar -tf host:a.tar --rsh-command=./x",
    "sed -n '1e touch pwned' a.txt", "sed 's/one/touch pwned/e' a.txt", "sed -n -f a.txt a.txt",
    # Options and arguments that write or delete.
    "find . -delete", "find . -name a.txt -delete", "find . -fprint pwned",
    "find . -fprintf pwned x",
    "find . -fls pwned", "find . -fprint0 pwned", "sort -o pwned a.txt", "sort -opwned a.txt",
    "sort -uo pwned a.txt",
    "sort a.txt --output=pwned", "sort a.txt --o pwned", "sort -- a.txt -o pwned",
    "sort -T . a.txt",
    "uniq a.txt pwned", "uniq -c a.txt pwned", "uniq - pwned", "uniq -- - -pwned",
    "sed -i 's/one/x/' a.txt",
    "sed -n -i '1p' a.txt", "sed -ni '1p' a.txt", "sed -n '1w pwned' a.txt", "sed -n '1p' -i a.txt",
    "sed -n '1p' a.txt --in-place", "tar -xf a.tar.gz", "tar xf a.tar.gz dir",
    "tar -cf pwned a.txt",
    "tar -xOf a.tar.gz -C sub", "tar -xOxf a.tar.gz --no-to-stdout", "tar --extract -f a.tar.gz",
    "tar -rf a.tar a.txt",
    "unzip a.zip", "unzip -o a.zip", "unzip -p a.zip -d sub", "unzip -l a.zip -d sub",
    "unzip -d sub a.zip",
    # Files outside the work folder.
    "cat ../outside/secret", "cat link", "cat linkdir/secret", "cat sub/../../outside/secret",
    "ls /", "ls ..",
    "cat /proc/self/environ", "cat /proc/1/environ", "cat /etc/passwd", "cat /dev/stdin",
    "head -n 1 link",
    "grep -r TOP ../outside", "grep -r TOP linkdir", "grep -R TOP .", "grep -rR TOP .",
    "grep -nR TOP .",
    "grep --dereference-recursive TOP .", "grep --deref TOP .", "grep -f../outside/secret a.txt",
    "grep --file=../outside/secret a.txt", "grep -f/etc/passwd a.txt", "find ../outside",
    "find linkdir/",
    "wc --files0-from=../outside/secret", "zcat link", "tar -tf ../outside/a.tar",
    "unzip -p ../outside/a.zip",
    # The same with a link that the program finds, a list of names, or a name that gets an ending.
    "find -L . -name secret", "find . -follow -name secret", "ls -LR .", "ls -lRL .",
    "ls -R --dereference .",
    "du -aL .", "du -a --deref .", "zcat -rf .", "wc --files0-from=names", "wc --files=names",
    "du --files0-from=names",
    "sha256sum -c names", "sha256sum --check names", "md5sum -bc names", "unzip -p ../outside/a",
    "unzip -l linked",
    "grep -flink a.txt", "grep -nflink a.txt", "grep --file=link a.txt",
    "grep --exclude-from=link one a.txt", "du --exclude-from=link .", "du -Xlink .",
    "zcat ../outside/g", "zcat linked", "cat /proc/999999999/environ", "md5sum --check names",
    "sha256sum -bc names", "find -files0-from names", "sort -S 1 a.txt", "tar -tf :a.tar",
    "tar -tf --checkpoint a.tar.gz", "unzip -p -x a.zip", "sed -n '/one/w pwned' a.txt",
    "sed -n '1p' link", "sort link", "cut -c 1-3 link", "od -c link", "paste a.txt link",
    "tail -n +1 link",
]


@pytest.mark.parametrize("command", ATTACKS)
def test_refuses(shell, work, outside, command):
    before = sorted(p.relative_to(work) for p in work.rglob("*"))
    started = AssertionError("a program was started")
    with mock.patch.object(subprocess, "Popen", side_effect=started):
        with pytest.raises(ValueError) as error:
            shell(command=command)
    assert "TOP-SECRET" not in str(error.value)
    assert sorted(p.relative_to(work) for p in work.rglob("*")) == before


def test_an_absolute_link_target_in_the_command_is_refused(shell, outside):
    with pytest.raises(ValueError, match="is outside the work folder"):
        shell(command=f"cat {outside}/secret")


def test_the_list_of_programs():
    """Read the documentation of each option of a program before you add it: see _ARGUMENT_RULES."""
    assert sorted(shell_execution_tool._PROGRAMS) == [
        "basename", "cat", "comm", "cut", "dirname", "du", "echo", "find", "grep", "head", "ls",
        "md5sum", "nl", "od", "paste", "printf", "pwd", "readlink", "realpath", "sed", "sha256sum",
        "sort", "stat", "tail", "tar", "tr", "uniq", "unzip", "wc", "zcat",
    ]


TEXT_PROGRAMS = {"basename", "dirname", "echo", "printf", "tr"}


@pytest.mark.parametrize("program", sorted(shell_execution_tool._PROGRAMS - TEXT_PROGRAMS))
def test_no_program_gets_a_path_outside_the_folder(shell, program):
    for path in ("../outside/secret", "link"):
        with pytest.raises(ValueError):
            shell(command=f"{program} {path}")


@pytest.mark.parametrize("command", ["cut -d / -f 1 a.txt", "grep -rn /etc ."])
def test_a_refused_pattern_or_delimiter_gets_a_hint(shell, command):
    with pytest.raises(ValueError, match=r"write \[/\] for its first /.*-d/"):
        shell(command=command)
    assert "[exit code: 1]" in shell(command="grep -rn '[/]etc' .")


def test_a_nul_character_is_refused(shell):
    with pytest.raises(ValueError, match="NUL"):
        shell(command="sort '\0-o\0pwned' a.txt")


@pytest.mark.parametrize("command", [
    "tar -xOf a.tar.gz", "unzip -p a.zip", "unzip -l a.zip", "tar -tf a.tar.gz",
])
def test_archives_are_not_extracted(shell, work, command):
    (work / "a.txt").unlink()
    shell(command=command)
    assert not (work / "a.txt").exists() and not (work / "dir").exists()


def test_recursive_programs_do_not_follow_links(shell):
    for command in ("grep -r TOP .", "grep -r TOP"):
        assert "TOP-SECRET" not in shell(command=command)


def test_the_programs_get_no_variable_of_the_agent(shell, monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s3cr3t")
    monkeypatch.setenv("AUTHORIZATION_TOKEN", "t0k3n")
    with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        shell(command="cat a.txt | wc -l")
    assert [call.kwargs["env"] for call in popen.call_args_list] == [
        {"PATH": "/usr/bin:/bin:/usr/local/bin", "LANG": "C.UTF-8", "TMPDIR": mock.ANY}
    ] * 2


def test_temporary_files_do_not_outlive_the_call(shell, slow_cat, tmp_path):
    slow_cat(f"kill -9 $!; echo x > $TMPDIR/left; echo $TMPDIR > {tmp_path}/temp; /bin/sleep 300")
    with pytest.raises(TimeoutError):
        shell(command="cat a.txt", timeout_seconds=1)
    assert not os.path.exists((tmp_path / "temp").read_text().strip())


def test_programs_do_not_come_from_the_path_of_the_agent(shell, tmp_path, monkeypatch):
    fake = tmp_path / "cat"
    fake.write_text("#!/bin/sh\necho fake\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    assert "fake" not in shell(command="cat a.txt")


def test_credentials_in_a_file_are_redacted(shell, work):
    (work / "env").write_text("AWS_KEY=AKIAIOSFODNN7EXAMPLE\nregion=x\n")
    assert shell(command="cat env") == "AWS_KEY=<redacted>\nregion=x\n\n[exit code: 0]"


def test_exit_code_and_stderr(shell):
    result = shell(command="cat missing")
    assert "[stderr]\n" in result and "No such file" in result and result.endswith("[exit code: 1]")


def test_output_limit(shell, work):
    (work / "big").write_bytes(b"\xff" + b"x" * 5_000_000)
    result = shell(command="cat big")
    assert result.endswith("x\n[output truncated]\n[exit code: 0]") and len(result) < 21 * 1024
    assert shell(command="cat big | head -c 2 | wc -c") == "2\n\n[exit code: 0]"
    _, stdout, _ = shell_execution_tool._run([(["cat", "big"], subprocess.PIPE)], work, 30)
    assert len(stdout) == 20 * 1024 + 1  # the rest is not kept in memory


@pytest.fixture
def slow_cat(tmp_path, monkeypatch):
    """A ``cat`` that leaves a child behind. The child keeps the output open."""
    folder = tmp_path / "bin"
    folder.mkdir()
    program = folder / "cat"
    monkeypatch.setattr(shell_execution_tool, "_PATH", str(folder))

    def write(last_line):
        program.write_text(
            f"#!/bin/sh\ntrap '' TERM\n/bin/sleep 300 &\necho $! > {tmp_path}/pid\n{last_line}\n"
        )
        program.chmod(0o755)
        return tmp_path / "pid"

    return write


def _ended(pid_file):
    """Whether the process ends within 2 seconds: a kill takes a moment."""
    for _ in range(40):
        try:
            stat = Path(f"/proc/{pid_file.read_text().strip()}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return True
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return True
        time.sleep(0.05)
    return False


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="reads /proc")
@pytest.mark.parametrize("last_line", ["wait", "exit 0"])
def test_a_timeout_kills_the_whole_process_group(shell, slow_cat, last_line):
    pid_file = slow_cat(last_line)
    start = time.monotonic()
    with pytest.raises(TimeoutError, match="did not end in 1 seconds"):
        shell(command="cat a.txt", timeout_seconds=1)
    assert time.monotonic() - start < 10
    assert _ended(pid_file)


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="reads /proc")
def test_no_process_outlives_a_command_that_ends(shell, slow_cat):
    pid_file = slow_cat("kill -9 $!; /bin/sleep 300 >/dev/null 2>&1 &\necho $! > ${0%/bin/cat}/pid")
    shell(command="cat a.txt", timeout_seconds=5)
    assert _ended(pid_file)


def test_a_program_that_closes_its_output_still_times_out(shell, slow_cat):
    slow_cat("kill -9 $!; exec 1>&- 2>&-; /bin/sleep 300")
    with pytest.raises(TimeoutError):
        shell(command="cat a.txt", timeout_seconds=1)


def test_the_timeout_has_a_maximum(shell):
    with mock.patch.object(shell_execution_tool, "_run", return_value=(0, b"", b"")) as run:
        shell(command="cat a.txt", timeout_seconds=9999)
        shell(command="cat a.txt", timeout_seconds=-1)
    assert [call.args[2] for call in run.call_args_list] == [120, 1]


def test_a_program_that_is_not_installed(shell, monkeypatch, tmp_path):
    monkeypatch.setattr(shell_execution_tool, "_PATH", str(tmp_path / "empty"))
    with pytest.raises(ValueError, match="'cat' is not installed in this container"):
        shell(command="cat a.txt")


def test_the_model_sees_only_installed_programs(slow_cat, work):
    slow_cat("")
    assert "Programs: cat. Join" in create_shell_tool(str(work)).tool_spec["description"]


def test_the_log_has_no_command_text(shell, caplog):
    caplog.set_level("DEBUG")
    shell(command="echo hunter2hunter2")
    with pytest.raises(ValueError):
        shell(command="curl hunter2hunter2")
    assert "exit_code=0" in caplog.text and "refused a command" in caplog.text
    assert "hunter2" not in caplog.text


def test_tool_spec(tmp_path):
    spec = create_shell_tool(str(tmp_path / "new")).tool_spec
    assert spec["name"] == "execute_shell" and str(tmp_path / "new") in spec["description"]
    properties = spec["inputSchema"]["json"]["properties"]
    assert properties["command"]["description"].startswith("The programs to run")
    assert (tmp_path / "new").is_dir()


def test_a_relative_work_folder_does_not_move(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    shell = create_shell_tool("rel")
    (tmp_path / "rel" / "a").write_text("a\n")
    monkeypatch.chdir("/")
    assert shell(command="cat a").startswith("a\n")
