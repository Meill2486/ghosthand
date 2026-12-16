"""Stdlib-only Git HEAD commit reader without spawning git subprocesses."""

from __future__ import annotations

import re
from pathlib import Path

_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_MAX_SYMREF_DEPTH = 5


def _valid_commit(value: str) -> str | None:
    stripped = value.strip()
    if _COMMIT_RE.fullmatch(stripped):
        return stripped.lower()
    return None


def resolve_git_dir(repo_dir: Path) -> Path | None:
    """Resolve the .git metadata directory for a standard repo or linked worktree."""
    dot_git = repo_dir / ".git"
    try:
        if dot_git.is_dir():
            return dot_git.resolve()
        if not dot_git.is_file():
            return None
        first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if not first_line or not first_line[0].startswith("gitdir:"):
        return None
    raw = first_line[0][len("gitdir:") :].strip()
    if not raw:
        return None
    candidate = Path(raw)
    resolved = candidate if candidate.is_absolute() else (repo_dir / candidate)
    try:
        resolved = resolved.resolve()
        return resolved if resolved.is_dir() else None
    except OSError:
        return None


def _common_git_dir(git_dir: Path) -> Path:
    commondir_file = git_dir / "commondir"
    try:
        if commondir_file.is_file():
            raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                candidate = Path(raw)
                resolved = candidate if candidate.is_absolute() else (git_dir / candidate)
                resolved = resolved.resolve()
                if resolved.is_dir():
                    return resolved
    except OSError:
        pass
    return git_dir


def _safe_ref_subpath(ref_name: str) -> tuple[str, ...] | None:
    parts = ref_name.split("/")
    if not parts or any(part in ("", ".", "..") or "\\" in part or "\x00" in part for part in parts):
        return None
    return tuple(parts)


def _lookup_packed_ref(git_dirs: tuple[Path, ...], ref_name: str) -> str | None:
    seen: set[Path] = set()
    for directory in git_dirs:
        if directory in seen:
            continue
        seen.add(directory)
        packed = directory / "packed-refs"
        try:
            if not packed.is_file():
                continue
            content = packed.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", "^")):
                continue
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[1] == ref_name:
                return _valid_commit(parts[0])
    return None


def read_git_commit(repo_dir: Path | None = None) -> str | None:
    """Read HEAD commit hash from .git metadata (supports worktrees and packed-refs)."""
    root = Path(__file__).resolve().parent.parent if repo_dir is None else repo_dir
    git_dir = resolve_git_dir(root)
    if git_dir is None:
        return None
    common_dir = _common_git_dir(git_dir)
    search_dirs = (git_dir,) if common_dir == git_dir else (git_dir, common_dir)

    try:
        target = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None

    for _ in range(_MAX_SYMREF_DEPTH):
        if not target.startswith("ref:"):
            return _valid_commit(target)
        ref_name = target[len("ref:") :].strip()
        parts = _safe_ref_subpath(ref_name)
        if parts is None:
            return None
        loose_text: str | None = None
        for directory in search_dirs:
            ref_path = directory.joinpath(*parts)
            try:
                if ref_path.is_file():
                    loose_text = ref_path.read_text(encoding="utf-8", errors="replace").strip()
                    break
            except OSError:
                continue
        if loose_text is not None:
            target = loose_text
            continue
        return _lookup_packed_ref(search_dirs, ref_name)
    return None
