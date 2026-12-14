# pyright: standard
import io
import json
import os
import subprocess
import sys
import time

import pytest

from ghosthand import cli
from ghosthand.ipc import ClientError

SHA = "a" * 64


class FakeRequest:
    def __init__(self, monkeypatch, results=None):
        self.calls = []
        self.results = results or {}
        monkeypatch.setattr(cli, "request", self)

    def __call__(self, action, params=None, *, project_dir=None, start=True):
        self.calls.append({"action": action, "params": params, "project_dir": project_dir, "start": start})
        result = self.results.get(action)
        if isinstance(result, Exception):
            raise result
        if callable(result):
            return result(params)
        return result


def set_stdin(monkeypatch, data: bytes):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))


def test_cli_hot_path_imports_only_stdlib(tmp_path):
    script = r"""
import json, os, socket, sys, threading
from pathlib import Path
state = Path(sys.argv[1])
os.environ["GHOSTHAND_STATE_DIR"] = str(state)
from ghosthand import ipc
lock = ipc.try_lock(state / ipc.LOCK_FILE)
server = socket.create_server(("127.0.0.1", 0))
(state / ipc.STATE_FILE).write_text(json.dumps({"pid": os.getpid(), "port": server.getsockname()[1], "token": "t"}))
seen = []
def serve():
    conn, _ = server.accept()
    with conn, conn.makefile("rwb") as stream:
        seen.append(json.loads(stream.readline()))
        reply = {"ok": True, "result": {"entries": [{"path": "src", "type": "directory", "size": 0}], "truncated": False, "skipped_entries": 0}}
        stream.write(json.dumps(reply).encode() + b"\n")
        stream.flush()
threading.Thread(target=serve, daemon=True).start()
from ghosthand.cli import main
code = main(["ls", "-C", str(state)])
heavy = sorted(m for m in ("asyncssh", "pydantic", "mcp", "dotenv", "anyio", "ghosthand.daemon", "ghosthand.project", "ghosthand.settings", "ghosthand.errors") if m in sys.modules)
print(json.dumps({"code": code, "heavy": heavy, "request": seen[0]}))
"""
    state = tmp_path / "state"
    state.mkdir()
    done = subprocess.run(
        [sys.executable, "-c", script, str(state)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    lines = done.stdout.strip().splitlines()
    report = json.loads(lines[-1])
    assert report["heavy"] == []
    assert report["code"] == 0
    assert report["request"]["action"] == "ls" and report["request"]["token"] == "t"
    assert report["request"]["project_dir"] == str(state.resolve())
    assert "src/" in lines[0]


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "-C", "{dir}", "ls", "src"],
        ["ls", "src", "--json", "-C", "{dir}"],
        ["-C{dir}", "ls", "--json", "src"],
        ["--project-dir={dir}", "ls", "src", "--json"],
    ],
)
def test_global_options_before_or_after_subcommand(monkeypatch, capsys, tmp_path, argv):
    fake = FakeRequest(monkeypatch, {"ls": {"entries": [], "truncated": False, "skipped_entries": 0}})
    assert cli.main([a.replace("{dir}", str(tmp_path)) for a in argv]) == 0
    (call,) = fake.calls
    assert call["params"] == {"rel_path": "src", "max_entries": 100}
    assert call["project_dir"] == tmp_path.resolve()
    assert json.loads(capsys.readouterr().out)["entries"] == []


def test_default_project_dir_is_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    fake = FakeRequest(monkeypatch, {"ls": {"entries": [], "truncated": True, "skipped_entries": 2}})
    assert cli.main(["ls"]) == 0
    assert fake.calls[0]["project_dir"] == tmp_path.resolve()


def test_text_formatting_for_browse_commands(monkeypatch, capsys):
    FakeRequest(
        monkeypatch,
        {
            "ls": {
                "entries": [
                    {"path": "src", "type": "directory", "size": 4096},
                    {"path": "a.py", "type": "file", "size": 12},
                ],
                "truncated": True,
                "skipped_entries": 1,
            },
            "search": {"matches": [{"path": "a.py", "line": 3, "text": "x = 1"}], "truncated": True, "exit_code": 0},
            "read": {"path": "/srv/app/a.py", "content": "one\ntwo", "total_lines": 2, "sha256": SHA, "content_truncated": True},
        },
    )
    assert cli.main(["ls", "--max-entries", "2"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["directory", "-", "src/"]
    assert out[1].split() == ["file", "12", "a.py"]
    assert "raise --max-entries" in out[2] and "skipped_entries=1" in out[3]

    assert cli.main(["search", "x", "src", "--max-results", "1"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "a.py:3:x = 1",
        "[truncated at 1 matches; raise --max-results]",
    ]

    assert cli.main(["read", "a.py", "--end-line", "50"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"# path=/srv/app/a.py lines=1-2 total_lines=2 sha256={SHA}"
    assert out[1:3] == ["one", "two"] and "truncated" in out[3]


def test_search_no_matches_and_backend_failure(monkeypatch, capsys):
    fake = FakeRequest(monkeypatch, {"search": {"matches": [], "truncated": False, "exit_code": 1}})
    assert cli.main(["search", "zzz", "--include-hidden"]) == 0
    assert capsys.readouterr().out == "(no matches)\n"
    assert fake.calls[0]["params"]["include_hidden"] is True
    fake.results["search"] = {"matches": [], "truncated": False, "exit_code": 2, "stderr": "rg: bad"}
    assert cli.main(["search", "zzz"]) == 1
    assert "rg: bad" in capsys.readouterr().err


def test_write_sources_and_powershell_stdin(monkeypatch, capsys, tmp_path):
    written = {"path": "/srv/app/a.txt", "bytes_written": 3, "sha256": SHA, "atomic_method": "rename"}
    fake = FakeRequest(monkeypatch, {"write": written})
    # PowerShell may send a UTF-8 BOM; it is stripped while CRLF and non-ASCII text are preserved.
    set_stdin(monkeypatch, "\ufeff中文\r\nline2\r\n".encode())
    assert cli.main(["write", "a.txt", "--stdin", "--sha256", SHA]) == 0
    assert fake.calls[-1]["params"] == {
        "rel_path": "a.txt",
        "content": "中文\r\nline2\r\n",
        "expected_sha256": SHA,
        "create_only": False,
    }
    assert capsys.readouterr().out.startswith("ok path=/srv/app/a.txt bytes_written=3")

    local = tmp_path / "local.txt"
    local.write_bytes("\ufeffkeep bom\n".encode())
    assert cli.main(["write", "a.txt", "--from-file", str(local), "--create-only"]) == 0
    assert fake.calls[-1]["params"]["content"] == "\ufeffkeep bom\n"
    assert fake.calls[-1]["params"]["create_only"] is True

    assert cli.main(["write", "a.txt", "--content", "inline"]) == 0
    assert fake.calls[-1]["params"]["content"] == "inline"

    assert cli.main(["write", "a.txt", "--from-file", str(tmp_path / "missing")]) == 1
    assert "ERROR [INVALID_ARGUMENT]" in capsys.readouterr().err
    set_stdin(monkeypatch, b"\xff\xfe")
    assert cli.main(["write", "a.txt", "--stdin"]) == 1
    assert cli.main(["write", "a.txt"]) == 2
    assert cli.main(["write", "a.txt", "--content", "x", "--sha256", SHA, "--create-only"]) == 2
    assert len(fake.calls) == 3


def test_patch_sources(monkeypatch, capsys, tmp_path):
    patched = {
        "path": "/srv/app/a.py",
        "bytes_written": 5,
        "sha256": SHA,
        "atomic_method": "posix_rename",
        "diff": "--- a/a.py\n+++ b/a.py\n",
        "diff_truncated": False,
    }
    fake = FakeRequest(monkeypatch, {"patch": patched})
    edits = [{"old_text": "a", "new_text": "b"}, {"old_text": "c", "new_text": ""}]
    set_stdin(monkeypatch, json.dumps(edits).encode() + b"\r\n")
    assert cli.main(["patch", "a.py", "--sha256", SHA, "--stdin"]) == 0
    assert fake.calls[-1]["params"] == {"rel_path": "a.py", "edits": edits, "expected_sha256": SHA}
    assert "+++ b/a.py" in capsys.readouterr().out

    edits_file = tmp_path / "edits.json"
    edits_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(edits[:1]).encode())
    assert cli.main(["patch", "a.py", "--sha256", SHA, "--edits-file", str(edits_file)]) == 0
    assert fake.calls[-1]["params"]["edits"] == edits[:1]

    assert cli.main(["patch", "a.py", "--sha256", SHA, "--old", "x", "--new", ""]) == 0
    assert fake.calls[-1]["params"]["edits"] == [{"old_text": "x", "new_text": ""}]

    calls = len(fake.calls)
    assert cli.main(["patch", "a.py", "--sha256", SHA, "--old", "x"]) == 1
    capsys.readouterr()
    edits_file.write_text('{"old_text": "a"}')
    assert cli.main(["patch", "a.py", "--sha256", SHA, "--edits-file", str(edits_file), "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error_code"] == "INVALID_ARGUMENT"
    assert cli.main(["patch", "a.py", "--stdin"]) == 2
    assert len(fake.calls) == calls


def test_errors_text_and_json(monkeypatch, capsys):
    failure = ClientError("SHA256_CONFLICT", "SHA-256 conflict", {"current_sha256": SHA})
    FakeRequest(monkeypatch, {"read": failure})
    assert cli.main(["read", "a.py"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "ERROR [SHA256_CONFLICT]: SHA-256 conflict\n"
    assert cli.main(["read", "a.py", "--json"]) == 1
    payload = json.loads(capsys.readouterr().err)
    assert payload == {
        "error_code": "SHA256_CONFLICT",
        "message": "SHA-256 conflict",
        "details": {"current_sha256": SHA},
    }


def test_exec_command_sources_and_exit_codes(monkeypatch, capsys):
    result = {"stdout": "hi\n", "stderr": "", "exit_code": 0, "process_state": "exited", "duration_ms": 5, "timed_out": False}
    fake = FakeRequest(monkeypatch, {"exec": lambda params: dict(result)})
    assert cli.main(["exec", "--cwd", "src", "--timeout", "9", "ls", "-la", "--json"]) == 0
    assert fake.calls[-1]["params"] == {"command": "ls -la --json", "cwd": "src", "timeout": 9}
    assert capsys.readouterr().out == "hi\n"
    assert cli.main(["exec", "--", "echo", "-n", "x"]) == 0
    assert fake.calls[-1]["params"]["command"] == "echo -n x"
    capsys.readouterr()

    set_stdin(monkeypatch, b"cd build && make 2>&1 | tail -n 5\r\nmake install\r\n")
    assert cli.main(["exec", "--stdin"]) == 0
    assert fake.calls[-1]["params"]["command"] == "cd build && make 2>&1 | tail -n 5\nmake install\n"
    capsys.readouterr()

    calls = len(fake.calls)
    assert cli.main(["exec"]) == 1
    assert cli.main(["exec", "--stdin", "ls"]) == 1
    assert len(fake.calls) == calls
    capsys.readouterr()

    result.update(stdout="partial", stderr="boom\n", exit_code=3, stdout_truncated=True, output_id="f" * 32)
    assert cli.main(["exec", "false"]) == 3
    captured = capsys.readouterr()
    assert captured.err == "boom\n"
    assert captured.out.startswith("partial\n[exit_code=3 process_state=exited duration_ms=5")
    assert f"ghosthand output {'f' * 32}" in captured.out

    result.update(exit_code=None, timed_out=True, error_code="TIMEOUT", output_id=None)
    del result["output_id"]
    assert cli.main(["exec", "sleep 99"]) == 1
    assert "timed_out=true error_code=TIMEOUT" in capsys.readouterr().out
    assert cli.main(["exec", "--json", "sleep 99"]) == 1
    assert json.loads(capsys.readouterr().out)["error_code"] == "TIMEOUT"


def test_sudo_output_and_jobs(monkeypatch, capsys):
    job_id = "b" * 32
    log = "".join(f"line {i}\n" for i in range(30))

    def job_status(params):
        offset, length = params["offset"], min(params["length"], 100)
        page = log[offset : offset + length]
        return {
            "job_id": job_id,
            "state": "running",
            "exit_code": None,
            "content": page,
            "offset": offset,
            "next_offset": offset + len(page),
            "available_chars": len(log),
            "log_truncated": False,
        }

    fake = FakeRequest(
        monkeypatch,
        {
            "sudo": {"stdout": "root\n", "stderr": "", "exit_code": 0, "process_state": "exited", "duration_ms": 1, "timed_out": False},
            "output": {"stream": "stderr", "offset": 10, "content": "page", "next_offset": None, "cached_chars": 14, "total_chars": 14},
            "job_start": {"job_id": job_id, "state": "running", "cwd": "/srv/app"},
            "job_status": job_status,
            "job_kill": {"job_id": job_id, "state": "killed", "exit_code": None},
        },
    )
    assert cli.main(["sudo", "--timeout", "60", "--", "/usr/bin/id", "-u"]) == 0
    assert fake.calls[-1]["params"] == {"argv": ["/usr/bin/id", "-u"], "cwd": ".", "timeout": 60}
    assert cli.main(["sudo"]) == 1
    capsys.readouterr()

    assert cli.main(["output", "f" * 32, "--stream", "stderr", "--offset", "10"]) == 0
    assert fake.calls[-1]["params"] == {"output_id": "f" * 32, "stream": "stderr", "offset": 10}
    assert capsys.readouterr().out.startswith("page\n[stream=stderr offset=10 next_offset=None")

    assert cli.main(["job", "start", "--cwd", "src", "--", "make", "-j4"]) == 0
    assert fake.calls[-1]["params"] == {"command": "make -j4", "cwd": "src"}
    assert f"job_id={job_id}" in capsys.readouterr().out

    assert cli.main(["job", "status", job_id, "--tail-lines", "3"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[:3] == ["line 27", "line 28", "line 29"]
    assert out[3].startswith(f"[job_id={job_id} state=running")
    assert cli.main(["job", "status", job_id, "--offset", "7", "--length", "6", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["content"] == "line 1"

    assert cli.main(["job", "kill", job_id]) == 0
    assert capsys.readouterr().out == f"job_id={job_id} state=killed exit_code=None\n"


def test_daemon_commands_without_running_daemon(monkeypatch, capsys):
    fake = FakeRequest(monkeypatch, {"daemon.status": ClientError("DAEMON_NOT_RUNNING", "not running")})
    assert cli.main(["daemon", "status"]) == 0
    assert capsys.readouterr().out == "daemon not running\n"
    assert cli.main(["daemon", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"running": False}
    assert fake.calls[0]["start"] is False
    fake.results["daemon.reload"] = {"closed_sessions": 2, "idle_timeout_seconds": 1200}
    assert cli.main(["daemon", "reload"]) == 0
    assert capsys.readouterr().out == "daemon reloaded: closed 2 session(s)\n"


def test_init_dispatch_passes_through(tmp_path, capsys):
    target = tmp_path / "wsl-project"
    assert cli.main(["init", "wsl", str(target), "--distro", "Ubuntu-22.04", "--with-skill"]) == 0
    assert (target / ".ghosthand.env").is_file()
    assert (target / ".agents" / "skills" / "ghosthand" / "SKILL.md").is_file()
    assert "Initialized ghosthand (wsl)" in capsys.readouterr().out
    assert cli.main(["init", "--help"]) == 0
    assert "ghosthand init" in capsys.readouterr().out


def test_global_options_before_init_are_rejected(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "proj"
    for argv in (
        ["-C", str(target), "init", "wsl"],
        [f"-C{target}", "init", "wsl", str(target)],
        ["--json", "init", "ssh", str(target)],
    ):
        assert cli.main(argv) == 1
        err = capsys.readouterr().err
        assert err.startswith("ERROR [INVALID_ARGUMENT]") and "ghosthand init <ssh|wsl> [target_dir]" in err
    assert list(tmp_path.iterdir()) == []


def test_real_daemon_spawn_status_and_stop(tmp_path):
    env = {
        **os.environ,
        "GHOSTHAND_STATE_DIR": str(tmp_path / "state"),
        "APPDATA": str(tmp_path / "config"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    project = tmp_path / "plain"
    project.mkdir()

    def ghosthand(*args):
        return subprocess.run(
            [sys.executable, "-m", "ghosthand.cli", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            check=False,
        )

    try:
        first = ghosthand("-C", str(project), "ls")
        assert first.returncode == 1
        assert first.stderr.startswith("ERROR [CONFIG_MISSING]")
        status = json.loads(ghosthand("daemon", "status", "--json").stdout)
        assert status["running"] is True and status["sessions"] == []
        again = ghosthand("-C", str(project), "ls", "--json")
        assert json.loads(again.stderr)["error_code"] == "CONFIG_MISSING"
        assert json.loads(ghosthand("daemon", "status", "--json").stdout)["pid"] == status["pid"]
        assert ghosthand("daemon", "stop").stdout == "daemon stopped\n"
    finally:
        ghosthand("daemon", "stop")
    for _ in range(100):
        if not (tmp_path / "state" / "daemon.json").exists():
            break
        time.sleep(0.05)
    assert ghosthand("daemon", "status").stdout == "daemon not running\n"
