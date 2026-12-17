"""Stdlib-only daemon discovery, single-instance lock, background spawn, and NDJSON client.

The CLI hot path imports only this module and the standard library so client commands start
fast; the daemon reuses the same state paths and lock helpers.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any

STATE_FILE = "daemon.json"
LOCK_FILE = "daemon.lock"
_CONNECT_TIMEOUT = 2.0
_START_TIMEOUT = 15.0
_DETACHED_PROCESS: int = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_CREATE_NEW_PROCESS_GROUP: int = getattr(
    subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
)
_CREATE_BREAKAWAY_FROM_JOB: int = getattr(
    subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000
)


class ClientError(Exception):
    """CLI-side failure carrying a machine-readable error_code from the daemon or local validation."""

    def __init__(
        self, error_code: str, message: str, details: dict[str, Any] | None = None
    ):
        super().__init__(message)
        self.error_code = error_code
        self.details = details or {}

    def payload(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": str(self),
            "details": self.details,
        }


def state_dir() -> Path:
    """Per-user runtime directory holding daemon.json and the single-instance lock."""
    override = os.environ.get("GHOSTHAND_STATE_DIR")
    if override:
        return Path(override).resolve()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "ghosthand"
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return (Path(runtime) if runtime else Path.home() / ".cache") / "ghosthand"


def canonical_path(path: Path) -> str:
    """Case-normalized resolved path string for consistent per-project scoping."""
    return os.path.normcase(str(path.resolve()))


def output_cache_dir(project_root: Path) -> Path:
    """Per-project directory under state_dir()/outputs/ holding persisted exec output entries."""
    scope = hashlib.sha256(canonical_path(project_root).encode("utf-8")).hexdigest()[:16]
    return state_dir() / "outputs" / scope


def user_config_path() -> Path:
    """User-level daemon policy file (%APPDATA%/ghosthand or $XDG_CONFIG_HOME/ghosthand)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
    else:
        base = os.environ.get("XDG_CONFIG_HOME")
        root = Path(base) if base else Path.home() / ".config"
    return root / "ghosthand" / "config.toml"


def try_lock(path: Path) -> IO[bytes] | None:
    """Take an exclusive non-blocking lock; return the open handle, or None if another holder exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # The handle must stay open (not a with-block) for the lock to persist.
    handle = open(path, "a+b")  # noqa: SIM115
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def release_lock(handle: IO[bytes]) -> None:
    if os.name == "nt":
        import msvcrt

        # Unlock explicitly: Windows may release region locks on close only after a delay.
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    handle.close()


def daemon_running() -> bool:
    """A live daemon holds the lock for its whole lifetime, so a free lock means any daemon.json is stale."""
    handle = try_lock(state_dir() / LOCK_FILE)
    if handle is None:
        return True
    release_lock(handle)
    return False


def read_state() -> dict[str, Any] | None:
    try:
        state = json.loads((state_dir() / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(state, dict)
        and isinstance(state.get("port"), int)
        and isinstance(state.get("token"), str)
    ):
        return state
    return None


def _connect_running() -> tuple[socket.socket, str] | None:
    state = read_state()
    # Check the lock first so a stale port reused by another program never receives the token.
    if state is None or not daemon_running():
        return None
    try:
        sock = socket.create_connection(
            ("127.0.0.1", state["port"]), timeout=_CONNECT_TIMEOUT
        )
    except OSError:
        return None
    return sock, state["token"]


def _spawn() -> subprocess.Popen[bytes]:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    python = Path(sys.executable)
    cmd = [str(python), "-m", "ghosthand.daemon"]
    env: dict[str, str] | None = None
    if os.environ.get("GHOSTHAND_STATE_DIR"):
        env = dict(os.environ)
        env["GHOSTHAND_STATE_DIR"] = str(directory)
    if os.name == "nt":
        # pythonw (GUI subsystem) never allocates a console window, even through the venv
        # redirector. DETACHED_PROCESS drops the caller's console but keeps the interactive
        # desktop session, so the sudo Tk approval dialog can still appear.
        windowless = python.with_name("pythonw.exe")
        if windowless.is_file():
            cmd[0] = str(windowless)
        base_flags = _DETACHED_PROCESS | _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
        # Break out of an outer Job Object (e.g. agent shell runners) when permitted so the
        # background daemon survives the shell exiting; fall back cleanly if the Job denies it.
        try:
            return subprocess.Popen(
                cmd,
                cwd=directory,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=base_flags | _CREATE_BREAKAWAY_FROM_JOB,
                start_new_session=False,
            )
        except OSError as exc:
            if not isinstance(exc, PermissionError) and getattr(
                exc, "winerror", None
            ) != 5:
                raise
        return subprocess.Popen(
            cmd,
            cwd=directory,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=base_flags,
            start_new_session=False,
        )
    # cwd=state dir so the daemon never pins (and blocks deletion of) a project directory.
    return subprocess.Popen(
        cmd,
        cwd=directory,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=0,
        start_new_session=True,
    )


def _start_daemon() -> tuple[socket.socket, str]:
    child: subprocess.Popen[bytes] | None = None
    deadline = time.monotonic() + _START_TIMEOUT
    while time.monotonic() < deadline:
        connected = _connect_running()
        if connected is not None:
            return connected
        try:
            if child is None and not daemon_running():
                child = _spawn()
            elif child is not None and child.poll() is not None and not daemon_running():
                raise ClientError(
                    "DAEMON_START_FAILED",
                    f"Ghosthand daemon exited during startup (exit code {child.returncode}); "
                    "run `ghosthand daemon run` to see the error",
                )
        except OSError as exc:
            raise ClientError(
                "DAEMON_START_FAILED",
                f"Failed to start ghosthand daemon: {exc}",
            ) from exc
        time.sleep(0.05)
    raise ClientError(
        "DAEMON_START_FAILED",
        f"Ghosthand daemon did not become ready within {_START_TIMEOUT:.0f}s",
    )


def _exchange(
    sock: socket.socket,
    token: str,
    message: dict[str, Any],
    *,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    payload: dict[str, Any] = {**message, "token": token}
    if on_event is not None:
        payload["events"] = True
    with sock:
        # No client read timeout: the daemon enforces exec timeouts and the sudo approval window.
        try:
            sock.settimeout(None)
            data = json.dumps(payload, ensure_ascii=False)
            sock.sendall(data.encode("utf-8") + b"\n")
        except OSError as exc:
            raise ClientError(
                "DAEMON_CONNECTION_LOST",
                "Lost connection to the daemon; check remote state before retrying",
            ) from exc
        with sock.makefile("rb") as stream:
            while True:
                try:
                    line = stream.readline()
                except OSError as exc:
                    raise ClientError(
                        "DAEMON_CONNECTION_LOST",
                        "Lost connection to the daemon; check remote state before retrying",
                    ) from exc
                if not line:
                    raise ClientError(
                        "DAEMON_CONNECTION_LOST",
                        "Lost connection to the daemon; check remote state before retrying",
                    )
                try:
                    response = json.loads(line)
                except ValueError:
                    response = None
                if not isinstance(response, dict):
                    raise ClientError(
                        "DAEMON_ERROR", "Daemon returned an invalid response"
                    )
                if "ok" not in response and isinstance(response.get("event"), str):
                    if on_event is not None:
                        on_event(response)
                    continue
                break
    if response.get("ok") is True:
        return response.get("result")
    error = response.get("error")
    error = error if isinstance(error, dict) else {}
    details = error.get("details")
    raise ClientError(
        str(error.get("error_code") or "DAEMON_ERROR"),
        str(error.get("message") or "Daemon request failed"),
        details if isinstance(details, dict) else None,
    )


def request(
    action: str,
    params: dict[str, Any] | None = None,
    *,
    project_dir: Path | None = None,
    start: bool = True,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> Any:
    """Send one request to the local daemon, starting it in the background first when allowed."""
    message: dict[str, Any] = {"action": action, "params": params or {}}
    if project_dir is not None:
        message["project_dir"] = str(project_dir)
    if on_event is not None:
        message["events"] = True
    connected = _connect_running()
    if connected is None:
        if not start:
            raise ClientError("DAEMON_NOT_RUNNING", "Ghosthand daemon is not running")
        connected = _start_daemon()
    return _exchange(*connected, message, on_event=on_event)
