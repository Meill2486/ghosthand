"""One-way incremental local-to-remote directory sync with SHA-256 diffing and atomic replacement."""

from __future__ import annotations

import asyncio
import base64
import errno
import fnmatch
import json
import os
import re
import shlex
import stat
import struct
import threading
import zlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Any, TypeVar, cast
from uuid import uuid4

import anyio
import anyio.to_thread
import asyncssh
from asyncssh.constants import (
    FILEXFER_TYPE_DIRECTORY,
    FILEXFER_TYPE_REGULAR,
    FILEXFER_TYPE_SYMLINK,
)

from . import events
from .backend import (
    DirEntry,
    ProjectContext,
    RemoteConnection,
    RemoteFileSystem,
)
from .errors import (
    EXISTS_ERRORS,
    FS_ERRORS,
    MISSING_PATH,
    NOT_A_DIRECTORY,
    RECONNECT_ERRORS,
    UNSUPPORTED_ERRORS,
    GhosthandError,
)
from .exec_output import drain_stream
from .remote_files import (
    _SFTP_READ_SIZE,
    _apply_staged_metadata,
    _canonicalize_roots,
    _commit_staged_file,
    _match_writable_anchor,
    parse_write_path,
    resolve_cwd_path,
)

_PROGRESS_CHUNK_INTERVAL = 1.5
_PROGRESS_FILE_INTERVAL = 1.0
_DEFAULT_SYNC_CONCURRENCY = 4
_MAX_SYNC_CONCURRENCY = 16
_BUNDLE_DIRS_BATCH = 500
_BUNDLE_MAX_STDERR_BYTES = 16 * 1024
_BUNDLE_HANDSHAKE_TIMEOUT = 15.0
_BUNDLE_IDLE_TIMEOUT = 120.0
_BUNDLE_CLOSE_TIMEOUT = 10.0
_CHOWN_RE = re.compile(r"^(?:[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]*)?|:[A-Za-z0-9_.-]+)$")

_T = TypeVar("_T")
_R = TypeVar("_R")

_REMOTE_MANIFEST_PY = """
import hashlib, json, os, stat, sys
root = sys.argv[2]
raw_in = sys.stdin.read().strip()
expected = json.loads(raw_in) if raw_in else None
files = {}
dirs = []
def _raise_err(err):
    raise err
for cur, dirnames, filenames in os.walk(root, topdown=True, followlinks=False, onerror=_raise_err):
    rel_cur = os.path.relpath(cur, root)
    rel_cur = "" if rel_cur == "." else rel_cur.replace(os.sep, "/")
    keep_dirs = []
    for d in dirnames:
        full = os.path.join(cur, d)
        rel = f"{rel_cur}/{d}" if rel_cur else d
        st = os.lstat(full)
        if stat.S_ISLNK(st.st_mode):
            files[rel] = {"type": "symlink", "size": st.st_size, "sha256": None}
        else:
            dirs.append(rel)
            keep_dirs.append(d)
    dirnames[:] = keep_dirs
    for fn in filenames:
        full = os.path.join(cur, fn)
        rel = f"{rel_cur}/{fn}" if rel_cur else fn
        st = os.lstat(full)
        if stat.S_ISLNK(st.st_mode):
            files[rel] = {"type": "symlink", "size": st.st_size, "sha256": None}
        elif stat.S_ISREG(st.st_mode):
            digest = None
            if expected is None or expected.get(rel) == st.st_size:
                h = hashlib.sha256()
                with open(full, "rb") as fh:
                    while True:
                        chunk = fh.read(262144)
                        if not chunk:
                            break
                        h.update(chunk)
                digest = h.hexdigest()
            files[rel] = {"type": "file", "size": st.st_size, "sha256": digest}
        else:
            files[rel] = {"type": "other", "size": st.st_size, "sha256": None}
print(json.dumps({"files": files, "dirs": dirs}, ensure_ascii=True))
""".strip()
_REMOTE_MANIFEST_B64 = base64.b64encode(_REMOTE_MANIFEST_PY.encode("utf-8")).decode(
    "ascii"
)
_REMOTE_MANIFEST_SH = (
    'command -v python3 >/dev/null 2>&1 || exit 127; '
    'exec python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]))" "$1" "$2"'
)

_REMOTE_CHOWN_PY = """
import subprocess, sys
owner = sys.argv[2]
paths = [p for p in sys.stdin.buffer.read().split(b"\\0") if p]
batch = []
batch_bytes = 0
for p in paths:
    if batch and (len(batch) >= 500 or batch_bytes + len(p) + 1 > 32768):
        rc = subprocess.call(["chown", "-h", "--", owner, *batch])
        if rc != 0:
            sys.exit(rc)
        batch = []
        batch_bytes = 0
    batch.append(p)
    batch_bytes += len(p) + 1
if batch:
    rc = subprocess.call(["chown", "-h", "--", owner, *batch])
    if rc != 0:
        sys.exit(rc)
""".strip()
_REMOTE_CHOWN_B64 = base64.b64encode(_REMOTE_CHOWN_PY.encode("utf-8")).decode("ascii")
_REMOTE_CHOWN_SH = (
    'if command -v python3 >/dev/null 2>&1; then '
    'exec python3 -c "import base64,sys; exec(base64.b64decode(sys.argv[1]))" "$1" "$2"; '
    'elif command -v xargs >/dev/null 2>&1; then '
    'exec xargs -0 chown -h -- "$2"; '
    "else exit 127; fi"
)

_REMOTE_BUNDLE_PY = r"""
import ctypes, errno, json, os, stat, struct, sys, uuid

_AT_FDCWD = -100
_RENAME_NOREPLACE = 1

class _SyncErr(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message

def _emit(prefix, payload=None):
    if payload is None:
        line = prefix.encode("ascii") + b"\n"
    else:
        body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        line = prefix.encode("ascii") + b" " + body + b"\n"
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()

def _is_safe_rel(rel):
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or "\0" in rel:
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))

def _load_renameat2():
    if sys.platform != "linux":
        return None
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        fn = libc.renameat2
    except (OSError, AttributeError):
        return None
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    return fn

def _parse_chown(spec):
    if not spec:
        return None
    try:
        import grp, pwd
    except ImportError:
        raise _SyncErr("IO_ERROR", f"chown {spec} failed: pwd/grp unavailable on remote host")
    if ":" in spec:
        user_part, group_part = spec.split(":", 1)
        has_colon = True
    else:
        user_part, group_part = spec, ""
        has_colon = False
    uid = -1
    gid = -1
    login_gid = None
    if user_part:
        try:
            pw = pwd.getpwnam(user_part)
            uid = pw.pw_uid
            login_gid = pw.pw_gid
        except KeyError:
            if user_part.isascii() and user_part.isdigit():
                uid = int(user_part)
                if has_colon and not group_part:
                    try:
                        login_gid = pwd.getpwuid(uid).pw_gid
                    except KeyError:
                        raise _SyncErr("INVALID_ARGUMENT", f"chown {spec} failed: unknown user {user_part}")
            else:
                raise _SyncErr("INVALID_ARGUMENT", f"chown {spec} failed: unknown user {user_part}")
    if has_colon:
        if group_part:
            try:
                gid = grp.getgrnam(group_part).gr_gid
            except KeyError:
                if group_part.isascii() and group_part.isdigit():
                    gid = int(group_part)
                else:
                    raise _SyncErr("INVALID_ARGUMENT", f"chown {spec} failed: unknown group {group_part}")
        elif user_part:
            if login_gid is None:
                raise _SyncErr("INVALID_ARGUMENT", f"chown {spec} failed: cannot determine login group for {user_part}")
            gid = login_gid
    return (uid, gid)

def _validate_target(target_dir):
    if not target_dir or "\0" in target_dir or not os.path.isabs(target_dir):
        raise _SyncErr("INVALID_ARGUMENT", "Remote sync destination must be an absolute path")
    cur = target_dir
    depth = 0
    while True:
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            parent = os.path.dirname(cur)
            if parent == cur:
                raise _SyncErr("PATH_NOT_FOUND", "Remote sync parent directory does not exist")
            cur = parent
            depth += 1
            continue
        if stat.S_ISLNK(st.st_mode) and depth == 0:
            raise _SyncErr("INVALID_ARGUMENT", "Remote sync destination must not be a symlink")
        if not stat.S_ISDIR(st.st_mode):
            raise _SyncErr("NOT_A_DIRECTORY", "Remote sync destination or parent is not a directory")
        break

_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_USE_DIR_FD = (
    os.name != "nt"
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.lstat in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.replace in os.supports_dir_fd
    and os.link in os.supports_dir_fd
)

def _open_dir_nofollow(path, *, dir_fd=None, label=None):
    shown = label or path
    try:
        if dir_fd is None:
            return os.open(path, _DIR_OPEN_FLAGS)
        return os.open(path, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        raise _SyncErr("PATH_NOT_FOUND", f"Remote parent directory does not exist: {shown}")
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is a symlink, not a directory: {shown}")
        if exc.errno == errno.ENOTDIR:
            raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is not a directory: {shown}")
        raise

def _ensure_target_root(target_dir, created_dirs):
    missing = []
    cur = target_dir
    while True:
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            parent = os.path.dirname(cur)
            if parent == cur:
                raise _SyncErr("PATH_NOT_FOUND", "Remote sync parent directory does not exist")
            missing.append(cur)
            cur = parent
            continue
        if stat.S_ISLNK(st.st_mode) and not missing:
            raise _SyncErr("INVALID_ARGUMENT", "Remote sync destination must not be a symlink")
        if not stat.S_ISDIR(st.st_mode):
            raise _SyncErr("NOT_A_DIRECTORY", "Remote sync destination or parent is not a directory")
        break
    for directory in reversed(missing):
        try:
            os.mkdir(directory)
            created_dirs.append(directory)
        except FileExistsError:
            st = os.lstat(directory)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise _SyncErr("NOT_A_DIRECTORY", "Remote sync destination is not a directory")
    if _USE_DIR_FD:
        try:
            return os.open(target_dir, _DIR_OPEN_FLAGS)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _SyncErr("INVALID_ARGUMENT", "Remote sync destination must not be a symlink")
            if exc.errno == errno.ENOTDIR:
                raise _SyncErr("NOT_A_DIRECTORY", "Remote sync destination is not a directory")
            raise
    return None

def _ensure_dir_no_symlinks(target_dir, root_fd, rel_dir, created_dirs, created_rel_dirs):
    if not _is_safe_rel(rel_dir):
        raise _SyncErr("INVALID_ARGUMENT", f"Unsafe relative directory path: {rel_dir}")
    if _USE_DIR_FD and root_fd is not None:
        cur_fd = os.dup(root_fd)
        rel_acc = ""
        try:
            for part in rel_dir.split("/"):
                rel_acc = f"{rel_acc}/{part}" if rel_acc else part
                nxt_path = os.path.join(target_dir, rel_acc)
                try:
                    nxt_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, dir_fd=cur_fd)
                        created_dirs.append(nxt_path)
                        created_rel_dirs.append(rel_acc)
                    except FileExistsError:
                        pass
                    nxt_fd = _open_dir_nofollow(part, dir_fd=cur_fd, label=nxt_path)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is a symlink, not a directory: {nxt_path}")
                    if exc.errno == errno.ENOTDIR:
                        raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is not a directory: {nxt_path}")
                    raise
                os.close(cur_fd)
                cur_fd = nxt_fd
        finally:
            os.close(cur_fd)
        return

    cur = target_dir
    rel_acc = ""
    for part in rel_dir.split("/"):
        rel_acc = f"{rel_acc}/{part}" if rel_acc else part
        nxt = os.path.join(cur, part)
        try:
            st = os.lstat(nxt)
        except FileNotFoundError:
            try:
                os.mkdir(nxt)
                created_dirs.append(nxt)
                created_rel_dirs.append(rel_acc)
            except FileExistsError:
                st = os.lstat(nxt)
                if not stat.S_ISDIR(st.st_mode):
                    raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is not a directory: {nxt}")
        else:
            if stat.S_ISLNK(st.st_mode):
                raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is a symlink, not a directory: {nxt}")
            if not stat.S_ISDIR(st.st_mode):
                raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is not a directory: {nxt}")
        cur = nxt

def _open_parent_dir_fd(target_dir, root_fd, parts):
    cur_fd = os.dup(root_fd)
    rel_acc = ""
    try:
        for part in parts:
            rel_acc = f"{rel_acc}/{part}" if rel_acc else part
            nxt_fd = _open_dir_nofollow(part, dir_fd=cur_fd, label=os.path.join(target_dir, rel_acc))
            os.close(cur_fd)
            cur_fd = nxt_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise

def _verify_parent_no_symlinks(target_dir, parts):
    cur = target_dir
    for part in parts:
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            raise _SyncErr("PATH_NOT_FOUND", f"Remote parent directory does not exist: {cur}")
        if stat.S_ISLNK(st.st_mode):
            raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is a symlink, not a directory: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise _SyncErr("INVALID_ARGUMENT", f"Remote path segment is not a directory: {cur}")
    return cur

def _read_exact(stdin, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = stdin.read(n - len(buf))
        if not chunk:
            raise EOFError("Unexpected EOF in sync stream")
        buf.extend(chunk)
    return bytes(buf)

def _write_all(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        step = os.write(fd, view[written:])
        if step <= 0:
            raise OSError("Incomplete write to temporary file")
        written += step

def _commit_new_atomic(tmp_ref, dest_ref, *, pfd, renameat2, unsupported_errnos, rel):
    try:
        if pfd is not None:
            os.link(tmp_ref, dest_ref, src_dir_fd=pfd, dst_dir_fd=pfd)
        else:
            os.link(tmp_ref, dest_ref)
    except FileExistsError:
        raise _SyncErr("TARGET_EXISTS", f"Destination already exists: {rel}")
    except OSError as exc:
        if exc.errno not in unsupported_errnos:
            raise
    else:
        if pfd is not None:
            os.unlink(tmp_ref, dir_fd=pfd)
        else:
            os.unlink(tmp_ref)
        return
    if renameat2 is None:
        raise _SyncErr("ATOMIC_UNSUPPORTED", "Server does not support atomic non-overwriting file creation")
    dir_arg = _AT_FDCWD if pfd is None else pfd
    ctypes.set_errno(0)
    rc = renameat2(dir_arg, os.fsencode(tmp_ref), dir_arg, os.fsencode(dest_ref), _RENAME_NOREPLACE)
    if rc == 0:
        return
    err = ctypes.get_errno()
    if err == errno.EEXIST:
        raise _SyncErr("TARGET_EXISTS", f"Destination already exists: {rel}")
    if err in unsupported_errnos or err == errno.EINVAL:
        raise _SyncErr("ATOMIC_UNSUPPORTED", "Server does not support atomic non-overwriting file creation")
    raise OSError(err, os.strerror(err))

def _main():
    target_dir = sys.argv[2]
    chown_spec = sys.argv[3]
    mode_arg = sys.argv[4]
    explicit_mode = int(mode_arg) if mode_arg else None
    chown_ids = _parse_chown(chown_spec)
    _validate_target(target_dir)
    renameat2 = _load_renameat2()
    _emit("READY")

    stdin = sys.stdin.buffer
    created_dirs = []
    created_rel_dirs = []
    target_ensured = False
    root_fd = None
    committed = 0
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    enotsup = getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)
    unsupported_errnos = {errno.EPERM, errno.EOPNOTSUPP, enotsup, errno.ENOSYS, errno.EXDEV, errno.EMLINK}
    chown_ignore_errnos = {errno.EPERM, errno.EOPNOTSUPP, enotsup, errno.EINVAL, errno.ENOSYS}
    chmod_ignore_errnos = {errno.EOPNOTSUPP, enotsup, errno.ENOSYS}

    try:
        while True:
            raw_len = _read_exact(stdin, 4)
            (header_len,) = struct.unpack(">I", raw_len)
            if header_len == 0:
                break
            if header_len > 64 * 1024 * 1024:
                raise _SyncErr("INVALID_ARGUMENT", "Sync frame header exceeds size limit")
            header = json.loads(_read_exact(stdin, header_len).decode("utf-8"))
            if header.get("op") == "dirs":
                if not target_ensured:
                    root_fd = _ensure_target_root(target_dir, created_dirs)
                    target_ensured = True
                for rel_dir in header.get("dirs") or []:
                    _ensure_dir_no_symlinks(target_dir, root_fd, rel_dir, created_dirs, created_rel_dirs)
                continue

            if not target_ensured:
                root_fd = _ensure_target_root(target_dir, created_dirs)
                target_ensured = True

            rel = header.get("rel")
            size = header.get("size")
            is_new = bool(header.get("is_new"))
            is_exec = bool(header.get("is_exec"))
            if not _is_safe_rel(rel) or isinstance(size, bool) or not isinstance(size, int) or size < 0:
                raise _SyncErr("INVALID_ARGUMENT", f"Invalid sync file frame header for {rel!r}")

            parts = rel.split("/")
            leaf = parts[-1]
            pfd = None
            try:
                if _USE_DIR_FD and root_fd is not None:
                    pfd = _open_parent_dir_fd(target_dir, root_fd, parts[:-1])
                    dest_ref = leaf
                    tmp_ref = f".ssh-mcp-{uuid.uuid4().hex}.tmp"
                else:
                    parent_dir = _verify_parent_no_symlinks(target_dir, parts[:-1])
                    dest_ref = os.path.join(parent_dir, leaf)
                    tmp_ref = os.path.join(parent_dir, f".ssh-mcp-{uuid.uuid4().hex}.tmp")

                existing = None
                try:
                    existing = os.lstat(dest_ref, dir_fd=pfd) if pfd is not None else os.lstat(dest_ref)
                except FileNotFoundError:
                    existing = None

                if is_new and existing is not None:
                    raise _SyncErr("TARGET_EXISTS", f"Destination already exists: {rel}")
                if existing is not None and not stat.S_ISREG(existing.st_mode):
                    raise _SyncErr("INVALID_ARGUMENT", f"Existing remote destination must be a regular file: {rel}")

                fd = None
                temp_created = False
                try:
                    fd = os.open(tmp_ref, open_flags, 0o600, dir_fd=pfd) if pfd is not None else os.open(tmp_ref, open_flags, 0o600)
                    temp_created = True
                    remaining = size
                    while remaining > 0:
                        chunk = stdin.read(min(remaining, 262144))
                        if not chunk:
                            raise EOFError("Unexpected EOF in sync stream")
                        _write_all(fd, chunk)
                        remaining -= len(chunk)

                    preserve_chown_ok = True
                    owner_changed = False
                    if chown_ids is not None:
                        req_uid, req_gid = chown_ids
                        if not hasattr(os, "fchown"):
                            raise _SyncErr("IO_ERROR", f"chown {chown_spec} failed: fchown unsupported")
                        if existing is not None and (req_uid == -1 or req_gid == -1):
                            eff_uid = existing.st_uid if req_uid == -1 else req_uid
                            eff_gid = existing.st_gid if req_gid == -1 else req_gid
                            try:
                                os.fchown(fd, eff_uid, eff_gid)
                            except OSError as exc:
                                if exc.errno not in chown_ignore_errnos:
                                    raise
                                preserve_chown_ok = False
                                owner_changed = True
                                try:
                                    os.fchown(fd, req_uid, req_gid)
                                except PermissionError as pexc:
                                    raise _SyncErr("PERMISSION_DENIED", f"chown {chown_spec} failed: {pexc}")
                                except OSError as oexc:
                                    raise _SyncErr("IO_ERROR", f"chown {chown_spec} failed: {oexc}")
                            else:
                                if eff_uid != existing.st_uid or eff_gid != existing.st_gid:
                                    owner_changed = True
                        else:
                            try:
                                os.fchown(fd, req_uid, req_gid)
                            except PermissionError as exc:
                                raise _SyncErr("PERMISSION_DENIED", f"chown {chown_spec} failed: {exc}")
                            except OSError as exc:
                                raise _SyncErr("IO_ERROR", f"chown {chown_spec} failed: {exc}")
                            if existing is not None:
                                final_uid = existing.st_uid if req_uid == -1 else req_uid
                                final_gid = existing.st_gid if req_gid == -1 else req_gid
                                if final_uid != existing.st_uid or final_gid != existing.st_gid:
                                    owner_changed = True
                    elif existing is not None:
                        if hasattr(os, "fchown"):
                            try:
                                os.fchown(fd, existing.st_uid, existing.st_gid)
                            except OSError as exc:
                                if exc.errno in chown_ignore_errnos:
                                    preserve_chown_ok = False
                                else:
                                    raise
                        else:
                            preserve_chown_ok = False

                    if explicit_mode is not None:
                        target_mode = explicit_mode & 0o7777
                    elif existing is not None:
                        target_mode = stat.S_IMODE(existing.st_mode)
                        # Mirror POSIX chown(2): never reinstate inherited setuid/setgid after ownership changes.
                        if owner_changed:
                            target_mode &= ~(stat.S_ISUID | stat.S_ISGID)
                    else:
                        target_mode = 0o755 if is_exec else 0o644

                    if existing is not None and not preserve_chown_ok:
                        target_mode &= ~(stat.S_ISUID | stat.S_ISGID)

                    if hasattr(os, "fchmod"):
                        try:
                            os.fchmod(fd, target_mode)
                        except OSError as exc:
                            if exc.errno not in chmod_ignore_errnos:
                                raise
                        os.close(fd)
                        fd = None
                    else:
                        os.close(fd)
                        fd = None
                        try:
                            os.chmod(tmp_ref, target_mode)
                        except OSError:
                            pass

                    if is_new:
                        _commit_new_atomic(
                            tmp_ref,
                            dest_ref,
                            pfd=pfd,
                            renameat2=renameat2,
                            unsupported_errnos=unsupported_errnos,
                            rel=rel,
                        )
                        temp_created = False
                    else:
                        if pfd is not None:
                            os.replace(tmp_ref, dest_ref, src_dir_fd=pfd, dst_dir_fd=pfd)
                        else:
                            os.replace(tmp_ref, dest_ref)
                        temp_created = False
                finally:
                    if fd is not None:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    if temp_created:
                        try:
                            if pfd is not None:
                                os.unlink(tmp_ref, dir_fd=pfd)
                            else:
                                os.unlink(tmp_ref)
                        except OSError:
                            pass
            finally:
                if pfd is not None:
                    os.close(pfd)

            committed += 1
            _emit("OK", {"rel": rel, "bytes": size})

        if chown_ids is not None:
            req_uid, req_gid = chown_ids
            if _USE_DIR_FD and root_fd is not None and hasattr(os, "fchown"):
                try:
                    os.fchown(root_fd, req_uid, req_gid)
                except PermissionError as exc:
                    raise _SyncErr("PERMISSION_DENIED", f"chown {chown_spec} failed: {exc}")
                except OSError as exc:
                    raise _SyncErr("IO_ERROR", f"chown {chown_spec} failed: {exc}")
                seen_rel = set()
                for rel_dir in created_rel_dirs:
                    if rel_dir in seen_rel:
                        continue
                    seen_rel.add(rel_dir)
                    dfd = _open_parent_dir_fd(target_dir, root_fd, rel_dir.split("/"))
                    try:
                        os.fchown(dfd, req_uid, req_gid)
                    except PermissionError as exc:
                        raise _SyncErr("PERMISSION_DENIED", f"chown {chown_spec} failed: {exc}")
                    except OSError as exc:
                        raise _SyncErr("IO_ERROR", f"chown {chown_spec} failed: {exc}")
                    finally:
                        os.close(dfd)
            else:
                if not hasattr(os, "lchown"):
                    raise _SyncErr("IO_ERROR", f"chown {chown_spec} failed: lchown unsupported")
                seen = set()
                for path in [target_dir, *created_dirs]:
                    if path in seen:
                        continue
                    seen.add(path)
                    try:
                        os.lchown(path, req_uid, req_gid)
                    except PermissionError as exc:
                        raise _SyncErr("PERMISSION_DENIED", f"chown {chown_spec} failed: {exc}")
                    except OSError as exc:
                        raise _SyncErr("IO_ERROR", f"chown {chown_spec} failed: {exc}")
    finally:
        if root_fd is not None:
            try:
                os.close(root_fd)
            except OSError:
                pass

    _emit("DONE", {"files": committed})

try:
    _main()
except _SyncErr as exc:
    _emit("ERR", {"code": exc.code, "message": exc.message})
    sys.exit(2)
except PermissionError as exc:
    _emit("ERR", {"code": "PERMISSION_DENIED", "message": str(exc)})
    sys.exit(2)
except Exception as exc:
    _emit("ERR", {"code": "IO_ERROR", "message": f"{type(exc).__name__}: {exc}"})
    sys.exit(2)
""".strip()
_REMOTE_BUNDLE_B64 = base64.b64encode(
    zlib.compress(_REMOTE_BUNDLE_PY.encode("utf-8"), 9)
).decode("ascii")
_REMOTE_BUNDLE_SH = (
    'command -v python3 >/dev/null 2>&1 || exit 127; '
    'exec python3 -c "import base64,sys,zlib; exec(zlib.decompress(base64.b64decode(sys.argv[1])))" "$1" "$2" "$3" "$4"'
)


@dataclass(frozen=True)
class _LocalEntry:
    rel_path: str
    local_path: Path
    size: int
    sha256: str
    is_executable: bool


@dataclass(frozen=True)
class _RemoteEntry:
    type: str
    size: int | None
    sha256: str | None


def _glob_match_parts(path_parts: list[str], pat_parts: list[str]) -> bool:
    """Match POSIX path segments against glob segments with '**' multi-segment support."""
    n, m = len(path_parts), len(pat_parts)
    dp = [[False] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = True
    for j in range(1, m + 1):
        if pat_parts[j - 1] == "**":
            dp[0][j] = dp[0][j - 1]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if pat_parts[j - 1] == "**":
                dp[i][j] = dp[i][j - 1] or dp[i - 1][j]
            elif fnmatch.fnmatchcase(path_parts[i - 1], pat_parts[j - 1]):
                dp[i][j] = dp[i - 1][j - 1]
    return dp[n][m]


def _matches_exclude(rel_posix: str, is_dir: bool, patterns: list[str]) -> bool:
    """Return True if a relative POSIX path (or any ancestor directory) matches an exclude glob."""
    if not patterns:
        return False
    parts = rel_posix.split("/")
    for raw in patterns:
        pat = raw.replace("\\", "/").lstrip("/").removeprefix("./")
        dir_only = pat.endswith("/")
        pat = pat.rstrip("/")
        if not pat:
            continue
        if "/" not in pat:
            if dir_only:
                if (is_dir and fnmatch.fnmatchcase(parts[-1], pat)) or any(
                    fnmatch.fnmatchcase(seg, pat) for seg in parts[:-1]
                ):
                    return True
            elif any(fnmatch.fnmatchcase(seg, pat) for seg in parts):
                return True
            continue
        pat_parts = pat.split("/")
        if dir_only:
            upper = len(parts) if is_dir else len(parts) - 1
            for end in range(1, upper + 1):
                if _glob_match_parts(parts[:end], pat_parts):
                    return True
        else:
            for end in range(1, len(parts) + 1):
                if _glob_match_parts(parts[:end], pat_parts):
                    return True
    return False


class _ScanCancelled(Exception):
    """Internal signal that a local sync scan was cooperatively cancelled."""


def _hash_local_file(
    path: Path, *, cancel_event: threading.Event | None = None
) -> str:
    digest = sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_SFTP_READ_SIZE):
            if cancel_event is not None and cancel_event.is_set():
                raise _ScanCancelled
            digest.update(chunk)
    return digest.hexdigest()


def _is_safe_rel_path(rel: str) -> bool:
    """Validate that a manifest entry is a normalized relative POSIX path with no traversal segments."""
    if not rel or rel.startswith("/") or "\\" in rel or "\0" in rel:
        return False
    parts = rel.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _is_reparse_or_symlink(
    entry: os.DirEntry[str], st: os.stat_result | None = None
) -> bool:
    if entry.is_symlink():
        return True
    if os.name == "nt":
        isjunction = getattr(os.path, "isjunction", None)
        if callable(isjunction) and isjunction(entry.path):
            return True
        if st is not None:
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & reparse_flag:
                return True
    return False


def _scan_local_dir(
    src_root: Path,
    excludes: list[str],
    cancel_event: threading.Event | None = None,
) -> tuple[dict[str, _LocalEntry], set[str], int]:
    """Walk src_root without following symlinks/junctions and hash every included regular file."""
    files: dict[str, _LocalEntry] = {}
    dirs: set[str] = set()
    skipped_symlinks = 0

    def _walk(current: Path, rel_prefix: str) -> None:
        nonlocal skipped_symlinks
        if cancel_event is not None and cancel_event.is_set():
            raise _ScanCancelled
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except PermissionError as exc:
            raise GhosthandError(
                "PERMISSION_DENIED", f"Local directory access denied: {current}"
            ) from exc
        except OSError as exc:
            raise GhosthandError(
                "IO_ERROR", f"Cannot scan local directory {current}: {exc}"
            ) from exc
        for entry in entries:
            if cancel_event is not None and cancel_event.is_set():
                raise _ScanCancelled
            name = entry.name
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if _is_reparse_or_symlink(entry):
                if not _matches_exclude(rel, False, excludes):
                    skipped_symlinks += 1
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except PermissionError as exc:
                raise GhosthandError(
                    "PERMISSION_DENIED", f"Local file access denied: {entry.path}"
                ) from exc
            except OSError as exc:
                raise GhosthandError(
                    "IO_ERROR", f"Cannot stat local path {entry.path}: {exc}"
                ) from exc
            if _is_reparse_or_symlink(entry, st):
                if not _matches_exclude(rel, False, excludes):
                    skipped_symlinks += 1
                continue
            if stat.S_ISDIR(st.st_mode):
                if _matches_exclude(rel, True, excludes):
                    continue
                dirs.add(rel)
                _walk(Path(entry.path), rel)
            elif stat.S_ISREG(st.st_mode):
                if _matches_exclude(rel, False, excludes):
                    continue
                entry_path = Path(entry.path)
                try:
                    file_hash = _hash_local_file(entry_path, cancel_event=cancel_event)
                except _ScanCancelled:
                    raise
                except PermissionError as exc:
                    raise GhosthandError(
                        "PERMISSION_DENIED", f"Local file access denied: {entry_path}"
                    ) from exc
                except OSError as exc:
                    raise GhosthandError(
                        "IO_ERROR", f"Cannot read local file {entry_path}: {exc}"
                    ) from exc
                is_exec = False if os.name == "nt" else bool(st.st_mode & 0o111)
                files[rel] = _LocalEntry(
                    rel_path=rel,
                    local_path=entry_path,
                    size=st.st_size,
                    sha256=file_hash,
                    is_executable=is_exec,
                )

    _walk(src_root, "")
    return files, dirs, skipped_symlinks


async def _validate_missing_relative_target(
    sftp: RemoteFileSystem,
    root: PurePosixPath,
    rel_target: PurePosixPath,
) -> tuple[PurePosixPath, bool]:
    """Validate every existing prefix of a relative target path without creating directories."""
    current = root
    parts = [p for p in rel_target.parts if p not in ("", ".")]
    for index, part in enumerate(parts):
        next_path = current / part
        try:
            attrs = await sftp.lstat(str(next_path))
        except MISSING_PATH:
            remaining = PurePosixPath(*parts[index:])
            return current / remaining, False
        if attrs.type == FILEXFER_TYPE_SYMLINK:
            if index == len(parts) - 1:
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    "Remote sync destination must not be a symlink",
                )
            try:
                target = PurePosixPath(await sftp.realpath(str(next_path)))
            except MISSING_PATH:
                raise GhosthandError(
                    "NOT_A_DIRECTORY",
                    "Remote sync parent path component is not a directory",
                ) from None
            if not target.is_relative_to(root) or ".." in target.parts:
                raise GhosthandError(
                    "PATH_OUTSIDE_ROOT", "Path resolves outside allowed root"
                )
            try:
                target_attrs = await sftp.stat(str(target))
            except MISSING_PATH:
                raise GhosthandError(
                    "NOT_A_DIRECTORY",
                    "Remote sync parent path component is not a directory",
                ) from None
            if target_attrs.type != FILEXFER_TYPE_DIRECTORY:
                raise GhosthandError(
                    "NOT_A_DIRECTORY",
                    "Remote sync parent path component is not a directory",
                )
            current = target
            continue
        if attrs.type != FILEXFER_TYPE_DIRECTORY:
            if index == len(parts) - 1:
                raise GhosthandError(
                    "NOT_A_DIRECTORY",
                    "Remote sync destination is not a directory",
                )
            raise GhosthandError(
                "NOT_A_DIRECTORY",
                "Remote sync parent path component is not a directory",
            )
        current = next_path
    return current, True


async def _resolve_sync_target(
    sftp: RemoteFileSystem,
    root: PurePosixPath,
    parsed: PurePosixPath,
    writable_roots: tuple[PurePosixPath, ...],
    *,
    restrict: bool,
) -> tuple[PurePosixPath, bool]:
    """Validate remote sync destination without mutating remote state; return (target_dir, exists)."""
    if parsed in (PurePosixPath("."), PurePosixPath("/")) or not parsed.name:
        resolved, _ = await resolve_cwd_path(
            sftp, root, writable_roots, str(parsed), restrict=restrict
        )
        attrs = await sftp.stat(str(resolved))
        if attrs.type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "NOT_A_DIRECTORY", "Remote sync destination is not a directory"
            )
        return resolved, True

    if not parsed.is_absolute():
        return await _validate_missing_relative_target(sftp, root, parsed)

    if not restrict:
        try:
            parent = PurePosixPath(await sftp.realpath(str(parsed.parent)))
            if not parent.is_absolute() or ".." in parent.parts:
                raise GhosthandError(
                    "PATH_OUTSIDE_ROOT", "Path resolved to an invalid target"
                )
            parent_attrs = await sftp.stat(str(parent))
        except NOT_A_DIRECTORY:
            raise GhosthandError(
                "NOT_A_DIRECTORY",
                "Remote sync parent path component is not a directory",
            ) from None
        except MISSING_PATH:
            # OpenSSH SFTP realpath may succeed for a single missing trailing component, so both
            # realpath() and stat() MISSING_PATH fall back to walking up to the longest existing ancestor.
            for ancestor in parsed.parents:
                try:
                    cand = PurePosixPath(await sftp.realpath(str(ancestor)))
                    attrs = await sftp.stat(str(cand))
                except MISSING_PATH:
                    continue
                except NOT_A_DIRECTORY:
                    raise GhosthandError(
                        "NOT_A_DIRECTORY",
                        "Remote sync parent path component is not a directory",
                    ) from None
                if not cand.is_absolute() or ".." in cand.parts:
                    raise GhosthandError(
                        "PATH_OUTSIDE_ROOT", "Path resolved to an invalid target"
                    )
                if attrs.type != FILEXFER_TYPE_DIRECTORY:
                    raise GhosthandError(
                        "NOT_A_DIRECTORY",
                        "Remote sync parent path component is not a directory",
                    )
                return cand / parsed.relative_to(ancestor), False
            raise GhosthandError(
                "PATH_NOT_FOUND", "Parent directory does not exist"
            ) from None

        if parent_attrs.type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "NOT_A_DIRECTORY",
                "Remote sync parent path component is not a directory",
            )
        candidate = parent / parsed.name
        try:
            attrs = await sftp.lstat(str(candidate))
        except MISSING_PATH:
            return candidate, False
        if attrs.type == FILEXFER_TYPE_SYMLINK:
            raise GhosthandError(
                "INVALID_ARGUMENT", "Remote sync destination must not be a symlink"
            )
        if attrs.type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "NOT_A_DIRECTORY", "Remote sync destination is not a directory"
            )
        return candidate, True

    # Absolute path with restrict=True: allow configured writable roots and descendants.
    canonical_roots = await _canonicalize_roots(sftp, writable_roots)
    # Direct match on a configured writable root (reject arbitrary terminal symlinks inside a writable root pointing back to the root).
    is_configured_root = parsed in writable_roots
    if not is_configured_root:
        with suppress(*MISSING_PATH, *NOT_A_DIRECTORY):
            self_lstat = await sftp.lstat(str(parsed))
            if self_lstat.type == FILEXFER_TYPE_SYMLINK:
                raise GhosthandError(
                    "INVALID_ARGUMENT", "Remote sync destination must not be a symlink"
                )
    try:
        resolved_self = PurePosixPath(await sftp.realpath(str(parsed)))
    except MISSING_PATH + NOT_A_DIRECTORY:
        resolved_self = None
    if resolved_self is not None and any(
        resolved_self == canonical for canonical in canonical_roots
    ):
        attrs = await sftp.stat(str(resolved_self))
        if attrs.type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "NOT_A_DIRECTORY", "Remote sync destination is not a directory"
            )
        return resolved_self, True

    matched = await _match_writable_anchor(sftp, parsed, canonical_roots)
    if matched is None:
        raise GhosthandError(
            "PATH_OUTSIDE_ROOT",
            "Path resolves outside REMOTE_PROJECT_ROOT and SSH_WRITABLE_ROOTS",
        )
    anchor, rel_target = matched
    return await _validate_missing_relative_target(sftp, anchor, rel_target)


async def _ensure_dir_no_symlinks(
    sftp: RemoteFileSystem,
    base: PurePosixPath,
    rel_dir: str,
    created_dirs: list[str],
) -> None:
    """Ensure base / rel_dir exists, creating missing segments while rejecting any symlink segment."""
    current = base
    for part in PurePosixPath(rel_dir).parts:
        if part in ("", "."):
            continue
        next_path = current / part
        next_str = str(next_path)
        try:
            attrs = await sftp.lstat(next_str)
            if attrs.type == FILEXFER_TYPE_SYMLINK:
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    f"Remote path segment is a symlink, not a directory: {next_str}",
                )
            if attrs.type != FILEXFER_TYPE_DIRECTORY:
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    f"Remote path segment is not a directory: {next_str}",
                )
        except MISSING_PATH:
            try:
                await sftp.mkdir(next_str)
                created_dirs.append(next_str)
            except EXISTS_ERRORS + (asyncssh.SFTPFailure,):
                attrs = await sftp.lstat(next_str)
                if attrs.type != FILEXFER_TYPE_DIRECTORY:
                    raise GhosthandError(
                        "INVALID_ARGUMENT",
                        f"Remote path segment is not a directory: {next_str}",
                    ) from None
        current = next_path


async def _ensure_target_root(
    sftp: RemoteFileSystem,
    target_dir: PurePosixPath,
    created_dirs: list[str],
) -> None:
    """Create missing trailing segments of target_dir from its longest existing ancestor."""
    missing: list[PurePosixPath] = []
    cur = target_dir
    while True:
        try:
            attrs = await sftp.lstat(str(cur))
        except MISSING_PATH:
            if cur == cur.parent:
                raise GhosthandError(
                    "PATH_NOT_FOUND", "Remote sync parent directory does not exist"
                ) from None
            missing.append(cur)
            cur = cur.parent
            continue
        if attrs.type == FILEXFER_TYPE_SYMLINK and not missing:
            raise GhosthandError(
                "INVALID_ARGUMENT", "Remote sync destination must not be a symlink"
            )
        if attrs.type != FILEXFER_TYPE_DIRECTORY:
            raise GhosthandError(
                "NOT_A_DIRECTORY",
                "Remote sync destination or parent is not a directory",
            )
        break
    for directory in reversed(missing):
        dir_str = str(directory)
        try:
            await sftp.mkdir(dir_str)
            created_dirs.append(dir_str)
        except EXISTS_ERRORS + (asyncssh.SFTPFailure,):
            attrs = await sftp.lstat(dir_str)
            if attrs.type != FILEXFER_TYPE_DIRECTORY:
                raise GhosthandError(
                    "NOT_A_DIRECTORY",
                    "Remote sync destination is not a directory",
                ) from None


async def _probe_remote_manifest(
    connection: RemoteConnection,
    sftp: RemoteFileSystem,
    target_dir: str,
    local_files: dict[str, _LocalEntry],
) -> tuple[dict[str, _RemoteEntry], set[str]]:
    """Collect remote file types/sizes/hashes and directory set in one round-trip, falling back to SFTP."""
    run_fn: Any = getattr(connection, "run", None)
    if run_fn is not None:
        clean_path = getattr(connection, "clean_path", None)
        path_prefix = (
            f"PATH={shlex.quote(clean_path)} "
            if isinstance(clean_path, str) and clean_path
            else ""
        )
        cmd = (
            f"{path_prefix}/bin/sh -c {shlex.quote(_REMOTE_MANIFEST_SH)} "
            f"_ {shlex.quote(_REMOTE_MANIFEST_B64)} {shlex.quote(target_dir)}"
        )
        expected_sizes = json.dumps(
            {rel: entry.size for rel, entry in local_files.items()},
            separators=(",", ":"),
        )
        try:
            if isinstance(connection, asyncssh.SSHClientConnection):
                # Manage real AsyncSSH manifest processes explicitly so dry-run cancellation closes the channel.
                proc = await connection.create_process(
                    cmd, request_pty=False, encoding="utf-8", errors="replace"
                )
                try:
                    proc.stdin.write(expected_sizes)
                    await drain_stream(proc.stdin)
                    proc.stdin.write_eof()
                    stdout_text, _ = await proc.communicate()
                    completed: Any = type(
                        "_ManifestCompleted",
                        (),
                        {"exit_status": proc.exit_status, "stdout": stdout_text},
                    )()
                finally:
                    await _close_process(proc)
            else:
                completed = await run_fn(cmd, input=expected_sizes, encoding="utf-8")
        except RECONNECT_ERRORS:
            raise
        except (
            GhosthandError,
            asyncssh.Error,
            OSError,
            asyncio.TimeoutError,
            TypeError,
            ValueError,
        ):
            completed = None
        if completed is not None and getattr(completed, "exit_status", None) == 0:
            raw_out = getattr(completed, "stdout", None)
            if isinstance(raw_out, bytes):
                text = raw_out.decode("utf-8", errors="replace")
            elif isinstance(raw_out, str):
                text = raw_out
            else:
                text = ""
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if (
                isinstance(data, dict)
                and isinstance(data.get("files"), dict)
                and isinstance(data.get("dirs"), list)
            ):
                remote_files: dict[str, _RemoteEntry] = {}
                valid = True
                for rel, meta in data["files"].items():
                    if (
                        not isinstance(rel, str)
                        or not _is_safe_rel_path(rel)
                        or not isinstance(meta, dict)
                    ):
                        valid = False
                        break
                    kind = meta.get("type")
                    size = meta.get("size")
                    digest = meta.get("sha256")
                    if not isinstance(kind, str):
                        valid = False
                        break
                    remote_files[rel] = _RemoteEntry(
                        type=kind,
                        size=size if isinstance(size, int) else None,
                        sha256=digest.lower() if isinstance(digest, str) else None,
                    )
                if valid and all(
                    isinstance(d, str) and _is_safe_rel_path(d) for d in data["dirs"]
                ):
                    return remote_files, set(data["dirs"])

    # Fallback: recursive SFTP scandir + streaming SHA-256 (only hashing candidate matching-size files).
    remote_files = {}
    remote_dirs: set[str] = set()

    async def _scan(abs_dir: str, rel_prefix: str) -> None:
        scan = cast(
            AsyncGenerator[DirEntry, None],
            sftp.scandir(abs_dir.encode("utf-8")),
        )
        entries: list[tuple[str, int, int | None]] = []
        async with aclosing(scan) as listing:
            async for entry in listing:
                raw_name = (
                    entry.filename
                    if isinstance(entry.filename, bytes)
                    else entry.filename.encode("utf-8")
                )
                if raw_name in (b".", b"..") or not raw_name or any(
                    c in raw_name for c in b"/\\\0"
                ):
                    continue
                try:
                    name = raw_name.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                entries.append((name, entry.attrs.type, entry.attrs.size))
        for name, kind, size in entries:
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            full = f"{abs_dir}/{name}"
            if kind == FILEXFER_TYPE_DIRECTORY:
                remote_dirs.add(rel)
                await _scan(full, rel)
            elif kind == FILEXFER_TYPE_SYMLINK:
                remote_files[rel] = _RemoteEntry("symlink", size, None)
            elif kind == FILEXFER_TYPE_REGULAR:
                loc = local_files.get(rel)
                file_hash: str | None = None
                if loc is not None and (size is None or size == loc.size):
                    digest = sha256()
                    async with sftp.open(full, "rb") as fh:
                        while chunk := await fh.read(_SFTP_READ_SIZE):
                            digest.update(bytes(chunk))
                    file_hash = digest.hexdigest()
                remote_files[rel] = _RemoteEntry("file", size, file_hash)
            else:
                remote_files[rel] = _RemoteEntry("other", size, None)

    await _scan(target_dir, "")
    return remote_files, remote_dirs


async def _run_remote_chown(
    connection: RemoteConnection, owner: str, paths: list[str]
) -> None:
    if not paths:
        return
    run_fn: Any = getattr(connection, "run", None)
    if run_fn is None:
        raise GhosthandError(
            "IO_ERROR", "Remote command execution is unavailable for chown"
        )
    clean_path = getattr(connection, "clean_path", None)
    path_prefix = (
        f"PATH={shlex.quote(clean_path)} "
        if isinstance(clean_path, str) and clean_path
        else ""
    )
    cmd = (
        f"{path_prefix}/bin/sh -c {shlex.quote(_REMOTE_CHOWN_SH)} "
        f"_ {shlex.quote(_REMOTE_CHOWN_B64)} {shlex.quote(owner)}"
    )
    payload = "\0".join(paths) + "\0"
    completed = await run_fn(cmd, input=payload, encoding="utf-8")
    exit_status = getattr(completed, "exit_status", None)
    if exit_status != 0:
        raw_err = getattr(completed, "stderr", None) or ""
        if isinstance(raw_err, bytes):
            err_text = raw_err.decode("utf-8", errors="replace").strip()
        else:
            err_text = str(raw_err).strip()
        lower = err_text.lower()
        if "operation not permitted" in lower or "permission denied" in lower:
            raise GhosthandError(
                "PERMISSION_DENIED",
                f"chown {owner} failed: {err_text or f'exit status {exit_status}'}",
            )
        raise GhosthandError(
            "IO_ERROR",
            f"chown {owner} failed: {err_text or f'exit status {exit_status}'}",
        )


_ALLOWED_BUNDLE_ERROR_CODES = frozenset(
    {
        "INVALID_ARGUMENT",
        "PATH_NOT_FOUND",
        "NOT_A_DIRECTORY",
        "PERMISSION_DENIED",
        "TARGET_EXISTS",
        "ATOMIC_UNSUPPORTED",
        "IO_ERROR",
    }
)


async def _run_bounded(
    items: Sequence[_T],
    concurrency: int,
    worker: Callable[[_T], Awaitable[_R]],
) -> list[_R]:
    """Run worker over items with bounded concurrency, cancelling siblings on any failure."""
    if not items:
        return []
    if concurrency <= 1 or len(items) == 1:
        return [await worker(item) for item in items]
    sem = asyncio.Semaphore(concurrency)

    async def _bounded(item: _T) -> _R:
        async with sem:
            return await worker(item)

    tasks = [asyncio.create_task(_bounded(item)) for item in items]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _is_pipe_error(exc: BaseException) -> bool:
    if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
        return True
    return isinstance(exc, OSError) and (
        exc.errno in (errno.EPIPE, errno.ECONNRESET)
        or getattr(exc, "winerror", None) in (109, 232)
    )


async def _close_process(proc: Any, *, graceful_eof: bool = False) -> None:
    with anyio.move_on_after(3, shield=True):
        wait_closed: Any = getattr(proc, "wait_closed", None)
        if graceful_eof:
            stdin_stream: Any = getattr(proc, "stdin", None)
            write_eof: Any = getattr(stdin_stream, "write_eof", None)
            if callable(write_eof):
                with suppress(Exception):
                    write_eof()
            if callable(wait_closed):
                with anyio.move_on_after(1.5, shield=True), suppress(Exception):
                    await cast(Awaitable[Any], wait_closed())
        with suppress(Exception):
            proc.close()
        if callable(wait_closed):
            with suppress(Exception):
                await cast(Awaitable[Any], wait_closed())


def _parse_bundle_err(payload_text: str) -> GhosthandError:
    try:
        data = json.loads(payload_text)
    except ValueError:
        return GhosthandError("IO_ERROR", f"Remote sync failed: {payload_text}")
    if isinstance(data, dict):
        raw_code = data.get("code")
        code = (
            raw_code
            if isinstance(raw_code, str) and raw_code in _ALLOWED_BUNDLE_ERROR_CODES
            else "IO_ERROR"
        )
        msg = data.get("message")
        message = msg if isinstance(msg, str) and msg else "Remote sync failed"
        return GhosthandError(code, message)
    return GhosthandError("IO_ERROR", f"Remote sync failed: {payload_text}")


async def _stream_upload_bundle(
    connection: RemoteConnection,
    target_str: str,
    target_exists: bool,
    missing_dirs: list[str],
    created: list[str],
    updated: list[str],
    local_files: dict[str, _LocalEntry],
    *,
    chown: str | None,
    mode: int | None,
    total_transfer_bytes: int,
    started: float,
) -> tuple[bool, int, int]:
    """Stream directories and files (created then updated) to a single remote python3 receiver.

    Returns (True, bytes_transferred, files_done) on success, or (False, 0, 0) if the receiver
    declined or could not start BEFORE emitting READY (zero remote mutations).
    """
    create_process_raw: Any = getattr(connection, "create_process", None)
    if not callable(create_process_raw):
        return False, 0, 0
    create_process = cast(Callable[..., Awaitable[Any]], create_process_raw)

    clean_path = getattr(connection, "clean_path", None)
    path_prefix = (
        f"PATH={shlex.quote(clean_path)} "
        if isinstance(clean_path, str) and clean_path
        else ""
    )
    cmd = (
        f"{path_prefix}/bin/sh -c {shlex.quote(_REMOTE_BUNDLE_SH)} "
        f"_ {shlex.quote(_REMOTE_BUNDLE_B64)} {shlex.quote(target_str)} "
        f"{shlex.quote(chown or '')} {shlex.quote('' if mode is None else str(mode))}"
    )

    try:
        proc: Any = await create_process(cmd, request_pty=False, encoding=None)
    except RECONNECT_ERRORS:
        raise
    except (
        TypeError,
        NotImplementedError,
        AttributeError,
        asyncssh.ChannelOpenError,
        asyncssh.ProcessError,
        OSError,
    ):
        return False, 0, 0

    stderr_chunks = bytearray()

    async def _drain_stderr() -> None:
        stderr_stream: Any = getattr(proc, "stderr", None)
        read_raw: Any = getattr(stderr_stream, "read", None)
        if not callable(read_raw):
            return
        read_fn = cast(Callable[[int], Awaitable[Any]], read_raw)
        while True:
            try:
                chunk = await read_fn(4096)
            except Exception:  # noqa: BLE001
                return
            if not chunk:
                return
            raw = chunk if isinstance(chunk, bytes) else str(chunk).encode("utf-8", errors="replace")
            remaining_cap = _BUNDLE_MAX_STDERR_BYTES - len(stderr_chunks)
            if remaining_cap > 0:
                stderr_chunks.extend(raw[:remaining_cap])

    stdout_stream: Any = getattr(proc, "stdout", None)
    stdin_stream: Any = getattr(proc, "stdin", None)
    readline_raw: Any = getattr(stdout_stream, "readline", None)
    write_fn: Any = getattr(stdin_stream, "write", None)
    if not callable(readline_raw) or not callable(write_fn):
        await _close_process(proc)
        return False, 0, 0
    readline_fn = cast(Callable[[], Awaitable[Any]], readline_raw)

    stderr_task: asyncio.Task[None] = asyncio.create_task(_drain_stderr())
    try:
        # Pre-write handshake: wait for READY\n (or explicit ERR {...}\n) with a bounded timeout before mutating anything.
        try:
            raw_ready = await asyncio.wait_for(
                readline_fn(), timeout=_BUNDLE_HANDSHAKE_TIMEOUT
            )
        except RECONNECT_ERRORS:
            raise
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            return False, 0, 0

        if not isinstance(raw_ready, bytes) or not raw_ready:
            return False, 0, 0
        ready_line = raw_ready.decode("utf-8", errors="replace").rstrip("\r\n")
        if ready_line.startswith("ERR "):
            raise _parse_bundle_err(ready_line[4:])
        if ready_line != "READY":
            return False, 0, 0

        # Handshake succeeded: from here on, any failure MUST fail loudly (never silently fall back).
        ordered_uploads: list[tuple[str, bool]] = [
            *((rel, True) for rel in created),
            *((rel, False) for rel in updated),
        ]
        files_total = len(ordered_uploads)
        files_done = 0
        bytes_transferred = 0
        last_progress = started
        last_activity = monotonic()
        done_files: int | None = None
        abort_writing = asyncio.Event()

        def _touch_activity() -> None:
            nonlocal last_activity
            last_activity = monotonic()

        async def _maybe_emit_progress(current_file: str, interval: float) -> None:
            nonlocal last_progress
            now = monotonic()
            if now - last_progress >= interval:
                last_progress = now
                await events.emit_event(
                    {
                        "event": "transfer_progress",
                        "op": "sync",
                        "bytes_transferred": bytes_transferred,
                        "total_bytes": total_transfer_bytes,
                        "elapsed_ms": round((now - started) * 1000),
                        "files_done": files_done,
                        "files_total": files_total,
                        "current_file": current_file,
                    }
                )

        async def _read_stdout() -> None:
            nonlocal files_done, done_files
            while True:
                raw_line = await readline_fn()
                _touch_activity()
                if not raw_line:
                    if done_files is None:
                        raise GhosthandError(
                            "IO_ERROR",
                            "Remote sync receiver exited before completing transfer",
                        )
                    return
                if not isinstance(raw_line, bytes):
                    raise GhosthandError(
                        "IO_ERROR", "Remote sync receiver returned non-binary output"
                    )
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith("OK "):
                    try:
                        ack = json.loads(line[3:])
                    except ValueError as exc:
                        raise GhosthandError(
                            "IO_ERROR", f"Malformed remote sync ACK: {line}"
                        ) from exc
                    raw_ack_rel = ack.get("rel") if isinstance(ack, dict) else None
                    ack_rel = raw_ack_rel if isinstance(raw_ack_rel, str) else ""
                    files_done += 1
                    await _maybe_emit_progress(ack_rel, _PROGRESS_FILE_INTERVAL)
                elif line.startswith("DONE "):
                    try:
                        summary = json.loads(line[5:])
                    except ValueError as exc:
                        raise GhosthandError(
                            "IO_ERROR", f"Malformed remote sync DONE line: {line}"
                        ) from exc
                    if isinstance(summary, dict) and isinstance(
                        summary.get("files"), int
                    ):
                        done_files = summary["files"]
                    else:
                        done_files = files_done
                    return
                elif line.startswith("ERR "):
                    abort_writing.set()
                    raise _parse_bundle_err(line[4:])
                else:
                    abort_writing.set()
                    raise GhosthandError(
                        "IO_ERROR", f"Unexpected output from remote sync receiver: {line}"
                    )

        async def _send_header(header_obj: dict[str, Any]) -> None:
            encoded = json.dumps(
                header_obj, ensure_ascii=True, separators=(",", ":")
            ).encode("utf-8")
            write_fn(struct.pack(">I", len(encoded)) + encoded)
            await drain_stream(stdin_stream)
            _touch_activity()

        async def _write_frames() -> None:
            nonlocal bytes_transferred
            if not target_exists or missing_dirs:
                if not missing_dirs:
                    await _send_header({"op": "dirs", "dirs": []})
                else:
                    for idx in range(0, len(missing_dirs), _BUNDLE_DIRS_BATCH):
                        if abort_writing.is_set():
                            return
                        await _send_header(
                            {
                                "op": "dirs",
                                "dirs": missing_dirs[idx : idx + _BUNDLE_DIRS_BATCH],
                            }
                        )

            for rel, is_new in ordered_uploads:
                if abort_writing.is_set():
                    return
                loc = local_files[rel]
                try:
                    local_fh = await anyio.open_file(loc.local_path, "rb")
                except FileNotFoundError as exc:
                    raise GhosthandError(
                        "PATH_NOT_FOUND",
                        f"Local source file disappeared during sync: {loc.local_path}",
                    ) from exc
                except PermissionError as exc:
                    raise GhosthandError(
                        "PERMISSION_DENIED",
                        f"Local file access denied: {loc.local_path}",
                    ) from exc
                except OSError as exc:
                    raise GhosthandError(
                        "IO_ERROR",
                        f"Cannot open local file {loc.local_path}: {exc}",
                    ) from exc

                try:
                    expected_size = loc.size
                    header_obj = {
                        "rel": rel,
                        "size": expected_size,
                        "is_new": is_new,
                        "is_exec": loc.is_executable,
                    }
                    if expected_size == 0:
                        try:
                            probe = await local_fh.read(1)
                        except OSError as exc:
                            raise GhosthandError(
                                "IO_ERROR",
                                f"Failed reading local file {loc.local_path}: {exc}",
                            ) from exc
                        if probe:
                            raise GhosthandError(
                                "IO_ERROR",
                                f"Local file changed size during sync: {loc.local_path}",
                            )
                        await _send_header(header_obj)
                    else:
                        try:
                            cur_size = loc.local_path.stat().st_size
                        except FileNotFoundError as exc:
                            raise GhosthandError(
                                "PATH_NOT_FOUND",
                                f"Local source file disappeared during sync: {loc.local_path}",
                            ) from exc
                        except OSError as exc:
                            raise GhosthandError(
                                "IO_ERROR",
                                f"Cannot stat local file {loc.local_path}: {exc}",
                            ) from exc
                        if cur_size != expected_size:
                            raise GhosthandError(
                                "IO_ERROR",
                                f"Local file changed size during sync: {loc.local_path}",
                            )
                        await _send_header(header_obj)
                        remaining = expected_size
                        while remaining > 0:
                            if abort_writing.is_set():
                                return
                            # Read remaining + 1 on the final chunk so file growth is caught before writing it.
                            to_read = (
                                remaining + 1
                                if remaining <= _SFTP_READ_SIZE
                                else _SFTP_READ_SIZE
                            )
                            try:
                                chunk = await local_fh.read(to_read)
                            except OSError as exc:
                                raise GhosthandError(
                                    "IO_ERROR",
                                    f"Failed reading local file {loc.local_path}: {exc}",
                                ) from exc
                            if not chunk or len(chunk) > remaining:
                                raise GhosthandError(
                                    "IO_ERROR",
                                    f"Local file changed size during sync: {loc.local_path}",
                                )
                            write_fn(chunk)
                            await drain_stream(stdin_stream)
                            _touch_activity()
                            remaining -= len(chunk)
                            bytes_transferred += len(chunk)
                            await _maybe_emit_progress(rel, _PROGRESS_CHUNK_INTERVAL)
                finally:
                    with anyio.move_on_after(3, shield=True), suppress(OSError):
                        await local_fh.aclose()

            if abort_writing.is_set():
                return
            write_fn(struct.pack(">I", 0))
            await drain_stream(stdin_stream)
            write_eof = getattr(stdin_stream, "write_eof", None)
            if callable(write_eof):
                write_eof()

        async def _idle_watchdog() -> None:
            while True:
                remaining_idle = _BUNDLE_IDLE_TIMEOUT - (monotonic() - last_activity)
                if remaining_idle <= 0:
                    raise GhosthandError(
                        "TIMEOUT",
                        "Remote sync receiver stalled with no transfer progress",
                    )
                await asyncio.sleep(min(remaining_idle, 1.0))

        stdout_task: asyncio.Task[None] = asyncio.create_task(_read_stdout())
        writer_task: asyncio.Task[None] = asyncio.create_task(_write_frames())
        watchdog_task: asyncio.Task[None] = asyncio.create_task(_idle_watchdog())
        try:
            done, _ = await asyncio.wait(
                (writer_task, stdout_task, watchdog_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if watchdog_task in done:
                watchdog_exc = watchdog_task.exception()
                if watchdog_exc is not None:
                    raise watchdog_exc
            if stdout_task in done:
                stdout_exc = stdout_task.exception()
                if stdout_exc is not None:
                    if not writer_task.done():
                        writer_task.cancel()
                    with suppress(BaseException):
                        await writer_task
                    raise stdout_exc
                # Wait for writer to finish cleanly under the idle watchdog.
                done_w, _ = await asyncio.wait(
                    (writer_task, watchdog_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if watchdog_task in done_w:
                    wd_exc = watchdog_task.exception()
                    if wd_exc is not None:
                        raise wd_exc
                await writer_task
            else:
                writer_exc = writer_task.exception()
                if writer_exc is not None:
                    if _is_pipe_error(writer_exc) or isinstance(
                        writer_exc, asyncssh.Error
                    ):
                        # Receiver may have emitted an explicit ERR line right before closing stdin.
                        try:
                            await asyncio.wait_for(stdout_task, timeout=5.0)
                        except (GhosthandError, *RECONNECT_ERRORS):
                            raise
                        except Exception:  # noqa: BLE001, S110
                            pass
                        if isinstance(writer_exc, RECONNECT_ERRORS):
                            raise writer_exc
                        stderr_note = stderr_chunks.decode(
                            "utf-8", errors="replace"
                        ).strip()
                        suffix = f": {stderr_note}" if stderr_note else ""
                        raise GhosthandError(
                            "IO_ERROR",
                            f"Remote sync stream aborted ({type(writer_exc).__name__}){suffix}",
                        ) from writer_exc
                    # Local failure (e.g. file vanished/changed size): send EOF first so the remote receiver
                    # sees EOFError, cleans up its staged .tmp file, and exits cleanly before hard close.
                    await _close_process(proc, graceful_eof=True)
                    if not stdout_task.done():
                        stdout_task.cancel()
                    with suppress(BaseException):
                        await stdout_task
                    raise writer_exc
                # Writer finished EOF frame; wait for receiver DONE/ERR under the idle watchdog.
                done_s, _ = await asyncio.wait(
                    (stdout_task, watchdog_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if watchdog_task in done_s:
                    wd_exc = watchdog_task.exception()
                    if wd_exc is not None:
                        raise wd_exc
                await stdout_task
        finally:
            for task in (watchdog_task, writer_task, stdout_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(
                watchdog_task, writer_task, stdout_task, return_exceptions=True
            )

        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stderr_task, timeout=_BUNDLE_CLOSE_TIMEOUT)
        wait_closed: Any = getattr(proc, "wait_closed", None)
        if callable(wait_closed):
            try:
                await asyncio.wait_for(
                    cast(Awaitable[Any], wait_closed()),
                    timeout=_BUNDLE_CLOSE_TIMEOUT,
                )
            except asyncio.TimeoutError:
                if done_files != files_total or files_done != files_total:
                    raise GhosthandError(
                        "TIMEOUT",
                        "Remote sync receiver timed out while closing",
                    ) from None
        returncode = getattr(proc, "returncode", None)
        if returncode not in (0, None) or done_files != files_total or files_done != files_total:
            stderr_note = stderr_chunks.decode("utf-8", errors="replace").strip()
            detail = f": {stderr_note}" if stderr_note else ""
            raise GhosthandError(
                "IO_ERROR",
                f"Remote sync receiver failed (exit={returncode}, files={files_done}/{files_total}){detail}",
            )
        return True, bytes_transferred, files_done
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
        with suppress(BaseException):
            await stderr_task
        await _close_process(proc)


async def sync_directory(
    project: ProjectContext,
    details: dict[str, Any],
    local_dir: str,
    rel_path: str,
    *,
    delete: bool = False,
    dry_run: bool = False,
    excludes: list[str] | None = None,
    chown: str | None = None,
    mode: int | None = None,
    concurrency: int = _DEFAULT_SYNC_CONCURRENCY,
) -> dict[str, Any]:
    """Incrementally sync a local directory to a remote directory with SHA-256 comparison."""
    started = monotonic()
    restrict = project.settings.effective_restrict_to_root
    writable_roots = project.settings.writable_roots
    parsed = parse_write_path(rel_path, writable_roots, restrict=restrict)
    details["path"] = str(
        parsed if parsed.is_absolute() else project.settings.root / parsed
    )

    if (
        isinstance(concurrency, bool)
        or not isinstance(concurrency, int)
        or not 1 <= concurrency <= _MAX_SYNC_CONCURRENCY
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT",
            f"concurrency must be an integer between 1 and {_MAX_SYNC_CONCURRENCY}",
        )
    if mode is not None and (
        isinstance(mode, bool) or not isinstance(mode, int) or not 0 <= mode <= 0o7777
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT", "mode must be an integer between 0 and 0o7777"
        )
    if chown is not None and (
        not isinstance(chown, str)
        or not _CHOWN_RE.fullmatch(chown)
        or chown.startswith("-")
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "chown must match USER, USER:GROUP, USER:, or :GROUP",
        )
    normalized_excludes: list[str] = []
    if excludes is not None:
        if not isinstance(excludes, list) or not all(
            isinstance(item, str) and item and "\0" not in item for item in excludes
        ):
            raise GhosthandError(
                "INVALID_ARGUMENT",
                "excludes must be a list of non-empty glob strings without NUL",
            )
        normalized_excludes = list(excludes)

    if not local_dir or "\0" in local_dir or not Path(local_dir).is_absolute():
        raise GhosthandError(
            "INVALID_ARGUMENT", "local_dir must be an absolute local path"
        )
    raw_src = Path(local_dir)
    try:
        src_stat = raw_src.stat()
    except FileNotFoundError as exc:
        raise GhosthandError(
            "PATH_NOT_FOUND", f"Local source directory does not exist: {raw_src}"
        ) from exc
    except PermissionError as exc:
        raise GhosthandError(
            "PERMISSION_DENIED", f"Local directory access denied: {raw_src}"
        ) from exc
    except OSError as exc:
        raise GhosthandError(
            "IO_ERROR", f"Cannot access local source directory {raw_src}: {exc}"
        ) from exc
    if not stat.S_ISDIR(src_stat.st_mode):
        raise GhosthandError(
            "INVALID_ARGUMENT", f"Local source must be a directory: {raw_src}"
        )
    src_root = raw_src.resolve()

    cancel_scan = threading.Event()
    try:
        local_files, scanned_dirs, skipped_symlinks = await anyio.to_thread.run_sync(
            _scan_local_dir, src_root, normalized_excludes, cancel_scan
        )
    except _ScanCancelled:
        raise asyncio.CancelledError from None
    finally:
        cancel_scan.set()
    local_dirs: set[str] = set(scanned_dirs)
    for rel in local_files:
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            local_dirs.add("/".join(parts[:depth]))

    def _plan(
        remote_files: dict[str, _RemoteEntry],
        remote_dirs: set[str],
    ) -> tuple[list[str], list[str], list[str], int, list[str]]:
        for local_dir_rel in sorted(local_dirs):
            if local_dir_rel in remote_files:
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    f"Remote non-directory conflicts with local directory: {local_dir_rel}",
                )
        created: list[str] = []
        updated: list[str] = []
        unchanged_count = 0
        for rel in sorted(local_files):
            if rel in remote_dirs:
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    f"Remote directory conflicts with local file: {rel}",
                )
            rem = remote_files.get(rel)
            if rem is None:
                created.append(rel)
            elif rem.type != "file":
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    f"Remote {rem.type} conflicts with local file: {rel}",
                )
            elif rem.size == local_files[rel].size and rem.sha256 == local_files[rel].sha256:
                unchanged_count += 1
            else:
                updated.append(rel)

        deleted: list[str] = []
        prunable_dirs: list[str] = []
        if delete:
            deleted_set: set[str] = set()
            for rel in sorted(remote_files):
                if (
                    rel not in local_files
                    and not _matches_exclude(rel, False, normalized_excludes)
                    and remote_files[rel].type in ("file", "symlink")
                ):
                    deleted.append(rel)
                    deleted_set.add(rel)
            # Determine which non-local directories will have no remaining non-deleted entries beneath them.
            kept_entries = set(local_files) | (set(remote_files) - deleted_set)
            kept_excluded_dirs = {
                d
                for d in remote_dirs
                if _matches_exclude(d, True, normalized_excludes)
            }
            for d in sorted(
                remote_dirs, key=lambda item: (-item.count("/"), item)
            ):
                if d in local_dirs or d in kept_excluded_dirs:
                    continue
                prefix = d + "/"
                if any(
                    entry.startswith(prefix) for entry in kept_entries
                ) or any(
                    ex_dir.startswith(prefix) for ex_dir in kept_excluded_dirs
                ):
                    continue
                prunable_dirs.append(d)
        return created, updated, deleted, unchanged_count, prunable_dirs

    if dry_run:
        async def _dry_op(
            connection: RemoteConnection,
            sftp: RemoteFileSystem,
            root: PurePosixPath,
        ) -> dict[str, Any]:
            details["path"] = str(parsed if parsed.is_absolute() else root / parsed)
            target_dir, target_exists = await _resolve_sync_target(
                sftp, root, parsed, writable_roots, restrict=restrict
            )
            details["path"] = str(target_dir)
            if target_exists:
                remote_files, remote_dirs = await _probe_remote_manifest(
                    connection, sftp, str(target_dir), local_files
                )
            else:
                remote_files, remote_dirs = {}, set()
            created, updated, deleted, unchanged_count, _ = _plan(
                remote_files, remote_dirs
            )
            return {
                **details,
                "path": str(target_dir),
                "local_dir": str(src_root),
                "dry_run": True,
                "delete": delete,
                "created": created,
                "updated": updated,
                "deleted": deleted,
                "unchanged_count": unchanged_count,
                "skipped_symlinks": skipped_symlinks,
                "bytes_transferred": 0,
                "files_transferred": 0,
                "transfer_mode": "none",
                "duration_ms": round((monotonic() - started) * 1000),
            }

        return await project._run_idempotent(_dry_op)

    async with project._write_lock, project._session() as (connection, sftp, root):
        details["path"] = str(parsed if parsed.is_absolute() else root / parsed)
        target_dir, target_exists = await _resolve_sync_target(
            sftp, root, parsed, writable_roots, restrict=restrict
        )
        target_str = str(target_dir)
        details["path"] = target_str
        if target_exists:
            remote_files, remote_dirs = await _probe_remote_manifest(
                connection, sftp, target_str, local_files
            )
        else:
            remote_files, remote_dirs = {}, set()

        created, updated, deleted, unchanged_count, prunable_dirs = _plan(
            remote_files, remote_dirs
        )

        # On case-insensitive filesystems (e.g. WSL DrvFs), delete case-colliding obsolete remote files
        # before uploading their differently-cased replacements so post-upload deletion cannot remove the new file.
        all_uploads = [*created, *updated]
        pre_delete: list[str] = []
        post_delete: list[str] = list(deleted)
        if delete and deleted and all_uploads:
            upload_folded = {rel.casefold() for rel in all_uploads}
            pre_delete = [rel for rel in deleted if rel.casefold() in upload_folded]
            if pre_delete:
                pre_set = set(pre_delete)
                post_delete = [rel for rel in deleted if rel not in pre_set]
                for rel in pre_delete:
                    with suppress(*MISSING_PATH):
                        await sftp.remove(str(target_dir / rel))

        missing_dirs = sorted(local_dirs - remote_dirs)
        all_local_dirs = sorted(local_dirs)
        # WSLFileClient shares a single local stdio RPC pipe; serialize fallback ops on WSL so
        # sibling cancellation can never tear down an in-flight RPC on the shared pipe.
        effective_concurrency = 1 if project.settings.is_wsl else concurrency
        total_transfer_bytes = sum(local_files[rel].size for rel in all_uploads)
        files_total = len(all_uploads)
        files_done = 0
        bytes_transferred = 0
        last_progress = started
        created_dirs: list[str] = []
        uploaded_abs_paths: list[str] = []
        used_stream = False

        # Fast path: stream dirs + Phase 1 (created) + Phase 2 (updated) + chown over a single SSH exec channel.
        if (
            not project.settings.is_wsl
            and files_total >= 2
            and callable(getattr(connection, "create_process", None))
        ):
            used_stream, bytes_transferred, files_done = await _stream_upload_bundle(
                connection,
                target_str,
                target_exists,
                missing_dirs,
                created,
                updated,
                local_files,
                chown=chown,
                mode=mode,
                total_transfer_bytes=total_transfer_bytes,
                started=started,
            )

        if not used_stream:
            # Phase 1 setup: ensure target root and verify/create ALL local subdirectories by depth level
            # without symlink traversal (checking existing remote_dirs as well prevents post-manifest substitution).
            if not target_exists:
                await _ensure_target_root(sftp, target_dir, created_dirs)
            if all_local_dirs:
                dirs_by_depth: dict[int, list[str]] = {}
                for rel_subdir in all_local_dirs:
                    dirs_by_depth.setdefault(rel_subdir.count("/"), []).append(
                        rel_subdir
                    )

                async def _ensure_one_dir(rel_subdir: str) -> list[str]:
                    local_created: list[str] = []
                    await _ensure_dir_no_symlinks(
                        sftp, target_dir, rel_subdir, local_created
                    )
                    return local_created

                seen_created_dirs: set[str] = set(created_dirs)
                for depth in sorted(dirs_by_depth):
                    depth_results = await _run_bounded(
                        dirs_by_depth[depth], effective_concurrency, _ensure_one_dir
                    )
                    for batch in depth_results:
                        for dir_path in batch:
                            if dir_path not in seen_created_dirs:
                                seen_created_dirs.add(dir_path)
                                created_dirs.append(dir_path)

            async def _upload_one(rel: str, *, is_new: bool) -> str:
                nonlocal bytes_transferred, files_done, last_progress
                loc = local_files[rel]
                dest_path = target_dir / rel
                dest_str = str(dest_path)
                existing = None
                if not is_new:
                    with suppress(*MISSING_PATH):
                        existing = await sftp.lstat(dest_str)
                    if existing is not None and existing.type != FILEXFER_TYPE_REGULAR:
                        raise GhosthandError(
                            "INVALID_ARGUMENT",
                            f"Existing remote destination must be a regular file: {rel}",
                        )

                try:
                    local_fh = await anyio.open_file(loc.local_path, "rb")
                except FileNotFoundError as exc:
                    raise GhosthandError(
                        "PATH_NOT_FOUND",
                        f"Local source file disappeared during sync: {loc.local_path}",
                    ) from exc
                except PermissionError as exc:
                    raise GhosthandError(
                        "PERMISSION_DENIED",
                        f"Local file access denied: {loc.local_path}",
                    ) from exc
                except OSError as exc:
                    raise GhosthandError(
                        "IO_ERROR",
                        f"Cannot open local file {loc.local_path}: {exc}",
                    ) from exc

                temporary = str(dest_path.parent / f".ssh-mcp-{uuid4().hex}.tmp")
                temp_may_exist = False
                file_bytes = 0
                stream_digest = sha256()
                try:
                    try:
                        # Mark temp_may_exist before awaiting OPEN so cancellation mid-OPEN still cleans up
                        # our unique uuid4 temp path if the server already created it before the cancel arrived.
                        temp_may_exist = True
                        async with sftp.open(
                            temporary, "xb", attrs=asyncssh.SFTPAttrs(permissions=0o600)
                        ) as remote_file:
                            while True:
                                try:
                                    chunk = await local_fh.read(_SFTP_READ_SIZE)
                                except OSError as exc:
                                    raise GhosthandError(
                                        "IO_ERROR",
                                        f"Failed reading local file {loc.local_path}: {exc}",
                                    ) from exc
                                if not chunk:
                                    break
                                if file_bytes + len(chunk) > loc.size:
                                    raise GhosthandError(
                                        "IO_ERROR",
                                        f"Local file changed size during sync: {loc.local_path}",
                                    )
                                if await remote_file.write(chunk) != len(chunk):
                                    raise GhosthandError(
                                        "IO_ERROR", "Incomplete SFTP write"
                                    )
                                stream_digest.update(chunk)
                                file_bytes += len(chunk)
                                bytes_transferred += len(chunk)
                                now = monotonic()
                                if now - last_progress >= _PROGRESS_CHUNK_INTERVAL:
                                    last_progress = now
                                    await events.emit_event(
                                        {
                                            "event": "transfer_progress",
                                            "op": "sync",
                                            "bytes_transferred": bytes_transferred,
                                            "total_bytes": total_transfer_bytes,
                                            "elapsed_ms": round((now - started) * 1000),
                                            "files_done": files_done,
                                            "files_total": files_total,
                                            "current_file": rel,
                                        }
                                    )
                            if (
                                file_bytes != loc.size
                                or stream_digest.hexdigest() != loc.sha256
                            ):
                                raise GhosthandError(
                                    "IO_ERROR",
                                    f"Local file changed during sync: {loc.local_path}",
                                )
                            default_mode = 0o755 if loc.is_executable else 0o644
                            await _apply_staged_metadata(
                                sftp,
                                remote_file,
                                temporary,
                                existing,
                                default_mode=default_mode,
                                mode=mode,
                            )
                    finally:
                        with anyio.move_on_after(3, shield=True), suppress(OSError):
                            await local_fh.aclose()
                    atomic_method = await _commit_staged_file(
                        sftp,
                        temporary,
                        dest_str,
                        existing=existing,
                        create_only=False,
                    )
                    temp_may_exist = atomic_method == "hardlink"
                finally:
                    if temp_may_exist:
                        with anyio.move_on_after(3, shield=True), suppress(*FS_ERRORS):
                            await sftp.remove(temporary)

                files_done += 1
                now = monotonic()
                if now - last_progress >= _PROGRESS_FILE_INTERVAL:
                    last_progress = now
                    await events.emit_event(
                        {
                            "event": "transfer_progress",
                            "op": "sync",
                            "bytes_transferred": bytes_transferred,
                            "total_bytes": total_transfer_bytes,
                            "elapsed_ms": round((now - started) * 1000),
                            "files_done": files_done,
                            "files_total": files_total,
                            "current_file": rel,
                        }
                    )
                return dest_str

            # Phase 1: commit ALL newly created files before overwriting any existing files.
            uploaded_abs_paths.extend(
                await _run_bounded(
                    created, effective_concurrency, lambda rel: _upload_one(rel, is_new=True)
                )
            )
            # Phase 2: commit ALL updated files before deleting obsolete files.
            uploaded_abs_paths.extend(
                await _run_bounded(
                    updated, effective_concurrency, lambda rel: _upload_one(rel, is_new=False)
                )
            )

        if files_total > 0:
            await events.emit_event(
                {
                    "event": "transfer_progress",
                    "op": "sync",
                    "bytes_transferred": bytes_transferred,
                    "total_bytes": total_transfer_bytes,
                    "elapsed_ms": round((monotonic() - started) * 1000),
                    "files_done": files_done,
                    "files_total": files_total,
                    "final": True,
                }
            )

        # Phase 3: delete obsolete files (bounded-concurrent) and prune empty directories bottom-up.
        if delete:
            delete_parents: set[str] = set()
            for rel in post_delete:
                parts = rel.split("/")
                for depth in range(1, len(parts)):
                    delete_parents.add("/".join(parts[:depth]))
            if delete_parents:
                async def _verify_delete_parent(rel_dir: str) -> None:
                    cur = target_dir
                    for part in rel_dir.split("/"):
                        cur = cur / part
                        try:
                            attrs = await sftp.lstat(str(cur))
                        except MISSING_PATH:
                            return
                        if attrs.type == FILEXFER_TYPE_SYMLINK:
                            raise GhosthandError(
                                "INVALID_ARGUMENT",
                                f"Remote path segment is a symlink, not a directory: {cur}",
                            )
                        if attrs.type != FILEXFER_TYPE_DIRECTORY:
                            raise GhosthandError(
                                "INVALID_ARGUMENT",
                                f"Remote path segment is not a directory: {cur}",
                            )

                await _run_bounded(
                    sorted(delete_parents), effective_concurrency, _verify_delete_parent
                )

            async def _remove_one(rel: str) -> None:
                with suppress(*MISSING_PATH):
                    await sftp.remove(str(target_dir / rel))

            await _run_bounded(post_delete, effective_concurrency, _remove_one)
            rmdir_fn: Any = getattr(sftp, "rmdir", None)
            if rmdir_fn is not None:
                for rel_dir in prunable_dirs:
                    try:
                        await rmdir_fn(str(target_dir / rel_dir))
                    except RECONNECT_ERRORS:
                        raise
                    except MISSING_PATH + UNSUPPORTED_ERRORS + (asyncssh.SFTPFailure,):
                        pass
                    except OSError as exc:
                        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                            raise

        if chown is not None and not used_stream:
            touched: list[str] = []
            seen_touched: set[str] = set()
            for p in (target_str, *created_dirs, *uploaded_abs_paths):
                if p not in seen_touched:
                    seen_touched.add(p)
                    touched.append(p)
            await _run_remote_chown(connection, chown, touched)

    transfer_mode = (
        "none" if files_total == 0 else ("stream" if used_stream else "sftp")
    )
    return {
        **details,
        "path": target_str,
        "local_dir": str(src_root),
        "dry_run": False,
        "delete": delete,
        "created": created,
        "updated": updated,
        "deleted": deleted,
        "unchanged_count": unchanged_count,
        "skipped_symlinks": skipped_symlinks,
        "bytes_transferred": bytes_transferred,
        "files_transferred": files_done,
        "transfer_mode": transfer_mode,
        "duration_ms": round((monotonic() - started) * 1000),
    }
