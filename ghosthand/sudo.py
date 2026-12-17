"""Interactive desktop-approved root execution with byte-gated single-use sudo password delivery."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

import anyio

from . import sudo_prompt
from .backend import ProjectContext
from .errors import RECONNECT_ERRORS, GhosthandError
from .exec_output import TerminalOutputBuffer, collect_streams
from .remote_exec import with_exec_details
from .remote_files import parse_write_path, resolve_cwd_path

EventCallback = Callable[[dict[str, Any]], Awaitable[None] | None]
_EVENT_SINK: contextvars.ContextVar[EventCallback | None] = contextvars.ContextVar(
    "ghosthand_sudo_event_sink", default=None
)


@contextmanager
def event_sink(callback: EventCallback | None) -> Iterator[None]:
    """Bind a per-task event callback for sudo lifecycle notices."""
    token = _EVENT_SINK.set(callback)
    try:
        yield
    finally:
        _EVENT_SINK.reset(token)


async def _emit_event(
    callback: EventCallback | None, payload: dict[str, Any]
) -> None:
    if callback is None:
        return
    result = callback(payload)
    if inspect.isawaitable(result):
        await result


async def _approve_sudo(review: dict[str, Any]) -> bytes:
    if os.name != "nt":
        raise GhosthandError(
            "APPROVAL_UNAVAILABLE", "An interactive Windows desktop is required"
        )
    script = Path(sudo_prompt.__file__).resolve()
    # Launch sudo_prompt.py isolated (-I) with no console window; password is returned only over private stdout pipe.
    try:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(script),
            cwd=script.parent,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError:
        raise GhosthandError(
            "APPROVAL_UNAVAILABLE", "Could not open the local password dialog"
        ) from None
    try:
        data, _ = await asyncio.wait_for(
            child.communicate(
                json.dumps(review, ensure_ascii=True, indent=2).encode("ascii")
            ),
            timeout=sudo_prompt.TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        raise GhosthandError(
            "APPROVAL_TIMEOUT", "The 120-second approval period expired"
        ) from None
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
            with anyio.CancelScope(shield=True):
                await child.wait()
    if child.returncode == sudo_prompt.CANCELLED_EXIT_CODE:
        raise GhosthandError("APPROVAL_CANCELLED", "User cancelled sudo approval")
    # Exit code 3 is sudo_prompt's internal timeout code; 4 is cancel (exit 1 is reserved for Python exceptions).
    if child.returncode == 3:
        raise GhosthandError(
            "APPROVAL_TIMEOUT", "The 120-second approval period expired"
        )
    require_password = review.get("require_password") is not False
    # Reject unexpected stdout bytes in passwordless WSL-root mode so the approval protocol stays strict.
    if child.returncode != 0 or (
        not sudo_prompt.valid_password(data) if require_password else bool(data)
    ):
        raise GhosthandError(
            "APPROVAL_UNAVAILABLE", "Local password dialog unavailable or invalid"
        )
    return data


async def execute(
    project: ProjectContext,
    details: dict[str, Any],
    argv: list[str],
    cwd: str,
    timeout: int,
    *,
    on_event: EventCallback | None = None,
) -> dict[str, Any]:
    callback = _EVENT_SINK.get() if on_event is None else on_event
    details["process_state"] = "not_started"
    if not project.sudo_enabled:
        raise GhosthandError("SUDO_DISABLED", "Desktop sudo approval is disabled")
    settings = project.settings
    restrict = settings.effective_restrict_to_root
    writable_roots = settings.writable_roots
    path = parse_write_path(cwd, writable_roots, restrict=restrict)
    # Require an absolute executable path (no shell parsing) so the user reviews the exact binary and argv.
    if (
        timeout < 1
        or not argv
        or not argv[0].startswith("/")
        or any("\0" in arg for arg in argv)
    ):
        raise GhosthandError(
            "INVALID_ARGUMENT",
            "Provide absolute executable argv and a positive timeout",
        )
    # Fail fast with SUDO_BUSY rather than queuing multiple desktop approval dialogs.
    if project._sudo_slot.locked():
        raise GhosthandError("SUDO_BUSY", "Another sudo request is pending")
    async with project._sudo_slot, project._session() as (connection, sftp, root):
        details["cwd"] = str(path if path.is_absolute() else root / path)
        resolved_dir, _ = await resolve_cwd_path(
            sftp, root, writable_roots, cwd, restrict=restrict
        )
        directory = str(resolved_dir)
        details["cwd"] = directory
        if not await sftp.isdir(directory):
            raise GhosthandError("PATH_NOT_FOUND", "cwd must be a directory")
        if project.settings.is_wsl:
            assert project._resolved_wsl is not None
            wsl_distro, wsl_user, wsl_uid = project._resolved_wsl
            # WSL distros configured as root already run as uid 0; still require desktop approval, but skip sudo -S.
            require_password = wsl_uid != 0
            review: dict[str, Any] = {
                "wsl_distro": wsl_distro,
                "user": wsl_user,
                "run_as": "root",
                "cwd": directory,
                "argv": argv,
                "timeout_seconds": timeout,
                "require_password": require_password,
            }
        else:
            require_password = True
            review = {
                "host": project.settings.host,
                "port": project.settings.port,
                "user": project.settings.user,
                "run_as": "root",
                "cwd": directory,
                "argv": argv,
                "timeout_seconds": timeout,
            }
        await _emit_event(
            callback,
            {
                "event": "sudo_approval_waiting",
                "timeout_seconds": sudo_prompt.TIMEOUT_SECONDS,
            },
        )
        password = await _approve_sudo(review)
        stdout = TerminalOutputBuffer(project.settings.output_limit)
        stderr = TerminalOutputBuffer(project.settings.output_limit)
        process = None
        started = monotonic()
        timed_out = False
        code: int | None = None
        try:
            await _emit_event(callback, {"event": "sudo_approved"})
            auth = "GH-AUTH-" + uuid4().hex
            ready = "GH-READY-" + uuid4().hex
            release = uuid4().hex
            # The reviewed program cannot produce any output until the client disarms
            # password delivery and releases this fixed gate. Its fd 0 is always /dev/null.
            gate = (
                'cd -P "$1" && [ "$PWD" = "$1" ] || exit 125; '
                'printf %s "$2" >&2; IFS= read -r ack && [ "$ack" = "$3" ] || exit 125; '
                'shift 3; exec "$@" </dev/null'
            )
            if require_password:
                # env -i + sudo -k -S clears ambient env/cached timestamps and uses a per-call random prompt token to prevent spoofing.
                launch = shlex.join(
                    [
                        "/usr/bin/env",
                        "-i",
                        "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
                        "/usr/bin/sudo",
                        "-k",
                        "-S",
                        "-p",
                        auth,
                        "-u",
                        "root",
                        "--",
                        "/bin/sh",
                        "-c",
                        gate,
                        "ghosthand",
                        directory,
                        ready,
                        release,
                        *argv,
                    ]
                )
            else:
                launch = shlex.join(
                    [
                        "/usr/bin/env",
                        "-i",
                        "PATH=/usr/sbin:/usr/bin:/sbin:/bin",
                        "/bin/sh",
                        "-c",
                        gate,
                        "ghosthand",
                        directory,
                        ready,
                        release,
                        *argv,
                    ]
                )

            async def run():
                nonlocal process, password
                process = await connection.create_process(
                    "exec " + launch, request_pty=False, encoding="utf-8", errors="replace"
                )
                expected: tuple[str, ...] = (auth, ready) if require_password else (ready,)
                prefix = ""
                # Read stderr 1 byte at a time so password is sent ONLY on exact leading auth token and disarmed on mismatch or ready.
                while True:
                    char = await process.stderr.read(1)
                    prefix += char
                    if not char or not any(
                        marker.startswith(prefix) for marker in expected
                    ):
                        stderr.append(prefix)
                        break
                    if prefix == ready:
                        # Flip to unknown the instant release is written; remote execution may have side effects from here on.
                        details["process_state"] = "unknown"
                        process.stdin.write(release + "\n")
                        break
                    if require_password and prefix == auth:
                        process.stdin.write(password.decode("utf-8") + "\n")
                        password = b""
                        expected = (ready,)
                        prefix = ""
                password = b""
                process.stdin.write_eof()
                return await collect_streams(process, stdout, stderr)

            started = monotonic()
            try:
                try:
                    code = await asyncio.wait_for(run(), timeout)
                finally:
                    stdout.append("", final=True)
                    stderr.append("", final=True)
            except asyncio.TimeoutError:
                timed_out, code = True, None
            except RECONNECT_ERRORS:
                # Attach already-collected output before propagating so callers can inspect partial state.
                details.update(
                    exit_code=None,
                    stdout=stdout.display(),
                    stderr=stderr.display(),
                    stdout_truncated=stdout.total > stdout.limit,
                    stderr_truncated=stderr.total > stderr.limit,
                )
                raise
        finally:
            # Drop password reference on every exit path and reap WSL subprocesses under a shielded timeout.
            password = b""
            if process is not None:
                process.close()
                aclose = getattr(process, "aclose", None)
                if aclose is not None:
                    with anyio.move_on_after(3, shield=True), suppress(Exception):
                        await aclose()
        if code is not None and details["process_state"] == "unknown":
            details["process_state"] = "exited"
        result = {
            "exit_code": code,
            "stdout": stdout.display(),
            "stderr": stderr.display(),
            "stdout_truncated": stdout.total > stdout.limit,
            "stderr_truncated": stderr.total > stderr.limit,
            "duration_ms": round((monotonic() - started) * 1000),
            "timed_out": timed_out,
        }
        if code is None and not timed_out:
            result["error_code"] = "CONNECTION_FAILED"
        elif details["process_state"] == "not_started":
            result["error_code"] = "SUDO_NOT_STARTED"
        return with_exec_details(result, details)
