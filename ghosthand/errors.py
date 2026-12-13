"""Error hierarchy and backend-agnostic exception tuples for SSH/SFTP and WSL."""

from typing import Any

import asyncssh

# Each tuple pairs AsyncSSH/SFTP exceptions with local OSError/WSL equivalents.
RECONNECT_ERRORS = (
    asyncssh.ConnectionLost,
    asyncssh.DisconnectError,
    asyncssh.SFTPConnectionLost,
    asyncssh.SFTPNoConnection,
    ConnectionError,
)
MISSING_PATH = (asyncssh.SFTPNoSuchFile, asyncssh.SFTPNoSuchPath, FileNotFoundError)
NOT_A_DIRECTORY = (asyncssh.SFTPNotADirectory, NotADirectoryError)
PERMISSION_ERRORS = (asyncssh.SFTPPermissionDenied, PermissionError)
EXISTS_ERRORS = (asyncssh.SFTPFileAlreadyExists, FileExistsError)
UNSUPPORTED_ERRORS = (asyncssh.SFTPOpUnsupported, NotImplementedError)
FS_ERRORS = (asyncssh.SFTPError, OSError)


class GhosthandError(ValueError):
    """Structured machine-readable error preserving ValueError compatibility."""

    def __init__(self, error_code: str, message: str, **details: Any):
        super().__init__(message)
        self.error_code = error_code
        self.details = details

    def payload(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": str(self),
            "details": self.details,
        }
