# pyright: standard
import asyncio
import errno
import json
import os
import shlex
import struct
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from ghosthand import wsl_fs
from ghosthand.errors import GhosthandError
from ghosthand.project import SSHProject
from ghosthand.settings import Settings
from ghosthand.wsl_backend import (
    WSLConnection,
    WSLFileClient,
    WSLProcess,
    _TextStreamReader,
    _wsl_env,
    classify_wsl_error,
    decode_wsl_output,
    find_wsl_exe,
    open_wsl_session,
)


def _pack_frame(meta: dict, payload: bytes = b"") -> bytes:
    raw_meta = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    return (
        struct.pack(">I", len(raw_meta))
        + raw_meta
        + struct.pack(">I", len(payload))
        + payload
    )


async def _spawn_local_wsl_fs() -> tuple[asyncio.subprocess.Process, WSLFileClient]:
    script = Path(wsl_fs.__file__).resolve()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(script),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    return proc, WSLFileClient(proc)


class _PosixMountedFileClient:
    """Test adapter mapping POSIX /root/... paths to a local tmp_path over real WSLFileClient."""

    def __init__(self, client: WSLFileClient, base: Path):
        self._client = client
        self._base = base.resolve()

    def _to_local(self, posix_path: str) -> str:
        rel = posix_path.removeprefix("/root").lstrip("/")
        return str(self._base / rel) if rel else str(self._base)

    def _to_posix(self, local_path: str) -> str:
        resolved = Path(local_path).resolve()
        try:
            rel = resolved.relative_to(self._base)
        except ValueError:
            return "/outside/" + resolved.name
        return "/root" if str(rel) == "." else "/root/" + rel.as_posix()

    def is_closed(self) -> bool:
        return self._client.is_closed()

    async def realpath(self, path: str) -> str:
        return self._to_posix(await self._client.realpath(self._to_local(path)))

    async def isdir(self, path: str) -> bool:
        return await self._client.isdir(self._to_local(path))

    async def isfile(self, path: str) -> bool:
        return await self._client.isfile(self._to_local(path))

    async def stat(self, path: str):
        return await self._client.stat(self._to_local(path))

    async def lstat(self, path: str):
        return await self._client.lstat(self._to_local(path))

    async def mkdir(self, path: str) -> None:
        await self._client.mkdir(self._to_local(path))

    def scandir(self, path: bytes, max_entries: int | None = None):
        local = self._to_local(path.decode("utf-8")).encode("utf-8")
        return self._client.scandir(local, max_entries=max_entries)

    def open(self, path: str, mode: str = "rb", *, attrs=None, encoding=None):
        return self._client.open(
            self._to_local(path), mode, attrs=attrs, encoding=encoding
        )

    async def chmod(self, path: str, mode: int) -> None:
        await self._client.chmod(self._to_local(path), mode)

    async def link(self, oldpath: str, newpath: str) -> None:
        await self._client.link(self._to_local(oldpath), self._to_local(newpath))

    async def rename(self, oldpath: str, newpath: str) -> None:
        await self._client.rename(self._to_local(oldpath), self._to_local(newpath))

    async def posix_rename(self, oldpath: str, newpath: str) -> None:
        await self._client.posix_rename(
            self._to_local(oldpath), self._to_local(newpath)
        )

    async def remove(self, path: str) -> None:
        await self._client.remove(self._to_local(path))

    def exit(self) -> None:
        self._client.exit()

    async def wait_closed(self) -> None:
        await self._client.wait_closed()


async def test_wsl_fs_loopback_all_primitives_and_chunked_io(tmp_path):
    proc, client = await _spawn_local_wsl_fs()
    try:
        hello = await client.hello(str(tmp_path))
        assert hello["root_isdir"] is True
        assert Path(hello["root"]).resolve() == tmp_path.resolve()
        assert hello["clean_path"]

        sub = tmp_path / "sub"
        await client.mkdir(str(sub))
        assert await client.isdir(str(sub))
        assert not await client.isfile(str(sub))

        big = tmp_path / "big.bin"
        payload = b"0123456789abcdef" * 10_000  # 160 KiB (> 2x 64 KiB)
        async with client.open(
            str(big), "xb", attrs=SimpleNamespace(permissions=0o600)
        ) as fh:
            assert await fh.write(payload) == len(payload)

        assert await client.isfile(str(big))
        st = await client.stat(str(big))
        assert st.type == 1 and st.size == len(payload)
        lst = await client.lstat(str(big))
        assert lst.type == 1

        chunks = []
        async with client.open(str(big), "rb") as fh:
            while chunk := await fh.read(64 * 1024):
                chunks.append(chunk)
        assert b"".join(chunks) == payload

        async with client.open(str(big), "rb") as fh:
            assert await fh.read(16, offset=32) == payload[32:48]

        entries = [
            entry async for entry in client.scandir(str(tmp_path).encode("utf-8"))
        ]
        names = {entry.filename for entry in entries}
        assert {b"sub", b"big.bin"} <= names

        # Non-overwriting rename fails with FileExistsError when destination exists.
        other = tmp_path / "other.bin"
        other.write_bytes(b"other")
        with pytest.raises(FileExistsError):
            await client.rename(str(other), str(big))
        assert big.read_bytes() == payload

        moved = tmp_path / "moved.bin"
        await client.rename(str(other), str(moved))
        assert moved.read_bytes() == b"other"
        assert not other.exists()

        # posix_rename atomically replaces destination.
        await client.posix_rename(str(moved), str(big))
        assert big.read_bytes() == b"other"

        await client.chmod(str(big), 0o644)
        await client.remove(str(big))
        with pytest.raises(FileNotFoundError):
            await client.stat(str(big))
    finally:
        await client.wait_closed()
        assert proc.returncode is not None


async def test_wsl_fs_project_operations_reconnect_and_cancel(tmp_path, monkeypatch):
    spawned: list[tuple[asyncio.subprocess.Process, WSLFileClient]] = []

    async def open_session(_settings):
        proc, raw_client = await _spawn_local_wsl_fs()
        await raw_client.hello(str(tmp_path))
        spawned.append((proc, raw_client))
        mounted = _PosixMountedFileClient(raw_client, tmp_path)
        conn = SimpleNamespace(
            is_closed=mounted.is_closed,
            close=mounted.exit,
            wait_closed=mounted.wait_closed,
            resolved_distro="Ubuntu-22.04",
            resolved_user="alice",
            resolved_uid=1000,
            clean_path="/usr/bin:/bin",
            drvfs_mounts=("/mnt/c",),
        )
        return conn, mounted, PurePosixPath("/root")

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr("ghosthand.project.open_wsl_session", open_session)

    settings = Settings("", "", PurePosixPath("/root"), "", wsl_distro="*")
    project = SSHProject(settings)
    try:
        # Write, read, patch, create_only over real wsl_fs.py subprocess.
        big_text = ("line-data-内容\n") * 6000
        written = await project.ssh_write_file("nested/doc.txt", big_text)
        assert written["target"] == "wsl:alice@Ubuntu-22.04"
        assert written["atomic_method"] == "rename"

        read = await project.ssh_read_file("nested/doc.txt", 1, 2)
        assert read["content"] == "line-data-内容\nline-data-内容\n"
        assert read["total_lines"] == 6000
        assert read["sha256"] == written["sha256"]

        patched = await project.ssh_patch_file(
            "nested/doc.txt",
            [{"old_text": "line-data-内容\n" * 6000, "new_text": "patched\n"}],
            written["sha256"],
        )
        assert patched["atomic_method"] == "posix_rename"
        assert (tmp_path / "nested" / "doc.txt").read_bytes() == b"patched\n"

        created = await project.ssh_write_file("only.txt", "v1", create_only=True)
        assert created["atomic_method"] in ("hardlink", "rename")
        with pytest.raises(GhosthandError) as conflict:
            await project.ssh_write_file("only.txt", "v2", create_only=True)
        assert conflict.value.error_code == "TARGET_EXISTS"

        listing = await project.ssh_ls("nested")
        assert listing["entries"] == [
            {"path": "nested/doc.txt", "type": "file", "size": 8}
        ]

        # Kill persistent agent: read-only reconnects once transparently.
        proc1, _ = spawned[-1]
        proc1.kill()
        await proc1.wait()
        reread = await project.ssh_read_file("nested/doc.txt")
        assert reread["content"] == "patched\n"
        assert len(spawned) == 2

        # Kill persistent agent mid-session: write does NOT retry automatically.
        proc2, raw_client2 = spawned[-1]
        proc2.kill()
        await proc2.wait()
        # Force stale-looking check bypass so _rpc encounters the dead pipe directly.
        monkeypatch.setattr(raw_client2, "is_closed", lambda: False)
        with pytest.raises(GhosthandError) as write_err:
            await project.ssh_write_file("nested/doc.txt", "after-crash")
        assert write_err.value.error_code == "CONNECTION_FAILED"
        assert len(spawned) == 2

        # Mid-RPC CancelledError marks client broken and triggers rebuild on next call.
        rebuilt = await project.ssh_ls()
        assert len(spawned) == 3
        assert any(item["path"] == "only.txt" for item in rebuilt["entries"])
        _, raw_client3 = spawned[-1]
        blocked = asyncio.Event()

        async def hang_recv(*_args, **_kwargs):
            blocked.set()
            await asyncio.Future()

        monkeypatch.setattr(raw_client3, "_send_and_recv", hang_recv)
        task = asyncio.create_task(project.ssh_ls())
        await asyncio.wait_for(blocked.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert raw_client3.is_closed()
        after_cancel = await project.ssh_ls()
        assert len(spawned) == 4
        assert any(item["path"] == "only.txt" for item in after_cancel["entries"])
    finally:
        await project._close()


def test_wsl_fs_decision_4a_semantics(monkeypatch):
    # EBUSY maps to io (not permission).
    ebusy = wsl_fs._map_os_error(OSError(errno.EBUSY, "Device or resource busy"))
    assert ebusy["error"] == "io"
    eperm = wsl_fs._map_os_error(OSError(errno.EPERM, "Operation not permitted"))
    assert eperm["error"] == "permission"

    # Strict non-overwriting rename never falls back to os.replace.
    mounts = ["/mnt/c", "/mnt/d", "/usr/lib/wsl/drivers"]
    monkeypatch.setattr(os.path, "realpath", lambda path: path)
    replace_mock = Mock()
    monkeypatch.setattr(os, "replace", replace_mock)
    monkeypatch.setattr(
        os, "link", Mock(side_effect=OSError(errno.EOPNOTSUPP, "unsupported"))
    )
    with pytest.raises(NotImplementedError):
        wsl_fs._rename_noreplace("/mnt/c/a", "/mnt/c/b", None, mounts)
    replace_mock.assert_not_called()

    # DrvFs (FAT/exFAT) EPERM on os.link is treated as unsupported, while ext4 EPERM raises PermissionError.
    eperm_exc = PermissionError(errno.EPERM, "Operation not permitted")
    monkeypatch.setattr(os, "link", Mock(side_effect=eperm_exc))
    assert wsl_fs._link_unsupported(eperm_exc, "/mnt/c/file.txt", mounts)
    assert not wsl_fs._link_unsupported(eperm_exc, "/home/dev/file.txt", mounts)

    renameat2_ok = Mock(return_value=0)
    wsl_fs._rename_noreplace("/mnt/c/a", "/mnt/c/b", renameat2_ok, mounts)
    renameat2_ok.assert_called_once()

    with pytest.raises(NotImplementedError):
        wsl_fs._rename_noreplace("/mnt/c/a", "/mnt/c/b", None, mounts)

    renameat2_unused = Mock(return_value=0)
    with pytest.raises(PermissionError):
        wsl_fs._rename_noreplace("/home/dev/a", "/home/dev/b", renameat2_unused, mounts)
    renameat2_unused.assert_not_called()
    replace_mock.assert_not_called()

    # Path filtering for DrvFs / 9p mounts.
    assert wsl_fs._under_mounts("/mnt/c/Windows/System32", mounts)
    assert not wsl_fs._under_mounts("/mnt/custom/bin", mounts)
    monkeypatch.setenv("PATH", "/usr/local/bin:/mnt/c/Windows:/usr/bin:/mnt/d/tools")
    assert wsl_fs._build_clean_path(mounts) == "/usr/local/bin:/usr/bin"


async def test_open_wsl_session_args_env_and_sysnative_fallback(monkeypatch):
    monkeypatch.setenv("WSLENV", "FOO/p")
    monkeypatch.setenv("WslEnv", "BAR/u")
    env = _wsl_env()
    assert env["WSL_UTF8"] == "1"
    assert not any(k.upper() == "WSLENV" for k in env)

    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(Path, "is_file", lambda self: "Sysnative" in str(self))
    assert find_wsl_exe().endswith(r"Sysnative\wsl.exe")

    captured: dict = {}
    stdout = asyncio.StreamReader()
    stdout.feed_data(
        _pack_frame(
            {
                "ok": True,
                "distro": "Ubuntu-22.04",
                "user": "dev",
                "uid": 1000,
                "root": "/home/dev/app",
                "root_isdir": True,
                "drvfs_mounts": ["/mnt/c"],
                "clean_path": "/usr/bin:/bin",
            }
        )
    )
    stderr = asyncio.StreamReader()
    stderr.feed_eof()
    stdin = SimpleNamespace(
        write=Mock(),
        drain=AsyncMock(),
        can_write_eof=Mock(return_value=True),
        is_closing=Mock(return_value=False),
        write_eof=Mock(),
        close=Mock(),
    )
    fake_proc = SimpleNamespace(
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        returncode=None,
        kill=Mock(),
        wait=AsyncMock(return_value=0),
    )

    async def fake_exec(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return fake_proc

    monkeypatch.setattr(
        "ghosthand.wsl_backend.find_wsl_exe", lambda: r"C:\Windows\System32\wsl.exe"
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    # Default distro "*" omits --distribution; explicit user includes --user.
    settings = Settings(
        "", "dev", PurePosixPath("/home/dev/app"), "", wsl_distro="*", wsl_user="dev"
    )
    conn, client, root = await open_wsl_session(settings)
    assert root == PurePosixPath("/home/dev/app")
    assert (conn.resolved_distro, conn.resolved_user, conn.resolved_uid) == (
        "Ubuntu-22.04",
        "dev",
        1000,
    )
    args = captured["args"]
    assert "--distribution" not in args
    assert "--user" in args and args[args.index("--user") + 1] == "dev"
    assert "--cd" in args and args[args.index("--cd") + 1] == "/"
    assert "--exec" in args
    assert captured["kwargs"]["env"]["WSL_UTF8"] == "1"
    assert not any(k.upper() == "WSLENV" for k in captured["kwargs"]["env"])
    if sys.platform == "win32":
        assert captured["kwargs"]["creationflags"] == subprocess.CREATE_NO_WINDOW
    await client.wait_closed()


@pytest.mark.parametrize(
    ("returncode", "raw", "explicit_user", "expected_code"),
    [
        (
            0xFFFFFFFF,
            "错误代码: Wsl/Service/WSL_E_DISTRO_NOT_FOUND\r\n".encode(),
            False,
            "CONFIG_INVALID",
        ),
        (
            0xFFFFFFFF,
            "\ufeffWsl/Service/WSL_E_DEFAULT_DISTRO_NOT_FOUND\r\n".encode("utf-16-le"),
            False,
            "CONFIG_INVALID",
        ),
        (
            0xFFFFFFFF,
            "Wsl/WSL_E_USER_NOT_FOUND\r\n".encode("utf-16-le"),
            True,
            "CONFIG_INVALID",
        ),
        (
            0xFFFFFFFF,
            b"CreateProcessParseCommon: getpwnam(bad) failed 17\n",
            True,
            "CONFIG_INVALID",
        ),
        (
            0xFFFFFFFF,
            "Wsl/Service/HCS_E_SERVICE_DISCONNECT".encode("utf-16-le"),
            False,
            "CONNECTION_FAILED",
        ),
        (
            0xFFFFFFFF,
            b"WSL_E_WSL_OPTIONAL_COMPONENT_REQUIRED",
            False,
            "CONNECTION_FAILED",
        ),
        (127, b"", False, "CONNECTION_FAILED"),
        (126, b"", False, "CONNECTION_FAILED"),
        (0xFFFFFFFF, b"", False, "CONNECTION_FAILED"),
    ],
)
def test_wsl_error_decoding_and_classification(
    returncode, raw, explicit_user, expected_code
):
    err = classify_wsl_error(returncode, raw, explicit_user=explicit_user)
    assert err.error_code == expected_code
    decoded = decode_wsl_output(raw)
    assert "\ufeff" not in decoded


async def test_wsl_non_windows_rejected_at_session_open(monkeypatch):
    monkeypatch.setattr(os, "name", "posix")
    project = SSHProject(
        Settings("", "", PurePosixPath("/srv/project"), "", wsl_distro="Ubuntu-22.04")
    )
    with pytest.raises(GhosthandError) as error:
        await project.ssh_ls()
    assert error.value.error_code == "CONFIG_INVALID"
    assert error.value.details["target"] == "wsl:Ubuntu-22.04"


async def test_wsl_text_stream_reader_preserves_multibyte_utf8_on_read1():
    stream = asyncio.StreamReader()
    reader = _TextStreamReader(stream, errors="replace")
    text = "GH-AUTH-中文🙂\n第二行"
    raw = text.encode("utf-8")

    async def feed_byte_by_byte():
        for idx in range(len(raw)):
            stream.feed_data(raw[idx : idx + 1])
            await asyncio.sleep(0)
        stream.feed_eof()

    feeder = asyncio.create_task(feed_byte_by_byte())
    chars = []
    while ch := await reader.read(1):
        chars.append(ch)
    await feeder
    assert "".join(chars) == text
    assert "\ufffd" not in "".join(chars)


async def test_wsl_process_and_run_reject_infra_exit_codes(monkeypatch):
    proc_obj = SimpleNamespace(
        stdin=SimpleNamespace(
            write=Mock(),
            can_write_eof=Mock(return_value=True),
            is_closing=Mock(return_value=False),
            write_eof=Mock(),
            close=Mock(),
        ),
        stdout=asyncio.StreamReader(),
        stderr=asyncio.StreamReader(),
        returncode=0xFFFFFFFF,
        wait=AsyncMock(return_value=0xFFFFFFFF),
        kill=Mock(),
    )
    wsl_proc = WSLProcess(cast(asyncio.subprocess.Process, proc_obj))
    with pytest.raises(GhosthandError) as err:
        await wsl_proc.wait_closed()
    assert err.value.error_code == "CONNECTION_FAILED"

    fake_run_proc = SimpleNamespace(
        communicate=AsyncMock(return_value=(b"Wsl/Service/HCS_E_FAIL", b"")),
        returncode=0xFFFFFFFF,
        kill=Mock(),
        wait=AsyncMock(return_value=0xFFFFFFFF),
    )
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=fake_run_proc)
    )
    fake_client = cast(
        WSLFileClient, SimpleNamespace(is_closed=Mock(return_value=False))
    )
    conn = WSLConnection(
        "wsl.exe",
        "Ubuntu-22.04",
        None,
        fake_client,
        resolved_distro="Ubuntu-22.04",
        resolved_user="dev",
        resolved_uid=1000,
        clean_path="/usr/bin:/bin",
        drvfs_mounts=("/mnt/c",),
    )
    with pytest.raises(GhosthandError) as run_err:
        await conn.run("python3 -c 'print(1)'")
    assert run_err.value.error_code == "CONNECTION_FAILED"


async def test_wsl_search_uses_clean_path_and_exec_preserves_default_path(
    monkeypatch, process
):
    commands: list[str] = []

    async def fake_create_process(command, **_kwargs):
        commands.append(command)
        return process(stdout="", exit_code=1)

    sftp = SimpleNamespace(
        realpath=AsyncMock(side_effect=lambda p: p),
        isdir=AsyncMock(return_value=True),
        stat=AsyncMock(return_value=SimpleNamespace(type=2, size=0, permissions=0o755)),
        exit=Mock(),
        wait_closed=AsyncMock(),
    )
    wsl_conn = SimpleNamespace(
        is_closed=Mock(return_value=False),
        close=Mock(),
        wait_closed=AsyncMock(),
        create_process=AsyncMock(side_effect=fake_create_process),
        resolved_distro="Ubuntu-22.04",
        resolved_user="alice",
        resolved_uid=1000,
        clean_path="/usr/local/bin:/usr/bin:/bin",
        drvfs_mounts=("/mnt/c",),
    )
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        "ghosthand.project.open_wsl_session",
        AsyncMock(return_value=(wsl_conn, sftp, PurePosixPath("/srv/project"))),
    )
    project = SSHProject(
        Settings("", "", PurePosixPath("/srv/project"), "", wsl_distro="*")
    )

    search_res = await project.ssh_search("needle")
    assert search_res["target"] == "wsl:alice@Ubuntu-22.04"
    search_cmd = shlex.split(commands[-1])[-1]
    assert search_cmd.startswith("export PATH=/usr/local/bin:/usr/bin:/bin; ")

    exec_res = await project.ssh_exec("echo hi")
    assert exec_res["target"] == "wsl:alice@Ubuntu-22.04"
    exec_cmd = shlex.split(commands[-1])[-1]
    assert exec_cmd == "echo hi"

    # Reconnect clears and refreshes resolved target.
    await project._close()
    assert project._resolved_target is None
    assert project._resolved_wsl is None


def test_classify_wsl_error_decodes_streams_independently():
    # Odd-length UTF-8 on one stream must not shift UTF-16LE alignment on the other.
    odd_utf8 = b"err"
    utf16_msg = "Wsl/Service/WSL_E_DISTRO_NOT_FOUND\r\n".encode("utf-16-le")
    err = classify_wsl_error(0xFFFFFFFF, odd_utf8, utf16_msg)
    assert err.error_code == "CONFIG_INVALID"


async def test_wsl_create_process_sentinel_strips_pre_exec_warning_and_keeps_linux_stderr(
    monkeypatch,
):
    stdout = asyncio.StreamReader()
    stderr = asyncio.StreamReader()
    stdin = SimpleNamespace(
        write=Mock(),
        can_write_eof=Mock(return_value=True),
        is_closing=Mock(return_value=False),
        write_eof=Mock(),
        close=Mock(),
    )
    fake_proc = SimpleNamespace(
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        returncode=0,
        wait=AsyncMock(return_value=0),
        kill=Mock(),
    )

    async def fake_exec(*args, **_kwargs):
        sentinel = args[-2]
        assert sentinel.startswith("GH-WSL-START-")
        stderr.feed_data(
            "wsl: 检测到 localhost 代理配置，但未镜像到 WSL。\r\n".encode()
            + f"\n{sentinel}\n".encode("ascii")
            + "123\n真实错误-中文🙂\n".encode()
        )
        stderr.feed_eof()
        stdout.feed_data("输出-OK\n".encode())
        stdout.feed_eof()
        return fake_proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    fake_client = cast(
        WSLFileClient, SimpleNamespace(is_closed=Mock(return_value=False))
    )
    conn = WSLConnection(
        "wsl.exe",
        "Ubuntu-22.04",
        None,
        fake_client,
        resolved_distro="Ubuntu-22.04",
        resolved_user="dev",
        resolved_uid=1000,
        clean_path="/usr/bin:/bin",
        drvfs_mounts=("/mnt/c",),
    )

    proc = await conn.create_process("echo ok")
    assert await proc.stderr.readline() == "123\n"
    assert await proc.stderr.read() == "真实错误-中文🙂\n"
    assert await proc.stdout.read() == "输出-OK\n"
    await proc.wait_closed()


async def test_wsl_create_process_early_exit_before_sentinel_classifies_error(
    monkeypatch,
):
    stdout = asyncio.StreamReader()
    stderr = asyncio.StreamReader()
    # Odd-length UTF-8 warning on stderr + UTF-16LE WSL error on stdout, no sentinel.
    stderr.feed_data(b"wsl: warn")
    stderr.feed_eof()
    stdout.feed_data("Wsl/WSL_E_USER_NOT_FOUND\r\n".encode("utf-16-le"))
    stdout.feed_eof()
    fake_proc = SimpleNamespace(
        stdin=SimpleNamespace(
            write=Mock(),
            can_write_eof=Mock(return_value=True),
            is_closing=Mock(return_value=False),
            write_eof=Mock(),
            close=Mock(),
        ),
        stdout=stdout,
        stderr=stderr,
        returncode=0xFFFFFFFF,
        wait=AsyncMock(return_value=0xFFFFFFFF),
        kill=Mock(),
    )
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=fake_proc)
    )
    fake_client = cast(
        WSLFileClient, SimpleNamespace(is_closed=Mock(return_value=False))
    )
    conn = WSLConnection(
        "wsl.exe",
        "Ubuntu-22.04",
        "missing_user",
        fake_client,
        resolved_distro="Ubuntu-22.04",
        resolved_user="missing_user",
        resolved_uid=1000,
        clean_path="/usr/bin:/bin",
        drvfs_mounts=("/mnt/c",),
    )

    with pytest.raises(GhosthandError) as err:
        await conn.create_process("echo hi")
    assert err.value.error_code == "CONFIG_INVALID"
    fake_proc.wait.assert_awaited()


async def test_wsl_fs_realpath_parity_bounded_scandir_and_not_a_dir(
    tmp_path, monkeypatch
):
    proc, client = await _spawn_local_wsl_fs()
    try:
        await client.hello(str(tmp_path))
        # realpath raises FileNotFoundError for missing paths (matching OpenSSH SFTP).
        with pytest.raises(FileNotFoundError):
            await client.realpath(str(tmp_path / "does_not_exist"))

        # Bounded scandir caps returned entries to max_entries + 1.
        for i in range(6):
            (tmp_path / f"f{i}.txt").write_text("x", encoding="utf-8")
        scan = client.scandir(str(tmp_path).encode("utf-8"), max_entries=3)
        items = [entry async for entry in scan]
        assert len(items) == 4
        assert scan.skipped_entries == 0

        # ls on a regular file through SSHProject surfaces NOT_A_DIRECTORY (not PATH_NOT_FOUND).
        mounted = _PosixMountedFileClient(client, tmp_path)
        conn = SimpleNamespace(
            is_closed=mounted.is_closed,
            close=mounted.exit,
            wait_closed=mounted.wait_closed,
            resolved_distro="Ubuntu-22.04",
            resolved_user="alice",
            resolved_uid=1000,
            clean_path="/usr/bin:/bin",
            drvfs_mounts=("/mnt/c",),
        )
        monkeypatch.setattr(os, "name", "nt")
        monkeypatch.setattr(
            "ghosthand.project.open_wsl_session",
            AsyncMock(return_value=(conn, mounted, PurePosixPath("/root"))),
        )
        project = SSHProject(
            Settings("", "", PurePosixPath("/root"), "", wsl_distro="Ubuntu-22.04")
        )
        with pytest.raises(GhosthandError) as not_dir_err:
            await project.ssh_ls("f0.txt")
        assert not_dir_err.value.error_code == "NOT_A_DIRECTORY"

        with pytest.raises(GhosthandError) as missing_err:
            await project.ssh_read_file("missing.txt")
        assert missing_err.value.error_code == "PATH_NOT_FOUND"
    finally:
        await client.wait_closed()
        assert proc.returncode is not None


async def test_wsl_create_process_oversized_pre_sentinel_line_and_error_prefix(
    monkeypatch,
):
    stderr = SimpleNamespace(readline=AsyncMock(side_effect=ValueError("Separator not found")))
    fake_proc = SimpleNamespace(
        stdin=SimpleNamespace(
            write=Mock(),
            can_write_eof=Mock(return_value=True),
            is_closing=Mock(return_value=False),
            write_eof=Mock(),
            close=Mock(),
        ),
        stdout=asyncio.StreamReader(),
        stderr=stderr,
        returncode=None,
        wait=AsyncMock(return_value=1),
        kill=Mock(),
    )
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=fake_proc)
    )
    fake_client = cast(
        WSLFileClient, SimpleNamespace(is_closed=Mock(return_value=False))
    )
    conn = WSLConnection(
        "wsl.exe",
        "Ubuntu-22.04",
        None,
        fake_client,
        resolved_distro="Ubuntu-22.04",
        resolved_user="dev",
        resolved_uid=1000,
        clean_path="/usr/bin:/bin",
        drvfs_mounts=("/mnt/c",),
    )
    with pytest.raises(GhosthandError) as err:
        await conn.create_process("echo hi")
    assert err.value.error_code == "CONNECTION_FAILED"
    fake_proc.kill.assert_called_once()

    # Verify WSL error prefix in SSHProject._request for TimeoutError and ConnectionResetError.
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(
        "ghosthand.project.open_wsl_session",
        AsyncMock(side_effect=asyncio.TimeoutError()),
    )
    wsl_project = SSHProject(
        Settings("", "", PurePosixPath("/root"), "", wsl_distro="Ubuntu-22.04")
    )
    with pytest.raises(GhosthandError) as timeout_err:
        await wsl_project.ssh_ls()
    assert timeout_err.value.error_code == "TIMEOUT"
    assert str(timeout_err.value).startswith("WSL ")

    monkeypatch.setattr(
        "ghosthand.project.open_wsl_session",
        AsyncMock(side_effect=ConnectionResetError("lost")),
    )
    with pytest.raises(GhosthandError) as conn_err:
        await wsl_project.ssh_ls()
    assert conn_err.value.error_code == "CONNECTION_FAILED"
    assert str(conn_err.value).startswith("WSL ")


async def test_wsl_fs_uid_gid_and_chown_semantics(tmp_path, monkeypatch):
    import io

    # 1. _stat_info includes uid/gid on POSIX (os.name != "nt") and omits them on Windows.
    sample_stat = SimpleNamespace(
        st_mode=0o100640, st_size=12, st_uid=1001, st_gid=2002
    )
    monkeypatch.setattr(os, "name", "posix")
    posix_info = wsl_fs._stat_info(cast(os.stat_result, sample_stat))
    assert posix_info["uid"] == 1001
    assert posix_info["gid"] == 2002

    monkeypatch.setattr(os, "name", "nt")
    nt_info = wsl_fs._stat_info(cast(os.stat_result, sample_stat))
    assert "uid" not in nt_info and "gid" not in nt_info

    # 2. wsl_fs op == "chown" delegates to os.chown (mapping None -> -1), maps DrvFs EPERM to unsupported,
    #    maps non-DrvFs EPERM to permission, and maps missing os.chown to unsupported.
    def run_wsl_fs_ops(requests: list[dict], *, chown_impl=None, mounts=None):
        in_buf = io.BytesIO(b"".join(_pack_frame(req) for req in requests))
        out_buf = io.BytesIO()
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=in_buf))
        monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=out_buf))
        monkeypatch.setattr(wsl_fs, "_read_drvfs_mounts", lambda: mounts or [])
        monkeypatch.setattr(os.path, "realpath", lambda p: p)
        if chown_impl is None:
            monkeypatch.delattr(os, "chown", raising=False)
        else:
            monkeypatch.setattr(os, "chown", chown_impl, raising=False)
        wsl_fs.main()
        out_buf.seek(0)
        replies = []
        while (frame := wsl_fs._read_frame(out_buf)) is not None:
            replies.append(frame[0])
        return replies

    recorded: list[tuple[str, int, int]] = []

    def fake_chown(path: str, uid: int, gid: int) -> None:
        recorded.append((path, uid, gid))
        if path.startswith("/mnt/c/"):
            raise PermissionError(errno.EPERM, "drvfs")
        if path.startswith("/home/denied"):
            raise PermissionError(errno.EPERM, "denied")

    replies = run_wsl_fs_ops(
        [
            {"op": "chown", "path": "/home/ok", "uid": 1001, "gid": 2002},
            {"op": "chown", "path": "/home/uid_only", "uid": 1001, "gid": None},
            {"op": "chown", "path": "/mnt/c/file", "uid": 1001, "gid": 2002},
            {"op": "chown", "path": "/home/denied", "uid": 0, "gid": 0},
        ],
        chown_impl=fake_chown,
        mounts=["/mnt/c"],
    )
    assert recorded == [
        ("/home/ok", 1001, 2002),
        ("/home/uid_only", 1001, -1),
        ("/mnt/c/file", 1001, 2002),
        ("/home/denied", 0, 0),
    ]
    assert replies[0] == {"ok": True}
    assert replies[1] == {"ok": True}
    assert replies[2]["error"] == "unsupported"
    assert replies[3]["error"] == "permission"

    unsupported_replies = run_wsl_fs_ops(
        [{"op": "chown", "path": "/home/any", "uid": 1000, "gid": 1000}],
        chown_impl=None,
    )
    assert unsupported_replies == [
        {"error": "unsupported", "message": "chown is not supported"}
    ]

    # 3. WSLFileClient parses uid/gid into WSLFileAttrs and sends chown RPCs.
    stdout = asyncio.StreamReader()
    stdout.feed_data(
        _pack_frame({"ok": True, "type": 1, "size": 5, "permissions": 0o640, "uid": 1001, "gid": 2002})
        + _pack_frame({"ok": True, "type": 1, "size": 5, "permissions": 0o640, "uid": 1001, "gid": 2002})
        + _pack_frame({"ok": True})
    )
    written_frames = bytearray()
    stdin = SimpleNamespace(
        write=written_frames.extend,
        drain=AsyncMock(),
        can_write_eof=Mock(return_value=True),
        is_closing=Mock(return_value=False),
        write_eof=Mock(),
        close=Mock(),
    )
    fake_proc = SimpleNamespace(
        stdin=stdin,
        stdout=stdout,
        stderr=asyncio.StreamReader(),
        returncode=None,
        kill=Mock(),
        wait=AsyncMock(return_value=0),
    )
    client = WSLFileClient(cast(asyncio.subprocess.Process, fake_proc))
    st = await client.stat("/home/app/f")
    lst = await client.lstat("/home/app/f")
    assert (st.uid, st.gid) == (1001, 2002)
    assert (lst.uid, lst.gid) == (1001, 2002)
    await client.chown("/home/app/f", 1001, 2002)
    req_stream = io.BytesIO(bytes(written_frames))
    sent = []
    while (frame := wsl_fs._read_frame(req_stream)) is not None:
        sent.append(frame[0])
    assert sent[-1] == {"op": "chown", "path": "/home/app/f", "uid": 1001, "gid": 2002}


async def test_wsl_fs_fchown_and_fchmod_semantics(tmp_path, monkeypatch):
    import io

    def run_wsl_fs_ops(
        requests: list[dict],
        *,
        fchown_impl=None,
        fchmod_impl=None,
        mounts=None,
        open_impl=None,
        close_impl=None,
    ):
        in_buf = io.BytesIO(b"".join(_pack_frame(req) for req in requests))
        out_buf = io.BytesIO()
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=in_buf))
        monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=out_buf))
        monkeypatch.setattr(wsl_fs, "_read_drvfs_mounts", lambda: mounts or [])
        monkeypatch.setattr(os.path, "realpath", lambda p: p)
        if open_impl is not None:
            monkeypatch.setattr(os, "open", open_impl)
        if close_impl is not None:
            monkeypatch.setattr(os, "close", close_impl)
        if fchown_impl is None:
            monkeypatch.delattr(os, "fchown", raising=False)
        else:
            monkeypatch.setattr(os, "fchown", fchown_impl, raising=False)
        if fchmod_impl is None:
            monkeypatch.delattr(os, "fchmod", raising=False)
        else:
            monkeypatch.setattr(os, "fchmod", fchmod_impl, raising=False)
        wsl_fs.main()
        out_buf.seek(0)
        replies = []
        while (frame := wsl_fs._read_frame(out_buf)) is not None:
            replies.append(frame[0])
        return replies

    fd_to_path: dict[int, str] = {}
    next_fd = [100]

    def fake_open(path: str, _flags: int, _mode: int = 0o777) -> int:
        fd = next_fd[0]
        next_fd[0] += 1
        fd_to_path[fd] = path
        return fd

    fchown_calls: list[tuple[int, int, int]] = []
    fchmod_calls: list[tuple[int, int]] = []

    def fake_fchown(fd: int, uid: int, gid: int) -> None:
        fchown_calls.append((fd, uid, gid))
        path = fd_to_path[fd]
        if path.startswith("/mnt/c/"):
            raise PermissionError(errno.EPERM, "drvfs")
        if path.startswith("/home/denied"):
            raise PermissionError(errno.EPERM, "denied")

    def fake_fchmod(fd: int, mode: int) -> None:
        fchmod_calls.append((fd, mode))
        path = fd_to_path[fd]
        if path.startswith("/mnt/c/"):
            raise PermissionError(errno.EPERM, "drvfs")
        if path.startswith("/home/denied"):
            raise PermissionError(errno.EPERM, "denied")

    replies = run_wsl_fs_ops(
        [
            {"op": "open", "path": "/home/ok", "mode": "xb"},
            {"op": "open", "path": "/mnt/c/file", "mode": "xb"},
            {"op": "open", "path": "/home/denied", "mode": "xb"},
            {"op": "fchown", "fh": 1, "uid": 1001, "gid": 2002},
            {"op": "fchown", "fh": 1, "uid": 1001, "gid": None},
            {"op": "fchmod", "fh": 1, "mode": 0o4755},
            {"op": "fchown", "fh": 2, "uid": 1001, "gid": 2002},
            {"op": "fchmod", "fh": 2, "mode": 0o640},
            {"op": "fchown", "fh": 3, "uid": 0, "gid": 0},
            {"op": "fchmod", "fh": 3, "mode": 0o640},
            {"op": "close_fh", "fh": 1},
            {"op": "close_fh", "fh": 2},
            {"op": "close_fh", "fh": 3},
        ],
        fchown_impl=fake_fchown,
        fchmod_impl=fake_fchmod,
        mounts=["/mnt/c"],
        open_impl=fake_open,
        close_impl=lambda _fd: None,
    )
    assert fchown_calls == [
        (100, 1001, 2002),
        (100, 1001, -1),
        (101, 1001, 2002),
        (102, 0, 0),
    ]
    assert fchmod_calls == [(100, 0o4755), (101, 0o640), (102, 0o640)]
    assert replies[3] == {"ok": True}
    assert replies[4] == {"ok": True}
    assert replies[5] == {"ok": True}
    assert replies[6]["error"] == "unsupported"
    assert replies[7]["error"] == "unsupported"
    assert replies[8]["error"] == "permission"
    assert replies[9]["error"] == "permission"

    # Missing os.fchown / os.fchmod (e.g. Windows) returns unsupported.
    missing_replies = run_wsl_fs_ops(
        [
            {"op": "fchown", "fh": 1, "uid": 1000, "gid": 1000},
            {"op": "fchmod", "fh": 1, "mode": 0o644},
        ],
        fchown_impl=None,
        fchmod_impl=None,
    )
    assert missing_replies == [
        {"error": "unsupported", "message": "fchown is not supported"},
        {"error": "unsupported", "message": "fchmod is not supported"},
    ]

    # _WSLRemoteFile.chown and _WSLRemoteFile.chmod send fchown/fchmod RPCs over the open handle.
    stdout = asyncio.StreamReader()
    stdout.feed_data(
        _pack_frame({"ok": True, "fh": 7})
        + _pack_frame({"ok": True})
        + _pack_frame({"ok": True})
        + _pack_frame({"ok": True})
    )
    written_frames = bytearray()
    stdin = SimpleNamespace(
        write=written_frames.extend,
        drain=AsyncMock(),
        can_write_eof=Mock(return_value=True),
        is_closing=Mock(return_value=False),
        write_eof=Mock(),
        close=Mock(),
    )
    fake_proc = SimpleNamespace(
        stdin=stdin,
        stdout=stdout,
        stderr=asyncio.StreamReader(),
        returncode=None,
        kill=Mock(),
        wait=AsyncMock(return_value=0),
    )
    client = WSLFileClient(cast(asyncio.subprocess.Process, fake_proc))
    async with client.open("/home/app/f", "xb") as fh:
        await fh.chown(1001, 2002)
        await fh.chmod(0o4755)
    req_stream = io.BytesIO(bytes(written_frames))
    sent = []
    while (frame := wsl_fs._read_frame(req_stream)) is not None:
        sent.append(frame[0])
    assert sent == [
        {"op": "open", "path": "/home/app/f", "mode": "xb"},
        {"op": "fchown", "fh": 7, "uid": 1001, "gid": 2002},
        {"op": "fchmod", "fh": 7, "mode": 0o4755},
        {"op": "close_fh", "fh": 7},
    ]


async def test_wsl_fs_mtime_readlink_and_rmdir(tmp_path, monkeypatch):
    import io

    target_file = tmp_path / "sample.txt"
    target_file.write_text("hello", encoding="utf-8")
    empty_dir = tmp_path / "empty_sub"
    empty_dir.mkdir()

    # _stat_info includes float mtime from real os.stat_result.
    info = wsl_fs._stat_info(target_file.stat())
    assert isinstance(info["mtime"], float)
    assert info["mtime"] > 0

    # Roundtrip stat, readlink (monkeypatched for Windows without symlink privilege), and rmdir over wsl_fs.main().
    monkeypatch.setattr(os, "readlink", lambda p: f"target-of:{p}")
    in_buf = io.BytesIO(
        _pack_frame({"op": "stat", "path": str(target_file)})
        + _pack_frame({"op": "readlink", "path": "/fake/link"})
        + _pack_frame({"op": "rmdir", "path": str(empty_dir)})
    )
    out_buf = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=in_buf))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=out_buf))
    wsl_fs.main()
    out_buf.seek(0)
    stat_reply = wsl_fs._read_frame(out_buf)
    readlink_reply = wsl_fs._read_frame(out_buf)
    rmdir_reply = wsl_fs._read_frame(out_buf)
    assert stat_reply is not None and stat_reply[0]["ok"] is True
    assert isinstance(stat_reply[0]["mtime"], float)
    assert readlink_reply is not None and readlink_reply[0] == {
        "ok": True,
        "target": "target-of:/fake/link",
    }
    assert rmdir_reply is not None and rmdir_reply[0] == {"ok": True}
    assert not empty_dir.exists()

    # WSLFileClient.stat / readlink / rmdir wire protocol roundtrip.
    stdout = asyncio.StreamReader()
    stdout.feed_data(
        _pack_frame(
            {
                "ok": True,
                "type": 1,
                "size": 5,
                "permissions": 0o644,
                "uid": 1000,
                "gid": 1000,
                "mtime": 1700000123.5,
            }
        )
        + _pack_frame({"ok": True, "target": "../real.txt"})
        + _pack_frame({"ok": True})
    )
    written_frames = bytearray()
    stdin = SimpleNamespace(
        write=written_frames.extend,
        drain=AsyncMock(),
        can_write_eof=Mock(return_value=True),
        is_closing=Mock(return_value=False),
        write_eof=Mock(),
        close=Mock(),
    )
    fake_proc = SimpleNamespace(
        stdin=stdin,
        stdout=stdout,
        stderr=asyncio.StreamReader(),
        returncode=None,
        kill=Mock(),
        wait=AsyncMock(return_value=0),
    )
    client = WSLFileClient(cast(asyncio.subprocess.Process, fake_proc))
    attrs = await client.stat("/home/app/sample.txt")
    assert attrs.mtime == 1700000123.5
    assert await client.readlink("/home/app/link") == "../real.txt"
    await client.rmdir("/home/app/empty")

    req_stream = io.BytesIO(bytes(written_frames))
    sent = []
    while (frame := wsl_fs._read_frame(req_stream)) is not None:
        sent.append(frame[0])
    assert sent == [
        {"op": "stat", "path": "/home/app/sample.txt"},
        {"op": "readlink", "path": "/home/app/link"},
        {"op": "rmdir", "path": "/home/app/empty"},
    ]
