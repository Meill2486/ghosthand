"""Stdlib-only install/status/uninstall of the packaged ghosthand Agent Skill (copy-based, symlink-safe)."""

from __future__ import annotations

import hashlib
import re
from contextlib import suppress
from importlib import resources
from pathlib import Path
from typing import Any

from .ipc import ClientError

SKILL_NAME = "ghosthand"
SKILL_FILE = "SKILL.md"
_MANAGED_MARKER_RE = re.compile(r"^<!-- ghosthand-managed: sha256=([0-9a-f]{64}) -->$")
# Normalized-body SHA-256 digests of official SKILL.md templates shipped on main before
# commit 3428403 added the trailing managed marker. Future releases stamp the marker on install,
# so this historical allowlist is closed and lets pre-marker installs upgrade across versions without --force.
_LEGACY_UNMARKED_SHA256S = frozenset(
    {
        "67906e67af95260ec3142350094fcbd83810f8ff7606a5384ff975ec5a63cc70",  # 429bdc0
        "b8dc68ea77be997e7ad529f4a586f7369c76442099ad62f8ccee4370dab898ea",  # dfed49e
        "f5f919117446ea65142883ab0fda305b282fdfa0ba132428e96e835bc51e4bac",  # aebd234
        "9ea139e3166c4b7a06facc1ea7c9406964793760fd8bd4b8ade60237c0e46452",  # a1b9daa
        "53a6b00eea60c7036df8e6aafd097d441c92cfeb4b6fbdeb89e173c8fd80e490",  # f85c453 / 3428403
    }
)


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


def _normalize_newlines(text: str) -> str:
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _normalize_body(text: str) -> str:
    return _normalize_newlines(text).rstrip("\n")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _split_managed(text: str) -> tuple[str, str | None]:
    """Return (normalized_body, recorded_sha256) stripping an optional trailing managed marker."""
    trimmed = _normalize_newlines(text).rstrip("\n")
    if not trimmed:
        return "", None
    lines = trimmed.split("\n")
    match = _MANAGED_MARKER_RE.fullmatch(lines[-1])
    if match is None:
        return trimmed, None
    body = "\n".join(lines[:-1]).rstrip("\n")
    return body, match.group(1)


def render_managed(body: str | None = None) -> str:
    """Render SKILL.md with a trailing self-verification comment (YAML frontmatter untouched)."""
    normalized = _normalize_body(template() if body is None else body)
    digest = _sha256_text(normalized)
    return f"{normalized}\n\n<!-- ghosthand-managed: sha256={digest} -->\n"


def templates_differ(old_template: str, new_template: str) -> bool:
    return _normalize_body(old_template) != _normalize_body(new_template)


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


def preflight_writable(skills_dir: Path) -> None:
    """Reject symlinks and non-file/non-directory path conflicts before mutating anything."""
    try:
        _refuse_symlinks(skills_dir)
        _refuse_type_conflicts(skills_dir)
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot inspect Skill under {skills_dir}: {exc}"
        ) from exc


def status(skills_dir: Path, *, legacy_template: str | None = None) -> dict[str, Any]:
    """Compare the installed SKILL.md with the packaged template using the self-verification marker."""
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
        else:
            raw = skill_file.read_text(encoding="utf-8-sig", errors="replace")
            body, recorded_sha256 = _split_managed(raw)
            actual_sha256 = _sha256_text(body)
            current_body = _normalize_body(template())
            current_sha256 = _sha256_text(current_body)
            if recorded_sha256 is not None:
                if actual_sha256 != recorded_sha256:
                    state = "modified"
                    message = f"Skill modified: {skill_file} (reinstall with --force)"
                elif actual_sha256 == current_sha256:
                    state = "up_to_date"
                    message = f"Skill up to date: {skill_file}"
                else:
                    state = "outdated"
                    message = f"Skill outdated: {skill_file} (run `ghosthand skill install` to update)"
            elif body == current_body:
                state = "up_to_date"
                message = f"Skill up to date: {skill_file}"
            elif actual_sha256 in _LEGACY_UNMARKED_SHA256S or (
                legacy_template is not None
                and body == _normalize_body(legacy_template)
            ):
                state = "outdated"
                message = f"Skill outdated: {skill_file} (run `ghosthand skill install` to update)"
            else:
                state = "modified"
                message = f"Skill modified: {skill_file} (reinstall with --force)"
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot inspect Skill at {skill_file}: {exc}"
        ) from exc
    return {"path": str(skill_file), "status": state, "message": message}


def preflight_install(
    skills_dir: Path,
    *,
    force: bool = False,
    legacy_template: str | None = None,
) -> str:
    """Raise the same errors install() would, without writing; returns the current status."""
    preflight_writable(skills_dir)
    current = status(skills_dir, legacy_template=legacy_template)
    if current["status"] == "modified" and not force:
        raise ClientError(
            "SKILL_CONFLICT",
            f"{current['path']} was modified locally; pass --force to overwrite",
        )
    return current["status"]


def install(
    skills_dir: Path,
    *,
    force: bool = False,
    legacy_template: str | None = None,
) -> dict[str, Any]:
    """Copy the packaged SKILL.md into <skills_dir>/ghosthand/; auto-updates unmanaged outdated copies."""
    current = preflight_install(
        skills_dir, force=force, legacy_template=legacy_template
    )
    skill_dir, skill_file = _paths(skills_dir)
    try:
        if current == "up_to_date":
            # Backfill the self-verification marker on legacy unmarked copies that already match.
            raw = skill_file.read_text(encoding="utf-8-sig", errors="replace")
            if _split_managed(raw)[1] is None:
                skill_file.write_text(render_managed(), encoding="utf-8", newline="\n")
            state = "up_to_date"
        else:
            skill_dir.mkdir(parents=True, exist_ok=True)
            skill_file.write_text(render_managed(), encoding="utf-8", newline="\n")
            state = "updated" if current in ("outdated", "modified") else "installed"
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
