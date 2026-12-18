# pyright: standard
import contextlib
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from ghosthand import cli, daemon, ipc, skill
from ghosthand import install as installer
from ghosthand.ipc import ClientError

LAUNCHER = "ghosthand.exe" if os.name == "nt" else "ghosthand"


class FakeWinreg(types.ModuleType):
    HKEY_CURRENT_USER = "HKCU"
    KEY_QUERY_VALUE = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1
    REG_EXPAND_SZ = 2

    def __init__(self, value=None, kind=2):
        super().__init__("winreg")
        self.values = {} if value is None else {"Path": (value, kind)}
        self.writes = []

    def OpenKey(self, root, sub_key, reserved, access):
        assert (root, sub_key, access) == ("HKCU", "Environment", 3)
        return contextlib.nullcontext(self)

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name]

    def SetValueEx(self, key, name, reserved, kind, value):
        self.values[name] = (value, kind)
        self.writes.append((name, kind, value))


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(home))
    config_root = tmp_path / "config"
    for name in ("APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(config_root))
    scripts = tmp_path / "venv" / ("Scripts" if os.name == "nt" else "bin")
    scripts.mkdir(parents=True)
    (scripts / LAUNCHER).write_bytes(b"launcher-v1")
    monkeypatch.setattr(sys, "executable", str(scripts / "python.exe"))
    monkeypatch.setattr(installer, "request", lambda *a, **k: (_ for _ in ()).throw(ClientError("DAEMON_NOT_RUNNING", "x")))
    assert Path.home() == home
    assert ipc.user_config_path() == config_root / "ghosthand" / "config.toml"
    return home, scripts


@pytest.fixture
def broadcasts(monkeypatch):
    calls = []
    monkeypatch.setattr(installer, "_broadcast_environment_change", lambda: calls.append(1))
    return calls


@pytest.mark.skipif(os.name != "nt", reason="Windows launcher copy and HKCU PATH")
def test_windows_install_copies_launcher_and_updates_user_path(fake_home, monkeypatch, broadcasts, capsys):
    home, scripts = fake_home
    registry = FakeWinreg(r"C:\Windows;%SystemRoot%\system32;", FakeWinreg.REG_EXPAND_SZ)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setenv("PATH", r"C:\Windows")
    bin_dir = home / ".local" / "bin"

    assert cli.main(["install"]) == 0
    assert (bin_dir / LAUNCHER).read_bytes() == b"launcher-v1"
    assert registry.writes == [
        ("Path", FakeWinreg.REG_EXPAND_SZ, rf"C:\Windows;%SystemRoot%\system32;{bin_dir}")
    ]
    assert broadcasts == [1]
    out = capsys.readouterr().out
    assert "Installed launcher" in out and "open a new terminal" in out
    assert not (scripts / "ghosthand.bat").exists() and not (bin_dir / "ghosthand.cmd").exists()

    # Second run: launcher unchanged, PATH entry recognized case-insensitively with a trailing slash.
    registry.values["Path"] = (rf"C:\Windows;{str(bin_dir).upper()}\\", FakeWinreg.REG_EXPAND_SZ)
    registry.writes.clear()
    report = installer.install()
    assert "up to date" in report["message"] and report["path_updated"] is False
    assert registry.writes == [] and broadcasts == [1]

    (scripts / LAUNCHER).write_bytes(b"launcher-v2")
    installer.install()
    assert (bin_dir / LAUNCHER).read_bytes() == b"launcher-v2"


@pytest.mark.skipif(os.name != "nt", reason="Windows HKCU PATH")
@pytest.mark.parametrize(
    ("initial", "expected_kind"),
    [(None, FakeWinreg.REG_EXPAND_SZ), ("C:\\Tools", FakeWinreg.REG_SZ)],
)
def test_windows_path_value_type_preserved(fake_home, monkeypatch, broadcasts, initial, expected_kind):
    home, _ = fake_home
    registry = FakeWinreg(initial, FakeWinreg.REG_SZ) if initial else FakeWinreg()
    monkeypatch.setitem(sys.modules, "winreg", registry)
    report = installer.install()
    bin_dir = home / ".local" / "bin"
    expected = f"C:\\Tools;{bin_dir}" if initial else str(bin_dir)
    assert registry.values["Path"] == (expected, expected_kind)
    assert report["path_updated"] is True


@pytest.mark.skipif(os.name != "nt", reason="Windows HKCU PATH")
def test_windows_path_with_expandable_entry_is_deduplicated(fake_home, monkeypatch, broadcasts):
    registry = FakeWinreg(r"%USERPROFILE%\.local\bin", FakeWinreg.REG_EXPAND_SZ)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    assert installer.install()["path_updated"] is False
    assert registry.writes == [] and broadcasts == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink launcher")
def test_posix_install_symlinks_launcher(fake_home, monkeypatch):
    home, scripts = fake_home
    monkeypatch.setenv("PATH", "/usr/bin")
    report = installer.install()
    target = home / ".local" / "bin" / LAUNCHER
    assert target.is_symlink() and target.resolve() == (scripts / LAUNCHER).resolve()
    assert "not on PATH" in report["message"]
    assert "up to date" in installer.install()["message"]


def test_install_requires_launcher_next_to_interpreter(fake_home, monkeypatch, capsys):
    _, scripts = fake_home
    (scripts / LAUNCHER).unlink()
    assert cli.main(["install"]) == 1
    assert "ERROR [INSTALL_FAILED]" in capsys.readouterr().err
    assert not (fake_home[0] / ".local").exists()


@pytest.mark.parametrize("problem", ["modified", "symlink"])
def test_install_with_skill_preflight_fails_before_mutating(fake_home, monkeypatch, broadcasts, capsys, problem):
    home, _ = fake_home
    registry = FakeWinreg("C:\\Tools", FakeWinreg.REG_SZ)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    skill_dir = home / ".agents" / "skills" / "ghosthand"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("custom\n", encoding="utf-8")
    if problem == "symlink":
        original = Path.is_symlink
        monkeypatch.setattr(Path, "is_symlink", lambda self: self == skill_dir or original(self))
    expected = "SKILL_CONFLICT" if problem == "modified" else "SKILL_SYMLINK"
    assert cli.main(["install", "--with-skill"]) == 1
    assert f"ERROR [{expected}]" in capsys.readouterr().err
    assert not (home / ".local").exists()
    assert not ipc.user_config_path().exists()
    assert registry.writes == [] and broadcasts == []
    assert (skill_dir / "SKILL.md").read_text(encoding="utf-8") == "custom\n"


def test_install_with_skill_and_uninstall(fake_home, monkeypatch, broadcasts, capsys):
    home, _ = fake_home
    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg(""))
    stops = []

    def fake_request(action, params=None, *, project_dir=None, start=True):
        stops.append((action, start))
        return {"stopping": True}

    assert cli.main(["install", "--with-skill"]) == 0
    skill_file = home / ".agents" / "skills" / "ghosthand" / "SKILL.md"
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()
    skill_file.write_text("custom", encoding="utf-8")
    assert cli.main(["install", "--with-skill"]) == 1
    assert "SKILL_CONFLICT" in capsys.readouterr().err
    assert cli.main(["install", "--with-skill", "--force"]) == 0
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()
    # Outdated managed Skill auto-updates without --force.
    skill_file.write_text(skill.render_managed("old managed skill\n"), encoding="utf-8")
    assert cli.main(["install", "--with-skill"]) == 0
    assert skill_file.read_text(encoding="utf-8") == skill.render_managed()

    monkeypatch.setattr(installer, "request", fake_request)
    assert cli.main(["uninstall"]) == 0
    assert stops == [("daemon.stop", False)]
    assert not (home / ".local" / "bin" / LAUNCHER).exists()
    out = capsys.readouterr().out
    assert "Stopped the ghosthand daemon" in out and "Removed launcher" in out
    assert skill_file.is_file()

    monkeypatch.setattr(installer, "request", lambda *a, **k: (_ for _ in ()).throw(ClientError("DAEMON_NOT_RUNNING", "x")))
    report = installer.uninstall()
    assert report["removed"] is False and "not installed" in report["message"]


def test_install_creates_default_config_once_and_never_overwrites(fake_home, monkeypatch, broadcasts):
    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg(""))
    config_path = ipc.user_config_path()
    assert not config_path.exists()

    first = installer.install()
    assert first["config"] == str(config_path)
    assert first["config_created"] is True
    assert "Created default config (sudo disabled)" in first["message"]
    assert config_path.is_file()
    parsed = daemon.load_user_config(config_path)
    assert parsed == daemon.UserConfig(
        enable_sudo=False,
        sudo_projects=frozenset(),
        idle_timeout_seconds=daemon.DEFAULT_IDLE_TIMEOUT,
    )

    custom = "enable_sudo = true\nidle_timeout_seconds = 300\n"
    config_path.write_text(custom, encoding="utf-8")
    second = installer.install()
    assert second["config_created"] is False
    assert "Created default config" not in second["message"]
    assert config_path.read_text(encoding="utf-8") == custom

    installer.uninstall()
    assert config_path.read_text(encoding="utf-8") == custom


def test_install_refuses_symlinked_config_directory(fake_home, monkeypatch, broadcasts):
    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg(""))
    config_dir = ipc.user_config_path().parent
    config_dir.mkdir(parents=True)
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == config_dir or original(self))
    with pytest.raises(ClientError) as exc_info:
        installer.install()
    assert exc_info.value.error_code == "INSTALL_FAILED"
    assert not ipc.user_config_path().exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows symlinked launcher check")
def test_windows_install_refuses_symlinked_launcher(fake_home, monkeypatch, broadcasts):
    home, _ = fake_home
    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg(""))
    target = home / ".local" / "bin" / LAUNCHER
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == target or original(self))
    with pytest.raises(ClientError) as exc_info:
        installer.install()
    assert exc_info.value.error_code == "INSTALL_FAILED"
    assert "symlink" in str(exc_info.value)


def test_install_and_uninstall_wrap_unexpected_oserror(fake_home, monkeypatch):
    home, _ = fake_home
    bin_dir = home / ".local" / "bin"
    original_mkdir = Path.mkdir

    def fail_mkdir(self, *args, **kwargs):
        if self == bin_dir:
            raise PermissionError("access denied")
        return original_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    with pytest.raises(ClientError) as exc_info:
        installer.install()
    assert exc_info.value.error_code == "INSTALL_FAILED"

    monkeypatch.setattr(Path, "mkdir", original_mkdir)
    target = bin_dir / LAUNCHER
    target.parent.mkdir(parents=True)
    target.write_bytes(b"launcher")
    original_unlink = Path.unlink

    def fail_unlink(self, *args, **kwargs):
        if self == target:
            raise PermissionError("busy")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with pytest.raises(ClientError) as exc_info:
        installer.uninstall()
    assert exc_info.value.error_code == "INSTALL_FAILED"


def test_config_path_reads_without_creating_and_rejects_project_dir(fake_home, capsys):
    config_path = ipc.user_config_path()
    assert not config_path.exists()

    assert cli.main(["config", "path"]) == 0
    assert capsys.readouterr().out.strip() == str(config_path)
    assert not config_path.exists()

    assert cli.main(["config", "path", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"path": str(config_path), "exists": False}

    assert cli.main(["-C", str(fake_home[0]), "config", "path"]) == 1
    assert "ERROR [INVALID_ARGUMENT]" in capsys.readouterr().err


def test_config_path_reports_logical_path_when_resolved_differs(fake_home, tmp_path, monkeypatch, capsys):
    logical = ipc.user_config_path()
    logical.parent.mkdir(parents=True)
    logical.write_text("enable_sudo = false\n", encoding="utf-8")
    virtualized = tmp_path / "msix-cache" / "config.toml"
    original_resolve = Path.resolve

    def fake_resolve(self, strict=False):
        if self == logical:
            return virtualized
        return original_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    assert cli.main(["config", "path", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "path": str(virtualized),
        "exists": True,
        "logical_path": str(logical),
    }


def test_config_open_creates_default_once_and_uses_editor(fake_home, monkeypatch, capsys):
    config_path = ipc.user_config_path()
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", '"my editor" --wait')
    launched = []

    if os.name == "nt":
        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda argv, **kw: launched.append(argv),
        )
    else:
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda argv, **kw: (launched.append(argv), types.SimpleNamespace(returncode=0))[1],
        )

    assert cli.main(["config", "open"]) == 0
    out = capsys.readouterr().out
    assert "Created default config (sudo disabled):" in out
    assert f"Opened {config_path.resolve()}" in out
    assert launched == [["my editor", "--wait", str(config_path.resolve())]]
    parsed = daemon.load_user_config(config_path)
    assert parsed.enable_sudo is False

    # Existing file is never overwritten and created=False on second open.
    custom = "enable_sudo = true\n"
    config_path.write_text(custom, encoding="utf-8")
    assert cli.main(["config", "open", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["created"] is False
    assert payload["opened"] is True
    assert payload["opener"] == "my editor"
    assert config_path.read_text(encoding="utf-8") == custom


@pytest.mark.skipif(os.name != "nt", reason="Windows os.startfile and notepad fallback")
def test_windows_config_open_startfile_and_notepad_fallback(fake_home, monkeypatch, capsys):
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    started = []
    monkeypatch.setattr(os, "startfile", lambda target: started.append(target), raising=False)

    assert cli.main(["config", "open", "--json"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["created"] is True
    assert first["opener"] == "default"
    assert started == [str(ipc.user_config_path().resolve())]

    # Simulate missing .toml file association (winerror 1155) -> fall back to notepad.exe.
    def no_assoc(_target):
        err = OSError("No application is associated with the specified file")
        err.winerror = 1155  # type: ignore[attr-defined]
        raise err

    popens = []
    monkeypatch.setattr(os, "startfile", no_assoc, raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: popens.append(argv))

    assert cli.main(["config", "open", "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["created"] is False
    assert second["opener"] == "notepad.exe"
    assert popens == [["notepad.exe", str(ipc.user_config_path().resolve())]]


def test_config_open_refuses_symlinks_and_directories(fake_home, monkeypatch, capsys):
    config_path = ipc.user_config_path()
    config_path.parent.mkdir(parents=True)
    config_path.write_text("enable_sudo = false\n", encoding="utf-8")
    original = Path.is_symlink

    monkeypatch.setattr(Path, "is_symlink", lambda self: self == config_path or original(self))
    assert cli.main(["config", "open"]) == 1
    assert "ERROR [CONFIG_OPEN_FAILED]" in capsys.readouterr().err

    monkeypatch.setattr(Path, "is_symlink", original)
    config_path.unlink()
    config_path.mkdir()
    assert cli.main(["config", "open"]) == 1
    assert "ERROR [CONFIG_INVALID]" in capsys.readouterr().err


@pytest.mark.skipif(os.name != "nt", reason="Windows .cmd/.bat editor resolution and execution")
def test_windows_config_open_resolves_cmd_over_extensionless_script(
    fake_home, tmp_path, monkeypatch, capsys
):
    fake_bin = tmp_path / "vscode_bin"
    fake_bin.mkdir()
    # Extensionless POSIX shell wrapper placed alongside code.cmd (just like VS Code's bin/code).
    (fake_bin / "code").write_text("#!/usr/bin/env sh\nexit 1\n", encoding="utf-8")
    arg_log = tmp_path / "recorded_args.json"
    real_python = Path(installer.__file__).resolve()
    _ = real_python
    # Use the active test interpreter (before fake_home monkeypatched sys.executable).
    test_py = os.environ.get("PYTHONEXECUTABLE") or str(
        Path(os.__file__).resolve().parents[1] / "python.exe"
    )
    if not Path(test_py).is_file():
        test_py = r"D:\ghosthand\.venv\Scripts\python.exe"
    (fake_bin / "code.cmd").write_text(
        f'@echo off\r\n"{test_py}" -c '
        f'"import json, pathlib, sys; pathlib.Path(r\'{arg_log}\').write_text(json.dumps(sys.argv[1:]), encoding=\'utf-8\')" %*\r\n',
        encoding="utf-8",
    )

    special_appdata = tmp_path / "AppData & (Special) %TEMP%"
    monkeypatch.setenv("APPDATA", str(special_appdata))
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", "code --wait")

    real_popen = subprocess.Popen
    procs = []

    def tracking_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", tracking_popen)

    assert cli.main(["config", "open", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["opener"] == "code"
    assert len(procs) == 1
    procs[0].wait(timeout=10)
    recorded = json.loads(arg_log.read_text(encoding="utf-8"))
    assert recorded == ["--wait", str(ipc.user_config_path().resolve())]

    # Also verify .exe takes precedence over .cmd in the same directory.
    (fake_bin / "code.exe").write_bytes(b"MZ")
    assert installer._resolve_windows_editor("code") == str(fake_bin / "code.exe")


@pytest.mark.skipif(os.name != "nt", reason="Windows atomic launcher replace and retry")
def test_windows_atomic_launcher_replace_retries_and_cleans_temp_on_failure(
    fake_home, monkeypatch, broadcasts
):
    home, scripts = fake_home
    monkeypatch.setitem(sys.modules, "winreg", FakeWinreg(""))
    bin_dir = home / ".local" / "bin"
    target = bin_dir / LAUNCHER

    # Initial install succeeds cleanly with no leftover .tmp files.
    installer.install()
    assert target.read_bytes() == b"launcher-v1"
    assert list(bin_dir.glob("*.tmp")) == []

    # Transient PermissionError during os.replace retries and updates atomically.
    (scripts / LAUNCHER).write_bytes(b"launcher-v2")
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src, dst):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError("temporarily locked")
        return real_replace(src, dst)

    monkeypatch.setattr(installer.time, "sleep", lambda _s: None)
    monkeypatch.setattr(installer.os, "replace", flaky_replace)
    installer.install()
    assert attempts["count"] == 3
    assert target.read_bytes() == b"launcher-v2"
    assert list(bin_dir.glob("*.tmp")) == []

    # Persistent failure cleans up temporary file and leaves existing target intact.
    (scripts / LAUNCHER).write_bytes(b"launcher-v3")

    def always_locked(_src, _dst):
        err = PermissionError(13, "Access is denied")
        raise err

    monkeypatch.setattr(installer.os, "replace", always_locked)
    with pytest.raises(ClientError) as exc_info:
        installer.install()
    assert exc_info.value.error_code == "INSTALL_FAILED"
    assert target.read_bytes() == b"launcher-v2"
    assert list(bin_dir.glob("*.tmp")) == []


