# pyright: standard
"""Opt-in end-to-end real WSL integration test (no sshd required)."""

import asyncio
import os
import shlex
import subprocess
import sys
from pathlib import PurePosixPath
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ghosthand.errors import GhosthandError
from ghosthand.project import SSHProject
from ghosthand.settings import OUTPUT_LIMIT, Settings


def _wsl_distro() -> str:
    if os.name != "nt":
        pytest.skip("Real WSL integration test requires Windows")
    distro = os.environ.get("GHOSTHAND_TEST_WSL", "").strip()
    if not distro:
        pytest.skip("Set GHOSTHAND_TEST_WSL (e.g. Ubuntu-22.04) to run real WSL tests")
    return distro


def _wsl_run(distro: str, command: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k.upper() != "WSLENV"}
    env["WSL_UTF8"] = "1"
    return subprocess.run(
        [
            "wsl.exe",
            "--distribution",
            distro,
            "--cd",
            "/",
            "--exec",
            "/bin/sh",
            "-c",
            command,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
        check=False,
    )


async def test_real_wsl_mcp_stdio_end_to_end(tmp_path, server_script):
    distro = _wsl_distro()
    root = f"/tmp/ghosthand-wsl-{uuid4().hex}"
    py_setup = f'import os; open(os.path.join({root!r}.encode(), b"bad-\\xff.txt"), "wb").write(b"x")'
    setup = _wsl_run(
        distro,
        f"mkdir -p {shlex.quote(root)}/sub && "
        f"python3 -c {shlex.quote(py_setup)} && "
        f"ln -s /etc/hosts {shlex.quote(root)}/escape_link && "
        f"printf 'alpha needle line\\nbeta\\n' > {shlex.quote(root)}/sub/sample.txt",
    )
    assert setup.returncode == 0, setup.stdout + setup.stderr

    env_dir = tmp_path / "explicit_env"
    env_dir.mkdir()
    (env_dir / ".ghosthand.env").write_text(
        f"WSL_DISTRO={distro}\nREMOTE_PROJECT_ROOT={root}\n",
        encoding="utf-8",
    )
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("SSH_")
        and k not in ("REMOTE_PROJECT_ROOT", "WSL_DISTRO", "WSL_USER")
    }

    try:
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(server_script)],
            cwd=env_dir,
            env=clean_env,
        )
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()

            # 1. ssh_ls: normal entries + non-UTF-8 skipped + symlink escape rejected.
            ls_res = await session.call_tool("ssh_ls", {"rel_path": "."})
            assert not ls_res.isError, ls_res.structuredContent
            ls_data = ls_res.structuredContent
            assert ls_data is not None
            assert ls_data["target"].startswith("wsl:")
            assert ls_data["target"].endswith(f"@{distro}")
            assert ls_data["skipped_entries"] >= 1
            entry_map = {e["path"]: e["type"] for e in ls_data["entries"]}
            assert entry_map["sub"] == "directory"
            assert entry_map["escape_link"] == "symlink"

            escape = await session.call_tool(
                "ssh_read_file", {"rel_path": "escape_link"}
            )
            assert escape.isError
            assert escape.structuredContent is not None
            assert escape.structuredContent["error_code"] == "PATH_OUTSIDE_ROOT"

            # 2. ssh_read_file
            read_res = await session.call_tool(
                "ssh_read_file",
                {"rel_path": "sub/sample.txt", "start_line": 1, "end_line": 1},
            )
            assert not read_res.isError
            read_data = read_res.structuredContent
            assert read_data is not None
            assert read_data["content"] == "alpha needle line\n"
            assert read_data["total_lines"] == 2
            orig_sha = read_data["sha256"]

            # 3. ssh_patch_file + SHA256_CONFLICT
            patch_res = await session.call_tool(
                "ssh_patch_file",
                {
                    "rel_path": "sub/sample.txt",
                    "edits": [{"old_text": "beta", "new_text": "gamma"}],
                    "expected_sha256": orig_sha,
                },
            )
            assert not patch_res.isError
            patch_data = patch_res.structuredContent
            assert patch_data is not None
            assert "-beta" in patch_data["diff"] and "+gamma" in patch_data["diff"]

            conflict = await session.call_tool(
                "ssh_write_file",
                {
                    "rel_path": "sub/sample.txt",
                    "content": "stale",
                    "expected_sha256": orig_sha,
                },
            )
            assert conflict.isError
            assert conflict.structuredContent is not None
            assert conflict.structuredContent["error_code"] == "SHA256_CONFLICT"
            assert (
                conflict.structuredContent["details"]["current_sha256"]
                == patch_data["sha256"]
            )

            # 4. ssh_search (Linux PATH only, no Windows interop)
            search_res = await session.call_tool("ssh_search", {"pattern": "needle"})
            assert not search_res.isError, search_res.structuredContent
            search_data = search_res.structuredContent
            assert search_data is not None
            assert search_data["matches"] == [
                {"path": "sub/sample.txt", "line": 1, "text": "alpha needle line"}
            ]

            # 5. ssh_exec + ssh_output (paging + redaction + timeout killing process group)
            long_exec = await session.call_tool(
                "ssh_exec",
                {
                    "command": f'python3 -c \'print("OPENAI_API_KEY=sk-secret\\n" + "a" * {OUTPUT_LIMIT + 50} + "TAIL")\'',
                },
            )
            assert not long_exec.isError
            long_data = long_exec.structuredContent
            assert long_data is not None
            assert "sk-secret" not in long_data["stdout"]
            assert "OPENAI_API_KEY=[REDACTED]" in long_data["stdout"]
            assert "output_id" in long_data

            page = await session.call_tool(
                "ssh_output",
                {
                    "output_id": long_data["output_id"],
                    "offset": OUTPUT_LIMIT,
                },
            )
            assert not page.isError
            assert page.structuredContent is not None
            assert page.structuredContent["content"].endswith("TAIL\n")

            timeout_cmd = (
                "(trap '' TERM; while [ ! -e stop ]; do echo c >> child.log; sleep 0.05; done) & "
                "while [ ! -e stop ]; do echo p >> parent.log; sleep 0.05; done"
            )
            timed = await session.call_tool(
                "ssh_exec", {"command": timeout_cmd, "timeout": 2}
            )
            assert not timed.isError
            timed_data = timed.structuredContent
            assert timed_data is not None
            assert timed_data["timed_out"] is True
            assert timed_data["process_state"] == "terminated"
            snap1 = _wsl_run(distro, f"wc -c {root}/parent.log {root}/child.log").stdout
            await asyncio.sleep(0.3)
            snap2 = _wsl_run(distro, f"wc -c {root}/parent.log {root}/child.log").stdout
            assert snap1 == snap2 and snap1.strip()

            # 6. ssh_job_start / status / kill
            job_start = await session.call_tool(
                "ssh_job_start",
                {"command": "echo job-line-1; sleep 30"},
            )
            assert not job_start.isError, job_start.structuredContent
            job_data = job_start.structuredContent
            assert job_data is not None
            job_id = job_data["job_id"]
            assert job_data["state"] == "running"

            content = ""
            for _ in range(20):
                st = await session.call_tool("ssh_job_status", {"job_id": job_id})
                assert not st.isError
                assert st.structuredContent is not None
                content = st.structuredContent["content"]
                if "job-line-1" in content:
                    break
                await asyncio.sleep(0.1)
            assert "job-line-1" in content

            killed = await session.call_tool("ssh_job_kill", {"job_id": job_id})
            assert not killed.isError
            assert killed.structuredContent is not None
            assert killed.structuredContent["state"] == "killed"

        # 7. Concurrent create_only race + kill -9 agent self-healing + WSL_DISTRO=* target
        cfg = Settings("", "", PurePosixPath(root), "", wsl_distro=distro)
        p1, p2 = SSHProject(cfg), SSHProject(cfg)
        try:
            writes = await asyncio.gather(
                p1.ssh_write_file("race.txt", "one", create_only=True),
                p2.ssh_write_file("race.txt", "two", create_only=True),
                return_exceptions=True,
            )
            assert sum(isinstance(item, dict) for item in writes) == 1
            assert (
                sum(
                    isinstance(item, GhosthandError)
                    and item.error_code == "TARGET_EXISTS"
                    for item in writes
                )
                == 1
            )
            leftovers = _wsl_run(
                distro, f"ls -a {root} | grep -c '^\\.ssh-mcp-' || true"
            )
            assert leftovers.stdout.strip() == "0"

            # Verify search clean_path excludes /mnt/c Windows interop.
            assert p1._connection is not None
            clean_path = getattr(p1._connection, "clean_path", "")
            assert clean_path and "/mnt/c" not in clean_path

            # Kill persistent wsl_fs.py inside WSL with SIGKILL and verify read-only reconnect.
            old_conn = p1._connection
            kill_agent = _wsl_run(distro, "pkill -9 -f '[w]sl_fs\\.py' || true")
            assert kill_agent.returncode == 0
            await asyncio.sleep(0.2)
            healed = await p1.ssh_read_file("race.txt")
            assert healed["content"] in ("one", "two")
            assert p1._connection is not old_conn
        finally:
            await p1._close()
            await p2._close()

        # 8. WSL_DISTRO=* resolves actual default distro & user in target.
        default_dir = tmp_path / "default_env"
        default_dir.mkdir()
        (default_dir / ".ghosthand.env").write_text(
            f"WSL_DISTRO=*\nREMOTE_PROJECT_ROOT={root}\n",
            encoding="utf-8",
        )
        default_params = StdioServerParameters(
            command=sys.executable,
            args=[str(server_script)],
            cwd=default_dir,
            env=clean_env,
        )
        async with (
            stdio_client(default_params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            res = await session.call_tool("ssh_ls", {"rel_path": "."})
            assert not res.isError, res.structuredContent
            assert res.structuredContent is not None
            resolved_target = res.structuredContent["target"]
            assert resolved_target.startswith("wsl:")
            assert "@" in resolved_target
            assert "*" not in resolved_target

        # 9. Non-existent WSL distro reports CONFIG_INVALID via real wsl.exe.
        missing = SSHProject(
            Settings(
                "",
                "",
                PurePosixPath(root),
                "",
                wsl_distro=f"NonExistent-{uuid4().hex[:8]}",
            )
        )
        try:
            with pytest.raises(GhosthandError) as err:
                await missing.ssh_ls()
            assert err.value.error_code == "CONFIG_INVALID"
        finally:
            await missing._close()
    finally:
        _wsl_run(distro, f"rm -rf {root}")
