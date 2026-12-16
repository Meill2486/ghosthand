# pyright: standard
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import PurePosixPath
from unittest.mock import Mock

import anyio
import asyncssh
import pytest
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
)

from ghosthand.errors import GhosthandError
from ghosthand.settings import OUTPUT_LIMIT


@pytest.mark.parametrize(
    "path",
    ["../private", "inside/../../private", "/etc/passwd", "sub\\file", "\0"],
)
async def test_all_tools_reject_unsafe_relative_paths(remote, path):
    project, connect, _, _ = remote
    for call in (
        project.ssh_exec("true", cwd=path),
        project.ssh_search("needle", sub_path=path),
        project.ssh_ls(path),
        project.ssh_read_file(path),
        project.ssh_write_file(path, "text"),
    ):
        with pytest.raises(ValueError, match="relative POSIX path"):
            await call
    connect.assert_not_called()


async def test_canonical_root_blocks_symlink_and_prefix_escape(remote, remote_root):
    project, _, connection, sftp = remote
    resolved = {
        remote_root: "/canonical/project",
        "/canonical/project/jump": "/canonical/project-other",
        "/canonical/project/ok": "/canonical/project/sub",
    }
    sftp.realpath.side_effect = resolved.__getitem__
    await project.ssh_exec("true", cwd="ok")
    assert connection.create_process.call_args.args[0].startswith(
        "cd -P /canonical/project/sub || exit;"
    )
    for call in (
        project.ssh_exec("true", cwd="jump"),
        project.ssh_search("needle", "jump"),
        project.ssh_ls("jump"),
        project.ssh_read_file("jump"),
        project.ssh_write_file("jump/file", "text"),
    ):
        with pytest.raises(GhosthandError, match="outside") as error:
            await call
        assert error.value.error_code == "PATH_OUTSIDE_ROOT"
        assert error.value.details["target"] == "developer@example.com:22"
    sftp.open.assert_not_called()
    sftp.scandir.assert_not_called()


async def test_ls_returns_project_relative_entries_and_caps_results(
    remote, remote_root
):
    project, _, connection, sftp = remote
    finished = Mock()

    async def listing(_path):
        try:
            for name, kind, size in (
                (b".", FILEXFER_TYPE_DIRECTORY, None),
                (b"..", FILEXFER_TYPE_DIRECTORY, None),
                (b"../invalid", FILEXFER_TYPE_REGULAR, 0),
                (b".hidden", FILEXFER_TYPE_REGULAR, 5),
                (b"legacy-\xff.txt", FILEXFER_TYPE_REGULAR, 1),
                (b"invalid\\name", FILEXFER_TYPE_REGULAR, 2),
                (b"link", FILEXFER_TYPE_SYMLINK, 3),
                ("子目录".encode(), FILEXFER_TYPE_DIRECTORY, None),
            ):
                yield asyncssh.SFTPName(
                    name, attrs=asyncssh.SFTPAttrs(type=kind, size=size)
                )
        finally:
            finished()

    sftp.scandir.side_effect = listing
    result = await project.ssh_ls("sub", max_entries=2)
    assert result["path"] == f"{remote_root}/sub"
    assert result["entries"] == [
        {"path": "sub/子目录", "type": "directory", "size": None},
        {"path": "sub/.hidden", "type": "file", "size": 5},
    ]
    assert result["truncated"]
    assert result["skipped_entries"] == 3
    finished.assert_called_once()
    result = await project.ssh_ls("sub", max_entries=3)
    assert result["entries"] == [
        {"path": "sub/子目录", "type": "directory", "size": None},
        {"path": "sub/.hidden", "type": "file", "size": 5},
        {"path": "sub/link", "type": "symlink", "size": 3},
    ]
    assert not result["truncated"]
    assert result["skipped_entries"] == 3
    sftp.scandir.assert_called_with(f"{remote_root}/sub".encode())
    connection.create_process.assert_not_called()


async def test_read_returns_slice_and_hash_of_original_bytes(
    remote, mock_files, remote_root
):
    project, _, _, sftp = remote
    original = "one\r\n中文two\nthree".encode()
    events, _ = mock_files(sftp, original)
    result = await project.ssh_read_file("file", 2, 2)
    assert {k: result[k] for k in ("content", "total_lines", "sha256")} == {
        "content": "中文two\n",
        "total_lines": 3,
        "sha256": sha256(original).hexdigest(),
    }
    events.open.assert_called_once_with(f"{remote_root}/file", "rb")


@pytest.mark.parametrize("start,end", [(1, 9), (2, 2), (3, 4), (4, 4)])
async def test_read_across_utf8_and_newline_boundaries(
    remote, monkeypatch, start, end, mock_files
):
    project, _, _, sftp = remote
    monkeypatch.setattr("ghosthand.remote_files._SFTP_READ_SIZE", 1)
    original = "🙂\r\n二\r\r末\u2028€".encode()
    mock_files(sftp, original)
    result = await project.ssh_read_file("file", start, end)
    lines = ["🙂\r\n", "二\r", "\r", "末\u2028€"]
    assert result["content"] == "".join(lines[start - 1 : end])
    assert result["content_truncated"] is False
    assert result["total_lines"] == len(lines)
    assert result["sha256"] == sha256(original).hexdigest()


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"hello\x00world", "BINARY_FILE"),
        (b"\xff\xfe\x00binary", "BINARY_FILE"),
        (b"one\r\n\xfftwo\n", "NON_UTF8_FILE"),
        (b"valid\n\xe2\x82", "NON_UTF8_FILE"),
    ],
)
async def test_read_rejects_binary_and_non_utf8_files(
    remote, monkeypatch, mock_files, data, code
):
    project, _, _, sftp = remote
    monkeypatch.setattr("ghosthand.remote_files._SFTP_READ_SIZE", 4)
    mock_files(sftp, data)
    with pytest.raises(GhosthandError) as error:
        await project.ssh_read_file("file", 1, 10)
    assert error.value.error_code == code


@pytest.mark.parametrize(
    "line_length", [OUTPUT_LIMIT - 2, OUTPUT_LIMIT - 1, 5 * OUTPUT_LIMIT]
)
async def test_read_long_line_counts_full_file_and_caps_decoded_characters(
    remote, line_length, mock_files
):
    project, _, _, sftp = remote
    line = "界" * line_length + "\r\n"
    original = ("skip\r\n" + line + "last\r").encode()
    mock_files(sftp, original)
    result = await project.ssh_read_file("file", 2, 2)
    assert result["content"] == line[:OUTPUT_LIMIT]
    assert result["content_truncated"] is (len(line) > OUTPUT_LIMIT)
    assert result["total_lines"] == 3
    assert result["sha256"] == sha256(original).hexdigest()


@pytest.mark.parametrize("patch", [False, True])
async def test_existing_write_is_atomic_and_preserves_permissions(
    remote, mock_files, remote_root, patch
):
    project, _, _, sftp = remote
    events, writer = mock_files(sftp, b"old")
    new = "新内容"
    expected = sha256(b"old").hexdigest()
    if patch:
        result = await project.ssh_patch_file(
            "file", [{"old_text": "old", "new_text": new}], expected
        )
    else:
        result = await project.ssh_write_file("file", new, expected)
    temporary = sftp.posix_rename.call_args.args[0]
    assert PurePosixPath(temporary).parent == PurePosixPath(remote_root)
    assert [call[0] for call in events.mock_calls] == [
        "open",
        "close",
        "open",
        "close",
        "chmod",
        "posix_rename",
    ]
    assert events.open.call_args.kwargs["attrs"].permissions == 0o600
    assert events.open.call_args.args == (temporary, "xb")
    sftp.chmod.assert_awaited_once_with(temporary, 0o640)
    sftp.posix_rename.assert_awaited_once_with(temporary, f"{remote_root}/file")
    writer.write.assert_awaited_once_with(new.encode())
    assert {k: result[k] for k in ("bytes_written", "sha256", "atomic_method")} == {
        "bytes_written": len(new.encode()),
        "sha256": sha256(new.encode()).hexdigest(),
        "atomic_method": "posix_rename",
    }
    sftp.remove.assert_not_called()


@pytest.mark.parametrize("patch", [False, True])
async def test_write_conflict_never_opens_a_temporary_file(
    remote, mock_files, remote_root, patch
):
    project, _, _, sftp = remote
    newer = b"newer" * 50_000
    events, writer = mock_files(sftp, newer)
    with pytest.raises(GhosthandError, match="SHA-256 conflict") as error:
        expected = sha256(b"old").hexdigest()
        if patch:
            await project.ssh_patch_file(
                "file", [{"old_text": "old", "new_text": "mine"}], expected
            )
        else:
            await project.ssh_write_file("file", "mine", expected)
    assert error.value.error_code == "SHA256_CONFLICT"
    assert error.value.details["current_sha256"] == sha256(newer).hexdigest()
    assert error.value.details["path"] == f"{remote_root}/file"
    events.open.assert_called_once_with(f"{remote_root}/file", "rb")
    writer.write.assert_not_called()
    sftp.posix_rename.assert_not_called()


async def test_write_conflict_check_is_serialized(remote, mock_files, binary_reader):
    project, _, _, sftp = remote
    _, writer = mock_files(sftp, b"initial")
    data = b"initial"

    async def replace(_source, _destination):
        nonlocal data
        data = writer.write.call_args.args[0]

    original_open = sftp.open.side_effect

    @asynccontextmanager
    async def open_file(path, mode, **kwargs):
        if mode == "rb":
            yield binary_reader(data)
        else:
            async with original_open(path, mode, **kwargs) as file:
                yield file

    sftp.open.side_effect = open_file
    sftp.posix_rename.side_effect = replace
    expected = sha256(data).hexdigest()
    first, second = await asyncio.gather(
        project.ssh_write_file("file", "first", expected),
        project.ssh_write_file("file", "second", expected),
        return_exceptions=True,
    )
    assert first["sha256"] == sha256(b"first").hexdigest()
    assert isinstance(second, ValueError)
    assert "SHA-256 conflict" in str(second)
    sftp.posix_rename.assert_awaited_once()


@pytest.mark.parametrize("realpath_accepts_missing", [False, True])
async def test_new_file_creates_missing_parent_dirs_and_uses_rename(
    remote, realpath_accepts_missing, mock_files, remote_root
):
    project, _, _, sftp = remote
    mock_files(sftp)
    missing_parent = f"{remote_root}/sub"

    async def realpath(path):
        if (
            not realpath_accepts_missing
            and path == missing_parent
            and sftp.mkdir.await_count == 0
        ):
            raise asyncssh.SFTPNoSuchFile("missing")
        return path

    async def lstat(path):
        if path == missing_parent and sftp.mkdir.await_count == 0:
            raise asyncssh.SFTPNoSuchFile("missing")
        if path == missing_parent:
            return asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
        raise asyncssh.SFTPNoSuchFile("missing")

    sftp.realpath.side_effect = realpath
    sftp.stat.side_effect = lstat
    sftp.lstat.side_effect = lstat

    result = await project.ssh_write_file("sub/file.txt", "new")
    sftp.mkdir.assert_awaited_once_with(missing_parent)
    temporary = sftp.rename.call_args.args[0]
    sftp.rename.assert_awaited_once_with(temporary, f"{missing_parent}/file.txt")
    assert result["atomic_method"] == "rename"


@pytest.mark.parametrize("realpath_accepts_missing", [False, True])
async def test_expected_sha256_write_with_missing_parent_never_creates_dirs(
    remote, realpath_accepts_missing, remote_root
):
    project, _, _, sftp = remote

    async def realpath(path):
        if not realpath_accepts_missing and path != remote_root:
            raise asyncssh.SFTPNoSuchFile("missing")
        return path

    sftp.realpath.side_effect = realpath
    sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")

    with pytest.raises(GhosthandError, match="SHA-256 conflict") as error:
        await project.ssh_write_file(
            "missing_dir/sub/file.txt", "hello", expected_sha256="a" * 64
        )
    assert error.value.error_code == "SHA256_CONFLICT"
    assert error.value.details["current_sha256"] is None
    assert error.value.details["path"] == f"{remote_root}/missing_dir/sub/file.txt"
    sftp.mkdir.assert_not_called()
    sftp.open.assert_not_called()


@pytest.mark.parametrize("patch", [False, True])
@pytest.mark.parametrize("phase", ["stage", "rename"])
async def test_cancelled_update_shields_temp_cleanup_and_propagates_cancellation(
    remote, mock_files, patch, phase
):
    project, _, _, sftp = remote
    events, writer = mock_files(sftp, b"old")
    blocked = asyncio.Event()
    removed: list[str] = []

    async def hang(*_args):
        blocked.set()
        await asyncio.Future()

    async def async_remove(path: str) -> None:
        await asyncio.sleep(0)
        removed.append(path)

    if phase == "stage":
        writer.write.side_effect = hang
    else:
        sftp.posix_rename.side_effect = hang
    sftp.remove.side_effect = async_remove

    scope = anyio.CancelScope()
    propagated = False

    async def run() -> None:
        nonlocal propagated
        with scope:
            try:
                expected = sha256(b"old").hexdigest()
                if patch:
                    await project.ssh_patch_file(
                        "file",
                        [{"old_text": "old", "new_text": "new"}],
                        expected,
                    )
                else:
                    await project.ssh_write_file("file", "new", expected)
            except asyncio.CancelledError:
                propagated = True
                raise

    task = asyncio.create_task(run())
    await blocked.wait()
    scope.cancel()
    await task

    temporary = events.open.call_args.args[0]
    assert PurePosixPath(temporary).name.startswith(".ssh-mcp-")
    assert propagated is True
    assert scope.cancelled_caught is True
    assert removed == [temporary]
    sftp.remove.assert_awaited_once_with(temporary)


async def test_short_write_cleans_temp_without_replacing_destination(
    remote, mock_files
):
    project, _, _, sftp = remote
    events, writer = mock_files(sftp)
    writer.write.side_effect = None
    writer.write.return_value = 1
    with pytest.raises(GhosthandError, match="Incomplete SFTP write") as error:
        await project.ssh_write_file("file", "new")
    assert error.value.error_code == "IO_ERROR"
    sftp.remove.assert_awaited_once_with(events.open.call_args.args[0])
    sftp.posix_rename.assert_not_called()
    sftp.rename.assert_not_called()


async def test_no_posix_rename_reports_unsupported_and_cleans_temp(remote, mock_files):
    project, _, _, sftp = remote
    mock_files(sftp)
    sftp.posix_rename.side_effect = asyncssh.SFTPOpUnsupported("unsupported")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("file", "new")
    assert error.value.error_code == "ATOMIC_UNSUPPORTED"
    sftp.rename.assert_not_called()
    sftp.remove.assert_awaited_once_with(sftp.posix_rename.call_args.args[0])


async def test_write_rejects_destination_symlink(remote):
    project, _, _, sftp = remote
    sftp.lstat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_SYMLINK)
    with pytest.raises(ValueError, match="regular file"):
        await project.ssh_write_file("link", "text")
    with pytest.raises(ValueError, match="regular file"):
        await project.ssh_patch_file(
            "link", [{"old_text": "a", "new_text": ""}], "0" * 64
        )
    sftp.open.assert_not_called()


@pytest.mark.parametrize(
    ("original", "old", "code", "match_count"),
    [
        (b"start zzz", "zz", "PATCH_MATCH_FAILED", 2),
        (b"start", "secret_missing_needle", "PATCH_MATCH_FAILED", 0),
        (b"start\x00bin", "secret_bin_needle", "BINARY_FILE", None),
        (b"start\xff", "secret_utf8_needle", "NON_UTF8_FILE", None),
        (None, "secret_sha_needle", "SHA256_CONFLICT", None),
    ],
)
async def test_failed_patch_never_publishes(
    remote, mock_files, original, old, code, match_count
):
    project, _, _, sftp = remote
    if original is None:
        sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    _, writer = mock_files(sftp, original or b"")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_patch_file(
            "file",
            [
                {"old_text": "start", "new_text": "private replacement"},
                {"old_text": old, "new_text": ""},
            ],
            sha256(original or b"").hexdigest(),
        )
    assert error.value.error_code == code
    payload = error.value.payload()
    assert "private replacement" not in str(payload)
    assert old not in str(payload)
    if match_count is not None:
        assert error.value.details["edit_index"] == 2
        assert error.value.details["match_count"] == match_count
        assert f"Edit 2 matched {match_count} times (expected 1)" in str(error.value)
    writer.write.assert_not_called()
    sftp.mkdir.assert_not_called()
    sftp.posix_rename.assert_not_called()


async def test_create_only_conflicts_with_hash_and_an_existing_destination(remote):
    project, connect, _, sftp = remote
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file(
            "file", "new", sha256(b"old").hexdigest(), create_only=True
        )
    assert error.value.error_code == "INVALID_ARGUMENT"
    connect.assert_not_called()
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("file", "new", create_only=True)
    assert error.value.error_code == "TARGET_EXISTS"
    sftp.open.assert_not_called()


@pytest.mark.parametrize("hardlinks_supported", [False, True])
async def test_create_only_maps_sftp_v3_race_and_cleans_temp(
    remote, hardlinks_supported, mock_files
):
    project, _, _, sftp = remote
    events, _ = mock_files(sftp)
    sftp.lstat.side_effect = [
        asyncssh.SFTPNoSuchFile("missing"),
        sftp.lstat.return_value,
    ]
    if hardlinks_supported:
        sftp.link.side_effect = asyncssh.SFTPFailure("generic failure")
    else:
        sftp.link.side_effect = asyncssh.SFTPOpUnsupported("no hardlink")
        sftp.rename.side_effect = asyncssh.SFTPFailure("generic failure")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("file", "new", create_only=True)
    assert error.value.error_code == "TARGET_EXISTS"
    sftp.remove.assert_awaited_once_with(events.open.call_args.args[0])


async def test_create_only_falls_back_to_rename_when_hardlink_unsupported(
    remote, mock_files
):
    project, _, _, sftp = remote
    mock_files(sftp)
    sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    sftp.link.side_effect = asyncssh.SFTPOpUnsupported("no hardlink")
    result = await project.ssh_write_file("file", "new", create_only=True)
    assert result["atomic_method"] == "rename"
    sftp.rename.assert_awaited_once()
    sftp.remove.assert_not_called()


async def test_missing_path_and_missing_sha256_are_distinct(remote, remote_root):
    project, _, _, sftp = remote
    sftp.stat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    sftp.lstat.side_effect = asyncssh.SFTPNoSuchFile("missing")
    with pytest.raises(GhosthandError) as error:
        await project.ssh_read_file("missing.txt")
    assert error.value.error_code == "PATH_NOT_FOUND"
    assert error.value.details["path"] == f"{remote_root}/missing.txt"
    with pytest.raises(GhosthandError) as error:
        await project.ssh_write_file("missing.txt", "", sha256(b"").hexdigest())
    assert error.value.error_code == "SHA256_CONFLICT"
    assert error.value.details["current_sha256"] is None


@pytest.mark.parametrize(
    "exc",
    [asyncssh.SFTPNotADirectory("not a dir"), asyncssh.SFTPFailure("generic failure")],
)
async def test_ls_on_regular_file_reports_not_a_directory(remote, exc):
    project, _, _, sftp = remote

    async def failing_scandir(_path):
        raise exc
        yield  # pragma: no cover

    sftp.scandir.side_effect = failing_scandir
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR)
    with pytest.raises(GhosthandError) as error:
        await project.ssh_ls("file.txt")
    assert error.value.error_code == "NOT_A_DIRECTORY"


async def test_ls_deterministic_sort_and_scan_cap(remote, monkeypatch):
    project, _, _, sftp = remote
    monkeypatch.setattr("ghosthand.remote_files._LS_SCAN_MIN", 4)
    seen = 0

    async def huge_listing(_path):
        nonlocal seen
        for name, kind in (
            (b"b.txt", FILEXFER_TYPE_REGULAR),
            (b"A.txt", FILEXFER_TYPE_REGULAR),
            (b"a.txt", FILEXFER_TYPE_REGULAR),
            (b"zdir", FILEXFER_TYPE_DIRECTORY),
            (b"000_beyond_cap", FILEXFER_TYPE_REGULAR),
            (b"001_never_seen", FILEXFER_TYPE_REGULAR),
        ):
            seen += 1
            yield asyncssh.SFTPName(name, attrs=asyncssh.SFTPAttrs(type=kind, size=1))

    sftp.scandir.side_effect = huge_listing
    result = await project.ssh_ls(".", max_entries=4)
    assert [e["path"] for e in result["entries"]] == ["zdir", "A.txt", "a.txt", "b.txt"]
    assert result["truncated"] is True
    assert seen == 5  # Stopped right after hitting scan_cap + 1.


async def test_read_default_end_line_eol_and_shown_end_line(remote, mock_files):
    project, _, _, sftp = remote
    body = "".join(f"line {i}\r\n" for i in range(1, 451)).encode()
    mock_files(sftp, body)

    # Default end_line follows start_line (+199) instead of failing when start_line > 200.
    page = await project.ssh_read_file("big.txt", start_line=201)
    assert page["start_line"] == 201
    assert page["end_line"] == 400
    assert page["total_lines"] == 450
    assert page["eol"] == "crlf"
    assert page["content"].startswith("line 201\r\n")
    assert page["content"].endswith("line 400\r\n")

    # Out-of-range start_line returns end_line=None.
    empty_slice = await project.ssh_read_file("big.txt", start_line=500)
    assert empty_slice["content"] == ""
    assert empty_slice["start_line"] == 500
    assert empty_slice["end_line"] is None

    # EOL detection variants: lf, none, mixed.
    for data, expected_eol in (
        (b"a\nb\n", "lf"),
        (b"single line", "none"),
        (b"a\r\nb\n", "mixed"),
    ):
        mock_files(sftp, data)
        res = await project.ssh_read_file("file.txt")
        assert res["eol"] == expected_eol

    # Truncated read reports the exact last line that contributed characters.
    from dataclasses import replace

    project.settings = replace(project.settings, output_limit=12)
    mock_files(sftp, b"12345\n67890\nabcde\n")
    trunc = await project.ssh_read_file("file.txt", 1, 10)
    assert trunc["content"] == "12345\n67890\n"
    assert trunc["content_truncated"] is True
    assert trunc["end_line"] == 2


async def test_read_directory_and_size_guards(remote, mock_files, monkeypatch):
    project, _, _, sftp = remote
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_DIRECTORY)
    with pytest.raises(GhosthandError) as dir_err:
        await project.ssh_read_file("subdir")
    assert dir_err.value.error_code == "IS_A_DIRECTORY"
    assert "use ls" in str(dir_err.value)

    monkeypatch.setattr("ghosthand.remote_files.MAX_FILE_BYTES", 10)
    mock_files(sftp, b"0123456789a")
    with pytest.raises(GhosthandError) as size_err:
        await project.ssh_read_file("huge.txt")
    assert size_err.value.error_code == "FILE_TOO_LARGE"
    sftp.open.assert_not_called()

    # Streaming fallback when stat omits size.
    sftp.stat.side_effect = None
    sftp.stat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR, size=None)
    with pytest.raises(GhosthandError) as stream_err:
        await project.ssh_read_file("huge.txt")
    assert stream_err.value.error_code == "FILE_TOO_LARGE"


async def test_patch_size_guard_and_crlf_mismatch_hint(remote, mock_files, monkeypatch):
    project, _, _, sftp = remote
    original = b"alpha\r\nbeta\r\n"
    _, writer = mock_files(sftp, original)
    with pytest.raises(GhosthandError) as err:
        await project.ssh_patch_file(
            "file.txt",
            [{"old_text": "alpha\nbeta\n", "new_text": "secret_new"}],
            sha256(original).hexdigest(),
        )
    assert err.value.error_code == "PATCH_MATCH_FAILED"
    assert err.value.details["eol_mismatch"] is True
    assert "line-ending mismatch" in str(err.value)
    assert "alpha" not in str(err.value.payload())
    assert "secret_new" not in str(err.value.payload())
    writer.write.assert_not_called()

    monkeypatch.setattr("ghosthand.remote_files.MAX_FILE_BYTES", 8)
    sftp.lstat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR, size=100)
    with pytest.raises(GhosthandError) as stat_size_err:
        await project.ssh_patch_file(
            "file.txt",
            [{"old_text": "alpha", "new_text": "x"}],
            sha256(original).hexdigest(),
        )
    assert stat_size_err.value.error_code == "FILE_TOO_LARGE"

    sftp.lstat.return_value = asyncssh.SFTPAttrs(type=FILEXFER_TYPE_REGULAR, size=None)
    with pytest.raises(GhosthandError) as read_size_err:
        await project.ssh_patch_file(
            "file.txt",
            [{"old_text": "alpha", "new_text": "x"}],
            sha256(original).hexdigest(),
        )
    assert read_size_err.value.error_code == "FILE_TOO_LARGE"


async def test_readonly_roots_ls_read_missing_root_and_symlink_escape(
    remote, mock_files, remote_root
):
    from dataclasses import replace

    from ghosthand.remote_files import resolve_read_path

    project, connect, _, sftp = remote
    project.settings = replace(
        project.settings,
        readonly_roots=(
            PurePosixPath("/opt/missing-logs"),
            PurePosixPath("/var/log"),
            PurePosixPath("/etc/nginx"),
        ),
    )

    realpaths = {
        remote_root: remote_root,
        f"{remote_root}/README.md": f"{remote_root}/README.md",
        "/var/log": "/mnt/logs",
        "/var/log/app": "/mnt/logs/app",
        "/mnt/logs/app": "/mnt/logs/app",
        "/mnt/logs/app/error.log": "/mnt/logs/app/error.log",
        "/var/log/escape.log": "/etc/shadow",
        "/mnt/logs-other/secret.log": "/mnt/logs-other/secret.log",
        "/etc/nginx": "/etc/nginx",
        "/etc/nginx/nginx.conf": "/etc/nginx/nginx.conf",
        "/etc/passwd": "/etc/passwd",
    }

    async def fake_realpath(path: str) -> str:
        if path == "/opt/missing-logs":
            raise asyncssh.SFTPNoSuchFile("missing optional root")
        if path in realpaths:
            return realpaths[path]
        raise asyncssh.SFTPNoSuchFile(path)

    sftp.realpath.side_effect = fake_realpath

    rel_resolved, is_ro = await resolve_read_path(
        sftp,
        PurePosixPath(remote_root),
        project.settings.readonly_roots,
        "README.md",
    )
    assert (rel_resolved, is_ro) == (PurePosixPath(f"{remote_root}/README.md"), False)

    ro_resolved, is_ro = await resolve_read_path(
        sftp,
        PurePosixPath(remote_root),
        project.settings.readonly_roots,
        "/var/log/app",
    )
    assert (ro_resolved, is_ro) == (PurePosixPath("/mnt/logs/app"), True)

    async def ro_listing(_path):
        for name, kind, size in (
            (b"error.log", FILEXFER_TYPE_REGULAR, 14),
            (b"archive", FILEXFER_TYPE_DIRECTORY, None),
        ):
            yield asyncssh.SFTPName(
                name, attrs=asyncssh.SFTPAttrs(type=kind, size=size)
            )

    sftp.scandir.side_effect = ro_listing
    ls_res = await project.ssh_ls("/var/log/app")
    assert ls_res["path"] == "/mnt/logs/app"
    assert ls_res["entries"] == [
        {"path": "/mnt/logs/app/archive", "type": "directory", "size": None},
        {"path": "/mnt/logs/app/error.log", "type": "file", "size": 14},
    ]

    log_bytes = b"2026-12-16 ERROR failed\n"
    events, _ = mock_files(sftp, log_bytes)
    read_res = await project.ssh_read_file(ls_res["entries"][1]["path"])
    assert read_res["path"] == "/mnt/logs/app/error.log"
    assert read_res["content"] == "2026-12-16 ERROR failed\n"
    assert read_res["sha256"] == sha256(log_bytes).hexdigest()
    events.open.assert_called_once_with("/mnt/logs/app/error.log", "rb")

    # Outside allowlist, prefix-collision sibling, and symlink escape must fail with PATH_OUTSIDE_ROOT.
    for forbidden in (
        "/etc/passwd",
        "/mnt/logs-other/secret.log",
        "/var/log/escape.log",
        "/var/log/../etc/passwd",
    ):
        for op in (project.ssh_ls(forbidden), project.ssh_read_file(forbidden)):
            with pytest.raises(GhosthandError) as err:
                await op
            assert err.value.error_code == "PATH_OUTSIDE_ROOT"

    for invalid in ("", "/var/log\\error.log", "/var/log/\x00bad"):
        for op in (project.ssh_ls(invalid), project.ssh_read_file(invalid)):
            with pytest.raises(GhosthandError) as err:
                await op
            assert err.value.error_code == "INVALID_ARGUMENT"

    # Write and patch MUST still reject allowlisted readonly roots before opening any SFTP file.
    connect.reset_mock()
    sftp.open.reset_mock()
    for write_op in (
        project.ssh_write_file("/etc/nginx/nginx.conf", "hacked"),
        project.ssh_patch_file(
            "/etc/nginx/nginx.conf",
            [{"old_text": "user", "new_text": "root"}],
            "0" * 64,
        ),
    ):
        with pytest.raises(GhosthandError) as err:
            await write_op
        assert err.value.error_code == "PATH_OUTSIDE_ROOT"
    sftp.open.assert_not_called()


@pytest.mark.parametrize("chunk_size", [None, 1])
async def test_read_then_patch_utf8_bom_file_roundtrip(
    remote, monkeypatch, mock_files, chunk_size
):
    project, _, _, sftp = remote
    if chunk_size is not None:
        monkeypatch.setattr("ghosthand.remote_files._SFTP_READ_SIZE", chunk_size)

    original = b"\xef\xbb\xbf" + "第一行\r\n第二行\r\n".encode()
    mock_files(sftp, original)

    read_res = await project.ssh_read_file("bom.txt")
    assert read_res["content"] == "第一行\r\n第二行\r\n"
    assert not read_res["content"].startswith("\ufeff")
    assert read_res["sha256"] == sha256(original).hexdigest()
    assert read_res["eol"] == "crlf"
    assert read_res["total_lines"] == 2

    _, writer = mock_files(sftp, original)
    patch_res = await project.ssh_patch_file(
        "bom.txt",
        [{"old_text": "第一行", "new_text": "新第一行"}],
        read_res["sha256"],
    )
    expected = b"\xef\xbb\xbf" + "新第一行\r\n第二行\r\n".encode()
    writer.write.assert_awaited_once_with(expected)
    assert expected.count(b"\xef\xbb\xbf") == 1
    assert patch_res["sha256"] == sha256(expected).hexdigest()


@pytest.mark.parametrize("chunk_size", [None, 1])
@pytest.mark.parametrize("truncated_bom", [b"\xef", b"\xef\xbb"])
async def test_read_rejects_truncated_utf8_bom_prefix(
    remote, monkeypatch, mock_files, chunk_size, truncated_bom
):
    project, _, _, sftp = remote
    if chunk_size is not None:
        monkeypatch.setattr("ghosthand.remote_files._SFTP_READ_SIZE", chunk_size)

    mock_files(sftp, truncated_bom)
    with pytest.raises(GhosthandError) as exc_info:
        await project.ssh_read_file("bad_bom.txt")
    assert exc_info.value.error_code == "NON_UTF8_FILE"


@pytest.mark.parametrize("chunk_size", [None, 1])
@pytest.mark.parametrize(
    ("raw", "expected_content", "expected_lines", "expected_eol"),
    [
        (b"\xef\xbb\xbf", "", 0, "none"),
        (b"\xef\xbb\xbfline1\n", "line1\n", 1, "lf"),
        (b"\xef\xbb\xbf\xef\xbb\xbfline1\n", "\ufeffline1\n", 1, "lf"),
    ],
)
async def test_read_strips_only_single_leading_utf8_bom(
    remote,
    monkeypatch,
    mock_files,
    chunk_size,
    raw,
    expected_content,
    expected_lines,
    expected_eol,
):
    project, _, _, sftp = remote
    if chunk_size is not None:
        monkeypatch.setattr("ghosthand.remote_files._SFTP_READ_SIZE", chunk_size)

    mock_files(sftp, raw)
    res = await project.ssh_read_file("bom_edge.txt")
    assert res["content"] == expected_content
    assert res["total_lines"] == expected_lines
    assert res["eol"] == expected_eol
    assert res["sha256"] == sha256(raw).hexdigest()
