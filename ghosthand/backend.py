"""Structural protocols shared by the AsyncSSH and WSL backends."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

if TYPE_CHECKING:
    from .exec_output import OutputCache
    from .settings import Settings

T = TypeVar("T")


class FileAttrs(Protocol):
    @property
    def type(self) -> int: ...

    @property
    def size(self) -> int | None: ...

    @property
    def permissions(self) -> int | None: ...


class DirEntry(Protocol):
    @property
    def filename(self) -> str | bytes: ...

    @property
    def attrs(self) -> FileAttrs: ...


class RemoteFile(Protocol):
    def read(self, size: int = -1, offset: int | None = None) -> Awaitable[Any]: ...

    def write(self, data: Any, /) -> Awaitable[int]: ...


class RemoteFileContext(Protocol):
    def __aenter__(self) -> Awaitable[RemoteFile]: ...

    def __aexit__(
        self, exc_type: Any, exc_value: Any, traceback: Any, /
    ) -> Awaitable[Any]: ...


class RemoteFileSystem(Protocol):
    """SFTPClient-compatible filesystem contract implemented by AsyncSSH and WSLFileClient."""

    def realpath(self, path: str, /) -> Awaitable[Any]: ...

    def isdir(self, path: str, /) -> Awaitable[bool]: ...

    def isfile(self, path: str, /) -> Awaitable[bool]: ...

    def stat(self, path: str, /) -> Awaitable[FileAttrs]: ...

    def lstat(self, path: str, /) -> Awaitable[FileAttrs]: ...

    def readlink(self, path: str, /) -> Awaitable[Any]: ...

    def mkdir(self, path: str, /) -> Awaitable[None]: ...

    def rmdir(self, path: str, /) -> Awaitable[None]: ...

    # Bytes path requests raw filename bytes so callers can skip non-UTF-8 entries.
    def scandir(self, path: bytes, /) -> AsyncIterator[DirEntry]: ...

    def open(
        self,
        path: str,
        mode: Any = "rb",
        /,
        *,
        attrs: Any = ...,
        encoding: str | None = ...,
    ) -> RemoteFileContext: ...

    def chmod(self, path: str, mode: int, /) -> Awaitable[None]: ...

    def link(self, oldpath: str, newpath: str, /) -> Awaitable[None]: ...

    # rename must fail when newpath exists (SFTP v3); posix_rename atomically replaces.
    def rename(self, oldpath: str, newpath: str, /) -> Awaitable[None]: ...

    def posix_rename(self, oldpath: str, newpath: str, /) -> Awaitable[None]: ...

    def remove(self, path: str, /) -> Awaitable[None]: ...

    def exit(self) -> None: ...

    def wait_closed(self) -> Awaitable[None]: ...


class ProcessWriter(Protocol):
    def write(self, data: str, /) -> Any: ...

    def write_eof(self) -> Any: ...


class ProcessReader(Protocol):
    def read(self, size: int = -1, /) -> Awaitable[str]: ...

    def readline(self) -> Awaitable[str]: ...


class RemoteProcess(Protocol):
    @property
    def stdin(self) -> ProcessWriter: ...

    @property
    def stdout(self) -> ProcessReader: ...

    @property
    def stderr(self) -> ProcessReader: ...

    @property
    def returncode(self) -> int | None: ...

    def wait_closed(self) -> Awaitable[None]: ...

    def close(self) -> None: ...


class CompletedProcess(Protocol):
    @property
    def exit_status(self) -> int | None: ...

    @property
    def stdout(self) -> str | bytes | None: ...


class RemoteConnection(Protocol):
    """AsyncSSH-compatible process runner contract; WSLConnection also exposes clean_path."""

    def is_closed(self) -> bool: ...

    def close(self) -> None: ...

    def wait_closed(self) -> Awaitable[None]: ...

    def create_process(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> Awaitable[RemoteProcess]: ...

    def run(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> Awaitable[CompletedProcess]: ...


class ProjectContext(Protocol):
    """Structural contract for project state and session helpers used by remote operations."""

    @property
    def settings(self) -> Settings: ...

    @property
    def outputs(self) -> OutputCache: ...

    @property
    def sudo_enabled(self) -> bool: ...

    @property
    def _write_lock(self) -> asyncio.Lock: ...

    @property
    def _sudo_slot(self) -> asyncio.Lock: ...

    @property
    def _exec_slots(self) -> asyncio.Semaphore: ...

    @property
    def _job_logs(self) -> dict[str, bytes]: ...

    @property
    def _resolved_wsl(self) -> tuple[str, str, int] | None: ...

    def _session(
        self,
    ) -> AbstractAsyncContextManager[
        tuple[RemoteConnection, RemoteFileSystem, PurePosixPath]
    ]: ...

    def _run_idempotent(
        self,
        operation: Callable[
            [RemoteConnection, RemoteFileSystem, PurePosixPath],
            Awaitable[T],
        ],
    ) -> Awaitable[T]: ...
