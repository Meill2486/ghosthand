# pyright: standard
import asyncio
import os
import shlex
import shutil
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import cast

import anyio
import asyncssh
import pytest
from asyncssh.constants import FILEXFER_TYPE_DIRECTORY, FILEXFER_TYPE_REGULAR
from mcp.types import CallToolResult

from ghosthand.errors import GhosthandError
from ghosthand.mcp_server import create_server
from ghosthand.project import SSHProject
from ghosthand.remote_exec import (
    _MAX_MATCH_TEXT,
    _TRUNCATED_PREFIX,
    _TRUNCATED_SUFFIX,
    _git_grep_pathspecs,
    _truncate_match_text,
    run_command,
)
from ghosthand.settings import OUTPUT_LIMIT, Settings


async def test_exec_captures_independent_streams_and_quotes_cwd(
    remote, process, remote_root
):
    project, _, connection, _ = remote
    running = process("start:" + "x" * OUTPUT_LIMIT + ":end", "diagnostic", 7)
    connection.create_process.side_effect = None
    connection.create_process.return_value = running
    cwd = "it's here"
    result = await project.ssh_exec("work; more", cwd=cwd)
    assert result["exit_code"] == 7
    assert result["process_state"] == "exited"
    assert result["stderr"] == "diagnostic"
    assert not result["stderr_truncated"]
    assert not result["timed_out"]
    assert result["stdout_truncated"]
    assert result["stdout_total_chars"] == OUTPUT_LIMIT + 10
    assert result["stdout_cached_chars"] == OUTPUT_LIMIT + 10
    assert "stderr_total_chars" not in result
    assert len(result["stdout"]) == OUTPUT_LIMIT
    before, marker, after = result["stdout"].split("\n")
    assert result["stdout_omitted_offset"] == len(before)
    assert before.startswith("start:") and after.endswith(":end")
    assert f"{OUTPUT_LIMIT + 10 - len(before + after)} characters omitted" in marker
    assert result["cwd"] == f"{remote_root}/{cwd}"
    assert result["request_id"]
    assert result["target"] == "developer@example.com:22"
    command = connection.create_process.call_args.args[0]
    assert command.startswith(
        f"cd -P {shlex.quote(f'{remote_root}/{cwd}')} || exit; exec setsid --wait "
    )
    assert shlex.split(command)[-1] == "work; more"
    running.stdin.write.assert_called_once_with("start\n")
    running.stdin.write_eof.assert_called_once()
    running.close.assert_called_once()


@pytest.mark.parametrize(
    ("status", "state"),
    [(0, "terminated"), (1, "still_running"), (2, "unknown")],
)
async def test_exec_timeout_cancels_group_and_keeps_partial_output(
    remote, status, state, process
):
    project, _, connection, _ = remote
    running = process()

    async def stdout(_size):
        if running.stdout.read.await_count == 1:
            return "working\rpartial DB_PASS\x1b[0mWORD=synthetic\r"
        await asyncio.Event().wait()

    running.stdout.read.side_effect = stdout
    control = process(exit_code=status)
    connection.create_process.side_effect = [running, control]
    result = await project.ssh_exec("long-running", timeout=1)
    running.close.assert_called_once()
    assert result["exit_code"] is None
    assert result["timed_out"]
    assert result["error_code"] == "TIMEOUT"
    assert result["process_state"] == state
    assert result["request_id"]
    assert result["stdout"] == "partial DB_PASSWORD=[REDACTED]"
    control.close.assert_called_once()
    cancel = shlex.split(connection.create_process.call_args.args[0])
    assert cancel[-1] == "123"
    assert cancel[2].index("kill -TERM") < cancel[2].index("kill -KILL")


async def test_timeout_before_group_id_does_not_start_command(remote, process):
    project, _, connection, _ = remote
    running = process()

    async def await_group():
        await asyncio.Event().wait()

    running.stderr.readline.side_effect = await_group
    connection.create_process.side_effect = None
    connection.create_process.return_value = running
    result = await project.ssh_exec("long-running", timeout=1)
    assert result["timed_out"]
    assert result["process_state"] == "unknown"
    connection.create_process.assert_awaited_once()
    running.stdin.write.assert_not_called()
    running.close.assert_called_once()


@pytest.fixture
async def linux_shell(tmp_path):
    launcher = []
    env = dict(os.environ)
    if os.name == "nt":
        if not shutil.which("wsl.exe"):
            pytest.skip("process-group verification requires Linux or WSL")
        launcher = ["wsl.exe", "--exec"]
        env["WSL_UTF8"] = "1"

    async def spawn(command):
        return await asyncio.create_subprocess_exec(
            *launcher,
            "sh",
            "-c",
            'printf "\\nGH-TEST-READY\\n" >&2; exec sh -c "$1"',
            "_",
            command,
            cwd=tmp_path,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    check = await spawn(
        "command -v setsid >/dev/null && command -v git >/dev/null && pwd"
    )
    cwd, _ = await asyncio.wait_for(check.communicate(), 15)
    if check.returncode:
        pytest.skip("process-group verification requires Linux setsid and git")
    return spawn, cwd.decode().strip()


def shell_connection(spawn) -> asyncssh.SSHClientConnection:
    async def create_process(command, **_kwargs):
        proc = await spawn(command)
        while True:
            line = await proc.stderr.readline()
            if not line or line.rstrip(b"\r\n") == b"GH-TEST-READY":
                break

        def text_reader(reader):
            async def read(size):
                return (await reader.read(size)).decode("utf-8", errors="replace")

            async def readline():
                return (await reader.readline()).decode("utf-8", errors="replace")

            return SimpleNamespace(read=read, readline=readline)

        class Process:
            stdin = SimpleNamespace(
                write=lambda text: proc.stdin.write(text.encode()),
                write_eof=proc.stdin.close,
            )
            stdout = text_reader(proc.stdout)
            stderr = text_reader(proc.stderr)
            wait_closed = proc.wait
            close = proc.stdin.close

            async def aclose(self):
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()

            @property
            def returncode(self):
                return proc.returncode

        return Process()

    # The local shell implements only the connection method used by run_command.
    return cast(
        asyncssh.SSHClientConnection, SimpleNamespace(create_process=create_process)
    )


async def test_exec_timeout_stops_real_linux_group_including_term_resistant_child(
    linux_shell, tmp_path
):
    spawn, cwd = linux_shell
    project = SSHProject(Settings("local", "test", PurePosixPath(cwd), "unused"))
    command = (
        "(trap '' TERM; while [ ! -e stop ]; do echo child >> child.log; sleep 0.05; done) & "
        "while [ ! -e stop ]; do echo parent >> parent.log; sleep 0.05; done"
    )
    try:
        result = await run_command(
            project, shell_connection(spawn), command, PurePosixPath(cwd), timeout=2
        )
        assert result["timed_out"]
        assert result["process_state"] == "terminated"
        paths = [tmp_path / "parent.log", tmp_path / "child.log"]
        contents = [path.read_bytes() for path in paths]
        assert all(contents)
        await asyncio.sleep(0.3)
        assert [path.read_bytes() for path in paths] == contents
    finally:
        (tmp_path / "stop").touch()


async def test_anyio_cancel_stops_running_linux_group(linux_shell, tmp_path):
    spawn, cwd = linux_shell
    project = SSHProject(Settings("local", "test", PurePosixPath(cwd), "unused"))
    heartbeat = tmp_path / "heartbeat"
    cancelled = False

    async def run():
        nonlocal cancelled
        try:
            await run_command(
                project,
                shell_connection(spawn),
                "while [ ! -f stop ]; do echo tick >> heartbeat; sleep 0.05; done",
                PurePosixPath(cwd),
                timeout=30,
            )
        except asyncio.CancelledError:
            cancelled = True
            raise

    try:
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(run)
                while not heartbeat.exists():
                    await anyio.sleep(0.05)
                tasks.cancel_scope.cancel()
        assert cancelled
        contents = heartbeat.read_bytes()
        assert contents
        await anyio.sleep(0.3)
        assert heartbeat.read_bytes() == contents
    finally:
        (tmp_path / "stop").touch()


@pytest.mark.parametrize("backend", ["rg", "git", None])
async def test_search_shell_backends(remote, linux_shell, tmp_path, backend):
    spawn, cwd = linux_shell
    project, _, connection, sftp = remote
    project.settings = Settings("local", "test", PurePosixPath(cwd), "unused")
    if backend == "rg":
        check = await spawn("command -v rg")
        await check.communicate()
        if check.returncode:
            pytest.skip("ripgrep backend verification requires Linux rg")
    (tmp_path / "bin").mkdir()
    commands = ["sh", "setsid", "awk", "xargs", "grep"]
    if backend:
        commands.append(backend)
    setup = await spawn(
        f"for tool in {' '.join(commands)}; do "
        'ln -s "$(command -v "$tool")" "bin/$tool" || exit 1; done'
    )
    _, stderr = await setup.communicate()
    assert setup.returncode == 0, stderr

    async def spawn_backend(command):
        return await spawn(
            f"export PATH={shlex.quote(cwd + '/bin')} SHELL=/bin/sh "
            f"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=grep.column GIT_CONFIG_VALUE_0=true; {command}"
        )

    local = shell_connection(spawn_backend)
    connection.create_process.side_effect = local.create_process
    if backend is None:
        error = await create_server(project).call_tool(
            "ssh_search", {"pattern": "needle"}
        )
        assert isinstance(error, CallToolResult)
        assert error.structuredContent is not None
        assert error.isError
        assert error.structuredContent["error_code"] == "SEARCH_BACKEND_MISSING"
        return
    (tmp_path / ".gitignore").write_text("ignored\n", encoding="utf-8")
    for name in ("visible", ".hidden", "ignored"):
        (tmp_path / name).write_text("my needle.*:more\n", encoding="utf-8")
    (tmp_path / "decoy").write_text("needle:more\n", encoding="utf-8")
    assert (await project.ssh_search("needle.*"))["matches"] == [
        {"path": "visible", "line": 1, "text": "my needle.*:more"}
    ]
    assert {
        match["path"]
        for match in (await project.ssh_search("needle.*", include_hidden=True))[
            "matches"
        ]
    } == {"visible", ".hidden"}
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "visible").write_text("needle\n", encoding="utf-8")
    assert (await project.ssh_search("needle", "sub"))["matches"] == [
        {"path": "sub/visible", "line": 1, "text": "needle"}
    ]
    sftp.stat.return_value.type = FILEXFER_TYPE_REGULAR
    ignored = await project.ssh_search("needle", "ignored", include_hidden=True)
    assert ignored["exit_code"] == 1
    assert ignored["matches"] == []
    assert (await project.ssh_search("needle", "visible"))["matches"][0][
        "path"
    ] == "visible"

    # Explicit hidden sub_path searches inside dotfiles/dotdirs even when include_hidden=False.
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text(
        "run: workflow_needle\n", encoding="utf-8"
    )
    sftp.stat.return_value.type = FILEXFER_TYPE_DIRECTORY
    gh = await project.ssh_search("workflow_needle", ".github/workflows")
    assert gh["matches"] == [
        {"path": ".github/workflows/ci.yml", "line": 1, "text": "run: workflow_needle"}
    ]

    # Long minified line does not starve subsequent matches in the 20KB OutputBuffer.
    (tmp_path / "min").mkdir()
    (tmp_path / "min" / "01_bundle.min.js").write_text(
        "var a='" + ("x" * 25_000) + "long_needle" + ("y" * 25_000) + "';\r\n",
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "min" / "02_app.js").write_text(
        "const x = 'long_needle';\n", encoding="utf-8", newline="\n"
    )
    long_res = await project.ssh_search("long_needle", "min")
    by_path = {m["path"]: m for m in long_res["matches"]}
    assert set(by_path) == {"min/01_bundle.min.js", "min/02_app.js"}
    bundle_text = by_path["min/01_bundle.min.js"]["text"]
    assert "long_needle" in bundle_text
    assert bundle_text.startswith(_TRUNCATED_PREFIX)
    assert bundle_text.endswith(_TRUNCATED_SUFFIX)
    assert "\r" not in bundle_text
    assert len(bundle_text) <= 535
    assert by_path["min/02_app.js"]["text"] == "const x = 'long_needle';"

    # Match positions, special characters, overlong patterns, and long paths (> 200 chars).
    (tmp_path / "win").mkdir()
    (tmp_path / "win" / "start.txt").write_text(
        "aa" + "edge_needle" + ("b" * 900) + "\r\n", encoding="utf-8", newline="\n"
    )
    (tmp_path / "win" / "end.txt").write_text(
        ("c" * 900) + "edge_needle" + "dd\r\n", encoding="utf-8", newline="\n"
    )
    edge_res = await project.ssh_search("edge_needle", "win")
    edge_by_path = {m["path"]: m["text"] for m in edge_res["matches"]}
    start_text = edge_by_path["win/start.txt"]
    assert "edge_needle" in start_text
    assert not start_text.startswith(_TRUNCATED_PREFIX)
    assert start_text.endswith(_TRUNCATED_SUFFIX)
    assert "\r" not in start_text
    assert len(start_text) == _MAX_MATCH_TEXT + len(_TRUNCATED_SUFFIX)
    end_text = edge_by_path["win/end.txt"]
    assert "edge_needle" in end_text
    assert end_text.startswith(_TRUNCATED_PREFIX)
    assert not end_text.endswith(_TRUNCATED_SUFFIX)
    assert "\r" not in end_text
    assert len(end_text) == len(_TRUNCATED_PREFIX) + _MAX_MATCH_TEXT

    special_pat = r"""needle.*'"\$%s`"""
    (tmp_path / "win" / "special.txt").write_text(
        ("p" * 800) + special_pat + ("q" * 800) + "\n", encoding="utf-8"
    )
    special_res = await project.ssh_search(special_pat, "win")
    assert len(special_res["matches"]) == 1
    special_text = special_res["matches"][0]["text"]
    assert special_pat in special_text
    assert special_text.startswith(_TRUNCATED_PREFIX)
    assert special_text.endswith(_TRUNCATED_SUFFIX)
    assert len(special_text) == (
        len(_TRUNCATED_PREFIX) + _MAX_MATCH_TEXT + len(_TRUNCATED_SUFFIX)
    )

    huge_pat = "H" * (_MAX_MATCH_TEXT + 120)
    (tmp_path / "win" / "huge.txt").write_text(
        ("m" * 200) + huge_pat + ("n" * 200) + "\n", encoding="utf-8"
    )
    huge_res = await project.ssh_search(huge_pat, "win")
    assert huge_res["matches"] == [
        {
            "path": "win/huge.txt",
            "line": 1,
            "text": _TRUNCATED_PREFIX + huge_pat[:_MAX_MATCH_TEXT] + _TRUNCATED_SUFFIX,
        }
    ]

    deep_dir = tmp_path / "longpath"
    for idx in range(12):
        deep_dir = deep_dir / f"segment_{idx:02d}_0123456789"
    deep_dir.mkdir(parents=True)
    deep_file = deep_dir / "exact_window.txt"
    rel_deep = deep_file.relative_to(tmp_path).as_posix()
    assert len(rel_deep) > 200
    exact_500 = ("z" * (_MAX_MATCH_TEXT - len("path_needle"))) + "path_needle"
    deep_file.write_text(exact_500 + "\n", encoding="utf-8")
    deep_res = await project.ssh_search("path_needle", "longpath")
    assert deep_res["matches"] == [{"path": rel_deep, "line": 1, "text": exact_500}]

    # Regex, ignore_case, and glob filtering across root, sub_path directories, and single files.
    (tmp_path / "pkg" / "nested").mkdir(parents=True)
    (tmp_path / "pkg" / "vendor").mkdir(parents=True)
    (tmp_path / "dir[1]").mkdir()
    (tmp_path / "root_code.py").write_text("Token_123 alpha\n", encoding="utf-8")
    (tmp_path / "pkg" / "app.py").write_text("TOKEN_456 beta\n", encoding="utf-8")
    (tmp_path / "pkg" / "test_app.py").write_text("token_789 gamma\n", encoding="utf-8")
    (tmp_path / "pkg" / "notes.md").write_text("token_999 delta\n", encoding="utf-8")
    (tmp_path / "pkg" / "nested" / "mod.py").write_text(
        "token_111 epsilon\n", encoding="utf-8"
    )
    (tmp_path / "pkg" / "vendor" / "dep.py").write_text(
        "token_222 zeta\n", encoding="utf-8"
    )
    (tmp_path / "dir[1]" / "meta.py").write_text("token_333 eta\n", encoding="utf-8")
    (tmp_path / "dir[1]" / "meta.txt").write_text("token_444 theta\n", encoding="utf-8")
    (tmp_path / "pkg" / "long_case.txt").write_text(
        ("x" * 700) + "MiXeD_CaSe_ToKeN" + ("y" * 700) + "\n", encoding="utf-8"
    )

    sftp.stat.return_value.type = FILEXFER_TYPE_DIRECTORY
    # Literal default does not treat regex pattern as regex.
    assert (await project.ssh_search(r"token_[0-9]+"))["matches"] == []
    # Regex + case-sensitive matches only lowercase token_NNN.
    re_sensitive = await project.ssh_search(r"token_[0-9]+", regex=True)
    assert {m["path"] for m in re_sensitive["matches"]} == {
        "pkg/test_app.py",
        "pkg/notes.md",
        "pkg/nested/mod.py",
        "pkg/vendor/dep.py",
        "dir[1]/meta.py",
        "dir[1]/meta.txt",
    }
    # Regex + ignore_case matches Token_, TOKEN_, and token_.
    re_icase = await project.ssh_search(
        r"token_[0-9]+", regex=True, ignore_case=True
    )
    assert {m["path"] for m in re_icase["matches"]} == {
        "root_code.py",
        "pkg/app.py",
        "pkg/test_app.py",
        "pkg/notes.md",
        "pkg/nested/mod.py",
        "pkg/vendor/dep.py",
        "dir[1]/meta.py",
        "dir[1]/meta.txt",
    }
    # Empty globs list is normalized as no globs.
    assert {
        m["path"]
        for m in (
            await project.ssh_search(
                r"token_[0-9]+", regex=True, ignore_case=True, globs=[]
            )
        )["matches"]
    } == {m["path"] for m in re_icase["matches"]}
    # Positive + negative globs at root.
    root_globs = await project.ssh_search(
        r"token_[0-9]+",
        regex=True,
        ignore_case=True,
        globs=["*.py", "!test_*.py", "!vendor/"],
    )
    assert {m["path"] for m in root_globs["matches"]} == {
        "root_code.py",
        "pkg/app.py",
        "pkg/nested/mod.py",
        "dir[1]/meta.py",
    }
    # Multiple positive globs are OR'd.
    multi_globs = await project.ssh_search(
        r"token_[0-9]+",
        "pkg",
        regex=True,
        ignore_case=True,
        globs=["*.md", "pkg/app.py"],
    )
    assert {m["path"] for m in multi_globs["matches"]} == {
        "pkg/app.py",
        "pkg/notes.md",
    }
    # Negative-only glob with sub_path.
    neg_only = await project.ssh_search(
        r"token_[0-9]+",
        "pkg",
        regex=True,
        ignore_case=True,
        globs=["!*.md", "!vendor/"],
    )
    assert {m["path"] for m in neg_only["matches"]} == {
        "pkg/app.py",
        "pkg/test_app.py",
        "pkg/nested/mod.py",
    }
    # sub_path containing glob metacharacters + positive glob.
    meta_res = await project.ssh_search(
        "token_", "dir[1]", ignore_case=True, globs=["*.py"]
    )
    assert {m["path"] for m in meta_res["matches"]} == {"dir[1]/meta.py"}
    # Single-file sub_path with matching vs non-matching vs excluding globs.
    sftp.stat.return_value.type = FILEXFER_TYPE_REGULAR
    assert {
        m["path"]
        for m in (
            await project.ssh_search(
                "token_456", "pkg/app.py", ignore_case=True, globs=["*.py"]
            )
        )["matches"]
    } == {"pkg/app.py"}
    file_miss = await project.ssh_search(
        "token_456", "pkg/app.py", ignore_case=True, globs=["*.md"]
    )
    assert file_miss["exit_code"] == 1
    assert file_miss["matches"] == []
    file_excl = await project.ssh_search(
        "token_456", "pkg/app.py", ignore_case=True, globs=["!*.py"]
    )
    assert file_excl["exit_code"] == 1
    assert file_excl["matches"] == []

    # Long line windowing with ignore_case (literal) centers on match; regex keeps leading window cleanly.
    sftp.stat.return_value.type = FILEXFER_TYPE_DIRECTORY
    icase_long = await project.ssh_search(
        "mixed_case_token", "pkg", ignore_case=True, globs=["*.txt"]
    )
    assert len(icase_long["matches"]) == 1
    icase_text = icase_long["matches"][0]["text"]
    assert "MiXeD_CaSe_ToKeN" in icase_text
    assert icase_text.startswith(_TRUNCATED_PREFIX)
    assert icase_text.endswith(_TRUNCATED_SUFFIX)

    regex_long = await project.ssh_search(
        "MiXeD_.*ToKeN", "pkg", regex=True, globs=["*.txt"]
    )
    assert len(regex_long["matches"]) == 1
    regex_text = regex_long["matches"][0]["text"]
    assert regex_text == ("x" * _MAX_MATCH_TEXT) + _TRUNCATED_SUFFIX


async def test_search_builds_literal_commands_and_limits_structured_matches(
    remote, process, mock_files, remote_root
):
    project, _, connection, sftp = remote
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR)
    connection.create_process.side_effect = None
    connection.create_process.return_value = process(
        "./a:b\x001:one:two\n./a:b\x002:three\n"
    )
    pattern, path = "-x'; touch dummy", "a:b"
    result = await project.ssh_search(pattern, path, max_results=1, include_hidden=True)
    command = shlex.split(connection.create_process.call_args.args[0])[-1]
    q_pattern = shlex.quote(pattern)
    assert "--no-require-git --hidden --files -0" in command
    assert "--max-columns" not in command
    assert f"GHOSTHAND_PATTERN={q_pattern}" in command
    assert f"--null -n -F -I -e {q_pattern} -- ':(literal){path}'" in command
    assert result["matches"] == [{"path": path, "line": 1, "text": "one:two"}]
    assert result["path"] == f"{remote_root}/{path}"
    assert result["truncated"]
    mock_files(sftp, b"one:two\n")
    assert (await project.ssh_read_file(result["matches"][0]["path"]))[
        "content"
    ] == "one:two\n"


async def test_search_no_match_is_distinct_from_failure(remote, process):
    project, _, connection, _ = remote
    connection.create_process.side_effect = [
        process(exit_code=1),
        process(stderr="error", exit_code=2),
    ]
    assert (await project.ssh_search("missing"))["exit_code"] == 1
    result = await project.ssh_search("needle")
    assert result["exit_code"] == 2
    assert result["stderr"] == "error"


async def test_search_parses_partial_eof_when_truncated_and_caps_match_text(
    remote, process
):
    project, _, connection, _ = remote
    long_line = "a.js\x001:" + ("x" * 700) + "\n"
    partial_tail = "b.js\x0042:" + ("z" * OUTPUT_LIMIT)
    connection.create_process.side_effect = None
    connection.create_process.return_value = process(long_line + partial_tail)
    result = await project.ssh_search("x")
    assert result["output_truncated"] is True
    assert result["truncated"] is True
    assert len(result["matches"]) == 2
    assert result["matches"][0] == {
        "path": "a.js",
        "line": 1,
        "text": ("x" * 500) + " ...[truncated]",
    }
    assert result["matches"][1]["path"] == "b.js"
    assert result["matches"][1]["line"] == 42
    assert result["matches"][1]["text"].endswith(" ...[truncated]")
    assert len(result["matches"][1]["text"]) == 500 + len(" ...[truncated]")


def test_truncate_match_text_window_positions_and_special_patterns():
    assert _truncate_match_text("hello needle\r", "needle") == "hello needle"
    exact = ("a" * (_MAX_MATCH_TEXT - 6)) + "needle"
    assert _truncate_match_text(exact + "\r", "needle") == exact

    # Match near start: right-truncated only, full window budget used.
    start_line = "xx" + "needle" + ("y" * 800) + "\r"
    start_out = _truncate_match_text(start_line, "needle")
    assert start_out == start_line[:_MAX_MATCH_TEXT] + _TRUNCATED_SUFFIX
    assert not start_out.startswith(_TRUNCATED_PREFIX)
    assert "needle" in start_out

    # Match past char 500 in the middle: both sides truncated, centered, full budget used.
    mid_line = ("a" * 700) + "needle" + ("b" * 700)
    mid_out = _truncate_match_text(mid_line, "needle")
    assert mid_out.startswith(_TRUNCATED_PREFIX)
    assert mid_out.endswith(_TRUNCATED_SUFFIX)
    mid_core = mid_out[len(_TRUNCATED_PREFIX) : -len(_TRUNCATED_SUFFIX)]
    assert len(mid_core) == _MAX_MATCH_TEXT
    assert mid_core == ("a" * 247) + "needle" + ("b" * 247)

    # Match near end: left-truncated only, full window budget used.
    end_line = ("a" * 800) + "needle" + "zz\r"
    end_out = _truncate_match_text(end_line, "needle")
    assert end_out.startswith(_TRUNCATED_PREFIX)
    assert not end_out.endswith(_TRUNCATED_SUFFIX)
    end_core = end_out[len(_TRUNCATED_PREFIX) :]
    assert len(end_core) == _MAX_MATCH_TEXT
    assert end_core.endswith("needlezz")

    # Regex metacharacters and shell characters are matched literally.
    special = r"""needle.*'"\$%s"""
    special_line = ("l" * 650) + special + ("r" * 650)
    special_out = _truncate_match_text(special_line, special)
    assert special_out.startswith(_TRUNCATED_PREFIX)
    assert special_out.endswith(_TRUNCATED_SUFFIX)
    assert special in special_out
    assert len(special_out) == len(_TRUNCATED_PREFIX) + _MAX_MATCH_TEXT + len(
        _TRUNCATED_SUFFIX
    )

    # Pattern longer than _MAX_MATCH_TEXT starts at match position and takes _MAX_MATCH_TEXT chars.
    long_pat = "P" * (_MAX_MATCH_TEXT + 80)
    long_pat_line = ("a" * 120) + long_pat + ("b" * 120)
    assert (
        _truncate_match_text(long_pat_line, long_pat)
        == _TRUNCATED_PREFIX + long_pat[:_MAX_MATCH_TEXT] + _TRUNCATED_SUFFIX
    )
    assert (
        _truncate_match_text(long_pat + "tail", long_pat)
        == long_pat[:_MAX_MATCH_TEXT] + _TRUNCATED_SUFFIX
    )

    # Defensive fallback when pattern is absent from text.
    missing_out = _truncate_match_text("q" * 700, "absent")
    assert missing_out == ("q" * _MAX_MATCH_TEXT) + _TRUNCATED_SUFFIX


def test_truncate_match_text_no_duplicate_markers_and_partial_eof():
    core = "x" * _MAX_MATCH_TEXT
    left_only = _TRUNCATED_PREFIX + core
    right_only = core + _TRUNCATED_SUFFIX
    both = _TRUNCATED_PREFIX + core + _TRUNCATED_SUFFIX

    assert _truncate_match_text(left_only, "x") == left_only
    assert _truncate_match_text(right_only, "x") == right_only
    assert _truncate_match_text(right_only + "\r", "x") == right_only
    assert _truncate_match_text(both, "x") == both

    # Partial EOF appends right marker once, never duplicating an existing right marker.
    assert _truncate_match_text(right_only, "x", partial_eof=True) == right_only
    assert _truncate_match_text(both, "x", partial_eof=True) == both
    assert _truncate_match_text(left_only, "x", partial_eof=True) == both
    assert _truncate_match_text("short", "short", partial_eof=True) == (
        "short" + _TRUNCATED_SUFFIX
    )

    # Oversized partial EOF with match near the truncated tail keeps both markers.
    tail_line = ("a" * 700) + "needle"
    tail_out = _truncate_match_text(tail_line, "needle", partial_eof=True)
    assert tail_out.startswith(_TRUNCATED_PREFIX)
    assert tail_out.endswith(_TRUNCATED_SUFFIX)
    assert "needle" in tail_out
    assert tail_out.count("...[truncated]") == 2


async def test_search_host_fallback_centers_window_and_preserves_long_paths(
    remote, process
):
    project, _, connection, _ = remote
    long_path = (
        "/".join(f"dir_{i:02d}_0123456789" for i in range(12)) + "/bundle.min.js"
    )
    assert len(long_path) > 200
    raw_output = (
        # Raw un-windowed rg line (match past char 500)
        f"{long_path}\x001:" + ("a" * 600) + "needle" + ("b" * 600) + "\r\n"
        # Raw un-windowed git grep line with long path and exact 500-char text
        f"{long_path}\x002\x00" + ("c" * 494) + "needle\n"
        # Already both-side truncated line from remote awk (must not duplicate markers)
        f"min.js\x003:{_TRUNCATED_PREFIX}"
        + ("d" * 247)
        + "needle"
        + ("e" * 247)
        + f"{_TRUNCATED_SUFFIX}\n"
        # Partial EOF truncated by OutputBuffer after already-left-truncated remote text
        f"tail.js\x004:{_TRUNCATED_PREFIX}" + ("f" * OUTPUT_LIMIT)
    )
    connection.create_process.side_effect = None
    connection.create_process.return_value = process(raw_output)

    result = await project.ssh_search("needle")
    assert result["output_truncated"] is True
    assert len(result["matches"]) == 4

    m0, m1, m2, m3 = result["matches"]
    assert m0["path"] == long_path
    assert m0["line"] == 1
    assert m0["text"] == (
        _TRUNCATED_PREFIX + ("a" * 247) + "needle" + ("b" * 247) + _TRUNCATED_SUFFIX
    )
    assert m1 == {"path": long_path, "line": 2, "text": ("c" * 494) + "needle"}
    assert m2["text"] == (
        _TRUNCATED_PREFIX + ("d" * 247) + "needle" + ("e" * 247) + _TRUNCATED_SUFFIX
    )
    assert m2["text"].count("...[truncated]") == 2
    assert m3["path"] == "tail.js"
    assert m3["line"] == 4
    assert m3["text"].startswith(_TRUNCATED_PREFIX)
    assert m3["text"].endswith(_TRUNCATED_SUFFIX)
    assert m3["text"].count("...[truncated]") == 2
    assert len(m3["text"]) == (
        len(_TRUNCATED_PREFIX) + _MAX_MATCH_TEXT + len(_TRUNCATED_SUFFIX)
    )


@pytest.mark.parametrize("awk_name", ["awk", "mawk"])
async def test_search_rg_wrapper_window_and_exit_codes(
    remote, linux_shell, tmp_path, awk_name
):
    spawn, cwd = linux_shell
    project, _, connection, _ = remote
    project.settings = Settings("local", "test", PurePosixPath(cwd), "unused")

    check_awk = await spawn(f"command -v {awk_name}")
    await check_awk.communicate()
    if check_awk.returncode:
        pytest.skip(f"{awk_name} not available in Linux shell")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    setup = await spawn(
        "for tool in sh setsid xargs printf cat; do "
        'ln -s "$(command -v "$tool")" "bin/$tool" || exit 1; done; '
        f'ln -s "$(command -v {awk_name})" "bin/awk" || exit 1'
    )
    _, stderr = await setup.communicate()
    assert setup.returncode == 0, stderr

    # Stub rg that emits rg-formatted NUL/colon lines and configurable exit codes.
    long_path = "/".join(f"d_{i:02d}_0123456789" for i in range(15)) + "/app.min.js"
    assert len(long_path) > 200
    (tmp_path / "stub_out").write_bytes(
        f"./{long_path}\x007:".encode()
        + (b"x" * 25_000)
        + b"needle.*'\"$"
        + (b"y" * 25_000)
        + b"\r\n"
        + f"./{long_path}\x008:".encode()
        + (b"z" * (_MAX_MATCH_TEXT - len("needle.*'\"$")))
        + b"needle.*'\"$\n"
    )
    (tmp_path / "stub_files").write_bytes(b"./sub/file.js\x00")
    rg_stub = bin_dir / "rg"
    rg_stub.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "--files" ]; then cat stub_files; exit 0; fi\n'
        "done\n"
        "mode=$(cat stub_mode)\n"
        'if [ "$mode" = "match" ]; then cat stub_out; exit 0; fi\n'
        'if [ "$mode" = "nomatch" ]; then exit 1; fi\n'
        'printf "rg fatal error\\n" >&2; exit 2\n',
        encoding="utf-8",
        newline="\n",
    )
    chmod = await spawn("chmod +x bin/rg")
    await chmod.communicate()
    assert chmod.returncode == 0

    async def spawn_stub(command):
        return await spawn(
            f"export PATH={shlex.quote(cwd + '/bin')} SHELL=/bin/sh; {command}"
        )

    local = shell_connection(spawn_stub)
    connection.create_process.side_effect = local.create_process

    # rel == "." branch: match (0), no-match (1), error (2)
    (tmp_path / "stub_mode").write_text("match", encoding="utf-8")
    res = await project.ssh_search("needle.*'\"$")
    assert res["exit_code"] == 0
    assert len(res["matches"]) == 2
    assert res["matches"][0]["path"] == long_path
    assert res["matches"][0]["line"] == 7
    assert "needle.*'\"$" in res["matches"][0]["text"]
    assert res["matches"][0]["text"].startswith(_TRUNCATED_PREFIX)
    assert res["matches"][0]["text"].endswith(_TRUNCATED_SUFFIX)
    assert "\r" not in res["matches"][0]["text"]
    assert len(res["matches"][0]["text"]) == (
        len(_TRUNCATED_PREFIX) + _MAX_MATCH_TEXT + len(_TRUNCATED_SUFFIX)
    )
    assert res["matches"][1] == {
        "path": long_path,
        "line": 8,
        "text": ("z" * (_MAX_MATCH_TEXT - len("needle.*'\"$"))) + "needle.*'\"$",
    }

    (tmp_path / "stub_mode").write_text("nomatch", encoding="utf-8")
    no_match = await project.ssh_search("needle.*'\"$")
    assert no_match["exit_code"] == 1
    assert no_match["matches"] == []

    (tmp_path / "stub_mode").write_text("error", encoding="utf-8")
    err = await project.ssh_search("needle.*'\"$")
    assert err["exit_code"] == 2
    assert "rg fatal error" in err["stderr"]

    # rel != "." (xargs) branch: match (0), no-match (1), error (non-zero/non-1)
    (tmp_path / "stub_mode").write_text("match", encoding="utf-8")
    sub_res = await project.ssh_search("needle.*'\"$", "sub")
    assert sub_res["exit_code"] == 0
    assert len(sub_res["matches"]) == 2
    assert "needle.*'\"$" in sub_res["matches"][0]["text"]

    (tmp_path / "stub_mode").write_text("nomatch", encoding="utf-8")
    sub_nomatch = await project.ssh_search("needle.*'\"$", "sub")
    assert sub_nomatch["exit_code"] == 1
    assert sub_nomatch["matches"] == []

    (tmp_path / "stub_mode").write_text("error", encoding="utf-8")
    sub_err = await project.ssh_search("needle.*'\"$", "sub")
    assert sub_err["exit_code"] not in (0, 1)
    assert "rg fatal error" in sub_err["stderr"]

    # ignore_case=True passes GHOSTHAND_ICASE=1 and centers mixed-case matches in awk/mawk.
    (tmp_path / "stub_mode").write_text("match", encoding="utf-8")
    icase_res = await project.ssh_search("NEEDLE.*'\"$", ignore_case=True)
    assert icase_res["exit_code"] == 0
    assert "needle.*'\"$" in icase_res["matches"][0]["text"]
    assert icase_res["matches"][0]["text"].startswith(_TRUNCATED_PREFIX)
    assert icase_res["matches"][0]["text"].endswith(_TRUNCATED_SUFFIX)

    # regex=True passes GHOSTHAND_PATTERN='' to awk/mawk, keeping leading 500 chars without regex evaluation.
    re_res = await project.ssh_search(r"needle\.\*", regex=True)
    assert re_res["exit_code"] == 0
    assert re_res["matches"][0]["text"] == ("x" * _MAX_MATCH_TEXT) + _TRUNCATED_SUFFIX


async def test_search_builds_regex_icase_and_glob_commands(remote, process):
    project, _, connection, sftp = remote
    connection.create_process.side_effect = [process(exit_code=1), process(exit_code=1)]

    # Root search with regex + ignore_case + globs.
    await project.ssh_search(
        r"foo\d+",
        ".",
        regex=True,
        ignore_case=True,
        globs=["*.py", "!test_*.py"],
    )
    cmd = shlex.split(connection.create_process.call_args.args[0])[-1]
    assert "rg --no-config --color=never --null -n -H -i " in cmd
    assert "-n -H -F" not in cmd
    assert "-g '*.py' -g '!test_*.py'" in cmd
    assert "GHOSTHAND_PATTERN=''" in cmd
    assert "GHOSTHAND_ICASE=1" not in cmd
    assert "--null -n -E -i -I -e" in cmd
    assert "':(glob)**/*.py'" in cmd
    assert "':(glob,exclude)**/test_*.py'" in cmd

    # sub_path directory search with literal ignore_case + globs.
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
    await project.ssh_search(
        "Hello",
        "src",
        regex=False,
        ignore_case=True,
        globs=["*.py", "!test_*.py"],
    )
    cmd_sub = shlex.split(connection.create_process.call_args.args[0])[-1]
    assert "rg --no-config --no-require-git -g '*.py' -g '!test_*.py' --files -0 ." in cmd_sub
    assert "rg --no-config --color=never --null -n -H -F -i" in cmd_sub
    assert "GHOSTHAND_ICASE=1 GHOSTHAND_PATTERN=Hello" in cmd_sub
    assert "--null -n -F -i -I -e Hello -- ':(glob)src/**/*.py'" in cmd_sub
    assert "':(glob,exclude)**/test_*.py'" in cmd_sub


def test_git_grep_pathspecs_edge_cases():
    # No globs preserves literal target and optional hidden exclusions.
    assert _git_grep_pathspecs(PurePosixPath("."), False, False, []) == [
        ":(literal).",
        ":(glob,exclude)**/.*",
        ":(glob,exclude)**/.*/**",
    ]
    assert _git_grep_pathspecs(PurePosixPath("a:b"), True, True, []) == [
        ":(literal)a:b"
    ]

    # Root with anchored and unanchored positive + negative globs.
    assert _git_grep_pathspecs(
        PurePosixPath("."),
        False,
        True,
        ["*.py", "/top.txt", "sub/*.ts", "!vendor/", "!/root_only.py"],
    ) == [
        ":(glob)**/*.py",
        ":(glob)top.txt",
        ":(glob)sub/*.ts",
        ":(glob,exclude)**/vendor/**",
        ":(glob,exclude)root_only.py",
        ":(glob,exclude)root_only.py/**",
    ]

    # Subdirectory with glob metacharacters and prefix-matching / relative / root-outside globs.
    assert _git_grep_pathspecs(
        PurePosixPath("a[1]"),
        False,
        True,
        ["*.py", "a[1]/*.ts", "nested/*.js", "/other/*.md"],
    ) == [
        r":(glob)a\[1\]/**/*.py",
        r":(glob)a\[1\]/*.ts",
        r":(glob)a\[1\]/nested/*.js",
    ]
    # Root-anchored positive glob outside sub_path excludes the sub_path cleanly.
    assert _git_grep_pathspecs(
        PurePosixPath("sub"), False, True, ["/other/*.py"]
    ) == [":(literal)sub", ":(literal,exclude)sub"]

    # Single file matching vs non-matching positive globs.
    assert _git_grep_pathspecs(
        PurePosixPath("src/app.py"), True, True, ["*.py", "!test_*.py"]
    ) == [
        ":(literal)src/app.py",
        ":(glob,exclude)**/test_*.py",
        ":(glob,exclude)**/test_*.py/**",
    ]
    assert _git_grep_pathspecs(
        PurePosixPath("src/app.py"), True, True, ["*.md", "/app.py"]
    ) == [":(literal)src/app.py", ":(literal,exclude)src/app.py"]


@pytest.mark.parametrize(
    "bad_globs",
    [
        [""],
        ["!"],
        ["*.py", ""],
        ["*.py\n*.ts"],
        ["*.py\x00"],
        [123],
        "*.py",
    ],
)
async def test_search_rejects_invalid_globs(remote, bad_globs):
    project, connect, connection, _ = remote
    with pytest.raises(GhosthandError) as exc_info:
        await project.ssh_search("needle", globs=bad_globs)
    assert exc_info.value.error_code == "INVALID_ARGUMENT"
    connect.assert_not_awaited()
    connection.create_process.assert_not_called()


def test_truncate_match_text_ignore_case_and_regex():
    # Literal ignore_case centers around match past char 500.
    icase_line = ("a" * 700) + "NeEdLe" + ("b" * 700)
    icase_out = _truncate_match_text(icase_line, "needle", ignore_case=True)
    assert icase_out == (
        _TRUNCATED_PREFIX + ("a" * 247) + "NeEdLe" + ("b" * 247) + _TRUNCATED_SUFFIX
    )

    # Regex centers around matched span.
    regex_line = ("a" * 700) + "foo1234bar" + ("b" * 700)
    regex_out = _truncate_match_text(regex_line, r"foo\d{4}bar", regex=True)
    assert regex_out == (
        _TRUNCATED_PREFIX + ("a" * 245) + "foo1234bar" + ("b" * 245) + _TRUNCATED_SUFFIX
    )

    # Regex + ignore_case centers around mixed-case regex match.
    regex_icase_line = ("a" * 700) + "FOO9876BAR" + ("b" * 700)
    regex_icase_out = _truncate_match_text(
        regex_icase_line, r"foo\d{4}bar", regex=True, ignore_case=True
    )
    assert regex_icase_out == (
        _TRUNCATED_PREFIX + ("a" * 245) + "FOO9876BAR" + ("b" * 245) + _TRUNCATED_SUFFIX
    )

    # Regex syntax unsupported by Python's re falls back cleanly to start=0 without raising.
    bad_re_line = ("q" * 700) + "match"
    assert (
        _truncate_match_text(bad_re_line, r"[unclosed", regex=True)
        == ("q" * _MAX_MATCH_TEXT) + _TRUNCATED_SUFFIX
    )
    assert (
        _truncate_match_text(bad_re_line, r"\p{L}+", regex=True)
        == ("q" * _MAX_MATCH_TEXT) + _TRUNCATED_SUFFIX
    )


@pytest.mark.parametrize("backend", ["rg", "git"])
async def test_search_readonly_roots_directory_and_single_file(
    remote, linux_shell, tmp_path, backend
):
    from ghosthand.errors import GhosthandError

    spawn, cwd = linux_shell
    if backend == "rg":
        check = await spawn("command -v rg")
        await check.communicate()
        if check.returncode:
            pytest.skip("ripgrep backend verification requires Linux rg")

    (tmp_path / "bin").mkdir()
    setup = await spawn(
        f"for tool in sh setsid awk xargs grep {backend}; do "
        'ln -s "$(command -v "$tool")" "bin/$tool" || exit 1; done'
    )
    _, stderr = await setup.communicate()
    assert setup.returncode == 0, stderr

    proj_dir = tmp_path / "proj"
    ro_dir = tmp_path / "readonly_logs"
    outside_dir = tmp_path / "outside_secret"
    (proj_dir).mkdir()
    (ro_dir / "nginx").mkdir(parents=True)
    (ro_dir / ".hidden_dir").mkdir()
    outside_dir.mkdir()

    (ro_dir / "syslog").write_text("boot ok\nops_needle: line 2\n", encoding="utf-8")
    (ro_dir / "nginx" / "error.log").write_text(
        "upstream ops_needle timeout\n", encoding="utf-8"
    )
    (ro_dir / ".dotlog").write_text("hidden ops_needle\n", encoding="utf-8")
    (ro_dir / ".hidden_dir" / "trace.log").write_text(
        "trace ops_needle\n", encoding="utf-8"
    )
    (outside_dir / "secret.txt").write_text("ops_needle secret\n", encoding="utf-8")

    proj_posix = PurePosixPath(f"{cwd}/proj")
    ro_posix = PurePosixPath(f"{cwd}/readonly_logs")
    outside_posix = PurePosixPath(f"{cwd}/outside_secret")

    project, _, connection, sftp = remote
    project.settings = Settings(
        "local",
        "test",
        proj_posix,
        "unused",
        readonly_roots=(PurePosixPath("/nonexistent/optional"), ro_posix),
    )

    async def spawn_backend(command):
        return await spawn(
            f"export PATH={shlex.quote(cwd + '/bin')} SHELL=/bin/sh; {command}"
        )

    local = shell_connection(spawn_backend)
    connection.create_process.side_effect = local.create_process

    async def real_stat(path: str) -> asyncssh.SFTPAttrs:
        rel = PurePosixPath(path).relative_to(PurePosixPath(cwd))
        host_path = tmp_path / Path(*rel.parts)
        if not host_path.exists():
            raise asyncssh.SFTPNoSuchFile(path)
        kind = FILEXFER_TYPE_DIRECTORY if host_path.is_dir() else FILEXFER_TYPE_REGULAR
        return asyncssh.SFTPAttrs(
            type=kind,
            size=host_path.stat().st_size if kind == FILEXFER_TYPE_REGULAR else None,
        )

    from pathlib import Path

    async def real_realpath(path: str) -> str:
        if path == "/nonexistent/optional":
            raise asyncssh.SFTPNoSuchFile(path)
        if path == f"{ro_posix}/escape":
            return str(outside_posix)
        return path

    sftp.realpath.side_effect = real_realpath
    sftp.stat.side_effect = real_stat

    # Directory search inside readonly root returns absolute POSIX paths.
    dir_res = await project.ssh_search("ops_needle", str(ro_posix))
    assert dir_res["path"] == str(ro_posix)
    assert {m["path"] for m in dir_res["matches"]} == {
        f"{ro_posix}/syslog",
        f"{ro_posix}/nginx/error.log",
    }

    hidden_dir_res = await project.ssh_search(
        "ops_needle", str(ro_posix), include_hidden=True
    )
    assert {m["path"] for m in hidden_dir_res["matches"]} == {
        f"{ro_posix}/syslog",
        f"{ro_posix}/nginx/error.log",
        f"{ro_posix}/.dotlog",
        f"{ro_posix}/.hidden_dir/trace.log",
    }

    # Explicit hidden directory and explicit hidden file honor effective_hidden automatically.
    dotdir_res = await project.ssh_search("ops_needle", f"{ro_posix}/.hidden_dir")
    assert dotdir_res["matches"] == [
        {
            "path": f"{ro_posix}/.hidden_dir/trace.log",
            "line": 1,
            "text": "trace ops_needle",
        }
    ]
    dotfile_res = await project.ssh_search("ops_needle", f"{ro_posix}/.dotlog")
    assert dotfile_res["matches"] == [
        {"path": f"{ro_posix}/.dotlog", "line": 1, "text": "hidden ops_needle"}
    ]

    # Single regular file search inside readonly root returns exact absolute file path.
    file_res = await project.ssh_search("ops_needle", f"{ro_posix}/syslog")
    assert file_res["path"] == f"{ro_posix}/syslog"
    assert file_res["matches"] == [
        {"path": f"{ro_posix}/syslog", "line": 2, "text": "ops_needle: line 2"}
    ]

    # Outside allowlist and symlink escape are rejected; ssh_exec cwd rejects readonly root too.
    for bad_search in (str(outside_posix), f"{ro_posix}/escape"):
        with pytest.raises(GhosthandError) as err:
            await project.ssh_search("ops_needle", bad_search)
        assert err.value.error_code == "PATH_OUTSIDE_ROOT"

    with pytest.raises(GhosthandError) as exec_err:
        await project.ssh_exec("pwd", cwd=str(ro_posix))
    assert exec_err.value.error_code == "PATH_OUTSIDE_ROOT"


async def test_search_readonly_rg_command_generation_and_malformed_filename_guard(
    remote, process
):
    from dataclasses import replace

    project, _, connection, sftp = remote
    project.settings = replace(
        project.settings,
        readonly_roots=(PurePosixPath("/var/log"), PurePosixPath("/etc/.secret_conf")),
    )

    # Directory search: cwd is /var/log, target is '.', malformed '../escape' records are dropped.
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
    connection.create_process.side_effect = None
    connection.create_process.return_value = process(
        "./nginx/error.log\x005:timeout\n../etc/passwd\x001:root\n/etc/shadow\x001:x\n"
    )
    dir_res = await project.ssh_search("timeout", "/var/log")
    dir_outer_cmd = connection.create_process.call_args.args[0]
    assert dir_outer_cmd.startswith("cd -P /var/log || exit; exec setsid --wait ")
    dir_inner_cmd = shlex.split(dir_outer_cmd)[-1]
    assert (
        "rg --no-config --color=never --null -n -H -F --no-require-git -- timeout ."
        in dir_inner_cmd
    )
    assert dir_res["path"] == "/var/log"
    assert dir_res["matches"] == [
        {"path": "/var/log/nginx/error.log", "line": 5, "text": "timeout"}
    ]

    # Single regular file inside hidden readonly parent: cwd is /etc/.secret_conf, --hidden enabled, returns exact resolved path.
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR)
    connection.create_process.return_value = process("./app.conf\x003:token_ref\n")
    file_res = await project.ssh_search("token_ref", "/etc/.secret_conf/app.conf")
    file_outer_cmd = connection.create_process.call_args.args[0]
    assert file_outer_cmd.startswith(
        "cd -P /etc/.secret_conf || exit; exec setsid --wait "
    )
    file_inner_cmd = shlex.split(file_outer_cmd)[-1]
    assert (
        "rg --no-config --color=never --null -n -H -F --no-require-git --hidden -- token_ref ./app.conf"
        in file_inner_cmd
    )
    assert "-- ':(literal)app.conf'" in file_inner_cmd
    assert file_res["path"] == "/etc/.secret_conf/app.conf"
    assert file_res["matches"] == [
        {"path": "/etc/.secret_conf/app.conf", "line": 3, "text": "token_ref"}
    ]

    # Single readonly file excluded by glob emits `false` for rg and exclude pathspec for git grep.
    connection.create_process.side_effect = [process(exit_code=1)]
    excluded_res = await project.ssh_search(
        "token_ref",
        "/etc/.secret_conf/app.conf",
        regex=True,
        ignore_case=True,
        globs=["*.log"],
    )
    assert excluded_res["matches"] == []
    excl_cmd = shlex.split(connection.create_process.call_args.args[0])[-1]
    assert "{ false; echo $? >&4; }" in excl_cmd
    assert "':(literal,exclude)app.conf'" in excl_cmd

    # Readonly directory search forwards regex, ignore_case, and globs to both rg and git grep.
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
    connection.create_process.side_effect = [process("./nginx/site.conf\x005:Server_Name\n")]
    ro_dir_res = await project.ssh_search(
        r"server_\w+",
        "/var/log",
        regex=True,
        ignore_case=True,
        globs=["*.conf", "!*.bak"],
    )
    assert ro_dir_res["matches"] == [
        {"path": "/var/log/nginx/site.conf", "line": 5, "text": "Server_Name"}
    ]
    dir_cmd = shlex.split(connection.create_process.call_args.args[0])[-1]
    assert "-n -H -i --no-require-git -g '*.conf' -g '!*.bak'" in dir_cmd
    assert "-n -E -i -I" in dir_cmd
    assert "':(glob)**/*.conf'" in dir_cmd
    assert "':(glob,exclude)**/*.bak'" in dir_cmd
