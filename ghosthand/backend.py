"""Structural protocols shared by the AsyncSSH and WSL backends."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable
from typing import Any, Protocol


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

    def mkdir(self, path: str, /) -> Awaitable[None]: ...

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
