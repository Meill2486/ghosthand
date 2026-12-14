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
    for needle in ("--stdin", "--from-file", "--edits-file", "ghosthand <command> --help", "sudo"):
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
    assert skill_file.read_text(encoding="utf-8") == skill.template()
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
    skill_file.write_bytes(skill.template().replace("\n", "\r\n").encode())
    assert skill.status(skills_dir)["status"] == "up_to_date"
    skill_file.write_text("old content\n", encoding="utf-8")
    assert skill.status(skills_dir)["status"] == "outdated_or_modified"
    assert cli.main(["skill", "install"]) == 1
    assert "ERROR [SKILL_CONFLICT]" in capsys.readouterr().err
    assert skill_file.read_text(encoding="utf-8") == "old content\n"
    assert cli.main(["skill", "install", "--force"]) == 0
    assert "Skill updated" in capsys.readouterr().out
    assert skill_file.read_text(encoding="utf-8") == skill.template()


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
