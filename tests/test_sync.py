# pyright: standard
import asyncio
import json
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
    FILEXFER_TYPE_SYMLINK,
)
from test_transfer import _PosixMountedFileClient

from ghosthand import events, wsl_fs
from ghosthand.errors import GhosthandError
from ghosthand.project import SSHProject
from ghosthand.remote_sync import _matches_exclude
from ghosthand.settings import Settings
from ghosthand.wsl_backend import WSLFileClient


class _SyncMountedClient(_PosixMountedFileClient):
    """Extends _PosixMountedFileClient with readlink and rmdir for full WSL sync roundtrips."""

    async def readlink(self, path: str) -> str:
        return await self._client.readlink(self._to_local(path))

    async def rmdir(self, path: str) -> None:
        await self._client.rmdir(self._to_local(path))


def test_exclude_glob_matching():
    patterns = ["*.map", "node_modules", "dist/*.tmp", "**/*.pyc", "logs/"]
    assert _matches_exclude("app.js.map", False, patterns) is True
    assert _matches_exclude("assets/app.js.map", False, patterns) is True
    assert _matches_exclude("assets/app.js", False, patterns) is False
    assert _matches_exclude("node_modules", True, patterns) is True
    assert _matches_exclude("node_modules/pkg/index.js", False, patterns) is True
    assert _matches_exclude("sub/node_modules/a.js", False, patterns) is True
    assert _matches_exclude("dist/a.tmp", False, patterns) is True
    assert _matches_exclude("dist/sub/a.tmp", False, patterns) is False
    assert _matches_exclude("mod.pyc", False, patterns) is True
    assert _matches_exclude("a/b/mod.pyc", False, patterns) is True
    assert _matches_exclude("logs", True, patterns) is True
    assert _matches_exclude("logs/app.log", False, patterns) is True
    assert _matches_exclude("logs", False, patterns) is False
    assert _matches_exclude("node_modules/a/b.js", False, ["node_modules/**"]) is True


async def test_sync_validation_guards_before_connect(remote, tmp_path):
    project, connect, _, _ = remote
    src = tmp_path / "src"
    src.mkdir()
    a_file = tmp_path / "not_a_dir.txt"
    a_file.write_text("hi", encoding="utf-8")

    # Invalid local_dir
    for bad_local in ("", "relative/dir", str(tmp_path / "missing"), str(a_file)):
        with pytest.raises(GhosthandError) as err:
            await project.sync_directory(bad_local, "dist")
        assert err.value.error_code in ("INVALID_ARGUMENT", "PATH_NOT_FOUND")

    # Invalid chown formats
    for bad_chown in ("", "-root", "root:grp:extra", "bad user", "user;rm -rf /", ":"):
        with pytest.raises(GhosthandError) as err:
            await project.sync_directory(str(src), "dist", chown=bad_chown)
        assert err.value.error_code == "INVALID_ARGUMENT"

    # Invalid mode
    for bad_mode in (-1, 0o10000, True):
        with pytest.raises(GhosthandError) as err:
            await project.sync_directory(str(src), "dist", mode=bad_mode)  # type: ignore[arg-type]
        assert err.value.error_code == "INVALID_ARGUMENT"

    # Readonly root is rejected pre-flight for sync
    project.settings = replace(
        project.settings, readonly_roots=(PurePosixPath("/var/log"),)
    )
    with pytest.raises(GhosthandError) as ro_err:
        await project.sync_directory(str(src), "/var/log/dist")
    assert ro_err.value.error_code == "PATH_OUTSIDE_ROOT"

    # restrict_to_root=True blocks absolute paths pre-flight
    project.settings = replace(project.settings, restrict_to_root=True)
    with pytest.raises(GhosthandError) as strict_err:
        await project.sync_directory(str(src), "/srv/other")
    assert strict_err.value.error_code == "PATH_OUTSIDE_ROOT"

    connect.assert_not_awaited()


async def test_sync_incremental_delete_dry_run_exclude_and_wsl_roundtrip(
    tmp_path, monkeypatch
):
    remote_root = tmp_path / "remote_root"
    local_dir = tmp_path / "local_dist"
    remote_root.mkdir()
    local_dir.mkdir()

    # Populate local_dist
    (local_dir / "index.html").write_bytes(b"<h1>v1</h1>")
    (local_dir / "assets").mkdir()
    (local_dir / "assets" / "app.js").write_bytes(b"console.log(1)\n")
    (local_dir / "assets" / "app.js.map").write_bytes(b"sourcemap")
    (local_dir / "node_modules").mkdir()
    (local_dir / "node_modules" / "dep.js").write_bytes(b"dep")

    # Pre-seed remote with an excluded persistent file that --delete must preserve, plus an obsolete dir/file.
    remote_dist = remote_root / "dist"
    remote_dist.mkdir()
    (remote_dist / "index.html").write_bytes(b"<h1>v1</h1>")
    (remote_dist / "assets").mkdir()
    (remote_dist / "assets" / "app.js").write_bytes(b"old js")
    (remote_dist / "keep.map").write_bytes(b"remote-excluded-keep")
    (remote_dist / "obsolete" / "nested").mkdir(parents=True)
    (remote_dist / "obsolete" / "nested" / "old.txt").write_bytes(b"bye")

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
    await raw_client.hello(str(remote_root))
    mounted = _SyncMountedClient(raw_client, remote_root)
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
        # 1. Dry-run plans changes accurately without mutating remote files.
        plan = await project.sync_directory(
            str(local_dir),
            "dist",
            delete=True,
            dry_run=True,
            excludes=["*.map", "node_modules"],
        )
        assert plan["dry_run"] is True
        assert plan["created"] == []
        assert plan["updated"] == ["assets/app.js"]
        assert plan["deleted"] == ["obsolete/nested/old.txt"]
        assert plan["unchanged_count"] == 1
        assert plan["bytes_transferred"] == 0
        assert plan["files_transferred"] == 0
        assert (remote_dist / "assets" / "app.js").read_text(encoding="utf-8") == "old js"
        assert (remote_dist / "obsolete" / "nested" / "old.txt").exists()

        # 2. Real sync applies updates, deletes extra files + prunes empty dirs, preserves excluded remote files.
        monkeypatch.setattr("ghosthand.remote_sync._PROGRESS_FILE_INTERVAL", 0.0)
        progress_events: list[dict[str, object]] = []
        with events.event_sink(progress_events.append):
            res = await project.sync_directory(
                str(local_dir),
                "dist",
                delete=True,
                excludes=["*.map", "node_modules"],
            )
        assert res["dry_run"] is False
        assert res["created"] == []
        assert res["updated"] == ["assets/app.js"]
        assert res["deleted"] == ["obsolete/nested/old.txt"]
        assert res["unchanged_count"] == 1
        assert res["files_transferred"] == 1
        assert res["bytes_transferred"] == len(b"console.log(1)\n")
        assert (remote_dist / "assets" / "app.js").read_text(encoding="utf-8") == "console.log(1)\n"
        assert not (remote_dist / "assets" / "app.js.map").exists()
        assert not (remote_dist / "node_modules").exists()
        assert (remote_dist / "keep.map").read_text(encoding="utf-8") == "remote-excluded-keep"
        assert not (remote_dist / "obsolete").exists()
        assert any(
            ev.get("event") == "transfer_progress"
            and ev.get("op") == "sync"
            and ev.get("files_done") == 1
            and ev.get("files_total") == 1
            for ev in progress_events
        )

        # 3. Second sync is a zero-transfer no-op.
        noop = await project.sync_directory(
            str(local_dir),
            "dist",
            delete=True,
            excludes=["*.map", "node_modules"],
        )
        assert noop["created"] == []
        assert noop["updated"] == []
        assert noop["deleted"] == []
        assert noop["unchanged_count"] == 2
        assert noop["bytes_transferred"] == 0
        assert noop["files_transferred"] == 0

        # 4. Syncing into a brand-new remote directory creates the target directory tree.
        fresh = await project.sync_directory(
            str(local_dir), "new_release/v2", excludes=["*.map", "node_modules"]
        )
        assert fresh["created"] == ["assets/app.js", "index.html"]
        assert (remote_root / "new_release" / "v2" / "index.html").read_text(
            encoding="utf-8"
        ) == "<h1>v1</h1>"
    finally:
        await project.close()


async def test_sync_fast_manifest_conflicts_chown_and_permissions(
    remote, mock_files, remote_root, tmp_path
):
    project, _, connection, sftp = remote
    local_dir = tmp_path / "app"
    local_dir.mkdir()
    (local_dir / "same.txt").write_bytes(b"same")
    (local_dir / "new.txt").write_bytes(b"brand-new")
    (local_dir / "sub").mkdir()
    (local_dir / "sub" / "file.txt").write_bytes(b"nested")

    # 1. Conflict: remote symlink where local has regular file -> INVALID_ARGUMENT without writing.
    manifest_symlink_conflict = {
        "files": {
            "new.txt": {"type": "symlink", "size": 5, "sha256": None},
        },
        "dirs": [],
    }
    sftp.lstat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
    connection.run = AsyncMock(
        return_value=SimpleNamespace(
            exit_status=0, stdout=json.dumps(manifest_symlink_conflict), stderr=""
        )
    )
    with pytest.raises(GhosthandError, match="symlink") as err:
        await project.sync_directory(str(local_dir), "target")
    assert err.value.error_code == "INVALID_ARGUMENT"
    sftp.open.assert_not_called()

    # 2. Conflict: remote file where local needs a directory -> INVALID_ARGUMENT.
    manifest_dir_conflict = {
        "files": {
            "sub": {"type": "file", "size": 10, "sha256": sha256(b"0123456789").hexdigest()},
        },
        "dirs": [],
    }
    connection.run.return_value = SimpleNamespace(
        exit_status=0, stdout=json.dumps(manifest_dir_conflict), stderr=""
    )
    with pytest.raises(GhosthandError, match="conflicts with local directory") as err:
        await project.sync_directory(str(local_dir), "target")
    assert err.value.error_code == "INVALID_ARGUMENT"

    # 3. Conflict: remote directory where local has a file -> INVALID_ARGUMENT.
    manifest_file_conflict = {
        "files": {},
        "dirs": ["new.txt"],
    }
    connection.run.return_value = SimpleNamespace(
        exit_status=0, stdout=json.dumps(manifest_file_conflict), stderr=""
    )
    with pytest.raises(GhosthandError, match="conflicts with local file") as err:
        await project.sync_directory(str(local_dir), "target")
    assert err.value.error_code == "INVALID_ARGUMENT"

    # 4. Target itself is a symlink -> INVALID_ARGUMENT.
    sftp.lstat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_SYMLINK)
    with pytest.raises(GhosthandError, match="symlink") as err:
        await project.sync_directory(str(local_dir), "target")
    assert err.value.error_code == "INVALID_ARGUMENT"

    # 5. Fast manifest + chown + default 0o644 permissions on newly created files.
    manifest_ok = {
        "files": {
            "same.txt": {
                "type": "file",
                "size": 4,
                "sha256": sha256(b"same").hexdigest(),
            }
        },
        "dirs": [],
    }
    run_calls: list[tuple[str, str | None]] = []

    async def fake_run(cmd: str, *, input: str | None = None, encoding: str = "utf-8"):
        _ = encoding
        run_calls.append((cmd, input))
        if len(run_calls) == 1:
            return SimpleNamespace(exit_status=0, stdout=json.dumps(manifest_ok), stderr="")
        return SimpleNamespace(exit_status=0, stdout="", stderr="")

    connection.run = AsyncMock(side_effect=fake_run)
    created_dirs: set[str] = {remote_root, f"{remote_root}/target"}

    async def fake_lstat(path: str) -> asyncssh.SFTPAttrs:
        if path in created_dirs:
            return asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
        raise asyncssh.SFTPNoSuchFile(path)

    async def fake_mkdir(path: str) -> None:
        created_dirs.add(path)

    mock_files(sftp)
    sftp.lstat.side_effect = fake_lstat
    sftp.mkdir.side_effect = fake_mkdir

    res = await project.sync_directory(
        str(local_dir), "target", chown="www-data:www-data"
    )
    assert res["created"] == ["new.txt", "sub/file.txt"]
    assert res["unchanged_count"] == 1
    assert sftp.chmod.await_count == 2
    assert all(call.args[1] == 0o644 for call in sftp.chmod.await_args_list)
    # Second connection.run call is chown receiving NUL-delimited touched paths on stdin.
    assert len(run_calls) == 2
    chown_cmd, chown_stdin = run_calls[1]
    assert "www-data:www-data" in chown_cmd
    assert chown_stdin is not None
    touched = [p for p in chown_stdin.split("\0") if p]
    assert touched == [
        f"{remote_root}/target",
        f"{remote_root}/target/sub",
        f"{remote_root}/target/new.txt",
        f"{remote_root}/target/sub/file.txt",
    ]

    # 6. chown permission denied maps to PERMISSION_DENIED.
    run_calls.clear()

    async def failing_chown(cmd: str, *, input: str | None = None, encoding: str = "utf-8"):
        _ = encoding, cmd, input
        if not run_calls:
            run_calls.append(("manifest", None))
            return SimpleNamespace(exit_status=0, stdout=json.dumps(manifest_ok), stderr="")
        return SimpleNamespace(
            exit_status=1, stdout="", stderr="chown: changing ownership: Operation not permitted"
        )

    connection.run = AsyncMock(side_effect=failing_chown)
    with pytest.raises(GhosthandError) as perm_err:
        await project.sync_directory(str(local_dir), "target", chown="root:root")
    assert perm_err.value.error_code == "PERMISSION_DENIED"


async def test_sync_skips_local_symlinks_and_counts_them(
    remote, mock_files, remote_root, tmp_path, monkeypatch
):
    project, _, _, sftp = remote
    local_dir = tmp_path / "with_link"
    local_dir.mkdir()
    real_file = local_dir / "real.txt"
    real_file.write_text("ok", encoding="utf-8")

    # Create a real symlink when OS allows, otherwise simulate DirEntry.is_symlink().
    link_file = local_dir / "sym.txt"
    try:
        link_file.symlink_to(real_file)
    except OSError:
        link_file.write_text("placeholder", encoding="utf-8")
        real_scandir = os.scandir

        class _FakeEntry:
            def __init__(self, inner):
                self._inner = inner
                self.name = inner.name
                self.path = inner.path

            def is_symlink(self) -> bool:
                return self.name == "sym.txt" or self._inner.is_symlink()

            def stat(self, *, follow_symlinks: bool = True):
                return self._inner.stat(follow_symlinks=follow_symlinks)

        class _FakeScandir:
            def __init__(self, path):
                self._it = real_scandir(path)

            def __enter__(self):
                return [_FakeEntry(e) for e in self._it]

            def __exit__(self, *args):
                self._it.close()

        monkeypatch.setattr(os, "scandir", _FakeScandir)

    sftp.lstat.side_effect = lambda p: (
        asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
        if p == remote_root
        else (_ for _ in ()).throw(asyncssh.SFTPNoSuchFile(p))
    )
    mock_files(sftp)
    res = await project.sync_directory(str(local_dir), "out", dry_run=True)
    assert res["created"] == ["real.txt"]
    assert res["skipped_symlinks"] == 1


async def test_sync_rejects_terminal_symlink_inside_writable_root_and_unsafe_manifest_paths(
    remote, tmp_path
):
    from ghosthand.remote_sync import _is_safe_rel_path

    assert _is_safe_rel_path("a/b.txt") is True
    assert _is_safe_rel_path("../escape.txt") is False
    assert _is_safe_rel_path("/abs/path") is False
    assert _is_safe_rel_path("a\\b") is False
    assert _is_safe_rel_path(".") is False
    assert _is_safe_rel_path("a//b") is False

    project, _, _, sftp = remote
    local_dir = tmp_path / "src"
    local_dir.mkdir()
    (local_dir / "a.txt").write_text("hi", encoding="utf-8")

    project.settings = replace(
        project.settings, writable_roots=(PurePosixPath("/srv/web"),)
    )
    sftp.realpath.side_effect = lambda p: (
        "/srv/web" if p in ("/srv/web", "/srv/web/alias") else p
    )
    sftp.lstat.side_effect = lambda p: (
        asyncssh.SFTPAttrs(type=FILEXFER_TYPE_SYMLINK)
        if p == "/srv/web/alias"
        else asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
    )
    sftp.stat.side_effect = lambda _p: asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)

    with pytest.raises(GhosthandError) as exc_info:
        await project.sync_directory(str(local_dir), "/srv/web/alias", delete=True)
    assert exc_info.value.error_code == "INVALID_ARGUMENT"
    assert "symlink" in str(exc_info.value).lower()


def test_cancel_group_script_is_single_line_csh_safe():
    from ghosthand.remote_exec import _CANCEL_GROUP

    assert "\n" not in _CANCEL_GROUP
    assert "!" not in _CANCEL_GROUP
