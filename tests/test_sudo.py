# pyright: standard
import asyncio
import json
import os
import shlex
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest
from mcp.types import CallToolResult

from ghosthand.errors import GhosthandError
from ghosthand.mcp_server import create_server
from ghosthand.project import SSHProject
from ghosthand.sudo_prompt import valid_password


@pytest.mark.parametrize(
    "mode", ["password", "nopasswd", "wrong", "pam", "forged", "partial"]
)
async def test_sudo_protocol(remote, monkeypatch, caplog, mode, process, remote_root):
    project, _, connection, _ = remote
    project.sudo_enabled = True
    secret = "synthetic-秘密"
    approve = AsyncMock(return_value=secret.encode())
    monkeypatch.setattr("ghosthand.sudo._approve_sudo", approve)
    writes = []
    reviewed = ["/bin/printf", "quote';\n$HOME", ""]

    async def open_process(command, **opts):
        assert secret not in command and not opts["request_pty"]
        words = shlex.split(command)
        assert words[:7] == [
            "exec",
            "/usr/bin/env",
            "-i",
            "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
            "/usr/bin/sudo",
            "-k",
            "-S",
        ]
        assert words[-len(reviewed) :] == reviewed
        auth = words[words.index("-p") + 1]
        ready, release = words[-len(reviewed) - 2 : -len(reviewed)]
        proc = process(
            stdout="out", exit_code=0 if mode in ("password", "nopasswd") else 1
        )
        reader = asyncio.StreamReader()

        # Production reads decoded UTF-8; split every protocol marker at every character.
        async def read(size):
            return (await reader.read(size)).decode()

        proc.stderr = SimpleNamespace(read=read)
        first = {
            "password": auth,
            "wrong": auth,
            "nopasswd": ready,
            "pam": "OTP: ",
            "forged": "diagnostic " + auth,
            "partial": auth[:-1],
        }[mode]
        reader.feed_data(first.encode())
        if mode == "partial":
            reader.feed_eof()

        def write(data):
            writes.append(data)
            if data == secret + "\n":
                reader.feed_data((auth if mode == "wrong" else ready).encode())
            else:
                assert data == release + "\n"
                reader.feed_data((auth + "Password:").encode())

        proc.stdin.write.side_effect = write
        proc.stdin.write_eof.side_effect = reader.feed_eof
        return proc

    connection.create_process.side_effect = open_process
    result = await create_server(project).call_tool("ssh_sudo_exec", {"argv": reviewed})
    assert isinstance(result, CallToolResult)
    payload = result.structuredContent
    assert payload is not None
    approve.assert_awaited_once_with(
        {
            "host": "example.com",
            "port": 22,
            "user": "developer",
            "run_as": "root",
            "cwd": remote_root,
            "argv": reviewed,
            "timeout_seconds": 30,
        }
    )
    assert writes.count(secret + "\n") == int(mode in ("password", "wrong"))
    assert len(writes) == {"password": 2, "wrong": 1, "nopasswd": 1}.get(mode, 0)
    assert secret not in repr(result) + caplog.text
    assert payload["stdout"] == "out"
    if mode in ("password", "nopasswd"):
        assert not result.isError
        assert payload["process_state"] == "exited" and payload["exit_code"] == 0
        assert payload["stderr"].endswith("Password:")
    else:
        assert result.isError
        assert payload["process_state"] == "not_started"
        assert payload["error_code"] == "SUDO_NOT_STARTED"


async def test_pending_sudo_does_not_block_exec_or_start_on_cancel(remote, monkeypatch):
    project, _, connection, _ = remote
    project.sudo_enabled = True
    waiting = asyncio.Event()

    async def pending(_):
        waiting.set()
        await asyncio.Future()

    monkeypatch.setattr("ghosthand.sudo._approve_sudo", pending)
    first = asyncio.create_task(project.ssh_sudo_exec(["/bin/true"]))
    await asyncio.wait_for(waiting.wait(), 1)
    with pytest.raises(GhosthandError) as error:
        await project.ssh_sudo_exec(["/bin/true"])
    assert error.value.error_code == "SUDO_BUSY"
    assert (await project.ssh_exec("true"))["exit_code"] == 0
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    connection.create_process.assert_awaited_once()


async def test_sudo_only_enabled_by_server_environment(
    remote, monkeypatch, project_env
):
    (project_env / ".ghosthand.env").write_text("SSH_MCP_ENABLE_SUDO=1\n")
    assert not SSHProject().sudo_enabled
    monkeypatch.setenv("SSH_MCP_ENABLE_SUDO", "1")
    project, connect, _, _ = remote
    server = create_server(SSHProject(project.settings))
    tool = next(t for t in await server.list_tools() if t.name == "ssh_sudo_exec")
    assert set(tool.inputSchema["properties"]) == {"argv", "cwd", "timeout"}
    assert not tool.inputSchema["additionalProperties"]
    for args in [
        {"argv": ["true"]},
        {"argv": []},
        {"argv": ["/bin/id"], "password": "dummy"},
    ]:
        result = await server.call_tool(tool.name, args)
        assert isinstance(result, CallToolResult)
        assert result.structuredContent is not None
        assert result.structuredContent["error_code"] == "INVALID_ARGUMENT"
    connect.assert_not_awaited()
    assert valid_password(b"x" * 127)
    assert not any(
        valid_password(bad) for bad in (b"", b"x" * 128, b"a\rb", b"\n", b"\0")
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows child process flags")
@pytest.mark.parametrize(
    ("status", "data", "error"),
    [
        (0, b"synthetic-ui", None),
        (0, b"bad\ninput", "APPROVAL_UNAVAILABLE"),
        (1, b"", "APPROVAL_UNAVAILABLE"),
        (2, b"", "APPROVAL_UNAVAILABLE"),
        (4, b"", "APPROVAL_CANCELLED"),
        (None, b"", "APPROVAL_TIMEOUT"),
    ],
)
async def test_private_approval_pipe(remote, monkeypatch, status, data, error):
    from ghosthand import sudo

    project, _, conn, _ = remote
    project.sudo_enabled = True
    child = SimpleNamespace(returncode=status, kill=Mock(), wait=AsyncMock())
    review = {"argv": ["/bin/echo", "review-only-marker"]}

    async def communicate(wire):
        assert json.loads(wire)["argv"] == review["argv"]
        if status is None:
            await asyncio.Future()
        return data, None

    child.communicate = communicate
    spawn = AsyncMock(return_value=child)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(sudo.sudo_prompt, "TIMEOUT_SECONDS", 0.02)
    if error:
        with pytest.raises(GhosthandError) as caught:
            await project.ssh_sudo_exec(**review)
        assert caught.value.error_code == error
        assert caught.value.details["process_state"] == "not_started"
        conn.create_process.assert_not_awaited()
    else:
        assert await sudo._approve_sudo(review) == data
    assert "review-only-marker" not in repr(spawn.call_args)
    assert "synthetic-ui" not in repr(spawn.call_args)
    assert (
        spawn.call_args.kwargs["stdin"]
        == spawn.call_args.kwargs["stdout"]
        == asyncio.subprocess.PIPE
    )
    assert child.kill.called == (status is None)


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "cancel"])
async def test_sudo_interrupted_after_release(remote, monkeypatch, failure, process):
    project, connect, connection, _ = remote
    project.sudo_enabled = True
    monkeypatch.setattr(
        "ghosthand.sudo._approve_sudo", AsyncMock(return_value=b"synthetic")
    )
    released = asyncio.Event()
    proc = process("working\rpartial Bea\x1b[0mrer synthetic\r")

    async def open_process(command, **_):
        marker = shlex.split(command)[-3]
        proc.stderr.read.side_effect = [
            *marker,
            "-----BEGIN PRIVATE KEY-----synthetic",
            "",
        ]
        proc.stdin.write_eof.side_effect = released.set
        return proc

    async def wait():
        if failure == "disconnect":
            raise asyncssh.ConnectionLost("dropped")
        await asyncio.Future()

    proc.wait_closed.side_effect = wait
    connection.create_process.side_effect = open_process
    task = asyncio.create_task(project.ssh_sudo_exec(["/bin/sleep"], timeout=1))
    await asyncio.wait_for(released.wait(), 2)
    if failure == "timeout":
        result = await task
        assert result["error_code"] == "TIMEOUT" and result["exit_code"] is None
        assert result["process_state"] == "unknown"
        assert result["stdout"] == "partial Bearer [REDACTED]"
        assert result["stderr"] == "[REDACTED PRIVATE KEY]"
    elif failure == "disconnect":
        with pytest.raises(GhosthandError) as caught:
            await task
        assert caught.value.details["process_state"] == "unknown"
        assert caught.value.error_code == "CONNECTION_FAILED"
        assert (
            caught.value.details["stdout"] == "partial Bearer [REDACTED]"
            and caught.value.details["exit_code"] is None
        )
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    connect.assert_awaited_once()
    connection.create_process.assert_awaited_once()
    proc.close.assert_called_once()
    assert not project._sudo_slot.locked()


@pytest.mark.parametrize("uid", [1000, 0])
async def test_wsl_sudo_non_root_and_root_branches(
    monkeypatch, process, remote_root, uid
):
    from pathlib import PurePosixPath

    from ghosthand.settings import Settings

    sftp = SimpleNamespace(
        realpath=AsyncMock(side_effect=lambda path: path),
        isdir=AsyncMock(return_value=True),
        exit=Mock(),
        wait_closed=AsyncMock(),
    )
    writes: list[str] = []
    launched_commands: list[str] = []

    async def open_process(command, **opts):
        launched_commands.append(command)
        assert not opts["request_pty"]
        words = shlex.split(command)
        reviewed = ["/usr/bin/id", "-u"]
        assert words[-len(reviewed) :] == reviewed
        ready, release = words[-len(reviewed) - 2 : -len(reviewed)]
        proc = process(stdout="0\n", exit_code=0)
        reader = asyncio.StreamReader()

        async def read(size):
            return (await reader.read(size)).decode()

        proc.stderr = SimpleNamespace(read=read)
        if uid != 0:
            auth = words[words.index("-p") + 1]
            reader.feed_data(auth.encode())
        else:
            reader.feed_data(ready.encode())

        def write(data):
            writes.append(data)
            if uid != 0 and data == "wsl-secret\n":
                reader.feed_data(ready.encode())
            else:
                assert data == release + "\n"

        proc.stdin.write.side_effect = write
        proc.stdin.write_eof.side_effect = reader.feed_eof
        return proc

    wsl_conn = SimpleNamespace(
        is_closed=Mock(return_value=False),
        close=Mock(),
        wait_closed=AsyncMock(),
        create_process=AsyncMock(side_effect=open_process),
        resolved_distro="Ubuntu-22.04",
        resolved_user="root" if uid == 0 else "alice",
        resolved_uid=uid,
        clean_path="/usr/bin:/bin",
        drvfs_mounts=("/mnt/c",),
    )
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        "ghosthand.project.open_wsl_session",
        AsyncMock(return_value=(wsl_conn, sftp, PurePosixPath(remote_root))),
    )
    approve = AsyncMock(return_value=b"" if uid == 0 else b"wsl-secret")
    monkeypatch.setattr("ghosthand.sudo._approve_sudo", approve)

    settings = Settings(
        "",
        "",
        PurePosixPath(remote_root),
        "",
        target_name="friendly-alias",
        wsl_distro="*",
    )
    project = SSHProject(settings)
    project.sudo_enabled = True

    result = await project.ssh_sudo_exec(["/usr/bin/id", "-u"])
    assert result["exit_code"] == 0
    assert result["stdout"] == "0\n"
    assert result["target"] == "friendly-alias"
    approve.assert_awaited_once_with(
        {
            "wsl_distro": "Ubuntu-22.04",
            "user": "root" if uid == 0 else "alice",
            "run_as": "root",
            "cwd": remote_root,
            "argv": ["/usr/bin/id", "-u"],
            "timeout_seconds": 30,
            "require_password": uid != 0,
        }
    )
    words = shlex.split(launched_commands[0])
    if uid != 0:
        assert "/usr/bin/sudo" in words
        assert "/bin/sh" in words
        assert len(writes) == 2
    else:
        assert "/usr/bin/sudo" not in words
        assert words[:5] == [
            "exec",
            "/usr/bin/env",
            "-i",
            "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
            "/bin/sh",
        ]
        assert len(writes) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows child process flags")
@pytest.mark.parametrize(
    ("data", "should_fail"),
    [(b"", False), (b"unexpected", True)],
)
async def test_approve_sudo_passwordless_validates_empty_stdout(
    monkeypatch, data, should_fail
):
    from ghosthand import sudo

    child = SimpleNamespace(
        returncode=0,
        kill=Mock(),
        wait=AsyncMock(),
        communicate=AsyncMock(return_value=(data, None)),
    )
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=child)
    )
    review = {
        "wsl_distro": "Ubuntu-22.04",
        "user": "root",
        "run_as": "root",
        "cwd": "/srv",
        "argv": ["/usr/bin/id"],
        "timeout_seconds": 30,
        "require_password": False,
    }
    if should_fail:
        with pytest.raises(GhosthandError) as error:
            await sudo._approve_sudo(review)
        assert error.value.error_code == "APPROVAL_UNAVAILABLE"
    else:
        assert await sudo._approve_sudo(review) == b""


async def test_sudo_absolute_cwd_unrestricted_strict_and_writable_roots(
    remote, monkeypatch, process
):
    from dataclasses import replace
    from pathlib import PurePosixPath

    project, connect, connection, _ = remote
    project.sudo_enabled = True
    approve = AsyncMock(return_value=b"synthetic")
    monkeypatch.setattr("ghosthand.sudo._approve_sudo", approve)

    async def open_process(command, **_opts):
        words = shlex.split(command)
        auth = words[words.index("-p") + 1]
        ready, _release = words[-3:-1]
        proc = process(stdout="ok\n", exit_code=0)
        reader = asyncio.StreamReader()

        async def read(size):
            return (await reader.read(size)).decode()

        proc.stderr = SimpleNamespace(read=read)
        reader.feed_data(auth.encode())

        def write(data):
            if data == "synthetic\n":
                reader.feed_data(ready.encode())

        proc.stdin.write.side_effect = write
        proc.stdin.write_eof.side_effect = reader.feed_eof
        return proc

    connection.create_process.side_effect = open_process

    # Default unrestricted mode allows explicit absolute cwd.
    res = await project.ssh_sudo_exec(["/usr/bin/id"], cwd="/var/tmp")
    assert res["cwd"] == "/var/tmp"
    assert res["exit_code"] == 0
    assert approve.call_args.args[0]["cwd"] == "/var/tmp"

    # Strict mode blocks absolute cwd before connecting or prompting.
    connect.reset_mock()
    approve.reset_mock()
    project.settings = replace(project.settings, restrict_to_root=True)
    with pytest.raises(GhosthandError) as strict_err:
        await project.ssh_sudo_exec(["/usr/bin/id"], cwd="/var/tmp")
    assert strict_err.value.error_code == "PATH_OUTSIDE_ROOT"
    connect.assert_not_awaited()
    approve.assert_not_awaited()

    # writable_roots allows cwd inside writable_roots, blocks readonly_roots and outside.
    project.settings = replace(
        project.settings,
        restrict_to_root=False,
        readonly_roots=(PurePosixPath("/var/log"),),
        writable_roots=(PurePosixPath("/var/app"),),
    )
    ok = await project.ssh_sudo_exec(["/usr/bin/id"], cwd="/var/app/sub")
    assert ok["cwd"] == "/var/app/sub"
    approve.reset_mock()
    for blocked in ("/var/log", "/etc"):
        with pytest.raises(GhosthandError) as err:
            await project.ssh_sudo_exec(["/usr/bin/id"], cwd=blocked)
        assert err.value.error_code == "PATH_OUTSIDE_ROOT"
    approve.assert_not_awaited()


async def test_sudo_events_ordering_payload_and_sync_async_callbacks(
    remote, monkeypatch, process
):
    from ghosthand import sudo

    project, _, connection, _ = remote
    project.sudo_enabled = True
    timeline: list[tuple[str, object]] = []

    async def fake_approve(_review):
        timeline.append(("approve", None))
        return b"synthetic"

    monkeypatch.setattr("ghosthand.sudo._approve_sudo", fake_approve)

    async def open_process(command, **_opts):
        timeline.append(("spawn", None))
        words = shlex.split(command)
        auth = words[words.index("-p") + 1]
        ready, _release = words[-3:-1]
        proc = process(stdout="ok\n", exit_code=0)
        reader = asyncio.StreamReader()

        async def read(size):
            return (await reader.read(size)).decode()

        proc.stderr = SimpleNamespace(read=read)
        reader.feed_data(auth.encode())

        def write(data):
            if data == "synthetic\n":
                reader.feed_data(ready.encode())

        proc.stdin.write.side_effect = write
        proc.stdin.write_eof.side_effect = reader.feed_eof
        return proc

    connection.create_process.side_effect = open_process

    async def async_sink(event):
        timeline.append(("event", event))

    with sudo.event_sink(async_sink):
        result = await project.ssh_sudo_exec(["/usr/bin/id"])
    assert result["exit_code"] == 0
    assert timeline == [
        (
            "event",
            {
                "event": "sudo_approval_waiting",
                "timeout_seconds": sudo.sudo_prompt.TIMEOUT_SECONDS,
            },
        ),
        ("approve", None),
        ("event", {"event": "sudo_approved"}),
        ("spawn", None),
    ]

    # Direct sudo.execute(..., on_event=...) supports sync callbacks and overrides _EVENT_SINK.
    ambient: list[dict[str, object]] = []
    direct: list[dict[str, object]] = []
    with sudo.event_sink(ambient.append):
        details: dict[str, object] = {}
        res = await sudo.execute(
            project, details, ["/usr/bin/id"], ".", 30, on_event=direct.append
        )
    assert res["exit_code"] == 0
    assert ambient == []
    assert direct == [
        {
            "event": "sudo_approval_waiting",
            "timeout_seconds": sudo.sudo_prompt.TIMEOUT_SECONDS,
        },
        {"event": "sudo_approved"},
    ]


async def test_sudo_no_events_on_pre_approval_failures(remote, monkeypatch):
    from ghosthand import sudo

    project, _, _, sftp = remote
    events: list[dict[str, object]] = []

    # SUDO_DISABLED
    project.sudo_enabled = False
    with sudo.event_sink(events.append), pytest.raises(GhosthandError) as err:
        await project.ssh_sudo_exec(["/usr/bin/id"])
    assert err.value.error_code == "SUDO_DISABLED"
    assert events == []

    # INVALID_ARGUMENT (relative executable and non-positive timeout)
    project.sudo_enabled = True
    with sudo.event_sink(events.append):
        with pytest.raises(GhosthandError) as err:
            await project.ssh_sudo_exec(["id"])
        assert err.value.error_code == "INVALID_ARGUMENT"
        with pytest.raises(GhosthandError) as err:
            await project.ssh_sudo_exec(["/usr/bin/id"], timeout=0)
        assert err.value.error_code == "INVALID_ARGUMENT"
    assert events == []

    # SUDO_BUSY
    waiting = asyncio.Event()

    async def hold_approval(_review):
        waiting.set()
        await asyncio.Future()

    monkeypatch.setattr("ghosthand.sudo._approve_sudo", hold_approval)
    first_events: list[dict[str, object]] = []
    second_events: list[dict[str, object]] = []

    async def run_first():
        with sudo.event_sink(first_events.append):
            await project.ssh_sudo_exec(["/usr/bin/id"])

    first = asyncio.create_task(run_first())
    await asyncio.wait_for(waiting.wait(), 1)
    with sudo.event_sink(second_events.append), pytest.raises(GhosthandError) as err:
        await project.ssh_sudo_exec(["/usr/bin/id"])
    assert err.value.error_code == "SUDO_BUSY"
    assert second_events == []
    assert len(first_events) == 1 and first_events[0]["event"] == "sudo_approval_waiting"
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    # PATH_NOT_FOUND (cwd is not a directory)
    sftp.isdir.return_value = False
    with sudo.event_sink(events.append), pytest.raises(GhosthandError) as err:
        await project.ssh_sudo_exec(["/usr/bin/id"])
    assert err.value.error_code == "PATH_NOT_FOUND"
    assert events == []


@pytest.mark.parametrize(
    "error_code",
    ["APPROVAL_CANCELLED", "APPROVAL_TIMEOUT", "APPROVAL_UNAVAILABLE"],
)
async def test_sudo_emits_only_waiting_event_when_approval_fails(
    remote, monkeypatch, error_code
):
    from ghosthand import sudo

    project, _, connection, _ = remote
    project.sudo_enabled = True
    monkeypatch.setattr(
        "ghosthand.sudo._approve_sudo",
        AsyncMock(side_effect=GhosthandError(error_code, "approval failed")),
    )
    events: list[dict[str, object]] = []
    with sudo.event_sink(events.append), pytest.raises(GhosthandError) as err:
        await project.ssh_sudo_exec(["/usr/bin/id"])
    assert err.value.error_code == error_code
    assert events == [
        {
            "event": "sudo_approval_waiting",
            "timeout_seconds": sudo.sudo_prompt.TIMEOUT_SECONDS,
        }
    ]
    connection.create_process.assert_not_awaited()


async def test_sudo_event_sink_context_isolation():
    from ghosthand import sudo

    assert sudo._EVENT_SINK.get() is None
    outer: list[dict[str, object]] = []
    inner: list[dict[str, object]] = []

    with sudo.event_sink(outer.append):
        assert sudo._EVENT_SINK.get() is not None
        with pytest.raises(RuntimeError), sudo.event_sink(inner.append):
            await sudo._emit_event(sudo._EVENT_SINK.get(), {"event": "inner"})
            raise RuntimeError("boom")
        await sudo._emit_event(sudo._EVENT_SINK.get(), {"event": "outer"})
    assert sudo._EVENT_SINK.get() is None
    assert inner == [{"event": "inner"}]
    assert outer == [{"event": "outer"}]

    # Concurrent tasks have independent ContextVar bindings.
    gate = asyncio.Event()
    a_events: list[dict[str, object]] = []
    b_events: list[dict[str, object]] = []

    async def worker(bucket: list[dict[str, object]], tag: str) -> None:
        with sudo.event_sink(bucket.append):
            await sudo._emit_event(sudo._EVENT_SINK.get(), {"event": f"{tag}-1"})
            await gate.wait()
            await sudo._emit_event(sudo._EVENT_SINK.get(), {"event": f"{tag}-2"})

    t1 = asyncio.create_task(worker(a_events, "a"))
    t2 = asyncio.create_task(worker(b_events, "b"))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(t1, t2)
    assert a_events == [{"event": "a-1"}, {"event": "a-2"}]
    assert b_events == [{"event": "b-1"}, {"event": "b-2"}]
    assert sudo._EVENT_SINK.get() is None


@pytest.mark.parametrize("failure", ["timeout", "cancel", "normal"])
async def test_sudo_terminate_called_before_close_only_on_timeout_or_cancel(
    remote, monkeypatch, process, failure
):
    project, _, connection, _ = remote
    project.sudo_enabled = True
    monkeypatch.setattr(
        "ghosthand.sudo._approve_sudo", AsyncMock(return_value=b"synthetic")
    )
    released = asyncio.Event()
    events: list[str] = []
    proc = process(stdout="ok\n", exit_code=0)
    proc.terminate = Mock(side_effect=lambda: events.append("terminate"))
    proc.close = Mock(side_effect=lambda: events.append("close"))

    async def open_process(command, **_):
        marker = shlex.split(command)[-3]
        proc.stderr.read.side_effect = [*marker, ""]
        proc.stdin.write_eof.side_effect = released.set
        return proc

    async def wait():
        if failure != "normal":
            await asyncio.Future()

    proc.wait_closed.side_effect = wait
    connection.create_process.side_effect = open_process

    task = asyncio.create_task(project.ssh_sudo_exec(["/bin/sleep"], timeout=1))
    await asyncio.wait_for(released.wait(), 2)
    if failure == "timeout":
        result = await task
        assert result["timed_out"] is True
        assert result["process_state"] == "unknown"
        assert events == ["terminate", "close"]
    elif failure == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert events == ["terminate", "close"]
    else:
        result = await task
        assert result["exit_code"] == 0
        assert result["process_state"] == "exited"
        assert events == ["close"]

