"""Project-scoped remote filesystem operations with atomic write and optimistic SHA-256 locking."""

from __future__ import annotations

import codecs
import difflib
import inspect
import io
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from hashlib import sha256
from pathlib import PurePosixPath
from stat import S_IMODE
from typing import Annotated, Any, cast
from uuid import uuid4

import anyio
import asyncssh
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
)
from pydantic import ConfigDict, Field, with_config
from typing_extensions import TypedDict

from .backend import (
    DirEntry,
    ProjectContext,
    RemoteConnection,
    RemoteFile,
    RemoteFileSystem,
)
from .errors import (
    EXISTS_ERRORS,
    FS_ERRORS,
    MISSING_PATH,
    UNSUPPORTED_ERRORS,
    GhosthandError,
)

_DIRECTORY_ENTRY_TYPES = {
    FILEXFER_TYPE_DIRECTORY: "directory",
    FILEXFER_TYPE_REGULAR: "file",
    FILEXFER_TYPE_SYMLINK: "symlink",
}
MAX_FILE_BYTES = 32 * 1024 * 1024
_SFTP_READ_SIZE = 256 * 1024
_LS_SCAN_MIN = 2000


def _accepts_max_entries(fn: Any) -> bool:
    try:
        return "max_entries" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def relative_path(value: str) -> PurePosixPath:
    # Reject '\' so Windows separators are never treated as literal POSIX filename characters.
    if not value or "\0" in value or "\\" in value:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'",
        )
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT",
            "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'",
        )
    return path


async def resolve_path(
    sftp: RemoteFileSystem,
    root: PurePosixPath,
    path: PurePosixPath,
) -> PurePosixPath:
    # Canonicalize on the remote host to block symlink escapes outside REMOTE_PROJECT_ROOT.
    resolved = PurePosixPath(await sftp.realpath(str(root / path)))
    if not resolved.is_relative_to(root) or ".." in resolved.parts:
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT", "Path resolves outside REMOTE_PROJECT_ROOT"
        )
    return resolved


async def _read_file_range(
    file: RemoteFile, start_line: int, end_line: int, limit: int
) -> dict[str, Any]:
    digest = sha256()
    # Carry incomplete UTF-8 and CRLF across reads, preserving the original line endings.
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder("utf-8")("strict"), translate=False
    )
    content = io.StringIO()
    truncated = False
    complete_lines = 0
    partial_line = False
    bytes_read = 0
    has_crlf = False
    has_lf = False
    has_cr = False
    shown_end_line: int | None = None
    while True:
        chunk = await file.read(_SFTP_READ_SIZE)
        bytes_read += len(chunk)
        if bytes_read > MAX_FILE_BYTES:
            raise GhosthandError(
                "FILE_TOO_LARGE",
                f"File size ({bytes_read} bytes) exceeds the 32 MiB read limit; use exec with head/tail/sed",
            )
        if b"\x00" in chunk:
            raise GhosthandError(
                "BINARY_FILE", "File appears to be binary (contains NUL byte)"
            )
        digest.update(chunk)
        try:
            text = decoder.decode(chunk, final=not chunk)
        except UnicodeDecodeError:
            raise GhosthandError("NON_UTF8_FILE", "File is not valid UTF-8") from None
        for fragment in io.StringIO(text, newline=""):
            current_line = complete_lines + 1
            if start_line <= current_line <= end_line and not truncated:
                remaining = limit - content.tell()
                piece = fragment[:remaining]
                if piece:
                    content.write(piece)
                    shown_end_line = current_line
                truncated = len(fragment) > remaining
            if fragment.endswith("\r\n"):
                has_crlf = True
                partial_line = False
            elif fragment.endswith("\n"):
                has_lf = True
                partial_line = False
            elif fragment.endswith("\r"):
                has_cr = True
                partial_line = False
            else:
                partial_line = True
            if not partial_line:
                complete_lines += 1
        if not chunk:
            break
    if has_crlf and not has_lf and not has_cr:
        eol = "crlf"
    elif has_lf and not has_crlf and not has_cr:
        eol = "lf"
    elif not (has_crlf or has_lf or has_cr):
        eol = "none"
    else:
        eol = "mixed"
    return {
        "content": content.getvalue(),
        "content_truncated": truncated,
        "start_line": start_line,
        "end_line": shown_end_line,
        "total_lines": complete_lines + int(partial_line),
        "eol": eol,
        "sha256": digest.hexdigest(),
    }


async def _ensure_parent_dir(
    sftp: RemoteFileSystem,
    root: PurePosixPath,
    rel_parent: PurePosixPath,
) -> PurePosixPath:
    """Resolve an existing parent directory within root, or create missing segments safely."""
    try:
        parent = await resolve_path(sftp, root, rel_parent)
        if (await sftp.stat(str(parent))).type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "PATH_NOT_FOUND", "Parent path component is not a directory"
            )
        return parent
    except MISSING_PATH:
        # Walk segment-by-segment with lstat so an existing symlink component cannot redirect mkdir.
        current = root
        for part in rel_parent.parts:
            if part in ("", "."):
                continue
            next_path = current / part
            try:
                attrs = await sftp.lstat(str(next_path))
                if attrs.type != FILEXFER_TYPE_DIRECTORY:
                    raise GhosthandError(
                        "PATH_NOT_FOUND", "Parent path component is not a directory"
                    )
            except MISSING_PATH:
                try:
                    await sftp.mkdir(str(next_path))
                except EXISTS_ERRORS + (asyncssh.SFTPFailure,):
                    # Treat SFTPFailure alongside FileExistsError as a possible concurrent mkdir race.
                    if (
                        await sftp.lstat(str(next_path))
                    ).type != FILEXFER_TYPE_DIRECTORY:
                        raise
            current = next_path
        return await resolve_path(sftp, root, rel_parent)


async def list_directory(
    project: ProjectContext,
    details: dict[str, Any],
    rel_path: str,
    max_entries: int,
) -> dict[str, Any]:
    path = relative_path(rel_path)
    if not 1 <= max_entries <= 500:
        raise GhosthandError("INVALID_ARGUMENT", "Expected 1 <= max_entries <= 500")

    async def _op(
        _connection: RemoteConnection,
        sftp: RemoteFileSystem,
        root: PurePosixPath,
    ) -> dict[str, Any]:
        details["path"] = str(root / path)
        resolved = await resolve_path(sftp, root, path)
        details["path"] = str(resolved)
        parent = resolved.relative_to(root)
        scan_cap = max(max_entries, _LS_SCAN_MIN)
        entries: list[dict[str, Any]] = []
        skipped_entries = 0
        scan_truncated = False
        target_bytes = str(resolved).encode("utf-8")
        # AsyncSSH declares an iterator but implements scandir as an async generator.
        if _accepts_max_entries(sftp.scandir):
            scan = cast(
                AsyncGenerator[DirEntry, None],
                cast(Any, sftp.scandir)(target_bytes, max_entries=scan_cap),
            )
        else:
            scan = cast(
                AsyncGenerator[DirEntry, None],
                sftp.scandir(target_bytes),
            )
        # Decode each filename separately so one invalid name doesn't abort the listing.
        try:
            async with aclosing(scan) as listing:
                async for entry in listing:
                    raw_name = cast(
                        bytes, entry.filename
                    )  # A bytes path yields bytes names.
                    if raw_name in (b".", b".."):
                        continue
                    if not raw_name or any(c in raw_name for c in b"/\\\0"):
                        skipped_entries += 1
                        continue
                    try:
                        name = raw_name.decode("utf-8")
                    except UnicodeDecodeError:
                        skipped_entries += 1
                        continue
                    if len(entries) == scan_cap:
                        scan_truncated = True
                        break
                    entries.append(
                        {
                            "path": str(parent / name),
                            "type": _DIRECTORY_ENTRY_TYPES.get(
                                entry.attrs.type, "other"
                            ),
                            "size": entry.attrs.size,
                        }
                    )
                skipped_entries += getattr(listing, "skipped_entries", 0)
        except asyncssh.SFTPFailure:
            # SFTP v3 servers often return generic FX_FAILURE when opendir targets a regular file.
            with suppress(*FS_ERRORS):
                if (await sftp.stat(str(resolved))).type != FILEXFER_TYPE_DIRECTORY:
                    raise GhosthandError(
                        "NOT_A_DIRECTORY", "Path is not a directory"
                    ) from None
            raise
        entries.sort(
            key=lambda e: (
                0 if e["type"] == "directory" else 1,
                e["path"].casefold(),
                e["path"],
            )
        )
        truncated = scan_truncated or len(entries) > max_entries
        return {
            "entries": entries[:max_entries],
            "truncated": truncated,
            "skipped_entries": skipped_entries,
        }

    return {**await project._run_idempotent(_op), **details}


async def read_file(
    project: ProjectContext,
    details: dict[str, Any],
    rel_path: str,
    start_line: int,
    end_line: int | None = None,
) -> dict[str, Any]:
    path = relative_path(rel_path)
    resolved_end_line = start_line + 199 if end_line is None else end_line
    if start_line < 1 or resolved_end_line < start_line:
        raise GhosthandError("INVALID_ARGUMENT", "Expected 1 <= start_line <= end_line")

    async def _op(
        _connection: RemoteConnection,
        sftp: RemoteFileSystem,
        root: PurePosixPath,
    ) -> dict[str, Any]:
        details["path"] = str(root / path)
        resolved = str(await resolve_path(sftp, root, path))
        details["path"] = resolved
        attrs = await sftp.stat(resolved)
        if attrs.type == FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "IS_A_DIRECTORY", "Path is a directory, not a regular file (use ls)"
            )
        if attrs.type != FILEXFER_TYPE_REGULAR:
            raise GhosthandError("PATH_NOT_FOUND", "Path must be a regular file")
        if attrs.size is not None and attrs.size > MAX_FILE_BYTES:
            raise GhosthandError(
                "FILE_TOO_LARGE",
                f"File size ({attrs.size} bytes) exceeds the 32 MiB read limit; use exec with head/tail/sed",
            )
        async with sftp.open(resolved, "rb") as file:
            return await _read_file_range(
                file, start_line, resolved_end_line, project.settings.output_limit
            )

    return {**await project._run_idempotent(_op), **details}


@with_config(ConfigDict(extra="forbid"))
class TextEdit(TypedDict):
    old_text: Annotated[str, Field(min_length=1)]
    new_text: str


def _apply_patch(
    original: bytearray, edits: list[TextEdit], path: PurePosixPath, limit: int
) -> tuple[bytes, dict[str, Any]]:
    if b"\x00" in original:
        raise GhosthandError(
            "BINARY_FILE", "Destination appears to be binary (contains NUL byte)"
        )
    # Strip any UTF-8 BOM during matching, then re-emit BOM only if the original file had one.
    try:
        before = original.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise GhosthandError(
            "NON_UTF8_FILE", "Destination is not valid UTF-8"
        ) from None

    after = before
    for index, edit in enumerate(edits, 1):
        old = edit["old_text"]
        start = after.find(old)
        # Reject missing or ambiguous matches so sequential edits cannot patch the wrong occurrence.
        if start < 0:
            if after.replace("\r\n", "\n").find(old.replace("\r\n", "\n")) >= 0:
                raise GhosthandError(
                    "PATCH_MATCH_FAILED",
                    f"Edit {index} matched 0 times (expected 1; line-ending mismatch between file and old_text)",
                    edit_index=index,
                    match_count=0,
                    eol_mismatch=True,
                )
            raise GhosthandError(
                "PATCH_MATCH_FAILED",
                f"Edit {index} matched 0 times (expected 1)",
                edit_index=index,
                match_count=0,
            )
        if after.find(old, start + 1) >= 0:
            count = 1
            pos = start + 1
            while (pos := after.find(old, pos)) >= 0:
                count += 1
                pos += 1
            raise GhosthandError(
                "PATCH_MATCH_FAILED",
                f"Edit {index} matched {count} times (expected 1)",
                edit_index=index,
                match_count=count,
            )
        after = after[:start] + edit["new_text"] + after[start + len(old) :]

    encoding = "utf-8-sig" if original.startswith(codecs.BOM_UTF8) else "utf-8"
    try:
        data = after.encode(encoding)
    except UnicodeEncodeError:
        raise GhosthandError(
            "INVALID_ARGUMENT", "Replacement must be valid UTF-8"
        ) from None
    lines = difflib.unified_diff(
        list(io.StringIO(before, newline="")),
        list(io.StringIO(after, newline="")),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=0,
    )
    preview = io.StringIO()
    truncated = False
    for line in lines:
        if not line.endswith(("\r", "\n")):
            line += "\n\\ No newline at end of file\n"
        remaining = limit - preview.tell()
        preview.write(line[:remaining])
        if len(line) > remaining:
            truncated = True
            break
    return data, {"diff": preview.getvalue(), "diff_truncated": truncated}


async def update_file(
    project: ProjectContext,
    details: dict[str, Any],
    rel_path: str,
    content: bytes | list[TextEdit],
    expected_sha256: str | None,
    create_only: bool,
) -> dict[str, Any]:
    path = relative_path(rel_path)
    if path == PurePosixPath("."):
        raise GhosthandError("INVALID_ARGUMENT", "rel_path must name a file")
    if create_only and expected_sha256 is not None:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "create_only and expected_sha256 are mutually exclusive",
        )
    if isinstance(content, list) and expected_sha256 is None:
        raise GhosthandError("INVALID_ARGUMENT", "Patching requires expected_sha256")
    if expected_sha256 is not None and not re.fullmatch(
        r"[0-9a-fA-F]{64}", expected_sha256
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "expected_sha256 must be a 64-digit hexadecimal hash",
        )
    if isinstance(content, list) and (
        not content or any(not edit["old_text"] for edit in content)
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT", "Expected non-empty edits and old_text"
        )
    preview = {}

    # Serialize in-process writes; external writers are caught by expected_sha256 or create_only.
    async with project._write_lock, project._session() as (_, sftp, root):
        details["path"] = str(root / path)
        if isinstance(content, bytes) and expected_sha256 is None:
            parent = await _ensure_parent_dir(sftp, root, path.parent)
        elif isinstance(content, bytes):
            # Optimistic-locked writes target an existing file; never create parent directories on a missing path.
            try:
                parent = await resolve_path(sftp, root, path.parent)
            except MISSING_PATH:
                raise GhosthandError(
                    "SHA256_CONFLICT",
                    "SHA-256 conflict: destination has changed or is missing",
                    current_sha256=None,
                ) from None
        else:
            parent = await resolve_path(sftp, root, path.parent)
        destination = str(parent / path.name)
        details["path"] = destination
        existing = None
        with suppress(*MISSING_PATH):
            existing = await sftp.lstat(destination)

        if create_only and existing is not None:
            raise GhosthandError("TARGET_EXISTS", "Destination already exists")
        if existing is not None and existing.type != FILEXFER_TYPE_REGULAR:
            raise GhosthandError(
                "INVALID_ARGUMENT",
                "Existing destination must be a regular file",
            )
        original = bytearray()
        if expected_sha256 is not None:
            current_sha256 = None
            if existing is not None:
                if (
                    isinstance(content, list)
                    and existing.size is not None
                    and existing.size > MAX_FILE_BYTES
                ):
                    raise GhosthandError(
                        "FILE_TOO_LARGE",
                        f"File size ({existing.size} bytes) exceeds the 32 MiB patch limit",
                    )
                digest = sha256()
                async with sftp.open(destination, "rb") as file:
                    while chunk := await file.read(_SFTP_READ_SIZE):
                        digest.update(chunk)
                        if isinstance(content, list):
                            if len(original) + len(chunk) > MAX_FILE_BYTES:
                                raise GhosthandError(
                                    "FILE_TOO_LARGE",
                                    f"File size ({len(original) + len(chunk)} bytes) exceeds the 32 MiB patch limit",
                                )
                            original.extend(chunk)
                current_sha256 = digest.hexdigest()
            if current_sha256 != expected_sha256.lower():
                raise GhosthandError(
                    "SHA256_CONFLICT",
                    "SHA-256 conflict: destination has changed or is missing",
                    current_sha256=current_sha256,
                )

        if isinstance(content, list):
            data, preview = _apply_patch(
                original, content, path, project.settings.output_limit
            )
        else:
            data = content

        # Stage into a 0o600 sibling temp file so the final link/rename stays atomic on one filesystem.
        temporary = str(parent / f".ssh-mcp-{uuid4().hex}.tmp")
        created = False
        try:
            async with sftp.open(
                temporary, "xb", attrs=asyncssh.SFTPAttrs(permissions=0o600)
            ) as file:
                created = True
                if await file.write(data) != len(data):
                    raise GhosthandError("IO_ERROR", "Incomplete SFTP write")
            if existing is not None and existing.permissions is not None:
                # Preserve existing file mode where supported; DrvFs and restricted SFTP servers may refuse chmod.
                with suppress(*UNSUPPORTED_ERRORS):
                    await sftp.chmod(temporary, S_IMODE(existing.permissions))
            try:
                # Atomic commit ladder: create_only prefers hardlink (atomic no-clobber) then SFTP v3 rename; overwrites use posix_rename.
                if create_only:
                    try:
                        await sftp.link(temporary, destination)
                        atomic_method = "hardlink"
                    except UNSUPPORTED_ERRORS:
                        await sftp.rename(temporary, destination)
                        atomic_method = "rename"
                elif existing is None:
                    # New-file writes also use non-overwriting rename so an external concurrent create is not silently clobbered.
                    await sftp.rename(temporary, destination)
                    atomic_method = "rename"
                else:
                    await sftp.posix_rename(temporary, destination)
                    atomic_method = "posix_rename"
            except EXISTS_ERRORS as exc:
                if existing is not None:
                    raise
                raise GhosthandError(
                    "TARGET_EXISTS", "Destination already exists"
                ) from exc
            except asyncssh.SFTPFailure as exc:
                # Some SFTP servers return generic FX_FAILURE instead of FX_FILE_ALREADY_EXISTS when rename/link collides.
                if existing is None:
                    with suppress(*MISSING_PATH):
                        await sftp.lstat(destination)
                        raise GhosthandError(
                            "TARGET_EXISTS", "Destination already exists"
                        ) from exc
                raise
            except UNSUPPORTED_ERRORS as exc:
                raise GhosthandError(
                    "ATOMIC_UNSUPPORTED",
                    "Server does not support the required atomic write operation",
                ) from exc
            # Hardlink leaves the temp path behind; rename and posix_rename already moved it away.
            created = atomic_method == "hardlink"
        finally:
            if created:
                # Shield temp cleanup so task cancellation after staging does not orphan remote .tmp files.
                with anyio.move_on_after(3, shield=True), suppress(*FS_ERRORS):
                    await sftp.remove(temporary)

    return {
        "bytes_written": len(data),
        "sha256": sha256(data).hexdigest(),
        "atomic_method": atomic_method,
        **preview,
        **details,
    }
