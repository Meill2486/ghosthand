"""Project-scoped remote filesystem operations with atomic write and optimistic SHA-256 locking."""

from __future__ import annotations

import codecs
import difflib
import inspect
import io
import os
import re
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from hashlib import sha256
from pathlib import Path, PurePosixPath
from stat import S_IMODE, S_ISGID, S_ISREG, S_ISUID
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
    FileAttrs,
    ProjectContext,
    RemoteConnection,
    RemoteFile,
    RemoteFileSystem,
)
from .errors import (
    EXISTS_ERRORS,
    FS_ERRORS,
    MISSING_PATH,
    NOT_A_DIRECTORY,
    PERMISSION_ERRORS,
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


def parse_read_path(
    raw_path: str,
    allowed_roots: tuple[PurePosixPath, ...] = (),
    *,
    restrict: bool | None = None,
) -> PurePosixPath:
    effective_restrict = bool(allowed_roots) if restrict is None else restrict
    restricted_relative_only = effective_restrict and not allowed_roots
    error_msg = (
        "Expected a relative POSIX path within REMOTE_PROJECT_ROOT without '..'"
        if restricted_relative_only
        else "Expected a POSIX path without '..', '\\\\', or NUL"
    )
    if not raw_path or "\0" in raw_path or "\\" in raw_path:
        raise GhosthandError("INVALID_ARGUMENT", error_msg)
    parsed = PurePosixPath(raw_path)
    if ".." in parsed.parts or (parsed.is_absolute() and restricted_relative_only):
        raise GhosthandError("PATH_OUTSIDE_ROOT", error_msg)
    return parsed


def parse_write_path(
    raw_path: str,
    writable_roots: tuple[PurePosixPath, ...] = (),
    *,
    restrict: bool = False,
) -> PurePosixPath:
    return parse_read_path(raw_path, writable_roots, restrict=restrict)


async def _canonicalize_roots(
    sftp: RemoteFileSystem,
    roots: tuple[PurePosixPath, ...],
) -> list[PurePosixPath]:
    canonical_roots: list[PurePosixPath] = []
    for configured in roots:
        # Skip temporarily absent optional directories so remaining allowlisted roots stay usable.
        with suppress(*MISSING_PATH):
            canonical = PurePosixPath(await sftp.realpath(str(configured)))
            if canonical.is_absolute() and ".." not in canonical.parts:
                canonical_roots.append(canonical)
    return canonical_roots


async def resolve_read_path(
    sftp: RemoteFileSystem,
    root: PurePosixPath,
    allowed_roots: tuple[PurePosixPath, ...],
    raw_path: str,
    *,
    restrict: bool | None = None,
) -> tuple[PurePosixPath, bool]:
    """Resolve a project-relative path under root, or an explicit absolute path subject to restriction policy."""
    effective_restrict = bool(allowed_roots) if restrict is None else restrict
    parsed = parse_read_path(raw_path, allowed_roots, restrict=effective_restrict)
    if not parsed.is_absolute():
        return await resolve_path(sftp, root, parsed), False
    resolved = PurePosixPath(await sftp.realpath(str(parsed)))
    if not resolved.is_absolute() or ".." in resolved.parts:
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT",
            "Path resolved to an invalid target",
        )
    if not effective_restrict:
        return resolved, True
    canonical_allowed = await _canonicalize_roots(sftp, allowed_roots)
    if not any(resolved.is_relative_to(allowed) for allowed in canonical_allowed):
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT",
            "Path resolves outside REMOTE_PROJECT_ROOT and allowed roots",
        )
    return resolved, True


async def resolve_cwd_path(
    sftp: RemoteFileSystem,
    root: PurePosixPath,
    writable_roots: tuple[PurePosixPath, ...],
    raw_path: str,
    *,
    restrict: bool,
) -> tuple[PurePosixPath, list[PurePosixPath]]:
    """Resolve a relative cwd under root or an explicit absolute cwd; returns (resolved, canonical_writable_roots)."""
    parsed = parse_write_path(raw_path, writable_roots, restrict=restrict)
    if not parsed.is_absolute():
        return await resolve_path(sftp, root, parsed), []
    resolved = PurePosixPath(await sftp.realpath(str(parsed)))
    if not resolved.is_absolute() or ".." in resolved.parts:
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT",
            "Path resolved to an invalid target",
        )
    if not restrict:
        return resolved, []
    canonical_allowed = await _canonicalize_roots(sftp, writable_roots)
    if not any(resolved.is_relative_to(allowed) for allowed in canonical_allowed):
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT",
            "Path resolves outside REMOTE_PROJECT_ROOT and SSH_WRITABLE_ROOTS",
        )
    return resolved, canonical_allowed


async def _read_file_range(
    file: RemoteFile, start_line: int, end_line: int, limit: int
) -> dict[str, Any]:
    digest = sha256()
    # Carry incomplete UTF-8 and CRLF across reads; strip a single leading UTF-8 BOM once to match _apply_patch.
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder("utf-8")("strict"), translate=False
    )
    strip_bom = True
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
        if strip_bom and text:
            text = text.removeprefix("\ufeff")
            strip_bom = False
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
        # Walk segment-by-segment with lstat so symlinks are verified against root before creating child dirs.
        current = root
        for part in rel_parent.parts:
            if part in ("", "."):
                continue
            next_path = current / part
            try:
                attrs = await sftp.lstat(str(next_path))
                if attrs.type == FILEXFER_TYPE_SYMLINK:
                    try:
                        target = PurePosixPath(await sftp.realpath(str(next_path)))
                    except MISSING_PATH:
                        raise GhosthandError(
                            "PATH_NOT_FOUND",
                            "Parent path component is not a directory",
                        ) from None
                    if not target.is_relative_to(root) or ".." in target.parts:
                        raise GhosthandError(
                            "PATH_OUTSIDE_ROOT",
                            "Path resolves outside allowed root",
                        )
                    try:
                        target_attrs = await sftp.stat(str(target))
                    except MISSING_PATH:
                        raise GhosthandError(
                            "PATH_NOT_FOUND",
                            "Parent path component is not a directory",
                        ) from None
                    if target_attrs.type != FILEXFER_TYPE_DIRECTORY:
                        raise GhosthandError(
                            "PATH_NOT_FOUND",
                            "Parent path component is not a directory",
                        )
                    current = target
                    continue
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
        return await resolve_path(sftp, root, current.relative_to(root))


async def _ensure_absolute_parent_dir(
    sftp: RemoteFileSystem,
    abs_parent: PurePosixPath,
) -> PurePosixPath:
    """Resolve an existing absolute parent directory, or create missing segments from the longest existing canonical ancestor."""
    try:
        parent = PurePosixPath(await sftp.realpath(str(abs_parent)))
        if not parent.is_absolute() or ".." in parent.parts:
            raise GhosthandError(
                "PATH_OUTSIDE_ROOT", "Path resolved to an invalid target"
            )
        if (await sftp.stat(str(parent))).type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "PATH_NOT_FOUND", "Parent path component is not a directory"
            )
        return parent
    except NOT_A_DIRECTORY:
        raise GhosthandError(
            "PATH_NOT_FOUND", "Parent path component is not a directory"
        ) from None
    except MISSING_PATH:
        pass

    canonical_base: PurePosixPath | None = None
    missing_parts: tuple[str, ...] = ()
    for ancestor in abs_parent.parents:
        try:
            candidate = PurePosixPath(await sftp.realpath(str(ancestor)))
            attrs = await sftp.stat(str(candidate))
        except MISSING_PATH:
            continue
        except NOT_A_DIRECTORY:
            raise GhosthandError(
                "PATH_NOT_FOUND", "Parent path component is not a directory"
            ) from None
        if not candidate.is_absolute() or ".." in candidate.parts:
            raise GhosthandError(
                "PATH_OUTSIDE_ROOT", "Path resolved to an invalid target"
            )
        if attrs.type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "PATH_NOT_FOUND", "Parent path component is not a directory"
            )
        canonical_base = candidate
        missing_parts = abs_parent.relative_to(ancestor).parts
        break

    if canonical_base is None:
        raise GhosthandError("PATH_NOT_FOUND", "Parent directory does not exist")

    current = canonical_base
    for part in missing_parts:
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
                if (
                    await sftp.lstat(str(next_path))
                ).type != FILEXFER_TYPE_DIRECTORY:
                    raise
        current = next_path

    resolved = PurePosixPath(await sftp.realpath(str(current)))
    if not resolved.is_absolute() or ".." in resolved.parts:
        raise GhosthandError("PATH_OUTSIDE_ROOT", "Path resolved to an invalid target")
    return resolved


async def _match_writable_anchor(
    sftp: RemoteFileSystem,
    abs_parent: PurePosixPath,
    canonical_roots: list[PurePosixPath],
) -> tuple[PurePosixPath, PurePosixPath] | None:
    """Return (canonical_root, rel_parent) for the most specific writable root containing the nearest existing ancestor."""
    for ancestor in abs_parent.parents:
        try:
            anc_real = PurePosixPath(await sftp.realpath(str(ancestor)))
        except MISSING_PATH + NOT_A_DIRECTORY:
            continue
        if not anc_real.is_absolute() or ".." in anc_real.parts:
            return None
        best: tuple[int, PurePosixPath, PurePosixPath] | None = None
        for canonical in canonical_roots:
            if anc_real.is_relative_to(canonical):
                depth = len(canonical.parts)
                rel = anc_real.relative_to(canonical) / abs_parent.relative_to(ancestor)
                if best is None or depth > best[0]:
                    best = (depth, canonical, rel)
        if best is None:
            return None
        try:
            attrs = await sftp.stat(str(anc_real))
        except MISSING_PATH:
            return best[1], best[2]
        if attrs.type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "PATH_NOT_FOUND", "Parent path component is not a directory"
            )
        return best[1], best[2]
    return None


async def _resolve_write_parent(
    sftp: RemoteFileSystem,
    root: PurePosixPath,
    parsed: PurePosixPath,
    writable_roots: tuple[PurePosixPath, ...],
    *,
    restrict: bool,
    create_parents: bool,
) -> PurePosixPath:
    if not parsed.is_absolute():
        if create_parents:
            return await _ensure_parent_dir(sftp, root, parsed.parent)
        return await resolve_path(sftp, root, parsed.parent)

    abs_parent = parsed.parent
    if not restrict:
        if create_parents:
            return await _ensure_absolute_parent_dir(sftp, abs_parent)
        parent = PurePosixPath(await sftp.realpath(str(abs_parent)))
        if not parent.is_absolute() or ".." in parent.parts:
            raise GhosthandError(
                "PATH_OUTSIDE_ROOT", "Path resolved to an invalid target"
            )
        return parent

    canonical_roots = await _canonicalize_roots(sftp, writable_roots)
    if not create_parents:
        try:
            parent = PurePosixPath(await sftp.realpath(str(abs_parent)))
        except MISSING_PATH:
            if await _match_writable_anchor(sftp, abs_parent, canonical_roots) is None:
                raise GhosthandError(
                    "PATH_OUTSIDE_ROOT",
                    "Path resolves outside REMOTE_PROJECT_ROOT and SSH_WRITABLE_ROOTS",
                ) from None
            raise
        if (
            not parent.is_absolute()
            or ".." in parent.parts
            or not any(parent.is_relative_to(c) for c in canonical_roots)
        ):
            raise GhosthandError(
                "PATH_OUTSIDE_ROOT",
                "Path resolves outside REMOTE_PROJECT_ROOT and SSH_WRITABLE_ROOTS",
            )
        return parent

    try:
        parent = PurePosixPath(await sftp.realpath(str(abs_parent)))
        if (
            not parent.is_absolute()
            or ".." in parent.parts
            or not any(parent.is_relative_to(c) for c in canonical_roots)
        ):
            raise GhosthandError(
                "PATH_OUTSIDE_ROOT",
                "Path resolves outside REMOTE_PROJECT_ROOT and SSH_WRITABLE_ROOTS",
            )
        if (await sftp.stat(str(parent))).type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "PATH_NOT_FOUND", "Parent path component is not a directory"
            )
        return parent
    except NOT_A_DIRECTORY:
        if await _match_writable_anchor(sftp, abs_parent, canonical_roots) is None:
            raise GhosthandError(
                "PATH_OUTSIDE_ROOT",
                "Path resolves outside REMOTE_PROJECT_ROOT and SSH_WRITABLE_ROOTS",
            ) from None
        raise GhosthandError(
            "PATH_NOT_FOUND", "Parent path component is not a directory"
        ) from None
    except MISSING_PATH:
        pass

    matched = await _match_writable_anchor(sftp, abs_parent, canonical_roots)
    if matched is None:
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT",
            "Path resolves outside REMOTE_PROJECT_ROOT and SSH_WRITABLE_ROOTS",
        )
    anchor, rel_parent = matched
    return await _ensure_parent_dir(sftp, anchor, rel_parent)


async def list_directory(
    project: ProjectContext,
    details: dict[str, Any],
    rel_path: str,
    max_entries: int,
) -> dict[str, Any]:
    restrict = project.settings.effective_restrict_to_root
    read_roots = project.settings.all_read_roots
    parsed = parse_read_path(rel_path, read_roots, restrict=restrict)
    if not 1 <= max_entries <= 500:
        raise GhosthandError("INVALID_ARGUMENT", "Expected 1 <= max_entries <= 500")

    async def _op(
        _connection: RemoteConnection,
        sftp: RemoteFileSystem,
        root: PurePosixPath,
    ) -> dict[str, Any]:
        details["path"] = str(parsed if parsed.is_absolute() else root / parsed)
        resolved, is_absolute = await resolve_read_path(
            sftp, root, read_roots, rel_path, restrict=restrict
        )
        details["path"] = str(resolved)
        parent = resolved if is_absolute else resolved.relative_to(root)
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
    restrict = project.settings.effective_restrict_to_root
    read_roots = project.settings.all_read_roots
    parsed = parse_read_path(rel_path, read_roots, restrict=restrict)
    resolved_end_line = start_line + 199 if end_line is None else end_line
    if start_line < 1 or resolved_end_line < start_line:
        raise GhosthandError("INVALID_ARGUMENT", "Expected 1 <= start_line <= end_line")

    async def _op(
        _connection: RemoteConnection,
        sftp: RemoteFileSystem,
        root: PurePosixPath,
    ) -> dict[str, Any]:
        details["path"] = str(parsed if parsed.is_absolute() else root / parsed)
        resolved_path, _ = await resolve_read_path(
            sftp, root, read_roots, rel_path, restrict=restrict
        )
        resolved = str(resolved_path)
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
    diff_label = str(path).lstrip("/")
    lines = difflib.unified_diff(
        list(io.StringIO(before, newline="")),
        list(io.StringIO(after, newline="")),
        fromfile=f"a/{diff_label}",
        tofile=f"b/{diff_label}",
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
    restrict = project.settings.effective_restrict_to_root
    writable_roots = project.settings.writable_roots
    path = parse_write_path(rel_path, writable_roots, restrict=restrict)
    if path in (PurePosixPath("."), PurePosixPath("/")) or not path.name:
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
        details["path"] = str(path if path.is_absolute() else root / path)
        if isinstance(content, bytes) and expected_sha256 is None:
            parent = await _resolve_write_parent(
                sftp,
                root,
                path,
                writable_roots,
                restrict=restrict,
                create_parents=True,
            )
        elif isinstance(content, bytes):
            # Optimistic-locked writes target an existing file; never create parent directories on a missing path.
            try:
                parent = await _resolve_write_parent(
                    sftp,
                    root,
                    path,
                    writable_roots,
                    restrict=restrict,
                    create_parents=False,
                )
            except MISSING_PATH:
                raise GhosthandError(
                    "SHA256_CONFLICT",
                    "SHA-256 conflict: destination has changed or is missing",
                    current_sha256=None,
                ) from None
        else:
            parent = await _resolve_write_parent(
                sftp,
                root,
                path,
                writable_roots,
                restrict=restrict,
                create_parents=False,
            )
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
                await _apply_staged_metadata(sftp, file, temporary, existing)
            atomic_method = await _commit_staged_file(
                sftp,
                temporary,
                destination,
                existing=existing,
                create_only=create_only,
            )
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


async def _apply_staged_metadata(
    sftp: RemoteFileSystem,
    file: RemoteFile,
    temporary: str,
    existing: FileAttrs | None,
) -> None:
    if existing is None:
        return
    # Preserve ownership before chmod on the open handle (FSETSTAT / fchown+fchmod) because Linux chown clears setid bits.
    uid = getattr(existing, "uid", None)
    gid = getattr(existing, "gid", None)
    needs_chown = uid is not None or gid is not None
    chown_ok = not needs_chown
    if needs_chown:
        file_chown = getattr(file, "chown", None)
        sftp_chown = getattr(sftp, "chown", None)
        if file_chown is not None or sftp_chown is not None:
            try:
                if file_chown is not None:
                    await file_chown(uid, gid)
                else:
                    assert sftp_chown is not None
                    await sftp_chown(temporary, uid, gid)
                chown_ok = True
            except UNSUPPORTED_ERRORS + PERMISSION_ERRORS + (asyncssh.SFTPFailure,):
                pass
    if existing.permissions is not None:
        mode = S_IMODE(existing.permissions)
        if not chown_ok:
            # Strip setuid/setgid bits when ownership could not be preserved so elevated bits are never applied under the wrong owner.
            mode &= ~(S_ISUID | S_ISGID)
        # Preserve existing file mode where supported; DrvFs and restricted SFTP servers may refuse chmod.
        file_chmod = getattr(file, "chmod", None)
        with suppress(*UNSUPPORTED_ERRORS):
            if file_chmod is not None:
                await file_chmod(mode)
            else:
                await sftp.chmod(temporary, mode)


async def _commit_staged_file(
    sftp: RemoteFileSystem,
    temporary: str,
    destination: str,
    *,
    existing: FileAttrs | None,
    create_only: bool,
) -> str:
    try:
        # Atomic commit ladder: create_only prefers hardlink (atomic no-clobber) then SFTP v3 rename; overwrites use posix_rename.
        if create_only:
            try:
                await sftp.link(temporary, destination)
                return "hardlink"
            except UNSUPPORTED_ERRORS:
                await sftp.rename(temporary, destination)
                return "rename"
        if existing is None:
            # New-file writes also use non-overwriting rename so an external concurrent create is not silently clobbered.
            await sftp.rename(temporary, destination)
            return "rename"
        await sftp.posix_rename(temporary, destination)
        return "posix_rename"
    except EXISTS_ERRORS as exc:
        if existing is not None:
            raise
        raise GhosthandError("TARGET_EXISTS", "Destination already exists") from exc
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


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        step = os.write(fd, view[written:])
        if step <= 0:
            raise OSError("Incomplete local file write")
        written += step


async def download_file(
    project: ProjectContext,
    details: dict[str, Any],
    rel_path: str,
    local_path: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    restrict = project.settings.effective_restrict_to_root
    read_roots = project.settings.all_read_roots
    path = parse_read_path(rel_path, read_roots, restrict=restrict)
    if path == PurePosixPath(".") or not path.name:
        raise GhosthandError("INVALID_ARGUMENT", "rel_path must name a file")
    details["path"] = str(path if path.is_absolute() else project.settings.root / path)
    if not local_path or "\0" in local_path or not Path(local_path).is_absolute():
        raise GhosthandError(
            "INVALID_ARGUMENT", "local_path must be an absolute local path"
        )

    dest = Path(local_path)
    if dest.is_symlink():
        raise GhosthandError(
            "INVALID_ARGUMENT", "Local destination must not be a symlink"
        )
    if dest.exists() and dest.is_dir():
        dest = dest / path.name
    if dest.is_symlink():
        raise GhosthandError(
            "INVALID_ARGUMENT", "Local destination must not be a symlink"
        )
    if dest.exists():
        if not dest.is_file():
            raise GhosthandError(
                "INVALID_ARGUMENT", "Local destination must be a regular file"
            )
        if not force:
            raise GhosthandError(
                "TARGET_EXISTS",
                f"Local destination already exists: {dest} (pass --force to overwrite)",
            )
    for ancestor in dest.parents:
        if ancestor.exists() or ancestor.is_symlink():
            if not ancestor.is_dir():
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    f"Local destination parent is not a directory: {ancestor}",
                )
            break

    binary_flag = getattr(os, "O_BINARY", 0)

    async def _op(
        _connection: RemoteConnection,
        sftp: RemoteFileSystem,
        root: PurePosixPath,
    ) -> dict[str, Any]:
        details["path"] = str(path if path.is_absolute() else root / path)
        resolved_path, _ = await resolve_read_path(
            sftp, root, read_roots, rel_path, restrict=restrict
        )
        resolved = str(resolved_path)
        details["path"] = resolved
        attrs = await sftp.stat(resolved)
        if attrs.type == FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "IS_A_DIRECTORY", "Path is a directory, not a regular file"
            )
        if attrs.type != FILEXFER_TYPE_REGULAR:
            raise GhosthandError("PATH_NOT_FOUND", "Path must be a regular file")

        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except PermissionError as exc:
            raise GhosthandError(
                "PERMISSION_DENIED",
                f"Local directory access denied: {dest.parent}",
            ) from exc
        except OSError as exc:
            raise GhosthandError(
                "INVALID_ARGUMENT" if not dest.parent.is_dir() else "IO_ERROR",
                f"Cannot create local destination directory {dest.parent}: {exc}",
            ) from exc
        if not dest.parent.is_dir():
            raise GhosthandError(
                "INVALID_ARGUMENT",
                f"Local destination parent is not a directory: {dest.parent}",
            )

        temp_path = dest.with_name(f".ghosthand-pull-{uuid4().hex}.tmp")
        fd: int | None = None
        temp_exists = False
        digest = sha256()
        total_bytes = 0
        try:
            try:
                fd = os.open(
                    temp_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | binary_flag,
                    0o600,
                )
                temp_exists = True
            except PermissionError as exc:
                raise GhosthandError(
                    "PERMISSION_DENIED",
                    f"Local file access denied: {temp_path}",
                ) from exc
            except OSError as exc:
                raise GhosthandError(
                    "IO_ERROR",
                    f"Cannot create local temporary file {temp_path}: {exc}",
                ) from exc

            async with sftp.open(resolved, "rb") as remote_file:
                while chunk := await remote_file.read(_SFTP_READ_SIZE):
                    raw = bytes(chunk)
                    try:
                        _write_all_fd(fd, raw)
                    except PermissionError as exc:
                        raise GhosthandError(
                            "PERMISSION_DENIED",
                            f"Local file access denied: {temp_path}",
                        ) from exc
                    except OSError as exc:
                        raise GhosthandError(
                            "IO_ERROR",
                            f"Failed writing local temporary file {temp_path}: {exc}",
                        ) from exc
                    digest.update(raw)
                    total_bytes += len(raw)

            try:
                os.close(fd)
            except OSError as exc:
                fd = None
                raise GhosthandError(
                    "IO_ERROR",
                    f"Failed closing local temporary file {temp_path}: {exc}",
                ) from exc
            fd = None

            if dest.is_symlink():
                raise GhosthandError(
                    "INVALID_ARGUMENT", "Local destination must not be a symlink"
                )
            if dest.exists() and not dest.is_file():
                raise GhosthandError(
                    "INVALID_ARGUMENT", "Local destination must be a regular file"
                )

            if not force:
                # Publish atomically without clobbering; fall back to existence check + os.replace where hardlinks are unsupported.
                try:
                    os.link(temp_path, dest)
                except FileExistsError as exc:
                    raise GhosthandError(
                        "TARGET_EXISTS",
                        f"Local destination already exists: {dest} (pass --force to overwrite)",
                    ) from exc
                except (OSError, NotImplementedError):
                    if dest.exists() or dest.is_symlink():
                        raise GhosthandError(
                            "TARGET_EXISTS",
                            f"Local destination already exists: {dest} (pass --force to overwrite)",
                        ) from None
                    try:
                        os.replace(temp_path, dest)
                    except PermissionError as exc:
                        raise GhosthandError(
                            "PERMISSION_DENIED",
                            f"Local file access denied: {dest}",
                        ) from exc
                    except OSError as exc:
                        raise GhosthandError(
                            "IO_ERROR",
                            f"Failed committing local file {dest}: {exc}",
                        ) from exc
                    temp_exists = False
            else:
                try:
                    os.replace(temp_path, dest)
                except PermissionError as exc:
                    raise GhosthandError(
                        "PERMISSION_DENIED",
                        f"Local file access denied: {dest}",
                    ) from exc
                except OSError as exc:
                    raise GhosthandError(
                        "IO_ERROR",
                        f"Failed committing local file {dest}: {exc}",
                    ) from exc
                temp_exists = False
        finally:
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)
            if temp_exists:
                with suppress(OSError):
                    temp_path.unlink()

        return {
            "path": resolved,
            "local_path": str(dest),
            "bytes_transferred": total_bytes,
            "sha256": digest.hexdigest(),
        }

    result = await project._run_idempotent(_op)
    return {**details, **result}


async def upload_file(
    project: ProjectContext,
    details: dict[str, Any],
    local_path: str,
    rel_path: str,
    expected_sha256: str | None = None,
    create_only: bool = False,
) -> dict[str, Any]:
    restrict = project.settings.effective_restrict_to_root
    writable_roots = project.settings.writable_roots
    path = parse_write_path(rel_path, writable_roots, restrict=restrict)
    if path in (PurePosixPath("."), PurePosixPath("/")) or not path.name:
        raise GhosthandError("INVALID_ARGUMENT", "rel_path must name a file")
    details["path"] = str(path if path.is_absolute() else project.settings.root / path)
    if create_only and expected_sha256 is not None:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "create_only and expected_sha256 are mutually exclusive",
        )
    if expected_sha256 is not None and not re.fullmatch(
        r"[0-9a-fA-F]{64}", expected_sha256
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "expected_sha256 must be a 64-digit hexadecimal hash",
        )
    if not local_path or "\0" in local_path or not Path(local_path).is_absolute():
        raise GhosthandError(
            "INVALID_ARGUMENT", "local_path must be an absolute local path"
        )

    src = Path(local_path)
    try:
        src_stat = src.stat()
    except FileNotFoundError as exc:
        raise GhosthandError(
            "PATH_NOT_FOUND", f"Local source file does not exist: {src}"
        ) from exc
    except PermissionError as exc:
        raise GhosthandError(
            "PERMISSION_DENIED", f"Local file access denied: {src}"
        ) from exc
    except OSError as exc:
        raise GhosthandError(
            "IO_ERROR", f"Cannot access local source file {src}: {exc}"
        ) from exc
    if not S_ISREG(src_stat.st_mode):
        raise GhosthandError(
            "INVALID_ARGUMENT", f"Local source must be a regular file: {src}"
        )

    async with project._write_lock, project._session() as (_, sftp, root):
        details["path"] = str(path if path.is_absolute() else root / path)
        if expected_sha256 is None:
            parent = await _resolve_write_parent(
                sftp,
                root,
                path,
                writable_roots,
                restrict=restrict,
                create_parents=True,
            )
        else:
            # Optimistic-locked writes target an existing file; never create parent directories on a missing path.
            try:
                parent = await _resolve_write_parent(
                    sftp,
                    root,
                    path,
                    writable_roots,
                    restrict=restrict,
                    create_parents=False,
                )
            except MISSING_PATH:
                raise GhosthandError(
                    "SHA256_CONFLICT",
                    "SHA-256 conflict: destination has changed or is missing",
                    current_sha256=None,
                ) from None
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
        if expected_sha256 is not None:
            current_sha256 = None
            if existing is not None:
                current_digest = sha256()
                async with sftp.open(destination, "rb") as remote_existing:
                    while chunk := await remote_existing.read(_SFTP_READ_SIZE):
                        current_digest.update(bytes(chunk))
                current_sha256 = current_digest.hexdigest()
            if current_sha256 != expected_sha256.lower():
                raise GhosthandError(
                    "SHA256_CONFLICT",
                    "SHA-256 conflict: destination has changed or is missing",
                    current_sha256=current_sha256,
                )

        try:
            local_file = await anyio.open_file(src, "rb")
        except FileNotFoundError as exc:
            raise GhosthandError(
                "PATH_NOT_FOUND", f"Local source file does not exist: {src}"
            ) from exc
        except PermissionError as exc:
            raise GhosthandError(
                "PERMISSION_DENIED", f"Local file access denied: {src}"
            ) from exc
        except OSError as exc:
            raise GhosthandError(
                "IO_ERROR", f"Cannot open local source file {src}: {exc}"
            ) from exc

        temporary = str(parent / f".ssh-mcp-{uuid4().hex}.tmp")
        created = False
        digest = sha256()
        total_bytes = 0
        try:
            try:
                async with sftp.open(
                    temporary, "xb", attrs=asyncssh.SFTPAttrs(permissions=0o600)
                ) as remote_file:
                    created = True
                    while True:
                        try:
                            chunk = await local_file.read(_SFTP_READ_SIZE)
                        except OSError as exc:
                            raise GhosthandError(
                                "IO_ERROR",
                                f"Failed reading local source file {src}: {exc}",
                            ) from exc
                        if not chunk:
                            break
                        if await remote_file.write(chunk) != len(chunk):
                            raise GhosthandError("IO_ERROR", "Incomplete SFTP write")
                        digest.update(chunk)
                        total_bytes += len(chunk)
                    await _apply_staged_metadata(sftp, remote_file, temporary, existing)
            finally:
                with anyio.move_on_after(3, shield=True), suppress(OSError):
                    await local_file.aclose()
            atomic_method = await _commit_staged_file(
                sftp,
                temporary,
                destination,
                existing=existing,
                create_only=create_only,
            )
            created = atomic_method == "hardlink"
        finally:
            if created:
                # Shield temp cleanup so task cancellation after staging does not orphan remote .tmp files.
                with anyio.move_on_after(3, shield=True), suppress(*FS_ERRORS):
                    await sftp.remove(temporary)

    return {
        **details,
        "path": destination,
        "local_path": str(src),
        "bytes_transferred": total_bytes,
        "sha256": digest.hexdigest(),
        "atomic_method": atomic_method,
    }
