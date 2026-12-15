"""Stdlib-only install/status/uninstall of the packaged ghosthand Agent Skill (copy-based, symlink-safe)."""

from __future__ import annotations

from contextlib import suppress
from importlib import resources
from pathlib import Path
from typing import Any

from .ipc import ClientError

SKILL_NAME = "ghosthand"
SKILL_FILE = "SKILL.md"


def global_skills_dir() -> Path:
    return Path.home() / ".agents" / "skills"


def project_skills_dir(project: Path) -> Path:
    return project / ".agents" / "skills"


def template() -> str:
    return (
        resources.files("ghosthand")
        .joinpath("templates", "skill", SKILL_FILE)
        .read_text(encoding="utf-8")
    )


def _paths(skills_dir: Path) -> tuple[Path, Path]:
    skill_dir = skills_dir / SKILL_NAME
    return skill_dir, skill_dir / SKILL_FILE


def _refuse_symlinks(skills_dir: Path) -> None:
    for path in _paths(skills_dir):
        if path.is_symlink():
            raise ClientError("SKILL_SYMLINK", f"Refusing to modify symlink: {path}")


def _type_conflict(skills_dir: Path) -> str | None:
    skill_dir, skill_file = _paths(skills_dir)
    if skill_dir.exists() and not skill_dir.is_dir():
        return f"Refusing to manage Skill: {skill_dir} exists and is not a directory"
    if skill_dir.is_dir() and skill_file.exists() and not skill_file.is_file():
        kind = "a directory" if skill_file.is_dir() else "not a regular file"
        return f"Refusing to manage Skill: {skill_file} exists and is {kind}"
    return None


def _refuse_type_conflicts(skills_dir: Path) -> None:
    conflict = _type_conflict(skills_dir)
    if conflict is not None:
        raise ClientError("SKILL_CONFLICT", conflict)


def status(skills_dir: Path) -> dict[str, Any]:
    """Compare the installed SKILL.md with the packaged template (line endings normalized)."""
    skill_dir, skill_file = _paths(skills_dir)
    try:
        if skill_dir.is_symlink() or skill_file.is_symlink():
            state = "symlink"
            message = f"Warning: {skill_file} is (inside) a symlink; ghosthand will not manage it"
        elif (conflict := _type_conflict(skills_dir)) is not None:
            state = "conflict"
            message = conflict
        elif not skill_file.is_file():
            state = "not_installed"
            message = f"Skill not installed: {skill_file}"
        elif skill_file.read_text(encoding="utf-8", errors="replace") == template():
            state = "up_to_date"
            message = f"Skill up to date: {skill_file}"
        else:
            state = "outdated_or_modified"
            message = f"Skill outdated or modified: {skill_file} (reinstall with --force)"
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot inspect Skill at {skill_file}: {exc}"
        ) from exc
    return {"path": str(skill_file), "status": state, "message": message}


def preflight_install(skills_dir: Path, *, force: bool = False) -> str:
    """Raise the same errors install() would, without writing; returns the current status."""
    try:
        _refuse_symlinks(skills_dir)
        _refuse_type_conflicts(skills_dir)
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot inspect Skill under {skills_dir}: {exc}"
        ) from exc
    current = status(skills_dir)
    if current["status"] == "outdated_or_modified" and not force:
        raise ClientError(
            "SKILL_CONFLICT",
            f"{current['path']} differs from the packaged Skill; pass --force to overwrite",
        )
    return current["status"]


def install(skills_dir: Path, *, force: bool = False) -> dict[str, Any]:
    """Copy the packaged SKILL.md into <skills_dir>/ghosthand/; idempotent when unchanged."""
    current = preflight_install(skills_dir, force=force)
    skill_dir, skill_file = _paths(skills_dir)
    try:
        if current == "up_to_date":
            state = "up_to_date"
        else:
            skill_dir.mkdir(parents=True, exist_ok=True)
            skill_file.write_text(template(), encoding="utf-8", newline="\n")
            state = "updated" if current == "outdated_or_modified" else "installed"
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot write Skill at {skill_file}: {exc}"
        ) from exc
    lines = [f"Skill {state.replace('_', ' ')}: {skill_file}"]
    global_file = _paths(global_skills_dir())[1]
    if skill_file.absolute() != global_file.absolute() and global_file.is_file():
        lines.append(
            f"Note: a global ghosthand Skill also exists at {global_file}; agents may load both."
        )
    return {"path": str(skill_file), "status": state, "message": "\n".join(lines)}


def uninstall(skills_dir: Path) -> dict[str, Any]:
    """Remove <skills_dir>/ghosthand/SKILL.md and the ghosthand/ directory when it becomes empty."""
    skill_dir, skill_file = _paths(skills_dir)
    try:
        _refuse_symlinks(skills_dir)
        _refuse_type_conflicts(skills_dir)
        if not skill_file.is_file():
            return {
                "path": str(skill_file),
                "status": "not_installed",
                "message": f"Skill not installed: {skill_file}",
            }
        skill_file.unlink()
        # rmdir only succeeds on an empty directory, so user-added files are kept.
        with suppress(OSError):
            skill_dir.rmdir()
    except ClientError:
        raise
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot remove Skill at {skill_file}: {exc}"
        ) from exc
    return {
        "path": str(skill_file),
        "status": "removed",
        "message": f"Skill removed: {skill_file}",
    }
