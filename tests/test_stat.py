# pyright: standard
import asyncio
import os
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncssh
import pytest
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
)

from ghosthand import wsl_fs
from ghosthand.errors import GhosthandError
from ghosthand.project import SSHProject
from ghosthand.settings import Settings
from ghosthand.wsl_backend import WSLFileClient


async def test_stat_regular_file_fast_sha256_and_no_sha256(
    remote, mock_files, remote_root
):
    project, _, connection, sftp = remote
    payload = b"hello remote stat\n"
    expected_hash = sha256(payload).hexdigest()
    events, _ = mock_files(sftp, payload)
    sftp.lstat.return_value = asyncssh.SFTPAttrs(
        type=FILEXFER_TYPE_REGULAR,
        size=len(payload),
        permissions=0o100644,
        uid=1000,
        gid=2000,
        mtime=1700000100,
    )

    # Fast path: connection.run returns sha256sum output without opening SFTP file.
    connection.run = AsyncMock(
        return_value=SimpleNamespace(
            exit_status=0,
            stdout=f"\\{expected_hash}  {remote_root}/app.txt\n",
        )
    )
    res = await project.ssh_stat("app.txt")
    assert res["path"] == f"{remote_root}/app.txt"
    assert res["type"] == "file"
    assert res["size"] == len(payload)
    assert res["permissions"] == 0o644
    assert res["mode"] == "0644"
    assert res["uid"] == 1000
    assert res["gid"] == 2000
    assert res["mtime"] == 1700000100
    assert res["sha256"] == expected_hash
    assert "symlink_target" not in res
    connection.run.assert_awaited_once()
    events.open.assert_not_called()

    # Fallback path: when connection.run fails or returns invalid output, falls back to SFTP streaming.
    connection.run.reset_mock()
    connection.run.return_value = SimpleNamespace(exit_status=127, stdout="not-a-hash")
    res_fallback = await project.ssh_stat("app.txt")
    assert res_fallback["sha256"] == expected_hash
    events.open.assert_called_once_with(f"{remote_root}/app.txt", "rb")

    # include_sha256=False skips both remote command and SFTP open.
    connection.run.reset_mock()
    events.open.reset_mock()
    res_no_hash = await project.ssh_stat("app.txt", include_sha256=False)
    assert res_no_hash["sha256"] is None
    assert res_no_hash["size"] == len(payload)
    connection.run.assert_not_awaited()
    events.open.assert_not_called()


async def test_stat_directory_skips_sha256(remote, remote_root):
    project, _, connection, sftp = remote
    connection.run = AsyncMock()
    sftp.lstat.return_value = asyncssh.SFTPAttrs(
        type=FILEXFER_TYPE_DIRECTORY,
        size=4096,
        permissions=0o40755,
        uid=0,
        gid=0,
        mtime=1700000200,
    )
    res = await project.ssh_stat(".")
    assert res["path"] == remote_root
    assert res["type"] == "directory"
    assert res["mode"] == "0755"
    assert res["sha256"] is None
    connection.run.assert_not_awaited()
    sftp.open.assert_not_called()


async def test_stat_symlinks_in_root_dangling_and_escape_blocked(
    remote, remote_root
):
    project, _, connection, sftp = remote
    connection.run = AsyncMock()
    sftp.readlink = AsyncMock()

    # 1. Valid in-root symlink reports type="symlink", symlink_target, target_type, sha256=None.
    sftp.realpath.side_effect = {
        remote_root: remote_root,
        f"{remote_root}/link": f"{remote_root}/real.txt",
    }.__getitem__
    sftp.lstat.return_value = asyncssh.SFTPAttrs(
        type=FILEXFER_TYPE_SYMLINK,
        size=8,
        permissions=0o120777,
        uid=1000,
        gid=1000,
        mtime=1700000300,
    )
    sftp.stat.return_value = asyncssh.SFTPAttrs(
        type=FILEXFER_TYPE_REGULAR, size=999
    )
    sftp.readlink.return_value = "real.txt"

    res = await project.ssh_stat("link")
    assert res["path"] == f"{remote_root}/link"
    assert res["type"] == "symlink"
    assert res["symlink_target"] == "real.txt"
    assert res["target_type"] == "file"
    assert res["sha256"] is None
    connection.run.assert_not_awaited()
    sftp.open.assert_not_called()

    # 2. Dangling in-root symlink returns target_type=None and sha256=None.
    async def dangling_realpath(path: str) -> str:
        if path == remote_root:
            return remote_root
        raise asyncssh.SFTPNoSuchFile(path)

    sftp.realpath.side_effect = dangling_realpath
    sftp.readlink.return_value = "missing.txt"
    dangling = await project.ssh_stat("dangling")
    assert dangling["type"] == "symlink"
    assert dangling["symlink_target"] == "missing.txt"
    assert dangling["target_type"] is None
    assert dangling["sha256"] is None

    # 3. Dangling symlink pointing outside root is blocked with PATH_OUTSIDE_ROOT.
    sftp.readlink.return_value = "/etc/shadow"
    with pytest.raises(GhosthandError) as dangling_esc:
        await project.ssh_stat("dangling_escape")
    assert dangling_esc.value.error_code == "PATH_OUTSIDE_ROOT"

    # 4. Symlink resolving outside root is strictly blocked under relative path and restrict_to_root=True.
    project.settings = replace(project.settings, restrict_to_root=True)
    sftp.realpath.side_effect = {
        remote_root: remote_root,
        f"{remote_root}/escape": "/etc/passwd",
    }.__getitem__
    sftp.stat.reset_mock()
    sftp.readlink.reset_mock()
    with pytest.raises(GhosthandError) as esc:
        await project.ssh_stat("escape")
    assert esc.value.error_code == "PATH_OUTSIDE_ROOT"
    sftp.stat.assert_not_awaited()
    sftp.readlink.assert_not_awaited()
    sftp.open.assert_not_called()
    connection.run.assert_not_awaited()

    # Absolute path outside root is blocked pre-flight when restrict_to_root=True.
    with pytest.raises(GhosthandError) as abs_blocked:
        await project.ssh_stat("/etc/passwd")
    assert abs_blocked.value.error_code == "PATH_OUTSIDE_ROOT"


async def test_stat_readonly_roots_and_unrestricted_absolute(
    remote, mock_files, remote_root
):
    project, _, _, sftp = remote
    project.settings = replace(
        project.settings, readonly_roots=(PurePosixPath("/var/log"),)
    )
    realpaths = {
        remote_root: remote_root,
        "/var": "/var",
        "/var/log": "/mnt/logs",
        "/mnt/logs": "/mnt/logs",
        "/mnt/logs/app.log": "/mnt/logs/app.log",
        "/etc": "/etc",
        "/etc/passwd": "/etc/passwd",
    }
    sftp.realpath.side_effect = realpaths.__getitem__
    body = b"log line\n"
    mock_files(sftp, body)

    # Allowlisted root itself (even when symlinked to /mnt/logs).
    sftp.lstat.return_value = asyncssh.SFTPAttrs(
        type=FILEXFER_TYPE_DIRECTORY, permissions=0o755
    )
    root_res = await project.ssh_stat("/var/log")
    assert root_res["path"] == "/mnt/logs"
    assert root_res["type"] == "directory"

    # File inside allowlisted root succeeds.
    sftp.lstat.return_value = asyncssh.SFTPAttrs(
        type=FILEXFER_TYPE_REGULAR, size=len(body), permissions=0o640
    )
    file_res = await project.ssh_stat("/var/log/app.log")
    assert file_res["path"] == "/mnt/logs/app.log"
    assert file_res["sha256"] == sha256(body).hexdigest()

    # Path outside allowlisted roots is rejected.
    with pytest.raises(GhosthandError) as denied:
        await project.ssh_stat("/etc/passwd")
    assert denied.value.error_code == "PATH_OUTSIDE_ROOT"


async def test_stat_wsl_fs_roundtrip(tmp_path, monkeypatch):
    remote_dir = tmp_path / "wsl_root"
    remote_dir.mkdir()
    sample = remote_dir / "data.bin"
    payload = b"\x00hello-wsl-stat\xff"
    sample.write_bytes(payload)

    script = Path(wsl_fs.__file__).resolve()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(script),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    raw_client = WSLFileClient(proc)
    await raw_client.hello(str(remote_dir))

    from test_transfer import _PosixMountedFileClient

    mounted = _PosixMountedFileClient(raw_client, remote_dir)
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
    monkeypatch.setattr(
        "ghosthand.project.os", SimpleNamespace(name="nt", environ=os.environ)
    )
    monkeypatch.setattr(
        "ghosthand.project.open_wsl_session",
        AsyncMock(return_value=(conn, mounted, PurePosixPath("/root"))),
    )
    project = SSHProject(Settings("", "", PurePosixPath("/root"), "", wsl_distro="*"))
    try:
        res = await project.ssh_stat("data.bin")
        assert res["path"] == "/root/data.bin"
        assert res["type"] == "file"
        assert res["size"] == len(payload)
        assert isinstance(res["mtime"], float)
        assert res["sha256"] == sha256(payload).hexdigest()
    finally:
        await project.close()
