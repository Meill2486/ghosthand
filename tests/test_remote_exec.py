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

from ghosthand.mcp_server import create_server
from ghosthand.project import SSHProject
from ghosthand.remote_exec import (
    _MAX_MATCH_TEXT,
    _TRUNCATED_PREFIX,
    _TRUNCATED_SUFFIX,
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
