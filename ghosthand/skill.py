"""Stdlib-only install/status/uninstall of the packaged ghosthand Agent Skill bundle (copy-based, symlink-safe)."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from contextlib import suppress
from importlib import resources
from pathlib import Path
from typing import Any, overload
from uuid import uuid4

from .ipc import ClientError

SKILL_NAME = "ghosthand"
SKILL_FILE = "SKILL.md"
REFERENCE_FILE = "REFERENCE.md"
SKILL_FILES: tuple[str, ...] = (SKILL_FILE, REFERENCE_FILE)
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
        "b76d2ff7d9b59048fa76a8c54ff0bdc97ad1520164ec69bb8edc10e3199f8569",  # bd7b74b
    }
)


def global_skills_dir() -> Path:
    return Path.home() / ".agents" / "skills"


def project_skills_dir(project: Path) -> Path:
    return project / ".agents" / "skills"


def _read_packaged_template(filename: str) -> str:
    return (
        resources.files("ghosthand")
        .joinpath("templates", "skill", filename)
        .read_text(encoding="utf-8")
    )


def template(filename: str = SKILL_FILE) -> str:
    return _read_packaged_template(filename)


_DEFAULT_TEMPLATE_FN = template


def templates() -> dict[str, str]:
    """Return all packaged Skill files mapped by filename."""
    if template is _DEFAULT_TEMPLATE_FN:
        return {name: _read_packaged_template(name) for name in SKILL_FILES}
    # Preserve compatibility when callers/tests monkeypatch `skill.template` as `() -> str` or `(name) -> str`.
    bundle: dict[str, str] = {}
    for name in SKILL_FILES:
        if name == SKILL_FILE:
            bundle[name] = template()
        else:
            try:
                bundle[name] = template(name)
            except TypeError:
                bundle[name] = _read_packaged_template(name)
    return bundle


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
    """Render a Skill markdown file with a trailing self-verification comment (YAML frontmatter untouched)."""
    normalized = _normalize_body(template() if body is None else body)
    digest = _sha256_text(normalized)
    return f"{normalized}\n\n<!-- ghosthand-managed: sha256={digest} -->\n"


@overload
def templates_differ(old_template: str, new_template: str) -> bool: ...


@overload
def templates_differ(
    old_template: Mapping[str, str], new_template: Mapping[str, str]
) -> bool: ...


def templates_differ(
    old_template: str | Mapping[str, str],
    new_template: str | Mapping[str, str],
) -> bool:
    if isinstance(old_template, str) or isinstance(new_template, str):
        if not (isinstance(old_template, str) and isinstance(new_template, str)):
            raise TypeError(
                "old_template and new_template must both be str or both be Mapping[str, str]"
            )
        return _normalize_body(old_template) != _normalize_body(new_template)
    if set(old_template) != set(new_template):
        return True
    return any(
        _normalize_body(old_template[name]) != _normalize_body(new_template[name])
        for name in old_template
    )


def _skill_dir_and_files(skills_dir: Path) -> tuple[Path, dict[str, Path]]:
    skill_dir = skills_dir / SKILL_NAME
    return skill_dir, {name: skill_dir / name for name in SKILL_FILES}


def _find_symlink(skills_dir: Path) -> Path | None:
    skill_dir, managed_files = _skill_dir_and_files(skills_dir)
    if skill_dir.is_symlink():
        return skill_dir
    for path in managed_files.values():
        if path.is_symlink():
            return path
    return None


def _refuse_symlinks(skills_dir: Path) -> None:
    linked = _find_symlink(skills_dir)
    if linked is not None:
        raise ClientError("SKILL_SYMLINK", f"Refusing to modify symlink: {linked}")


def _type_conflict(skills_dir: Path) -> tuple[str, str | None] | None:
    """Return (message, conflicting_filename_or_None_for_dir) if a non-regular/non-dir conflict exists."""
    skill_dir, managed_files = _skill_dir_and_files(skills_dir)
    if skill_dir.exists() and not skill_dir.is_dir():
        return (
            f"Refusing to manage Skill: {skill_dir} exists and is not a directory",
            None,
        )
    if skill_dir.is_dir():
        for name, target in managed_files.items():
            if target.exists() and not target.is_file():
                kind = "a directory" if target.is_dir() else "not a regular file"
                return (
                    f"Refusing to manage Skill: {target} exists and is {kind}",
                    name,
                )
    return None


def _refuse_type_conflicts(skills_dir: Path) -> None:
    conflict = _type_conflict(skills_dir)
    if conflict is not None:
        raise ClientError("SKILL_CONFLICT", conflict[0])


def preflight_writable(skills_dir: Path) -> None:
    """Reject symlinks and non-file/non-directory path conflicts before mutating anything."""
    try:
        _refuse_symlinks(skills_dir)
        _refuse_type_conflicts(skills_dir)
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot inspect Skill under {skills_dir}: {exc}"
        ) from exc


def _evaluate_file(
    name: str,
    file_path: Path,
    *,
    current_template: str,
    legacy_body: str | None,
) -> str:
    if not file_path.is_file():
        return "not_installed"
    raw = file_path.read_text(encoding="utf-8-sig", errors="replace")
    body, recorded_sha256 = _split_managed(raw)
    actual_sha256 = _sha256_text(body)
    current_body = _normalize_body(current_template)
    current_sha256 = _sha256_text(current_body)
    if recorded_sha256 is not None:
        if actual_sha256 != recorded_sha256:
            return "modified"
        if actual_sha256 == current_sha256:
            return "up_to_date"
        return "outdated"
    if body == current_body:
        return "up_to_date"
    if (name == SKILL_FILE and actual_sha256 in _LEGACY_UNMARKED_SHA256S) or (
        legacy_body is not None and body == legacy_body
    ):
        return "outdated"
    return "modified"


def status(
    skills_dir: Path,
    *,
    legacy_template: str | None = None,
    legacy_templates: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compare installed Skill files with packaged templates using self-verification markers."""
    skill_dir, managed_files = _skill_dir_and_files(skills_dir)
    skill_file = managed_files[SKILL_FILE]
    file_states: dict[str, str]
    try:
        if skill_dir.is_symlink():
            state = "symlink"
            file_states = {name: "symlink" for name in SKILL_FILES}
            message = f"Warning: {skill_file} is (inside) a symlink; ghosthand will not manage it"
        elif (linked := _find_symlink(skills_dir)) is not None:
            state = "symlink"
            file_states = {
                name: ("symlink" if path.is_symlink() else ("installed" if path.is_file() else "not_installed"))
                for name, path in managed_files.items()
            }
            message = f"Warning: {linked} is (inside) a symlink; ghosthand will not manage it"
        elif (conflict := _type_conflict(skills_dir)) is not None:
            state = "conflict"
            conflict_msg, conflict_name = conflict
            if conflict_name is None:
                file_states = {name: "conflict" for name in SKILL_FILES}
            else:
                file_states = {
                    name: ("conflict" if name == conflict_name else ("installed" if path.is_file() else "not_installed"))
                    for name, path in managed_files.items()
                }
            message = conflict_msg
        elif not any(path.is_file() for path in managed_files.values()):
            state = "not_installed"
            file_states = {name: "not_installed" for name in SKILL_FILES}
            message = f"Skill not installed: {skill_file}"
        else:
            current_bundle = templates()
            file_states = {}
            for name, path in managed_files.items():
                if legacy_templates is not None and name in legacy_templates:
                    legacy_body: str | None = _normalize_body(legacy_templates[name])
                elif name == SKILL_FILE and legacy_template is not None:
                    legacy_body = _normalize_body(legacy_template)
                else:
                    legacy_body = None
                file_states[name] = _evaluate_file(
                    name,
                    path,
                    current_template=current_bundle[name],
                    legacy_body=legacy_body,
                )

            if any(st == "modified" for st in file_states.values()):
                state = "modified"
                modified_targets = ", ".join(
                    str(managed_files[name])
                    for name, st in file_states.items()
                    if st == "modified"
                )
                message = f"Skill modified: {modified_targets} (reinstall with --force)"
            elif all(st == "up_to_date" for st in file_states.values()):
                state = "up_to_date"
                message = f"Skill up to date: {skill_file}"
            else:
                state = "outdated"
                message = f"Skill outdated: {skill_file} (run `ghosthand skill install` to update)"
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot inspect Skill at {skill_file}: {exc}"
        ) from exc
    return {
        "path": str(skill_file),
        "status": state,
        "files": file_states,
        "message": message,
    }


def preflight_install(
    skills_dir: Path,
    *,
    force: bool = False,
    legacy_template: str | None = None,
    legacy_templates: Mapping[str, str] | None = None,
) -> str:
    """Raise the same errors install() would, without writing; returns the current status."""
    preflight_writable(skills_dir)
    current = status(
        skills_dir,
        legacy_template=legacy_template,
        legacy_templates=legacy_templates,
    )
    if current["status"] == "modified" and not force:
        _, managed_files = _skill_dir_and_files(skills_dir)
        raw_files = current.get("files")
        modified_paths = (
            [
                str(managed_files[name])
                for name in SKILL_FILES
                if raw_files.get(name) == "modified"  # pyright: ignore[reportUnknownMemberType]
            ]
            if isinstance(raw_files, dict)
            else []
        )
        target_label = ", ".join(modified_paths) if modified_paths else str(current["path"])
        raise ClientError(
            "SKILL_CONFLICT",
            f"{target_label} was modified locally; pass --force to overwrite",
        )
    return current["status"]


def _write_managed_bundle(
    skill_dir: Path,
    writes: list[tuple[Path, str]],
) -> None:
    """Write Skill files via sibling temp files and roll back earlier writes if a later write fails."""
    if not writes:
        return
    created_dir = not skill_dir.exists()
    skill_dir.mkdir(parents=True, exist_ok=True)
    backups: list[tuple[Path, bytes | None]] = []
    current_target = writes[0][0]
    try:
        for target, content in writes:
            current_target = target
            previous = target.read_bytes() if target.is_file() else None
            tmp = target.with_name(f".{target.name}.{uuid4().hex[:8]}.tmp")
            try:
                _ = tmp.write_text(content, encoding="utf-8", newline="\n")
                os.replace(tmp, target)
            except BaseException:
                with suppress(OSError):
                    tmp.unlink()
                raise
            backups.append((target, previous))
    except OSError as exc:
        for target, previous in reversed(backups):
            with suppress(OSError):
                if previous is None:
                    target.unlink()
                else:
                    _ = target.write_bytes(previous)
        if created_dir:
            with suppress(OSError):
                skill_dir.rmdir()
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot write Skill at {current_target}: {exc}"
        ) from exc


def _is_known_managed_file(
    name: str,
    file_path: Path,
    current_template: str,
) -> bool:
    """Return True if an on-disk file carries a ghosthand-managed marker or matches an official template."""
    raw = file_path.read_text(encoding="utf-8-sig", errors="replace")
    body, recorded_sha256 = _split_managed(raw)
    if recorded_sha256 is not None:
        return True
    if body == _normalize_body(current_template):
        return True
    return name == SKILL_FILE and _sha256_text(body) in _LEGACY_UNMARKED_SHA256S


def install(
    skills_dir: Path,
    *,
    force: bool = False,
    legacy_template: str | None = None,
    legacy_templates: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Copy packaged Skill files into <skills_dir>/ghosthand/; auto-updates unmanaged outdated copies."""
    current = preflight_install(
        skills_dir,
        force=force,
        legacy_template=legacy_template,
        legacy_templates=legacy_templates,
    )
    skill_dir, managed_files = _skill_dir_and_files(skills_dir)
    skill_file = managed_files[SKILL_FILE]
    current_bundle = templates()
    writes: list[tuple[Path, str]] = []
    if current == "up_to_date":
        # Backfill the self-verification marker on legacy unmarked copies that already match.
        for name, target in managed_files.items():
            try:
                raw = target.read_text(encoding="utf-8-sig", errors="replace")
            except OSError as exc:
                raise ClientError(
                    "SKILL_IO_ERROR", f"Cannot read Skill at {target}: {exc}"
                ) from exc
            if _split_managed(raw)[1] is None:
                writes.append((target, render_managed(current_bundle[name])))
        _write_managed_bundle(skill_dir, writes)
        state = "up_to_date"
    else:
        for name, target in managed_files.items():
            writes.append((target, render_managed(current_bundle[name])))
        _write_managed_bundle(skill_dir, writes)
        state = "updated" if current in ("outdated", "modified") else "installed"
    lines = [f"Skill {state.replace('_', ' ')}: {skill_file}"]
    global_dir, global_files = _skill_dir_and_files(global_skills_dir())
    if skill_dir.absolute() != global_dir.absolute() and any(
        path.is_file() for path in global_files.values()
    ):
        lines.append(
            f"Note: a global ghosthand Skill also exists at {global_files[SKILL_FILE]}; agents may load both."
        )
    return {"path": str(skill_file), "status": state, "message": "\n".join(lines)}


def uninstall(skills_dir: Path) -> dict[str, Any]:
    """Remove ghosthand-managed Skill files under <skills_dir>/ghosthand/ and remove ghosthand/ when empty."""
    skill_dir, managed_files = _skill_dir_and_files(skills_dir)
    skill_file = managed_files[SKILL_FILE]
    current_target = skill_file
    try:
        _refuse_symlinks(skills_dir)
        _refuse_type_conflicts(skills_dir)
        current_bundle = templates()
        to_remove: list[Path] = []
        kept_unmanaged: list[Path] = []
        skill_present = skill_file.is_file()
        for name, path in managed_files.items():
            if not path.is_file():
                continue
            current_target = path
            if name == SKILL_FILE:
                # SKILL.md is the primary Skill entrypoint; always remove when present (even if locally edited).
                to_remove.append(path)
            elif _is_known_managed_file(name, path, current_bundle[name]):
                to_remove.append(path)
            else:
                # Never delete a user-created unmanaged companion file (e.g. custom REFERENCE.md).
                kept_unmanaged.append(path)
        if not to_remove:
            if not skill_present and kept_unmanaged:
                return {
                    "path": str(skill_file),
                    "status": "not_installed",
                    "message": (
                        f"Skill not installed: {skill_file} "
                        f"(kept unmanaged {', '.join(str(p) for p in kept_unmanaged)})"
                    ),
                }
            return {
                "path": str(skill_file),
                "status": "not_installed",
                "message": f"Skill not installed: {skill_file}",
            }
        for path in to_remove:
            current_target = path
            path.unlink()
        # rmdir only succeeds on an empty directory, so user-added files are kept.
        with suppress(OSError):
            skill_dir.rmdir()
    except ClientError:
        raise
    except OSError as exc:
        raise ClientError(
            "SKILL_IO_ERROR", f"Cannot remove Skill at {current_target}: {exc}"
        ) from exc
    msg = f"Skill removed: {skill_file}"
    if kept_unmanaged:
        msg += f" (kept unmanaged {', '.join(str(p) for p in kept_unmanaged)})"
    return {
        "path": str(skill_file),
        "status": "removed",
        "message": msg,
    }
