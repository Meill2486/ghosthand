"""Pure-stdlib configuration validators shared by settings and init."""

from __future__ import annotations

import re

# Disallow Windows path chars and leading '-' (wsl.exe option injection); '*' selects default distro.
_WSL_DISTRO_FORBIDDEN = set('/\\:*?"<>|')
# Match POSIX usernames (plus domain/machine accounts ending in '$') passed to wsl.exe --user.
_WSL_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}\$?", re.ASCII)
_WINDOWS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[/\\]|\\\\)")


def _valid_wsl_distro(name: str) -> bool:
    if name == "*":
        return True
    if name.startswith("-"):
        return False
    return not any(
        char.isspace()
        or ord(char) < 0x20
        or ord(char) == 0x7F
        or char in _WSL_DISTRO_FORBIDDEN
        for char in name
    )
