# pyright: standard
import json
import re
from pathlib import Path

import pytest

from ghosthand import cli, skill


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(home))
    return home


def test_template_has_valid_frontmatter():
    text = skill.template()
    match = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    assert match
    fields = dict(line.split(": ", 1) for line in match.group(1).splitlines())
    assert fields["name"] == "ghosthand"
    assert ".ghosthand.env" in fields["description"]
    for needle in (
        "--stdin",
        "--stdin-b64",
        "--content-b64",
        "--edits-b64",
        "--command-b64",
        "--from-file",
        "--edits-file",
        "--shell",
        "--merge-stderr",
        "SSH_RESTRICT_TO_ROOT",
        "SSH_WRITABLE_ROOTS",
        "ghosthand <command> --help",
        "sudo",
    ):
        assert needle in text


@pytest.mark.parametrize(
    ("scope", "relative"),
    [
        ([], "home/.agents/skills"),
        (["-g"], "home/.agents/skills"),
        (["--global"], "home/.agents/skills"),
        (["--project", "{tmp}/proj"], "proj/.agents/skills"),
        (["--dir", "{tmp}/custom/.claude/skills"], "custom/.claude/skills"),
    ],
)
def test_scopes_install_status_uninstall(home, tmp_path, capsys, scope, relative):
    args = [a.replace("{tmp}", str(tmp_path)) for a in scope]
    skill_file = tmp_path / relative / "ghosthand" / "SKILL.md"

    assert cli.main(["skill", "status", *args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "not_installed"
    assert cli.main(["skill", "install", *args]) == 0
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()
    assert "Skill installed" in capsys.readouterr().out
    assert cli.main(["skill", "install", *args]) == 0
    assert "Skill up to date" in capsys.readouterr().out
    assert cli.main(["skill", "status", *args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "up_to_date"
    assert cli.main(["skill", "uninstall", *args]) == 0
    assert not skill_file.parent.exists()
    assert "Skill removed" in capsys.readouterr().out
    assert cli.main(["skill", "uninstall", *args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "not_installed"


def test_project_default_dir_and_global_notice(home, tmp_path, monkeypatch, capsys):
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.chdir(project)
    assert cli.main(["skill", "install", "--project"]) == 0
    assert "global" not in capsys.readouterr().out
    assert (project / ".agents" / "skills" / "ghosthand" / "SKILL.md").is_file()
    skill.install(skill.global_skills_dir())
    skill.uninstall(skill.project_skills_dir(project))
    assert cli.main(["skill", "install", "--project"]) == 0
    assert "a global ghosthand Skill also exists" in capsys.readouterr().out


def test_modified_skill_requires_force_and_crlf_counts_as_same(home, capsys):
    skills_dir = skill.global_skills_dir()
    skill_file = skills_dir / "ghosthand" / "SKILL.md"
    skill.install(skills_dir)
    # Legacy unmanaged file with CRLF still counts as up_to_date when body matches template.
    skill_file.write_bytes(skill.template().replace("\n", "\r\n").encode())
    assert skill.status(skills_dir)["status"] == "up_to_date"
    # Managed file with CRLF, UTF-8 BOM, and extra trailing blank lines still counts as up_to_date.
    managed = skill.render_managed()
    skill_file.write_bytes(b"\xef\xbb\xbf" + (managed + "\n\n").replace("\n", "\r\n").encode())
    assert skill.status(skills_dir)["status"] == "up_to_date"

    skill_file.write_text("old content\n", encoding="utf-8")
    assert skill.status(skills_dir)["status"] == "modified"
    assert cli.main(["skill", "install"]) == 1
    assert "ERROR [SKILL_CONFLICT]" in capsys.readouterr().err
    assert skill_file.read_text(encoding="utf-8") == "old content\n"
    assert cli.main(["skill", "install", "--force"]) == 0
    assert "Skill updated" in capsys.readouterr().out
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()


def test_outdated_managed_skill_auto_updates_without_force(home, capsys):
    skills_dir = skill.global_skills_dir()
    skill_file = skills_dir / "ghosthand" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)

    # Managed file from an older ghosthand version (even after editor CRLF + BOM + blank lines).
    old_managed = skill.render_managed("---\nname: ghosthand\n---\nold v1 body\n")
    skill_file.write_bytes(b"\xef\xbb\xbf" + (old_managed + "\n\n").replace("\n", "\r\n").encode())

    # YAML frontmatter is untouched and marker sits on the last line.
    assert old_managed.startswith("---\nname: ghosthand\n---\n")
    assert old_managed.strip().splitlines()[-1].startswith("<!-- ghosthand-managed: sha256=")

    assert skill.status(skills_dir)["status"] == "outdated"
    assert cli.main(["skill", "install"]) == 0
    assert "Skill updated" in capsys.readouterr().out
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()
    assert skill.status(skills_dir)["status"] == "up_to_date"

    # Tampering with body while keeping the old marker hash is detected as modified.
    tampered = old_managed.replace("old v1 body", "user edited body")
    skill_file.write_text(tampered, encoding="utf-8")
    assert skill.status(skills_dir)["status"] == "modified"
    assert cli.main(["skill", "install"]) == 1
    assert "ERROR [SKILL_CONFLICT]" in capsys.readouterr().err


def test_legacy_template_transitions_unmarked_official_skill(home):
    skills_dir = skill.global_skills_dir()
    skill_file = skills_dir / "ghosthand" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    legacy_tpl = "---\nname: ghosthand\n---\nlegacy official content\n"

    # Without legacy_template an unmarked old copy looks modified; with legacy_template it is outdated.
    skill_file.write_bytes(b"\xef\xbb\xbf" + legacy_tpl.replace("\n", "\r\n").encode())
    assert skill.status(skills_dir)["status"] == "modified"
    assert skill.status(skills_dir, legacy_template=legacy_tpl)["status"] == "outdated"

    report = skill.install(skills_dir, legacy_template=legacy_tpl)
    assert report["status"] == "updated"
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()

    # A user-edited unmarked copy stays modified even when legacy_template is provided.
    skill_file.write_text(legacy_tpl + "custom note\n", encoding="utf-8")
    assert skill.status(skills_dir, legacy_template=legacy_tpl)["status"] == "modified"


def test_known_pre_marker_legacy_hashes_auto_upgrade_across_versions(home, monkeypatch, capsys):
    skills_dir = skill.global_skills_dir()
    skill_file = skills_dir / "ghosthand" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)

    # Simulate an unmodified official pre-marker Skill whose hash is in _LEGACY_UNMARKED_SHA256S
    # (even across skipped versions where legacy_template is None and with Windows CRLF + UTF-8 BOM).
    historical_tpl = "---\nname: ghosthand\n---\nhistorical official pre-marker v0\n"
    historical_sha = skill._sha256_text(skill._normalize_body(historical_tpl))
    monkeypatch.setattr(
        skill,
        "_LEGACY_UNMARKED_SHA256S",
        skill._LEGACY_UNMARKED_SHA256S | {historical_sha},
    )
    skill_file.write_bytes(
        b"\xef\xbb\xbf" + (historical_tpl + "\n\n").replace("\n", "\r\n").encode("utf-8")
    )

    assert skill.status(skills_dir)["status"] == "outdated"
    assert cli.main(["skill", "install"]) == 0
    assert "Skill updated" in capsys.readouterr().out
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()
    assert skill.status(skills_dir)["status"] == "up_to_date"

    # Tampering with a pre-marker copy still reports modified and blocks overwrite without --force.
    skill_file.write_text(historical_tpl + "user note\n", encoding="utf-8")
    assert skill.status(skills_dir)["status"] == "modified"
    assert cli.main(["skill", "install"]) == 1
    assert "ERROR [SKILL_CONFLICT]" in capsys.readouterr().err


def test_legacy_unmarked_matching_skill_backfills_marker_on_install(home, monkeypatch):
    skills_dir = skill.global_skills_dir()
    skill_file = skills_dir / "ghosthand" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)

    # Legacy install: exact match with current template, no managed comment marker.
    skill_file.write_text(skill.template(), encoding="utf-8")
    assert skill.status(skills_dir)["status"] == "up_to_date"

    # Calling install() stays up_to_date while stamping the self-verification marker onto disk.
    report = skill.install(skills_dir)
    assert report["status"] == "up_to_date"
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()

    # Subsequent template upgrades auto-update without --force thanks to the stamped marker.
    new_tpl = "---\nname: ghosthand\n---\nfuture official template v2\n"
    monkeypatch.setattr(skill, "template", lambda: new_tpl)
    assert skill.status(skills_dir)["status"] == "outdated"
    upgraded = skill.install(skills_dir)
    assert upgraded["status"] == "updated"
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed(new_tpl)


def test_uninstall_keeps_directory_with_other_files(home):
    skills_dir = skill.global_skills_dir()
    skill.install(skills_dir)
    extra = skills_dir / "ghosthand" / "notes.txt"
    extra.write_text("mine", encoding="utf-8")
    assert skill.uninstall(skills_dir)["status"] == "removed"
    assert extra.is_file() and not (skills_dir / "ghosthand" / "SKILL.md").exists()


@pytest.mark.parametrize("link", ["dir", "file"])
def test_symlinks_are_refused(home, monkeypatch, capsys, link):
    skills_dir = skill.global_skills_dir()
    skill.install(skills_dir)
    linked = skills_dir / "ghosthand" if link == "dir" else skills_dir / "ghosthand" / "SKILL.md"
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == linked or original(self))
    assert skill.status(skills_dir)["status"] == "symlink"
    for command in (["skill", "install", "--force"], ["skill", "uninstall"]):
        assert cli.main(command) == 1
        assert "ERROR [SKILL_SYMLINK]" in capsys.readouterr().err
    assert (skills_dir / "ghosthand" / "SKILL.md").is_file()


@pytest.mark.parametrize("kind", ["dir_is_file", "file_is_dir"])
def test_type_conflicts_report_conflict_and_reject_mutations(home, capsys, kind):
    skills_dir = skill.global_skills_dir()
    skills_dir.mkdir(parents=True)
    if kind == "dir_is_file":
        (skills_dir / "ghosthand").write_text("not a dir\n", encoding="utf-8")
    else:
        (skills_dir / "ghosthand" / "SKILL.md").mkdir(parents=True)

    report = skill.status(skills_dir)
    assert report["status"] == "conflict"
    for command in (["skill", "install"], ["skill", "install", "--force"], ["skill", "uninstall"]):
        assert cli.main(command) == 1
        assert "ERROR [SKILL_CONFLICT]" in capsys.readouterr().err


def test_skill_wraps_unexpected_oserror(home, monkeypatch):
    skills_dir = skill.global_skills_dir()
    skill.install(skills_dir)
    skill_file = skills_dir / "ghosthand" / "SKILL.md"
    original_read_text = Path.read_text

    def fail_read_text(self, *args, **kwargs):
        if self == skill_file:
            raise PermissionError("denied")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_read_text)
    with pytest.raises(skill.ClientError) as exc_info:
        skill.status(skills_dir)
    assert exc_info.value.error_code == "SKILL_IO_ERROR"

    monkeypatch.setattr(Path, "read_text", original_read_text)
    original_unlink = Path.unlink

    def fail_unlink(self, *args, **kwargs):
        if self == skill_file:
            raise PermissionError("denied")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with pytest.raises(skill.ClientError) as exc_info:
        skill.uninstall(skills_dir)
    assert exc_info.value.error_code == "SKILL_IO_ERROR"
