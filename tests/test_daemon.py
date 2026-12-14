# pyright: standard
import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import ClassVar

import pytest

from ghosthand import daemon as daemon_module
from ghosthand import ipc
from ghosthand.daemon import Daemon, UserConfig, load_user_config, user_config_path
from ghosthand.errors import GhosthandError

ENV_TEXT = "SSH_HOST=file.example\nSSH_USER=dev\nREMOTE_PROJECT_ROOT=/srv/app\n"


class FakeProject:
    """Stands in for SSHProject: records construction, close, and every ssh_* call."""

    instances: ClassVar[list["FakeProject"]] = []
    behavior: ClassVar[dict[str, object]] = {}

    def __init__(self, settings, *, sudo_enabled=None):
        self.settings = settings
        self.sudo_enabled = sudo_enabled
        self.closed = False
        self.calls = []
        FakeProject.instances.append(self)

    async def close(self):
        self.closed = True

    def _effective_target(self):
        return self.settings.target

    def __getattr__(self, name):
        if not name.startswith("ssh_"):
            raise AttributeError(name)

        async def method(**kwargs):
            self.calls.append((name, kwargs))
            action = FakeProject.behavior.get(name)
            if isinstance(action, BaseException):
                raise action
            if isinstance(action, asyncio.Event):
                await action.wait()
            return {"method": name, **kwargs}

        return method


@pytest.fixture
def daemon_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GHOSTHAND_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for name in ("SSH_HOST", "SSH_USER", "REMOTE_PROJECT_ROOT", "SSH_MCP_ENABLE_SUDO"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(daemon_module, "SSHProject", FakeProject)
    FakeProject.instances = []
    FakeProject.behavior = {}
    project = tmp_path / "proj"
    (project / "sub").mkdir(parents=True)
    (project / ".ghosthand.env").write_text(ENV_TEXT, encoding="utf-8")
    config = user_config_path()
    assert config == tmp_path / "config" / "ghosthand" / "config.toml"
    config.parent.mkdir(parents=True)
    return project, config


@asynccontextmanager
async def running_daemon():
    daemon = Daemon()
    task = asyncio.create_task(daemon.serve())
    for _ in range(500):
        state = ipc.read_state()
        if state is not None and state["token"] == daemon.token:
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("daemon did not publish state")
    try:
        yield daemon, state, task
    finally:
        daemon._stop.set()
        await asyncio.wait_for(task, 5)


async def send(state, message, *, token=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", state["port"])
    if isinstance(message, bytes):
        data = message
    else:
        payload = {"token": state["token"] if token is None else token, **message}
        data = json.dumps(payload).encode() + b"\n"
    writer.write(data)
    await writer.drain()
    line = await reader.readline()
    writer.close()
    await writer.wait_closed()
    return json.loads(line)


def project_request(project, action, **params):
    return {"action": action, "project_dir": str(project), "params": params}


async def test_status_reload_stop_and_state_file(daemon_env):
    project, _ = daemon_env
    async with running_daemon() as (daemon, state, task):
        assert state["pid"] == os.getpid() and state["port"] == daemon.port
        status = await send(state, {"action": "daemon.status"})
        assert status["ok"] and status["result"]["sessions"] == []
        assert status["result"]["idle_timeout_seconds"] == 1200

        reply = await send(state, project_request(project / "sub", "ls", rel_path="src"))
        assert reply == {
            "ok": True,
            "result": {"method": "ssh_ls", "rel_path": "src", "max_entries": 100},
        }
        (session,) = (await send(state, {"action": "daemon.status"}))["result"]["sessions"]
        assert session == {
            "project_dir": str(project.resolve()),
            "target": "dev@file.example:22",
            "sudo_enabled": False,
        }

        reload = await send(state, {"action": "daemon.reload"})
        assert reload["result"]["closed_sessions"] == 1
        assert FakeProject.instances[0].closed

        assert (await send(state, {"action": "daemon.stop"}))["result"] == {"stopping": True}
        await asyncio.wait_for(task, 5)
    assert ipc.read_state() is None


async def test_auth_and_argument_validation(daemon_env, monkeypatch):
    project, _ = daemon_env
    monkeypatch.setattr(daemon_module, "MAX_REQUEST_BYTES", 1024)
    async with running_daemon() as (_, state, _task):
        for token in ("wrong", ""):
            reply = await send(state, {"action": "daemon.status"}, token=token)
            assert reply["error"]["error_code"] == "AUTH_FAILED"
        reply = await send(state, json.dumps({"action": "daemon.status"}).encode() + b"\n")
        assert reply["error"]["error_code"] == "AUTH_FAILED"
        for raw in (b"{not json\n", b'"x' + b"a" * 2048 + b'"\n'):
            assert (await send(state, raw))["error"]["error_code"] == "INVALID_REQUEST"

        bad_requests = [
            {"action": "rm", "project_dir": str(project), "params": {}},
            {"action": "ls", "project_dir": "relative/dir", "params": {}},
            {"action": "ls", "project_dir": str(project), "params": []},
            project_request(project, "ls", bogus=1),
            project_request(project, "ls", max_entries=True),
            project_request(project, "ls", max_entries="5"),
            project_request(project, "read"),
            project_request(project, "write", rel_path="a", content=None),
            project_request(project, "patch", rel_path="a", expected_sha256="0" * 64, edits=[{"old_text": "a"}]),
            project_request(project, "patch", rel_path="a", expected_sha256="0" * 64, edits=["x"]),
            project_request(project, "sudo", argv=["/bin/id", 1]),
            project_request(project, "output", output_id="x", stream="both"),
            project_request(project, "search", pattern="x", include_hidden="yes"),
            project_request(project, "job_list", state="unknown"),
            project_request(project, "job_list", max_results=True),
            project_request(project, "job_prune", keep=True),
            project_request(project, "job_prune", keep="5"),
            project_request(project, "job_prune", older_than_days=False),
            project_request(project, "job_prune", older_than_days="7"),
            project_request(project, "job_prune", prune_all="yes"),
        ]
        for message in bad_requests:
            reply = await send(state, message)
            assert reply["ok"] is False
            assert reply["error"]["error_code"] == "INVALID_ARGUMENT", message
    assert FakeProject.instances == []


async def test_session_pool_reuse_and_rebuild_on_env_edit(daemon_env, monkeypatch):
    project, _ = daemon_env
    # Caller environment must never configure daemon sessions.
    monkeypatch.setenv("SSH_HOST", "caller-env.example")
    async with running_daemon() as (_, state, _task):
        await send(state, project_request(project, "exec", command="true"))
        await send(state, project_request(project / "sub", "exec", command="ls", cwd="src", timeout=5))
        (first,) = FakeProject.instances
        assert first.settings.host == "file.example"
        assert first.calls == [
            ("ssh_exec", {"command": "true", "cwd": ".", "timeout": 30}),
            ("ssh_exec", {"command": "ls", "cwd": "src", "timeout": 5}),
        ]
        (project / ".ghosthand.env").write_text(
            ENV_TEXT.replace("file.example", "edited.example"), encoding="utf-8"
        )
        await send(state, project_request(project, "ls"))
        assert first.closed
        second = FakeProject.instances[-1]
        assert second is not first and second.settings.host == "edited.example"

        (project / ".ghosthand.env").write_text("SSH_USER=dev\n", encoding="utf-8")
        reply = await send(state, project_request(project, "ls"))
        assert reply["error"]["error_code"] == "CONFIG_MISSING"


async def test_job_list_and_prune_dispatch(daemon_env):
    project, _ = daemon_env
    async with running_daemon() as (_, state, _task):
        listed = await send(
            state, project_request(project, "job_list", state="running", max_results=10)
        )
        assert listed == {
            "ok": True,
            "result": {"method": "ssh_job_list", "max_results": 10, "state": "running"},
        }
        pruned = await send(
            state, project_request(project, "job_prune", keep=5, older_than_days=7.5)
        )
        assert pruned == {
            "ok": True,
            "result": {
                "method": "ssh_job_prune",
                "keep": 5,
                "older_than_days": 7.5,
                "prune_all": False,
            },
        }
        pruned_all = await send(
            state, project_request(project, "job_prune", prune_all=True)
        )
        assert pruned_all == {
            "ok": True,
            "result": {
                "method": "ssh_job_prune",
                "keep": None,
                "older_than_days": None,
                "prune_all": True,
            },
        }


async def test_sudo_policy_comes_only_from_user_config(daemon_env, monkeypatch, tmp_path):
    project, config = daemon_env
    other = tmp_path / "other"
    other.mkdir()
    (other / ".ghosthand.env").write_text(ENV_TEXT, encoding="utf-8")
    (project / ".ghosthand.env").write_text(ENV_TEXT + "SSH_MCP_ENABLE_SUDO=1\n", encoding="utf-8")
    monkeypatch.setenv("SSH_MCP_ENABLE_SUDO", "1")
    async with running_daemon() as (_, state, _task):

        async def sudo_flags():
            await send(state, project_request(project, "ls"))
            await send(state, project_request(other, "ls"))
            sessions = (await send(state, {"action": "daemon.status"}))["result"]["sessions"]
            return {Path(s["project_dir"]).name: s["sudo_enabled"] for s in sessions}

        assert await sudo_flags() == {"proj": False, "other": False}

        listed = str(project / "sub" / "..").upper() if os.name == "nt" else str(project / "sub" / "..")
        config.write_text(f"sudo_projects = [{json.dumps(listed)}]\n", encoding="utf-8")
        assert await sudo_flags() == {"proj": True, "other": False}
        assert all(p.closed for p in FakeProject.instances[:2])

        config.write_text("enable_sudo = true\nidle_timeout_seconds = 600\n", encoding="utf-8")
        assert await sudo_flags() == {"proj": True, "other": True}
        status = await send(state, {"action": "daemon.status"})
        assert status["result"]["idle_timeout_seconds"] == 600

        config.write_text("enable_sudo = 'yes'\n", encoding="utf-8")
        reply = await send(state, project_request(project, "ls"))
        assert reply["error"]["error_code"] == "CONFIG_INVALID"


async def test_errors_are_structured_without_internal_details(daemon_env):
    project, _ = daemon_env
    async with running_daemon() as (_, state, _task):
        FakeProject.behavior["ssh_read_file"] = GhosthandError(
            "PATH_NOT_FOUND", "File or directory does not exist", path="/srv/app/x"
        )
        reply = await send(state, project_request(project, "read", rel_path="x"))
        assert reply["error"] == {
            "error_code": "PATH_NOT_FOUND",
            "message": "File or directory does not exist",
            "details": {"path": "/srv/app/x"},
        }
        FakeProject.behavior["ssh_ls"] = RuntimeError("secret-token-value")
        reply = await send(state, project_request(project, "ls"))
        assert reply["error"]["error_code"] == "INTERNAL_ERROR"
        assert "secret-token-value" not in json.dumps(reply)
        assert "RuntimeError" in reply["error"]["message"]


async def test_idle_timeout_never_interrupts_inflight_requests(daemon_env):
    project, config = daemon_env
    config.write_text("idle_timeout_seconds = 1\n", encoding="utf-8")
    gate = asyncio.Event()
    FakeProject.behavior["ssh_exec"] = gate
    async with running_daemon() as (_, state, task):
        pending = asyncio.create_task(send(state, project_request(project, "exec", command="sleep")))
        await asyncio.sleep(1.6)
        assert not task.done()
        gate.set()
        assert (await pending)["ok"]
        await asyncio.wait_for(asyncio.shield(task), 4)
    assert ipc.read_state() is None
    assert FakeProject.instances[0].closed


async def test_changed_idle_timeout_applies_to_running_daemon(daemon_env):
    project, config = daemon_env
    async with running_daemon() as (_, state, task):
        config.write_text("idle_timeout_seconds = 1\n", encoding="utf-8")
        assert (await send(state, project_request(project, "ls")))["ok"]
        await asyncio.wait_for(asyncio.shield(task), 4)


async def test_ipc_client_roundtrip_and_stale_state(daemon_env):
    project, _ = daemon_env
    with pytest.raises(ipc.ClientError) as error:
        ipc.request("daemon.status", start=False)
    assert error.value.error_code == "DAEMON_NOT_RUNNING"
    # A leftover daemon.json without a lock holder is stale and never contacted.
    state_file = ipc.state_dir() / ipc.STATE_FILE
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"pid": 1, "port": 1, "token": "stale"}))
    assert not ipc.daemon_running()
    with pytest.raises(ipc.ClientError):
        ipc.request("daemon.status", start=False)

    # main() holds the single-instance lock for the daemon lifetime; emulate it in-process.
    lock = ipc.try_lock(ipc.state_dir() / ipc.LOCK_FILE)
    assert lock is not None
    try:
        async with running_daemon():
            assert ipc.daemon_running()
            result = await asyncio.to_thread(
                ipc.request, "write", {"rel_path": "a.txt", "content": "多字节\n"}, project_dir=project
            )
            assert result["content"] == "多字节\n" and result["create_only"] is False
            with pytest.raises(ipc.ClientError) as error:
                await asyncio.to_thread(ipc.request, "read", {}, project_dir=project)
            assert error.value.error_code == "INVALID_ARGUMENT"
            status = await asyncio.to_thread(ipc.request, "daemon.status", start=False)
            assert status["pid"] == os.getpid()
    finally:
        ipc.release_lock(lock)
    assert not ipc.daemon_running()


def test_main_drops_stale_state_before_serving(daemon_env, monkeypatch):
    state_file = ipc.state_dir() / ipc.STATE_FILE
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({"pid": 1, "port": 1, "token": "crashed"}))
    seen = []

    def fake_run(coroutine):
        coroutine.close()
        seen.append((state_file.exists(), ipc.daemon_running()))

    monkeypatch.setattr(daemon_module.asyncio, "run", fake_run)
    assert daemon_module.main() == 0
    assert seen == [(False, True)]
    assert not ipc.daemon_running()


def test_single_instance_lock(daemon_env, monkeypatch):
    lock_path = ipc.state_dir() / ipc.LOCK_FILE
    held = ipc.try_lock(lock_path)
    assert held is not None
    try:
        assert ipc.try_lock(lock_path) is None
        assert ipc.daemon_running()
        monkeypatch.setattr(daemon_module.asyncio, "run", lambda _: pytest.fail("must not serve"))
        assert daemon_module.main() == 0
    finally:
        ipc.release_lock(held)
    again = ipc.try_lock(lock_path)
    assert again is not None
    ipc.release_lock(again)


@pytest.mark.parametrize(
    "content",
    [
        "enable_sudo = 1\n",
        "enable-sudo = true\n",
        "sudo_projects = 'D:/x'\n",
        "sudo_projects = ['relative/dir']\n",
        "sudo_projects = [1]\n",
        "idle_timeout_seconds = 0\n",
        "idle_timeout_seconds = true\n",
        "idle_timeout_seconds = 1.5\n",
        "not toml = = 1\n",
    ],
)
def test_invalid_user_config_rejected(tmp_path, content):
    path = tmp_path / "config.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(GhosthandError) as error:
        load_user_config(path)
    assert error.value.error_code == "CONFIG_INVALID"


def test_user_config_defaults_and_canonical_allowlist(tmp_path):
    assert load_user_config(tmp_path / "missing.toml") == UserConfig()
    project = tmp_path / "Proj"
    project.mkdir()
    path = tmp_path / "config.toml"
    path.write_text(
        f"sudo_projects = [{json.dumps(str(project) + os.sep)}]\nidle_timeout_seconds = 5\n",
        encoding="utf-8",
    )
    config = load_user_config(path)
    assert config.idle_timeout_seconds == 5 and not config.enable_sudo
    assert config.sudo_allowed(project)
    assert config.sudo_allowed(project / "." / "sub" / "..")
    assert not config.sudo_allowed(tmp_path)
    if os.name == "nt":
        assert config.sudo_allowed(Path(str(project).lower()))
