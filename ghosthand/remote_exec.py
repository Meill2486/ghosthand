"""Remote shell execution, process-group cancellation, and ripgrep/git literal search."""

from __future__ import annotations

import asyncio
import shlex
from contextlib import suppress
from pathlib import PurePosixPath
from time import monotonic
from typing import TYPE_CHECKING, Any

import anyio
import asyncssh
from asyncssh.constants import FILEXFER_TYPE_DIRECTORY, FILEXFER_TYPE_REGULAR

from .backend import RemoteConnection, RemoteFileSystem
from .errors import GhosthandError
from .exec_output import OutputBuffer, PagedOutputBuffer, collect_streams
from .remote_files import relative_path, resolve_path

if TYPE_CHECKING:
    from .project import SSHProject


_SEARCH_BACKEND_UNAVAILABLE = 69  # EX_UNAVAILABLE
_MAX_MATCH_TEXT = 500
_TRUNCATED_PREFIX = "...[truncated] "
_TRUNCATED_SUFFIX = " ...[truncated]"
# POSIX awk filter (gawk/mawk compatible) that separates the NUL/colon header from
# match text and keeps a match-centered window of _MAX_MATCH_TEXT chars on the remote host.
_SEARCH_AWK_WINDOW = shlex.quote(
    " ".join(
        (
            'BEGIN { nul = "\\0"; pat = ENVIRON["GHOSTHAND_PATTERN"]; plen = length(pat);',
            f'max = {_MAX_MATCH_TEXT}; pre = "{_TRUNCATED_PREFIX}"; suf = "{_TRUNCATED_SUFFIX}" }}',
            "{ p1 = index($0, nul); if (!p1) { print; next }",
            'rest = substr($0, p1 + 1); pn = index(rest, nul); pc = index(rest, ":");',
            "p2 = (pn && (!pc || pn < pc)) ? pn : pc; if (!p2) { print; next }",
            "hdr = substr($0, 1, p1 + p2); txt = substr(rest, p2 + 1); n = length(txt);",
            'if (n > 0 && substr(txt, n, 1) == "\\r") { txt = substr(txt, 1, n - 1); n-- }',
            'if (n <= max) { printf "%s%s\\n", hdr, txt; next }',
            "pos = (plen > 0) ? index(txt, pat) : 0;",
            "if (!pos) start = 1;",
            "else if (plen >= max) start = pos;",
            "else { start = pos - int((max - plen) / 2);",
            "if (start < 1) start = 1; if (start > n - max + 1) start = n - max + 1 }",
            "win = substr(txt, start, max);",
            'out = (start > 1 ? pre : "") win (start + max - 1 < n ? suf : "");',
            'printf "%s%s\\n", hdr, out }',
        )
    )
)
# Exit codes: 0 = group gone, 1 = still live after SIGTERM+SIGKILL, 2 = ps/probe failed.
_CANCEL_GROUP = """
group=$1
active() {
    listing=$(ps -eo pgid=,stat=) || return 2
    printf '%s\\n' "$listing" | awk -v group="$group" \
        '$1 == group && $2 !~ /^Z/ { live = 1 } END { exit !live }'
}
wait_group() {
    for delay in 1 2 3 4 5; do
        active
        case $? in 0) ;; 1) exit 0;; *) exit 2;; esac
        sleep 0.1
    done
}
active
case $? in 0) ;; 1) exit 0;; *) exit 2;; esac
kill -TERM "-$group" 2>/dev/null
wait_group
kill -KILL "-$group" 2>/dev/null
wait_group
active
case $? in 1) exit 0;; 0) exit 1;; *) exit 2;; esac
"""


async def run_command(
    project: SSHProject,
    connection: RemoteConnection,
    command: str,
    cwd: PurePosixPath,
    timeout: int,
    *,
    search: bool = False,
) -> dict[str, Any]:
    limit = project.settings.output_limit
    streams = (
        None
        if search
        else {
            "stdout": PagedOutputBuffer(limit),
            "stderr": PagedOutputBuffer(limit),
        }
    )
    stdout = OutputBuffer(limit) if streams is None else streams["stdout"]
    stderr = OutputBuffer(limit) if streams is None else streams["stderr"]

    process = None
    group = None

    async def run() -> int | None:
        nonlocal process, group
        # Wait for the isolated process group ID before starting the command.
        wrapper = (
            'printf "%s\\n" "$$" >&2; '
            'IFS= read -r start && [ "$start" = start ] || exit 125; '
            'exec "${SHELL:-/bin/sh}" -c "$1"'
        )
        # setsid --wait keeps the session leader alive so PGID stays pinned until the command exits.
        process = await connection.create_process(
            f"cd -P {shlex.quote(str(cwd))} || exit; "
            f"exec setsid --wait sh -c {shlex.quote(wrapper)} sh {shlex.quote(command)}",
            request_pty=False,
            encoding="utf-8",
            errors="replace",
        )
        header = (await process.stderr.readline()).rstrip("\r\n")
        # Reject PID <= 1 or non-numeric output so cancel_group can never signal init or process group 0.
        if not header.isascii() or not header.isdecimal() or int(header) <= 1:
            raise GhosthandError(
                "EXEC_START_FAILED",
                "Could not start an isolated remote process group",
            )
        group = int(header)
        process.stdin.write("start\n")
        process.stdin.write_eof()
        return await collect_streams(process, stdout, stderr)

    async def cancel_group() -> str:
        # Use clean_path on WSL so ps/awk/kill resolve to Linux binaries instead of Windows tools.
        clean_path = getattr(connection, "clean_path", None)
        path_prefix = f"PATH={shlex.quote(clean_path)} " if clean_path else ""
        control = await connection.create_process(
            f"{path_prefix}sh -c {shlex.quote(_CANCEL_GROUP)} sh {group}",
            request_pty=False,
        )
        try:
            control.stdin.write_eof()
            await control.wait_closed()
            if control.returncode == 0:
                return "terminated"
            if control.returncode == 1:
                return "still_running"
            return "unknown"
        finally:
            control.close()
            aclose = getattr(control, "aclose", None)
            if aclose is not None:
                with anyio.move_on_after(3, shield=True), suppress(Exception):
                    await aclose()

    async with project._exec_slots:
        started = monotonic()
        timed_out = False
        try:
            exit_code = await asyncio.wait_for(run(), timeout)
            state = "exited" if exit_code is not None else "unknown"
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            state = "unknown"
            # Kill the Linux process group BEFORE closing wsl.exe in finally; killing wsl.exe alone orphans Linux children.
            if group is not None:
                with (
                    anyio.move_on_after(3, shield=True),
                    suppress(
                        asyncssh.Error, asyncio.TimeoutError, OSError, GhosthandError
                    ),
                ):
                    state = await cancel_group()
            if isinstance(exc, asyncio.CancelledError):
                raise
            # Re-raise external cancellation if it arrived while cancel_group was shielded.
            await anyio.lowlevel.checkpoint_if_cancelled()
            exit_code = None
            timed_out = True
        finally:
            if process is not None:
                if group is None:
                    # Release the wrapper's blocking read if startup failed before sending 'start'.
                    with suppress(Exception):
                        process.stdin.write_eof()
                process.close()
                # Reap WSL subprocesses under a shielded timeout; AsyncSSH processes only need close().
                aclose = getattr(process, "aclose", None)
                if aclose is not None:
                    with anyio.move_on_after(3, shield=True), suppress(Exception):
                        await aclose()

    if streams is not None:
        for stream in streams.values():
            stream.append("", final=True)

    result = {
        "exit_code": exit_code,
        "stdout": stdout.head if search else stdout.display(),
        "stderr": stderr.display(),
        "stdout_truncated": stdout.total > limit,
        "stderr_truncated": stderr.total > limit,
        "duration_ms": round((monotonic() - started) * 1000),
        "timed_out": timed_out,
        "process_state": state,
    }
    if streams is not None and (stdout.total > limit or stderr.total > limit):
        result["output_id"] = project.outputs.store(streams)
        for name, stream_buf in streams.items():
            if stream_buf.total > limit:
                result[f"{name}_total_chars"] = stream_buf.total
                result[f"{name}_cached_chars"] = stream_buf.capture.tell()
                omitted = stream_buf.omitted_range()
                if omitted is not None:
                    result[f"{name}_omitted_offset"] = omitted[0]
    return result


def with_exec_details(
    result: dict[str, Any], details: dict[str, Any]
) -> dict[str, Any]:
    payload = {**result, **details}
    if result["timed_out"]:
        payload["error_code"] = "TIMEOUT"
    return payload


async def execute(
    project: SSHProject,
    details: dict[str, Any],
    command: str,
    cwd: str,
    timeout: int,
) -> dict[str, Any]:
    path = relative_path(cwd)
    if timeout < 1 or not command.strip() or "\0" in command:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "Provide a nonempty command and a positive timeout",
        )
    project.settings.check_command(command)
    async with project._session() as (connection, sftp, root):
        details["cwd"] = str(root / path)
        directory = await resolve_path(sftp, root, path)
        details["cwd"] = str(directory)
        if not await sftp.isdir(str(directory)):
            raise GhosthandError("PATH_NOT_FOUND", "cwd must be a directory")
        result = await run_command(project, connection, command, directory, timeout)
    return with_exec_details(result, details)


def _wrap_search_window(producer: str, needle: str) -> str:
    # Truncate long matching lines around the match on the remote host while preserving
    # the producer's POSIX exit status (0/1/2) without bash pipefail.
    return (
        f"exec 3>&1; rc=$( ({{ {producer}; echo $? >&4; }} | "
        f"GHOSTHAND_PATTERN={needle} awk {_SEARCH_AWK_WINDOW} >&3) 4>&1 ); "
        'exit "$rc"'
    )


def _truncate_match_text(text: str, pattern: str, *, partial_eof: bool = False) -> str:
    text = text.removesuffix("\r")
    has_left = text.startswith(_TRUNCATED_PREFIX)
    if has_left:
        text = text[len(_TRUNCATED_PREFIX) :]
    has_right = text.endswith(_TRUNCATED_SUFFIX)
    if has_right:
        text = text[: -len(_TRUNCATED_SUFFIX)]
    if len(text) > _MAX_MATCH_TEXT:
        n = len(text)
        idx = text.find(pattern) if pattern else -1
        if idx < 0:
            start = 0
        elif len(pattern) >= _MAX_MATCH_TEXT:
            start = idx
        else:
            start = idx - (_MAX_MATCH_TEXT - len(pattern)) // 2
            start = max(0, min(start, n - _MAX_MATCH_TEXT))
        end = start + _MAX_MATCH_TEXT
        has_left = has_left or start > 0
        has_right = has_right or end < n
        text = text[start:end]
    if partial_eof:
        has_right = True
    prefix = _TRUNCATED_PREFIX if has_left else ""
    suffix = _TRUNCATED_SUFFIX if has_right else ""
    return f"{prefix}{text}{suffix}"


async def search(
    project: SSHProject,
    details: dict[str, Any],
    pattern: str,
    sub_path: str,
    max_results: int,
    include_hidden: bool,
) -> dict[str, Any]:
    path = relative_path(sub_path)
    if not pattern or "\0" in pattern or "\n" in pattern or max_results < 1:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "Provide a nonempty single-line pattern and a positive max_results",
        )
    needle = shlex.quote(pattern)

    async def _op(
        connection: RemoteConnection,
        sftp: RemoteFileSystem,
        root: PurePosixPath,
    ) -> dict[str, Any]:
        details["path"] = str(root / path)
        resolved = await resolve_path(sftp, root, path)
        details["path"] = str(resolved)
        kind = (await sftp.stat(str(resolved))).type
        if kind not in (FILEXFER_TYPE_REGULAR, FILEXFER_TYPE_DIRECTORY):
            raise GhosthandError(
                "INVALID_ARGUMENT",
                "sub_path must be a regular file or directory",
            )
        rel = resolved.relative_to(root)
        effective_hidden = include_hidden or any(
            part.startswith(".") and part not in (".", "..") for part in rel.parts
        )
        hidden = " --hidden" if effective_hidden else ""
        rg_opts = f"--no-require-git{hidden}"
        rg = "rg --no-config --color=never --null -n -H -F"
        if rel == PurePosixPath("."):
            rg_producer = f"{rg} {rg_opts} -- {needle} ."
        else:
            # Explicit rg paths bypass ignore rules. Filter root's eligible file list first.
            scope = shlex.quote(f"./{rel}")
            select = shlex.quote(
                r'BEGIN { RS = ORS = "\0"; scope = ENVIRON["GHOSTHAND_SCOPE"] } '
                '$0 == scope || index($0, scope "/") == 1'
            )
            batch = shlex.quote(
                f'pattern=$1; shift; {rg} -- "$pattern" "$@"; [ "$?" -le 1 ]'
            )
            rg_producer = (
                f"rg --no-config {rg_opts} --files -0 . | GHOSTHAND_SCOPE={scope} awk {select} | "
                f"xargs -0 -r sh -c {batch} sh {needle}"
            )
        rg_command = _wrap_search_window(rg_producer, needle)
        exclusions = (
            ""
            if effective_hidden
            else " ':(glob,exclude)**/.*' ':(glob,exclude)**/.*/**'"
        )
        # :(literal) prevents git pathspec metacharacters in sub_path from acting as globs.
        literal_target = shlex.quote(":(literal)" + str(rel))
        git_grep = (
            "git grep --no-index --exclude-standard --no-color --no-column "
            f"--null -n -F -I -e {needle} -- {literal_target}{exclusions}"
        )
        git = _wrap_search_window(git_grep, needle)
        # Prefer Linux rg/git on WSL rather than Windows binaries on DrvFs PATH.
        clean_path = getattr(connection, "clean_path", None)
        path_setup = f"export PATH={shlex.quote(clean_path)}; " if clean_path else ""
        command = (
            f"{path_setup}"
            f"if command -v rg >/dev/null 2>&1; then {rg_command}; "
            f"elif command -v git >/dev/null 2>&1; then {git}; "
            f"else exit {_SEARCH_BACKEND_UNAVAILABLE}; fi"
        )
        return await run_command(
            project, connection, command, root, timeout=30, search=True
        )

    result = await project._run_idempotent(_op)
    if result["exit_code"] == _SEARCH_BACKEND_UNAVAILABLE:
        raise GhosthandError(
            "SEARCH_BACKEND_MISSING",
            "Remote search requires ripgrep (rg) or Git",
        )
    output = result.pop("stdout")
    truncated = result.pop("stdout_truncated")
    matches = []
    # Collect up to max_results+1 records to detect truncation; normalize rg (path\0line:text) and git grep (path\0line\0text).
    while output and len(matches) <= max_results:
        filename, separator, record = output.partition("\0")
        row, newline, output = record.partition("\n")
        if not separator:
            break
        partial_eof = not newline
        if partial_eof and not truncated:
            break
        line, sep, text = row.replace("\0", ":", 1).partition(":")
        # Skip malformed or non-UTF-8 (replacement-char) filenames from remote output.
        if (
            sep
            and line.isdecimal()
            and "\\" not in filename
            and "\ufffd" not in filename
        ):
            matches.append(
                {
                    "path": str(PurePosixPath(filename)),
                    "line": int(line),
                    "text": _truncate_match_text(
                        text, pattern, partial_eof=partial_eof
                    ),
                }
            )
        if partial_eof:
            break
    if not matches and not truncated and result["exit_code"] == 0:
        result["exit_code"] = 1
    result["matches"] = matches[:max_results]
    result["output_truncated"] = truncated
    result["truncated"] = truncated or len(matches) > max_results
    return with_exec_details(result, details)
