# pyright: standard
from importlib import resources
from pathlib import Path, PurePosixPath

import pytest

from ghosthand import skill
from ghosthand.init import init_project, main, read_template
from ghosthand.settings import Settings


@pytest.mark.parametrize("mode", ["ssh", "wsl"])
@pytest.mark.parametrize("filename", [".ghosthand.env.example", "AGENTS.md"])
def test_templates_readable_via_importlib_resources(mode, filename):
    resource = resources.files("ghosthand").joinpath("templates", mode, filename)
    assert resource.is_file()
    content = resource.read_text(encoding="utf-8")
    assert content.strip()
    assert read_template(mode, filename) == content


def test_ssh_default_init_parses_with_settings(project_env, capsys):
    target = project_env / "ssh-default"
    assert main(["ssh", str(target)]) == 0

    out = capsys.readouterr().out
    assert str(target / ".ghosthand.env") in out
    assert (target / ".ghosthand.env").is_file()
    assert (target / "AGENTS.md").read_text(encoding="utf-8") == read_template(
        "ssh", "AGENTS.md"
    )
    assert (target / ".gitignore").read_text(encoding="utf-8") == (
        ".ghosthand.env\n.env\nAGENTS.local.md\n"
    )

    settings = Settings.from_env(target)
    assert not settings.is_wsl
    assert settings.host == "dev.example.com"
    assert settings.user == "developer"
    assert settings.root == PurePosixPath("/")
    assert settings.known_hosts == str(Path("~/.ssh/known_hosts").expanduser())


def test_ssh_direct_init_with_options(project_env):
    target = project_env / "ssh-direct"
    known_hosts = str(project_env / "my hosts" / "known_hosts")
    assert (
        main(
            [
                "ssh",
                str(target),
                "--host",
                "prod.example.com",
                "--user",
                "deploy",
                "--root",
                "/srv/my app",
                "--known-hosts",
                known_hosts,
            ]
        )
        == 0
    )

    settings = Settings.from_env(target)
    assert settings.host == "prod.example.com"
    assert settings.user == "deploy"
    assert settings.root == PurePosixPath("/srv/my app")
    assert settings.known_hosts == known_hosts


def test_special_characters_roundtrip_with_settings(project_env):
    target = project_env / "special-chars"
    special_root = r"""/srv/my app #1 'single' "double" \ $HOME"""
    special_known_hosts = str(project_env / r"""dir #1 's' "d" $HOME""" / "known_hosts")
    assert (
        main(
            [
                "ssh",
                str(target),
                "--root",
                special_root,
                "--known-hosts",
                special_known_hosts,
            ]
        )
        == 0
    )

    settings = Settings.from_env(target)
    assert settings.root == PurePosixPath(special_root)
    assert settings.known_hosts == special_known_hosts


def test_ssh_alias_init_comments_direct_keys_and_resolves(project_env, monkeypatch):
    for var in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(var, str(project_env))
    ssh_dir = project_env / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "config").write_text(
        "Host app\n    HostName app.internal\n    User svc\n    Port 2222\n",
        encoding="utf-8",
    )

    target = project_env / "ssh-alias"
    assert main(["ssh", str(target), "--alias", "app", "--root", "/srv/app"]) == 0

    env_text = (target / ".ghosthand.env").read_text(encoding="utf-8")
    assert "# SSH_HOST=dev.example.com" in env_text
    assert "# SSH_USER=developer" in env_text
    assert "\nSSH_HOST_ALIAS=app\n" in env_text

    settings = Settings.from_env(target)
    assert settings.host == "app.internal"
    assert settings.user == "svc"
    assert settings.port == 2222
    assert settings.root == PurePosixPath("/srv/app")


def test_ssh_alias_init_with_explicit_user_overrides_alias_user(
    project_env, monkeypatch
):
    for var in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(var, str(project_env))
    ssh_dir = project_env / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "config").write_text(
        "Host app\n    HostName app.internal\n    User svc\n",
        encoding="utf-8",
    )

    target = project_env / "ssh-alias-user"
    assert (
        main(
            [
                "ssh",
                str(target),
                "--alias",
                "app",
                "--user",
                "override",
                "--root",
                "/srv/app",
            ]
        )
        == 0
    )

    settings = Settings.from_env(target)
    assert settings.host == "app.internal"
    assert settings.user == "override"
    assert settings.root == PurePosixPath("/srv/app")


def test_wsl_default_and_explicit_init_parse_with_settings(project_env):
    default_target = project_env / "wsl-default"
    assert main(["wsl", str(default_target)]) == 0

    default_settings = Settings.from_env(default_target)
    assert default_settings.is_wsl
    assert default_settings.wsl_distro == "*"
    assert default_settings.wsl_user is None
    assert default_settings.root == PurePosixPath("/home")
    assert (default_target / "AGENTS.md").read_text(encoding="utf-8") == read_template(
        "wsl", "AGENTS.md"
    )

    explicit_target = project_env / "wsl-explicit"
    assert (
        main(
            [
                "wsl",
                str(explicit_target),
                "--distro",
                "Ubuntu-22.04",
                "--user",
                "dev",
                "--root",
                "/home/dev/app",
            ]
        )
        == 0
    )

    explicit_settings = Settings.from_env(explicit_target)
    assert explicit_settings.is_wsl
    assert explicit_settings.wsl_distro == "Ubuntu-22.04"
    assert explicit_settings.wsl_user == "dev"
    assert explicit_settings.root == PurePosixPath("/home/dev/app")


@pytest.mark.parametrize("existing_name", [".ghosthand.env", "AGENTS.md"])
def test_conflict_protection_writes_no_partial_files_and_force_overwrites(
    project_env, capsys, existing_name
):
    target = project_env / "conflict"
    target.mkdir()
    existing_file = target / existing_name
    existing_file.write_text("keep-me\n", encoding="utf-8")

    rc = main(["ssh", str(target), "--host", "new.example.com"])
    assert rc == 1
    assert existing_name in capsys.readouterr().err
    assert existing_file.read_text(encoding="utf-8") == "keep-me\n"
    other_name = "AGENTS.md" if existing_name == ".ghosthand.env" else ".ghosthand.env"
    assert not (target / other_name).exists()
    assert not (target / ".gitignore").exists()

    rc_force = main(["ssh", str(target), "--host", "new.example.com", "--force"])
    assert rc_force == 0
    assert Settings.from_env(target).host == "new.example.com"
    assert (target / "AGENTS.md").read_text(encoding="utf-8") == read_template(
        "ssh", "AGENTS.md"
    )


@pytest.mark.parametrize("symlink_name", [".ghosthand.env", "AGENTS.md"])
def test_force_refuses_to_overwrite_symlink(
    project_env, monkeypatch, capsys, symlink_name
):
    target = project_env / "symlink-target"
    target.mkdir()
    symlink_path = target / symlink_name
    other_name = "AGENTS.md" if symlink_name == ".ghosthand.env" else ".ghosthand.env"

    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self == symlink_path:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)

    rc = main(["ssh", str(target), "--force"])
    assert rc == 1
    assert "symlink" in capsys.readouterr().err
    assert not (target / other_name).exists()
    assert not (target / ".gitignore").exists()


def test_gitignore_creation_skip_and_existing_preservation(project_env, capsys):
    no_gi = project_env / "no-gitignore"
    assert main(["wsl", str(no_gi), "--no-gitignore"]) == 0
    assert not (no_gi / ".gitignore").exists()

    existing_missing = project_env / "existing-missing"
    existing_missing.mkdir()
    original_missing = "*.pyc\n# .ghosthand.env\n"
    (existing_missing / ".gitignore").write_text(original_missing, encoding="utf-8")
    assert main(["ssh", str(existing_missing)]) == 0
    assert (existing_missing / ".gitignore").read_text(
        encoding="utf-8"
    ) == original_missing
    assert ".ghosthand.env" in capsys.readouterr().out

    for rule in (".ghosthand.env\n", "/.ghosthand.env\n"):
        existing_covered = project_env / f"covered-{len(rule)}"
        existing_covered.mkdir()
        original_covered = f"*.pyc\n{rule}"
        (existing_covered / ".gitignore").write_text(original_covered, encoding="utf-8")
        result = init_project("wsl", existing_covered)
        assert result.gitignore_warning is None
        assert (existing_covered / ".gitignore").read_text(
            encoding="utf-8"
        ) == original_covered

    # Non-UTF-8 .gitignore is tolerated without modification and warns if not ignored
    non_utf8 = project_env / "non-utf8"
    non_utf8.mkdir()
    raw_bytes = b"\xff\xfe*.pyc\n"
    (non_utf8 / ".gitignore").write_bytes(raw_bytes)
    non_utf8_result = init_project("wsl", non_utf8)
    assert non_utf8_result.gitignore_warning is not None
    assert (non_utf8 / ".gitignore").read_bytes() == raw_bytes

    # Negated !.ghosthand.env after an earlier ignore rule still warns
    negated = project_env / "negated-gitignore"
    negated.mkdir()
    negated_content = ".ghosthand.env\n!.ghosthand.env\n"
    (negated / ".gitignore").write_text(negated_content, encoding="utf-8")
    negated_result = init_project("ssh", negated)
    assert negated_result.gitignore_warning is not None
    assert (negated / ".gitignore").read_text(encoding="utf-8") == negated_content


def test_invalid_arguments_rejected_without_side_effects(project_env, capsys):
    target = project_env / "bad-args"

    # Mutually exclusive --host and --alias via CLI and Python API
    assert main(["ssh", str(target), "--host", "a.example", "--alias", "app"]) == 2
    assert not target.exists()
    with pytest.raises(ValueError, match="mutually exclusive"):
        init_project("ssh", target, host="a.example", alias="app")
    assert not target.exists()

    # ASCII control character injection (newlines, NUL, VT, FS, DEL)
    for bad_value in (
        "foo\nSSH_PASSWORD=1",
        "foo\rbar",
        "foo\x00bar",
        "foo\x0bbar",
        "foo\x1cbar",
        "foo\x7fbar",
    ):
        assert main(["ssh", str(target), "--host", bad_value]) == 1
        assert "ASCII control characters" in capsys.readouterr().err
        assert not target.exists()

    # Non-POSIX root (including Windows and UNC WSL paths)
    for bad_root in (r"D:\project", "D:/project", r"\\wsl.localhost\Ubuntu\home\dev"):
        assert main(["wsl", str(target), "--root", bad_root]) == 1
        err = capsys.readouterr().err
        assert "WSL" in err
        assert not target.exists()

    assert main(["ssh", str(target), "--root", "relative/path"]) == 1
    assert "absolute POSIX path" in capsys.readouterr().err
    assert not target.exists()

    # Invalid WSL distro and user
    for bad_distro_args in (
        ["--distro=-Ubuntu"],
        ["--distro", "Ubuntu 22.04"],
        ["--distro", "Ubuntu/22"],
    ):
        assert main(["wsl", str(target), *bad_distro_args]) == 1
        assert "WSL distribution" in capsys.readouterr().err
        assert not target.exists()

    assert main(["wsl", str(target), "--user", "bad user"]) == 1
    assert "Linux username" in capsys.readouterr().err
    assert not target.exists()

    # Empty whitespace-only option
    assert main(["ssh", str(target), "--user", "   "]) == 1
    assert "must not be empty" in capsys.readouterr().err
    assert not target.exists()

    # Target path exists and is a regular file
    regular_file = project_env / "not-a-dir"
    regular_file.write_text("file-content\n", encoding="utf-8")
    assert main(["ssh", str(regular_file)]) == 1
    assert "not a directory" in capsys.readouterr().err
    assert regular_file.read_text(encoding="utf-8") == "file-content\n"


def test_with_skill_installs_project_skill_and_preflights_conflicts(project_env, capsys):
    target = project_env / "with-skill"
    skill_file = target / ".agents" / "skills" / "ghosthand" / "SKILL.md"
    assert main(["ssh", str(target), "--with-skill"]) == 0
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()
    assert "Skill installed" in capsys.readouterr().out

    conflict = project_env / "skill-conflict"
    conflict_skill = conflict / ".agents" / "skills" / "ghosthand" / "SKILL.md"
    conflict_skill.parent.mkdir(parents=True)
    conflict_skill.write_text("custom\n", encoding="utf-8")
    assert main(["wsl", str(conflict), "--with-skill"]) == 1
    assert "SKILL_CONFLICT" not in capsys.readouterr().out
    assert not (conflict / ".ghosthand.env").exists()
    assert not (conflict / "AGENTS.md").exists()
    assert conflict_skill.read_text(encoding="utf-8") == "custom\n"
    assert main(["wsl", str(conflict), "--with-skill", "--force"]) == 0
    assert conflict_skill.read_text(encoding="utf-8") == skill.render_managed()

    plain = project_env / "plain"
    assert main(["wsl", str(plain)]) == 0
    assert not (plain / ".agents").exists()


@pytest.mark.parametrize("mode", ["ssh", "wsl"])
def test_slim_agents_templates_point_to_cli_and_skill(mode):
    text = read_template(mode, "AGENTS.md")
    assert "`ghosthand` CLI" in text and "Skill" in text
    assert "ssh_*" in text and "ghosthand sudo" in text
    assert "--stdin-b64" in text and "REMOTE_PROJECT_ROOT" in text
    assert len(text.splitlines()) <= 20

    env_example = read_template(mode, ".ghosthand.env.example")
    for key in ("SSH_RESTRICT_TO_ROOT", "SSH_READONLY_ROOTS", "SSH_WRITABLE_ROOTS"):
        assert f"# {key}=" in env_example
    assert "# SSH_MAX_OUTPUT_CHARS=12000" in env_example
    assert "20000" not in env_example


def test_skip_existing_keeps_env_and_creates_missing_files(project_env, capsys):
    target = project_env / "existing-env"
    target.mkdir()
    custom_env = "SSH_HOST=my.real.host\nSSH_USER=me\nREMOTE_PROJECT_ROOT=/srv/me\n"
    (target / ".ghosthand.env").write_text(custom_env, encoding="utf-8")

    assert main(["ssh", str(target), "--skip-existing"]) == 0
    out = capsys.readouterr().out
    assert (target / ".ghosthand.env").read_text(encoding="utf-8") == custom_env
    assert (target / "AGENTS.md").read_text(encoding="utf-8") == read_template(
        "ssh", "AGENTS.md"
    )
    assert (target / ".gitignore").is_file()
    assert "Skipped existing:" in out and str(target / ".ghosthand.env") in out

    # Second run is a safe no-op when both files already exist.
    assert main(["ssh", str(target), "--skip-existing"]) == 0
    assert (target / ".ghosthand.env").read_text(encoding="utf-8") == custom_env


def test_skip_existing_with_skill_and_mutual_exclusion(project_env, capsys):
    target = project_env / "skip-with-skill"
    skill_file = target / ".agents" / "skills" / "ghosthand" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    (target / ".ghosthand.env").write_text("WSL_DISTRO=*\nREMOTE_PROJECT_ROOT=/srv/a\n", encoding="utf-8")
    skill_file.write_text("my-custom-skill\n", encoding="utf-8")

    assert main(["wsl", str(target), "--skip-existing", "--with-skill"]) == 0
    out = capsys.readouterr().out
    assert (target / ".ghosthand.env").read_text(encoding="utf-8") == "WSL_DISTRO=*\nREMOTE_PROJECT_ROOT=/srv/a\n"
    assert skill_file.read_text(encoding="utf-8") == "my-custom-skill\n"
    assert (target / "AGENTS.md").read_text(encoding="utf-8") == read_template("wsl", "AGENTS.md")
    assert "Skipped existing Skill:" in out

    # Missing Skill is still created under --skip-existing --with-skill.
    fresh_skill = project_env / "skip-create-skill"
    fresh_skill.mkdir()
    (fresh_skill / ".ghosthand.env").write_text("WSL_DISTRO=*\nREMOTE_PROJECT_ROOT=/srv/b\n", encoding="utf-8")
    assert main(["wsl", str(fresh_skill), "--skip-existing", "--with-skill"]) == 0
    assert (fresh_skill / ".agents" / "skills" / "ghosthand" / "SKILL.md").read_text(
        encoding="utf-8"
    ) == skill.render_managed()

    # --force and --skip-existing are mutually exclusive.
    assert main(["ssh", str(target), "--force", "--skip-existing"]) == 2
    with pytest.raises(ValueError, match="mutually exclusive"):
        init_project("ssh", target, force=True, skip_existing=True)


def test_init_cli_has_clean_stderr_and_no_heavy_imports():
    import json
    import subprocess
    import sys

    for module_args in (["-m", "ghosthand.cli", "init", "--help"], ["-m", "ghosthand.init", "--help"]):
        proc = subprocess.run(
            [sys.executable, *module_args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stderr == ""

    check_script = (
        "import json, sys; "
        "from ghosthand.cli import main; "
        "code = main(['init', '--help']); "
        "heavy = sorted(m for m in ('asyncssh', 'dotenv', 'pydantic', 'mcp') if m in sys.modules); "
        "print(json.dumps({'code': code, 'heavy': heavy}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", check_script],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report == {"code": 0, "heavy": []}


def test_init_main_reconfigures_legacy_console_encoding_and_preserves_lf(
    project_env, monkeypatch
):
    import io
    import sys

    class TrackingTextIOWrapper(io.TextIOWrapper):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.reconfigure_calls: list[dict[str, object]] = []

        def reconfigure(self, **kwargs):
            self.reconfigure_calls.append(dict(kwargs))
            return super().reconfigure(**kwargs)

    for idx, initial_newline in enumerate((None, "\r\n")):
        out_buf = io.BytesIO()
        err_buf = io.BytesIO()
        out_stream = TrackingTextIOWrapper(
            out_buf, encoding="cp1252", errors="strict", newline=initial_newline
        )
        err_stream = TrackingTextIOWrapper(
            err_buf, encoding="cp1252", errors="strict", newline=initial_newline
        )
        monkeypatch.setattr(sys, "stdout", out_stream)
        monkeypatch.setattr(sys, "stderr", err_stream)

        target = project_env / f"项目-{idx}"
        assert main(["wsl", str(target)]) == 0
        out_stream.flush()
        assert out_stream.reconfigure_calls == [
            {"errors": "backslashreplace", "newline": "\n"}
        ]
        assert err_stream.reconfigure_calls == [
            {"errors": "backslashreplace", "newline": "\n"}
        ]
        assert out_stream.errors == "backslashreplace"
        assert err_stream.errors == "backslashreplace"
        raw_out = out_buf.getvalue()
        assert b"\n" in raw_out and b"\r\n" not in raw_out
        assert "Initialized ghosthand (wsl)" in raw_out.decode("cp1252")

        # Verify LF stays raw LF and explicit CRLF is never doubled into \r\r\n.
        sample_out = io.BytesIO()
        sample_err = io.BytesIO()
        s_out = TrackingTextIOWrapper(
            sample_out, encoding="utf-8", errors="strict", newline=initial_newline
        )
        s_err = TrackingTextIOWrapper(
            sample_err, encoding="utf-8", errors="strict", newline=initial_newline
        )
        monkeypatch.setattr(sys, "stdout", s_out)
        monkeypatch.setattr(sys, "stderr", s_err)
        assert main(["ssh", str(target), "--root", "relative"]) == 1
        s_err.flush()
        assert b"\n" in sample_err.getvalue() and b"\r\n" not in sample_err.getvalue()

        sample_out.seek(0)
        sample_out.truncate(0)
        s_out.write("a\nb\n")
        s_out.flush()
        assert sample_out.getvalue() == b"a\nb\n"

        sample_out.seek(0)
        sample_out.truncate(0)
        s_out.write("a\r\nb\r\n")
        s_out.flush()
        assert sample_out.getvalue() == b"a\r\nb\r\n"
