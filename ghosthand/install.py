"""Stdlib-only global registration of the ghosthand launcher in ~/.local/bin (plus user PATH on Windows)."""

from __future__ import annotations

import filecmp
import os
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from .ipc import ClientError, request, user_config_path

_WINDOWS_ERR_NO_ASSOCIATION = 1155
_WINDOWS_EXEC_EXTS = (".exe", ".com", ".cmd", ".bat")
_WINDOWS_BATCH_EXTS = (".cmd", ".bat")

_LAUNCHER = "ghosthand.exe" if os.name == "nt" else "ghosthand"
_DEFAULT_CONFIG_TEMPLATE = (
    "# Ghosthand user-level daemon policy.\n"
    "# Never read from project dotenv files or CLI arguments; changes apply on the next\n"
    "# request or via `ghosthand daemon reload`.\n\n"
    "# Enable `ghosthand sudo` for all projects (still requires Windows desktop approval).\n"
    "enable_sudo = false\n\n"
    "# Or allow `ghosthand sudo` only for specific local project root directories:\n"
    '# sudo_projects = ["D:/work/my-app"]\n'
    "sudo_projects = []\n\n"
    "# Auto-exit the background daemon after this many idle seconds (must be >= 1).\n"
    "idle_timeout_seconds = 1200\n"
)


def bin_dir() -> Path:
    return Path.home() / ".local" / "bin"


def _source_launcher() -> Path:
    # pip/uv console-script launchers live next to the interpreter and embed its absolute path,
    # so a copied (Windows) or symlinked (POSIX) launcher keeps using this environment.
    source = Path(sys.executable).with_name(_LAUNCHER)
    if not source.is_file():
        raise ClientError(
            "INSTALL_FAILED",
            f"Launcher {source} not found; run `pip install -e .` in this environment first",
        )
    return source


def _normalize(entry: str) -> str:
    expanded = os.path.expandvars(entry.strip().strip('"'))
    return os.path.normcase(os.path.normpath(expanded)).rstrip("\\/")


def _on_process_path(directory: Path) -> bool:
    entries = os.environ.get("PATH", "").split(os.pathsep)
    return _normalize(str(directory)) in {_normalize(e) for e in entries if e.strip()}


def _broadcast_environment_change() -> None:
    import ctypes

    # Best-effort WM_SETTINGCHANGE so Explorer-launched terminals see the new PATH.
    result = ctypes.c_size_t()
    with suppress(OSError, AttributeError):
        ctypes.windll.user32.SendMessageTimeoutW(
            0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(result)
        )


def _add_to_user_path(directory: Path) -> bool:
    """Append directory to HKCU\\Environment\\Path unless present; returns whether it changed."""
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        "Environment",
        0,
        winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE,
    ) as key:
        try:
            value, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, kind = "", winreg.REG_EXPAND_SZ
        if not isinstance(value, str) or kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
            raise ClientError(
                "INSTALL_FAILED",
                f"User PATH has an unexpected registry type; add {directory} manually",
            )
        existing = {_normalize(e) for e in value.split(";") if e.strip()}
        if _normalize(str(directory)) in existing:
            return False
        # Preserve the original value type (REG_EXPAND_SZ keeps %VAR% entries expandable).
        updated = f"{value.rstrip(';')};{directory}" if value.strip(";") else str(directory)
        winreg.SetValueEx(key, "Path", 0, kind, updated)
    _broadcast_environment_change()
    return True


def ensure_default_config(
    *,
    error_code: str = "CONFIG_OPEN_FAILED",
    reject_symlink_file: bool = False,
) -> tuple[Path, bool]:
    """Create a safe default config.toml (sudo disabled) when missing; never overwrite existing files."""
    path = user_config_path()
    if path.parent.is_symlink():
        raise ClientError(error_code, f"Refusing to write through symlink: {path.parent}")
    if path.is_symlink():
        if reject_symlink_file:
            raise ClientError(error_code, f"Refusing to use symlinked config file: {path}")
        return path, False
    if path.exists():
        return path, False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_DEFAULT_CONFIG_TEMPLATE, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise ClientError(error_code, f"Failed to create user config {path}: {exc}") from exc
    return path, True


def _ensure_default_config() -> tuple[Path, bool]:
    return ensure_default_config(error_code="INSTALL_FAILED")


def resolve_user_config_path() -> tuple[Path, Path, bool]:
    """Return (resolved_path, logical_path, exists) for user config.toml.

    On Windows Store Python installs, Path.resolve() follows MSIX AppData virtualization
    so external editors receive the real on-disk file path.
    """
    logical = user_config_path()
    if logical.is_symlink():
        return logical, logical, logical.exists()
    if logical.exists():
        return logical.resolve(), logical, True
    if logical.parent.exists() and not logical.parent.is_symlink():
        return logical.parent.resolve() / logical.name, logical, False
    return logical, logical, False


def config_path_info() -> dict[str, Any]:
    """Return user config.toml path metadata without creating or modifying files."""
    resolved, logical, exists = resolve_user_config_path()
    info: dict[str, Any] = {
        "path": str(resolved),
        "exists": exists,
    }
    if resolved != logical:
        info["logical_path"] = str(logical)
    return info


def _parse_editor_command(editor: str) -> list[str]:
    try:
        parts = shlex.split(editor, posix=(os.name != "nt"))
    except ValueError as exc:
        raise ClientError("CONFIG_OPEN_FAILED", f"Invalid editor command {editor!r}: {exc}") from exc
    if os.name == "nt":
        parts = [
            p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ('"', "'") else p
            for p in parts
        ]
    if not parts or not parts[0]:
        raise ClientError("CONFIG_OPEN_FAILED", "Editor command is empty")
    return parts


def _resolve_windows_editor(executable: str) -> str:
    """Resolve a Windows editor command, preferring .exe/.com/.cmd/.bat over extensionless shell scripts."""
    has_sep = (
        "/" in executable
        or "\\" in executable
        or bool(os.path.splitdrive(executable)[0])
    )
    if has_sep:
        candidate = Path(executable).expanduser()
        if candidate.suffix.lower() in _WINDOWS_EXEC_EXTS:
            return str(candidate)
        for ext in _WINDOWS_EXEC_EXTS:
            with_ext = Path(f"{candidate}{ext}")
            if with_ext.is_file():
                return str(with_ext)
        return executable

    raw_entries = (os.environ.get("PATH") or "").split(os.pathsep)
    dirs = [
        Path(os.path.expandvars(cleaned))
        for entry in raw_entries
        if (cleaned := entry.strip().strip('"'))
    ]
    if Path(executable).suffix.lower() in _WINDOWS_EXEC_EXTS:
        for directory in dirs:
            candidate = directory / executable
            if candidate.is_file():
                return str(candidate)
        return executable

    for directory in dirs:
        for ext in _WINDOWS_EXEC_EXTS:
            candidate = directory / f"{executable}{ext}"
            if candidate.is_file():
                return str(candidate)
    return executable


def _popen_windows_batch(argv: list[str]) -> None:
    """Launch a Windows .cmd/.bat editor via cmd.exe without shell-metacharacter splitting or re-expansion."""
    comspec = os.environ.get("COMSPEC") or shutil.which("cmd.exe") or "cmd.exe"
    for item in (comspec, *argv):
        if any(ch in item for ch in ('"', "\r", "\n", "\x00")):
            raise ClientError(
                "CONFIG_OPEN_FAILED",
                f"Invalid character in Windows batch editor command: {item!r}",
            )
    env = dict(os.environ)
    tokens: list[str] = []
    for index, value in enumerate(argv):
        key = f"_GHOSTHAND_EDITOR_ARG_{index}"
        env[key] = value
        tokens.append(f'"%{key}%"')
    cmdline = f'"{comspec}" /d /v:off /s /c "{" ".join(tokens)}"'
    subprocess.Popen(cmdline, env=env)


def _atomic_copy_launcher(source: Path, target: Path) -> None:
    from uuid import uuid4

    temporary = target.with_name(f".{target.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    binary_flag = getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | binary_flag,
            0o700,
        )
        try:
            with source.open("rb") as src_fh, os.fdopen(fd, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise
        shutil.copystat(source, temporary)
        attempts = 5 if os.name == "nt" else 1
        for attempt in range(attempts):
            try:
                os.replace(temporary, target)
                return
            except PermissionError:
                if attempt + 1 == attempts:
                    raise
                time.sleep(0.02)
    except BaseException:
        with suppress(OSError):
            temporary.unlink()
        raise


def open_user_config() -> dict[str, Any]:
    """Ensure default user config.toml exists and open it in an external editor for manual edits."""
    logical, created = ensure_default_config(
        error_code="CONFIG_OPEN_FAILED",
        reject_symlink_file=True,
    )
    if logical.is_dir():
        raise ClientError("CONFIG_INVALID", f"User config path is a directory: {logical}")
    resolved = logical.resolve()
    editor = (os.environ.get("VISUAL") or os.environ.get("EDITOR") or "").strip()
    opener: str
    try:
        if editor:
            parts = _parse_editor_command(editor)
            opener = parts[0]
            if os.name == "nt":
                resolved_exe = _resolve_windows_editor(parts[0])
                argv = [resolved_exe, *parts[1:], str(resolved)]
                if resolved_exe.lower().endswith(_WINDOWS_BATCH_EXTS):
                    _popen_windows_batch(argv)
                else:
                    subprocess.Popen(argv)
            else:
                argv = [*parts, str(resolved)]
                completed = subprocess.run(argv, check=False)
                if completed.returncode != 0:
                    raise ClientError(
                        "CONFIG_OPEN_FAILED",
                        f"Editor {opener!r} exited with status {completed.returncode}",
                    )
        elif os.name == "nt":
            try:
                os.startfile(str(resolved))  # type: ignore[attr-defined]
                opener = "default"
            except OSError as exc:
                if getattr(exc, "winerror", None) == _WINDOWS_ERR_NO_ASSOCIATION:
                    subprocess.Popen(["notepad.exe", str(resolved)])
                    opener = "notepad.exe"
                else:
                    raise
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-t", str(resolved)])
            opener = "open -t"
        else:
            xdg_open = shutil.which("xdg-open")
            if not xdg_open:
                raise ClientError(
                    "CONFIG_OPEN_FAILED",
                    f"No editor configured; set VISUAL or EDITOR, or edit {resolved} manually",
                )
            subprocess.Popen([xdg_open, str(resolved)])
            opener = "xdg-open"
    except ClientError:
        raise
    except OSError as exc:
        raise ClientError(
            "CONFIG_OPEN_FAILED",
            f"Failed to open user config {resolved}: {exc}",
        ) from exc

    result: dict[str, Any] = {
        "path": str(resolved),
        "created": created,
        "opened": True,
        "opener": opener,
    }
    if resolved != logical:
        result["logical_path"] = str(logical)
    return result


def install() -> dict[str, Any]:
    """Copy (Windows) or symlink (POSIX) this environment's launcher into ~/.local/bin."""
    source = _source_launcher()
    directory = bin_dir()
    target = directory / _LAUNCHER
    lines: list[str] = []
    path_updated = False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            if target.is_symlink():
                raise ClientError(
                    "INSTALL_FAILED",
                    f"Refusing to overwrite symlinked launcher: {target}",
                )
            if target.is_file() and filecmp.cmp(source, target, shallow=False):
                lines.append(f"Launcher up to date: {target}")
            else:
                try:
                    _atomic_copy_launcher(source, target)
                except OSError as exc:
                    raise ClientError(
                        "INSTALL_FAILED",
                        f"Cannot write {target} ({exc.strerror}); if it is running, rerun `{source} install`",
                    ) from exc
                lines.append(f"Installed launcher: {target} (copied from {source})")
            path_updated = _add_to_user_path(directory)
            if path_updated:
                lines.append(
                    f"Added {directory} to the user PATH; open a new terminal to use `ghosthand`."
                )
            elif not _on_process_path(directory):
                lines.append(
                    f"{directory} is already on the user PATH; open a new terminal to use `ghosthand`."
                )
        else:
            if target.is_symlink() and Path(os.readlink(target)) == source:
                lines.append(f"Launcher up to date: {target} -> {source}")
            else:
                if target.is_symlink() or target.exists():
                    target.unlink()
                target.symlink_to(source)
                lines.append(f"Linked launcher: {target} -> {source}")
            if not _on_process_path(directory):
                lines.append(
                    f'Note: {directory} is not on PATH; add `export PATH="$HOME/.local/bin:$PATH"` to your shell profile.'
                )
        config_path, config_created = _ensure_default_config()
    except ClientError:
        raise
    except OSError as exc:
        raise ClientError("INSTALL_FAILED", f"Install failed: {exc}") from exc
    if config_created:
        lines.append(f"Created default config (sudo disabled): {config_path}")
    return {
        "launcher": str(target),
        "source": str(source),
        "path_updated": path_updated,
        "config": str(config_path),
        "config_created": config_created,
        "message": "\n".join(lines),
    }


def uninstall() -> dict[str, Any]:
    """Best-effort stop the daemon, then remove the launcher from ~/.local/bin (PATH is left as is)."""
    lines: list[str] = []
    with suppress(ClientError):
        request("daemon.stop", start=False)
        lines.append("Stopped the ghosthand daemon.")
    target = bin_dir() / _LAUNCHER
    try:
        removed = target.is_symlink() or target.exists()
        if removed:
            try:
                target.unlink()
            except OSError as exc:
                raise ClientError(
                    "INSTALL_FAILED",
                    f"Cannot remove {target} ({exc.strerror}); if it is running, rerun "
                    f"`{Path(sys.executable).with_name(_LAUNCHER)} uninstall`",
                ) from exc
            lines.append(f"Removed launcher: {target}")
        else:
            lines.append(f"Launcher not installed: {target}")
    except ClientError:
        raise
    except OSError as exc:
        raise ClientError("INSTALL_FAILED", f"Uninstall failed: {exc}") from exc
    lines.append(
        "PATH, config.toml, and installed Skills were left unchanged (see `ghosthand skill uninstall`)."
    )
    return {"launcher": str(target), "removed": removed, "message": "\n".join(lines)}
