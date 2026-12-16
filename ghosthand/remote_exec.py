"""Remote shell execution, process-group cancellation, and ripgrep/git literal search."""

from __future__ import annotations

import asyncio
import re
import shlex
from contextlib import suppress
from pathlib import PurePosixPath
from time import monotonic
from typing import Any

import anyio
import asyncssh
from asyncssh.constants import FILEXFER_TYPE_DIRECTORY, FILEXFER_TYPE_REGULAR

from .backend import ProjectContext, RemoteConnection, RemoteFileSystem
from .errors import GhosthandError
from .exec_output import OutputBuffer, PagedOutputBuffer, collect_streams
from .remote_files import (
    parse_read_path,
    relative_path,
    resolve_path,
    resolve_read_path,
)

_SEARCH_BACKEND_UNAVAILABLE = 69  # EX_UNAVAILABLE
_MAX_MATCH_TEXT = 500
_TRUNCATED_PREFIX = "...[truncated] "
_TRUNCATED_SUFFIX = " ...[truncated]"
# POSIX awk filter (gawk/mawk compatible) that separates the NUL/colon header from
# match text and keeps a match-centered window of _MAX_MATCH_TEXT chars on the remote host.
_SEARCH_AWK_WINDOW = shlex.quote(
    " ".join(
        (
            'BEGIN { nul = "\\0"; icase = (ENVIRON["GHOSTHAND_ICASE"] == "1");',
            'pat = ENVIRON["GHOSTHAND_PATTERN"]; lpat = icase ? tolower(pat) : pat; plen = length(pat);',
            f'max = {_MAX_MATCH_TEXT}; pre = "{_TRUNCATED_PREFIX}"; suf = "{_TRUNCATED_SUFFIX}" }}',
            "{ p1 = index($0, nul); if (!p1) { print; next }",
            'rest = substr($0, p1 + 1); pn = index(rest, nul); pc = index(rest, ":");',
            "p2 = (pn && (!pc || pn < pc)) ? pn : pc; if (!p2) { print; next }",
            "hdr = substr($0, 1, p1 + p2); txt = substr(rest, p2 + 1); n = length(txt);",
            'if (n > 0 && substr(txt, n, 1) == "\\r") { txt = substr(txt, 1, n - 1); n-- }',
            'if (n <= max) { printf "%s%s\\n", hdr, txt; next }',
            "pos = (plen > 0) ? (icase ? index(tolower(txt), lpat) : index(txt, pat)) : 0;",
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
    project: ProjectContext,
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
                    result[f"{name}_omitted_end"] = omitted[1]
    return result


def with_exec_details(
    result: dict[str, Any], details: dict[str, Any]
) -> dict[str, Any]:
    payload = {**result, **details}
    if result["timed_out"]:
        payload["error_code"] = "TIMEOUT"
    return payload


async def execute(
    project: ProjectContext,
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


def _wrap_search_window(
    producer: str,
    needle: str,
    *,
    regex: bool = False,
    ignore_case: bool = False,
) -> str:
    # Truncate long matching lines around the match on the remote host while preserving
    # the producer's POSIX exit status (0/1/2) without bash pipefail.
    awk_pat = "''" if regex else needle
    icase_env = "GHOSTHAND_ICASE=1 " if (not regex and ignore_case) else ""
    return (
        f"exec 3>&1; rc=$( ({{ {producer}; echo $? >&4; }} | "
        f"{icase_env}GHOSTHAND_PATTERN={awk_pat} awk {_SEARCH_AWK_WINDOW} >&3) 4>&1 ); "
        'exit "$rc"'
    )


def _escape_git_glob(text: str) -> str:
    return "".join(f"\\{ch}" if ch in "\\*?[]" else ch for ch in text)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = [r"\A"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if i + 1 < n:
                out.append(re.escape(pattern[i + 1]))
                i += 2
            else:
                out.append(r"\\")
                i += 1
        elif ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                if pattern[j] == "\\" and j + 1 < n:
                    j += 2
                else:
                    j += 1
            if j >= n:
                out.append(r"\[")
                i += 1
            else:
                body = pattern[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                if body.startswith("^"):
                    out.append(f"[{body}/]")
                else:
                    out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append(r"\Z")
    return re.compile("".join(out))


def _glob_match(pattern: str, text: str) -> bool:
    try:
        return _glob_to_regex(pattern).match(text) is not None
    except re.error:
        return False


def _normalize_glob(raw: str) -> tuple[str, bool, bool]:
    """Return (cleaned_pattern, anchored, dir_only) for a glob body without leading '!'."""
    rooted = raw.startswith("/")
    pat = raw.lstrip("/")
    dir_only = pat.endswith("/")
    pat_clean = pat.rstrip("/")
    anchored = rooted or ("/" in pat_clean)
    return pat_clean, anchored, dir_only


def _glob_matches_file(rel: PurePosixPath, raw: str) -> bool:
    pat_clean, anchored, dir_only = _normalize_glob(raw)
    if not pat_clean:
        return False
    if dir_only:
        effective = f"{pat_clean}/**" if anchored else f"**/{pat_clean}/**"
    else:
        effective = pat_clean if anchored else f"**/{pat_clean}"
    return _glob_match(effective, rel.as_posix())


def _git_grep_pathspecs(
    rel: PurePosixPath,
    is_file: bool,
    effective_hidden: bool,
    globs: list[str],
) -> list[str]:
    positive_raw = [g for g in globs if not g.startswith("!")]
    negative_raw = [g[1:] for g in globs if g.startswith("!")]
    rel_str = str(rel)
    excludes: list[str] = (
        []
        if effective_hidden
        else [":(glob,exclude)**/.*", ":(glob,exclude)**/.*/**"]
    )
    for body in negative_raw:
        pat_clean, anchored, dir_only = _normalize_glob(body)
        if not pat_clean:
            continue
        base = pat_clean if anchored else f"**/{pat_clean}"
        if dir_only:
            excludes.append(f":(glob,exclude){base}/**")
        elif base.endswith("/**"):
            excludes.append(f":(glob,exclude){base}")
        else:
            excludes.append(f":(glob,exclude){base}")
            excludes.append(f":(glob,exclude){base}/**")

    if not positive_raw:
        # :(literal) prevents git pathspec metacharacters in sub_path from acting as globs.
        return [f":(literal){rel_str}", *excludes]

    if rel == PurePosixPath("."):
        positives: list[str] = []
        for raw in positive_raw:
            pat_clean, anchored, dir_only = _normalize_glob(raw)
            if not pat_clean:
                continue
            base = pat_clean if anchored else f"**/{pat_clean}"
            if dir_only:
                positives.append(f":(glob){base}/**")
            else:
                positives.append(f":(glob){base}")
        if not positives:
            return [f":(literal){rel_str}", f":(literal,exclude){rel_str}"]
        return [*positives, *excludes]

    if is_file:
        if any(_glob_matches_file(rel, raw) for raw in positive_raw):
            return [f":(literal){rel_str}", *excludes]
        return [f":(literal){rel_str}", f":(literal,exclude){rel_str}"]

    # rel is a subdirectory: scope every positive glob beneath escaped rel.
    esc_rel = _escape_git_glob(rel_str)
    rel_prefix = f"{rel_str}/"
    positives = []
    for raw in positive_raw:
        rooted = raw.startswith("/")
        pat_clean, anchored, dir_only = _normalize_glob(raw)
        if not pat_clean:
            continue
        if not anchored:
            if dir_only:
                if any(_glob_match(pat_clean, part) for part in rel.parts):
                    positives.append(f":(glob){esc_rel}/**")
                else:
                    positives.append(f":(glob){esc_rel}/**/{pat_clean}/**")
            else:
                positives.append(f":(glob){esc_rel}/**/{pat_clean}")
        elif pat_clean == rel_str:
            positives.append(f":(glob){esc_rel}/**")
        elif pat_clean.startswith(rel_prefix):
            suffix = pat_clean[len(rel_prefix) :]
            if dir_only:
                positives.append(f":(glob){esc_rel}/{suffix}/**")
            else:
                positives.append(f":(glob){esc_rel}/{suffix}")
        elif rooted:
            continue
        else:
            if dir_only:
                positives.append(f":(glob){esc_rel}/{pat_clean}/**")
            else:
                positives.append(f":(glob){esc_rel}/{pat_clean}")

    if not positives:
        return [f":(literal){rel_str}", f":(literal,exclude){rel_str}"]
    return [*positives, *excludes]


def _truncate_match_text(
    text: str,
    pattern: str,
    *,
    partial_eof: bool = False,
    regex: bool = False,
    ignore_case: bool = False,
) -> str:
    text = text.removesuffix("\r")
    has_left = text.startswith(_TRUNCATED_PREFIX)
    if has_left:
        text = text[len(_TRUNCATED_PREFIX) :]
    has_right = text.endswith(_TRUNCATED_SUFFIX)
    if has_right:
        text = text[: -len(_TRUNCATED_SUFFIX)]
    if len(text) > _MAX_MATCH_TEXT:
        n = len(text)
        idx = -1
        match_len = len(pattern)
        if pattern:
            if regex:
                try:
                    found = re.search(
                        pattern, text, re.IGNORECASE if ignore_case else 0
                    )
                except re.error:
                    found = None
                if found is not None:
                    idx = found.start()
                    match_len = found.end() - found.start()
            elif ignore_case:
                idx = text.lower().find(pattern.lower())
            else:
                idx = text.find(pattern)
        if idx < 0:
            start = 0
        elif match_len >= _MAX_MATCH_TEXT:
            start = idx
        else:
            start = idx - (_MAX_MATCH_TEXT - match_len) // 2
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
    project: ProjectContext,
    details: dict[str, Any],
    pattern: str,
    sub_path: str,
    max_results: int,
    include_hidden: bool,
    *,
    regex: bool = False,
    ignore_case: bool = False,
    globs: list[str] | None = None,
) -> dict[str, Any]:
    readonly_roots = project.settings.readonly_roots
    parsed = parse_read_path(sub_path, readonly_roots)
    if not pattern or "\0" in pattern or "\n" in pattern or max_results < 1:
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "Provide a nonempty single-line pattern and a positive max_results",
        )
    active_globs: list[str] = []
    if globs is not None:
        raw_globs: object = globs
        if not isinstance(raw_globs, list):
            raise GhosthandError(
                "INVALID_ARGUMENT",
                "globs must be a list of nonempty single-line glob strings",
                fields=["globs"],
            )
        for item in raw_globs:
            if (
                not isinstance(item, str)
                or not item
                or item == "!"
                or "\0" in item
                or "\n" in item
            ):
                raise GhosthandError(
                    "INVALID_ARGUMENT",
                    "Each glob must be a nonempty single-line pattern and not '!' alone",
                    fields=["globs"],
                )
            active_globs.append(item)
    needle = shlex.quote(pattern)

    async def _op(
        connection: RemoteConnection,
        sftp: RemoteFileSystem,
        root: PurePosixPath,
    ) -> tuple[dict[str, Any], PurePosixPath, bool, int]:
        details["path"] = str(parsed if parsed.is_absolute() else root / parsed)
        resolved, is_readonly = await resolve_read_path(
            sftp, root, readonly_roots, sub_path
        )
        details["path"] = str(resolved)
        kind = (await sftp.stat(str(resolved))).type
        if kind not in (FILEXFER_TYPE_REGULAR, FILEXFER_TYPE_DIRECTORY):
            raise GhosthandError(
                "INVALID_ARGUMENT",
                "sub_path must be a regular file or directory",
            )
        fixed = "" if regex else " -F"
        icase = " -i" if ignore_case else ""
        glob_opts = "".join(f" -g {shlex.quote(g)}" for g in active_globs)
        rg = f"rg --no-config --color=never --null -n -H{fixed}{icase}"
        if not is_readonly:
            rel = resolved.relative_to(root)
            effective_hidden = include_hidden or any(
                part.startswith(".") and part not in (".", "..") for part in rel.parts
            )
            hidden = " --hidden" if effective_hidden else ""
            rg_opts = f"--no-require-git{hidden}{glob_opts}"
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
            git_rel = rel
            search_cwd = root
        else:
            effective_hidden = include_hidden or any(
                part.startswith(".") and part not in (".", "..")
                for part in resolved.parts
            )
            hidden = " --hidden" if effective_hidden else ""
            rg_opts = f"--no-require-git{hidden}{glob_opts}"
            if kind == FILEXFER_TYPE_DIRECTORY:
                rg_producer = f"{rg} {rg_opts} -- {needle} ."
                git_rel = PurePosixPath(".")
                search_cwd = resolved
            else:
                target_file = shlex.quote(f"./{resolved.name}")
                git_rel = PurePosixPath(resolved.name)
                search_cwd = resolved.parent
                pos_globs = [g for g in active_globs if not g.startswith("!")]
                neg_globs = [g[1:] for g in active_globs if g.startswith("!")]
                file_excluded = (
                    bool(pos_globs)
                    and not any(_glob_matches_file(git_rel, g) for g in pos_globs)
                ) or any(_glob_matches_file(git_rel, g) for g in neg_globs)
                if file_excluded:
                    rg_producer = "false"
                else:
                    rg_producer = f"{rg} {rg_opts} -- {needle} {target_file}"
        rg_command = _wrap_search_window(
            rg_producer, needle, regex=regex, ignore_case=ignore_case
        )
        git_mode = "-E" if regex else "-F"
        git_icase = " -i" if ignore_case else ""
        git_pathspecs = " ".join(
            shlex.quote(spec)
            for spec in _git_grep_pathspecs(
                git_rel,
                is_file=(kind == FILEXFER_TYPE_REGULAR),
                effective_hidden=effective_hidden,
                globs=active_globs,
            )
        )
        git_grep = (
            "git grep --no-index --exclude-standard --no-color --no-column "
            f"--null -n {git_mode}{git_icase} -I -e {needle} -- {git_pathspecs}"
        )
        git = _wrap_search_window(
            git_grep, needle, regex=regex, ignore_case=ignore_case
        )
        # Prefer Linux rg/git on WSL rather than Windows binaries on DrvFs PATH.
        clean_path = getattr(connection, "clean_path", None)
        path_setup = f"export PATH={shlex.quote(clean_path)}; " if clean_path else ""
        command = (
            f"{path_setup}"
            f"if command -v rg >/dev/null 2>&1; then {rg_command}; "
            f"elif command -v git >/dev/null 2>&1; then {git}; "
            f"else exit {_SEARCH_BACKEND_UNAVAILABLE}; fi"
        )
        return (
            await run_command(
                project, connection, command, search_cwd, timeout=30, search=True
            ),
            resolved,
            is_readonly,
            kind,
        )

    result, resolved, is_readonly, kind = await project._run_idempotent(_op)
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
            if not is_readonly:
                match_path: str | None = str(PurePosixPath(filename))
            elif kind == FILEXFER_TYPE_REGULAR:
                match_path = str(resolved)
            else:
                rel_match = PurePosixPath(filename)
                if ".." in rel_match.parts or (
                    rel_match.is_absolute() and not rel_match.is_relative_to(resolved)
                ):
                    match_path = None
                else:
                    match_path = str(resolved / rel_match)
            if match_path is not None:
                matches.append(
                    {
                        "path": match_path,
                        "line": int(line),
                        "text": _truncate_match_text(
                            text,
                            pattern,
                            partial_eof=partial_eof,
                            regex=regex,
                            ignore_case=ignore_case,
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
