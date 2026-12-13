# ghosthand-mcp

English | [简体中文](README.zh-CN.md)

Lightweight `stdio` MCP server for operating remote Linux hosts over **AsyncSSH** or local **WSL** distributions on Windows.

- Zero remote agent setup: accesses remote Linux via standard `sshd` (`exec` + SFTP), or connects natively to local Windows WSL distros via `wsl.exe` without `sshd`.
- Multiplexed and resilient: single AsyncSSH connection + persistent SFTP channel (or persistent `wsl_fs.py` stdio agent in WSL mode), bounded concurrent execution (`Semaphore`, default 4), and automatic single reconnect for read-only tools.
- Project templates included: ready-to-use SSH and WSL templates (`.ghosthand.env.example` + `AGENTS.md`) with a lightweight `ghosthand-init` CLI.
- Security baseline: strict SSH host key verification (`known_hosts`), disabled agent/X11 forwarding, server-side `realpath` root confinement, symlink-safe atomic writes, and optional Windows desktop approval for one-time `sudo`.

## Architecture

```text
Local AI Client (Codex / Claude / Cursor / Antigravity)
   │  stdio (JSON-RPC)
   ▼
server.py → ghosthand.mcp_server (FastMCP) → ghosthand.project (SSHProject)
   │
   ├─[SSH mode] Single AsyncSSH Connection (keepalive=30s)
   │   ├──► Persistent SFTP Channel      ──► ssh_ls / ssh_read_file / ssh_write_file / ssh_patch_file
   │   └──► Semaphore(4) Exec / Job Pool ──► ssh_exec / ssh_search / ssh_job_* / ssh_sudo_exec
   │   ▼
   │   Remote Linux sshd (as SSH_USER)
   │
   └─[WSL mode (Windows)] wsl.exe --cd / --exec (WSL_UTF8=1, WSLENV cleared)
       ├──► Persistent wsl_fs.py (stdio) ──► ssh_ls / ssh_read_file / ssh_write_file / ssh_patch_file
       └──► Semaphore(4) Exec / Job Pool ──► ssh_exec / ssh_search (clean Linux PATH) / ssh_job_* / ssh_sudo_exec
       ▼
       Local WSL Distribution (as WSL_USER or distro default user)
```

## Requirements & Installation

- MCP server host: Python 3.10+ (`tkinter` on interactive Windows desktop only if enabling `ssh_sudo_exec`).
- Target Linux (SSH or WSL): POSIX shell, util-linux `setsid --wait`, `ps`, `awk`, fractional `sleep`, and Linux `rg` (with `xargs -0 -r`) or `git` for search. Background jobs (`ssh_job_*`) and WSL mode require Python 3.9+ on the target Linux side (no `sshd` needed for WSL).

Install in a virtual environment (Windows PowerShell):

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
# Include test dependencies:
# .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

## Quick Start

### 1. Register the MCP Server Once

Configure `ghosthand-mcp` globally in your MCP client. When the client launches the server with the project folder as `cwd`, configuration is loaded lazily from that project's `.ghosthand.env` (or `.env`) on the first tool call—normal local projects initialize cleanly without SSH settings.

Standard `mcpServers` JSON:

```json
{
  "mcpServers": {
    "ghosthand-mcp": {
      "command": "D:/ghosthand-mcp/.venv/Scripts/python.exe",
      "args": ["D:/ghosthand-mcp/server.py"]
    }
  }
}
```

Codex CLI (`~/.codex/config.toml`):

```toml
[mcp_servers.ghosthand_mcp]
command = "D:/ghosthand-mcp/.venv/Scripts/python.exe"
args = ["D:/ghosthand-mcp/server.py"]
```

Static client-level `env` can also be added directly if you only target a single host.

### 2. Initialize a Project Folder from Templates

Built-in templates live under `ghosthand/templates/ssh/` and `ghosthand/templates/wsl/` (`.ghosthand.env.example` + `AGENTS.md`). Use `python -m ghosthand.init` or `ghosthand-init`:

```powershell
# SSH direct connection (omit flags to keep template placeholders)
ghosthand-init ssh D:\work\my-app --host dev.example.com --user developer --root /srv/my-app

# SSH alias / ProxyJump mode (comments out SSH_HOST and default SSH_USER)
ghosthand-init ssh D:\work\my-app --alias app --root /srv/my-app

# Windows local WSL mode (defaults to WSL_DISTRO=*)
ghosthand-init wsl D:\work\my-wsl-app
ghosthand-init wsl D:\work\my-wsl-app --distro Ubuntu-22.04 --user developer --root /home/developer/my-wsl-app
```

Existing `.ghosthand.env` or `AGENTS.md` files are never overwritten unless `--force` is passed (symlinks are always refused). A minimal `.gitignore` is created only if absent (`--no-gitignore` skips it); existing `.gitignore` files are never modified and only checked for a `.ghosthand.env` rule.

### 3. Configure `.ghosthand.env`

Precedence: non-empty process env > `.ghosthand.env` > `.env` (an empty assignment in `.ghosthand.env` clears the key from `.env`; values are literal with no interpolation). Always keep `.ghosthand.env` out of Git.

SSH direct example:

```dotenv
SSH_HOST=dev.example.com
SSH_USER=developer
REMOTE_PROJECT_ROOT=/srv/project
SSH_KNOWN_HOSTS=C:/Users/Developer/.ssh/known_hosts
```

SSH alias / ProxyJump: replace `SSH_HOST` with `SSH_HOST_ALIAS=app` to read trusted `~/.ssh/config` (`Host`, `HostName`, `Port`, `User`, `IdentityFile`, `Include`, and comma-separated `ProxyJump` on the target; `Match`, `ProxyCommand`, and nested jump chains are rejected). Verify host keys for every hop and target into `SSH_KNOWN_HOSTS` (non-22 ports use `[host]:port`):

```powershell
$hostKey = ssh-keyscan -H -p 22 -t ed25519 dev.example.com
$hostKey | ssh-keygen -lf -   # verify fingerprint before appending
$hostKey | Out-File -FilePath "$HOME/.ssh/known_hosts" -Append -Encoding ascii
```

Windows local WSL example:

```dotenv
WSL_DISTRO=*                  # '*' uses default distro, or specify e.g. Ubuntu-22.04
REMOTE_PROJECT_ROOT=/home/developer/project
# WSL_USER=developer          # optional; omit to follow distro default user (including root)
```

WSL boundaries to keep in mind:
- Default `root` user: if the distro defaults to `root`, regular tools already run as `root`.
- Windows interop & `/mnt/*`: `ssh_search`, timeout cleanup, and jobs strip `9p`/`drvfs` mounts from `PATH`; `ssh_exec` keeps the distro default `PATH`.
- DrvFs atomic writes: on `/mnt/*` filesystems lacking both hard links and `renameat2(RENAME_NOREPLACE)`, new/`create_only` writes fail strictly with `ATOMIC_UNSUPPORTED` rather than clobbering.
- WSL2 idle shutdown: `ssh_job_start` jobs terminate (reporting `lost`) if WSL2 shuts down due to idle timeout or `wsl --shutdown`. Closing MCP never invokes `wsl --shutdown`/`--terminate`.

## Configuration Reference

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `SSH_HOST` | One of 3 | - | SSH host or IP (mutually exclusive with `SSH_HOST_ALIAS`, `WSL_DISTRO`) |
| `SSH_HOST_ALIAS` | One of 3 | - | Host alias from `~/.ssh/config` (mutually exclusive with `SSH_HOST`, `WSL_DISTRO`) |
| `WSL_DISTRO` | One of 3 | - | Local Windows WSL distro name or `*` for default (mutually exclusive with `SSH_HOST`, `SSH_HOST_ALIAS`, `SSH_USER`) |
| `WSL_USER` | No | Distro default | Linux user for WSL mode (valid only with `WSL_DISTRO`) |
| `SSH_USER` | Direct SSH | Alias `User` / local user | SSH username (disallowed in WSL mode; use `WSL_USER`) |
| `REMOTE_PROJECT_ROOT` | Yes | - | Absolute Linux POSIX root path (e.g. `/srv/project`; never `D:\...` or `\\wsl.localhost\...`) |
| `SSH_PORT` | No | `22` | SSH port 1–65535 (ignored in WSL mode) |
| `SSH_KNOWN_HOSTS` | No | `~/.ssh/known_hosts` | Strict OpenSSH known_hosts file (ignored in WSL mode) |
| `SSH_KEY_PATH` | No | - | Private key path; omitted uses AsyncSSH default keys & agent (ignored in WSL mode) |
| `SSH_KEY_PASSPHRASE` | No | - | Private key passphrase (ignored and not loaded in WSL mode) |
| `SSH_PASSWORD` | No | - | SSH login password only; never sent to `sudo` (ignored and not loaded in WSL mode) |
| `SSH_KEEPALIVE_INTERVAL` | No | `30` | SSH keepalive seconds (ignored in WSL mode) |
| `SSH_MAX_CONCURRENT_EXEC` | No | `4` | Max concurrent foreground commands |
| `SSH_COMMAND_BLACKLIST` | No | `[]` | JSON array of Python regexes blocking matching `ssh_exec`/`ssh_job_start` commands (`COMMAND_BLOCKED`; guardrail, not a sandbox) |
| `SSH_MAX_OUTPUT_CHARS` | No | `20000` | Per-stream preview limit for `ssh_exec` and content cap for `ssh_read_file` |
| `SSH_TARGET_NAME` | No | Auto | Display label in tool responses (never overrides the `ssh_sudo_exec` approval window) |
| `SSH_MCP_COMPAT_FULL_CONTENT` | No | `true` | Echo full JSON in text `content` alongside `structuredContent` for clients that ignore `structuredContent`; set `0`/`false` for a compact single-line summary |
| `SSH_MCP_LOG_LEVEL` | No | `INFO` | Log level to `stderr` (`DEBUG` logs full commands and search patterns) |
| `SSH_MCP_ENABLE_SUDO` | No | Off | Set `1` in trusted MCP client process env only (dotenv cannot enable it) |

## MCP Tools

All tool names stay `ssh_*` in both SSH and WSL modes. Responses return full data in `structuredContent` and echo full JSON in `content` by default (set `SSH_MCP_COMPAT_FULL_CONTENT=0` for a compact summary), echoing `request_id` and `target`.

| Tool | Signature | Purpose |
| --- | --- | --- |
| `ssh_exec` | `(command, cwd=".", timeout=30)` | Run non-interactive command in an isolated `setsid` process group with `TERM`/`KILL` cleanup |
| `ssh_output` | `(output_id, stream="stdout", offset=0, length=8000)` | Page through cached truncated `ssh_exec` output (up to 200k chars/stream, last 8 runs) |
| `ssh_search` | `(pattern, sub_path=".", max_results=50, include_hidden=False)` | Literal search via `rg` (fallback `git grep`), honoring ignore rules |
| `ssh_ls` | `(rel_path=".", max_entries=100)` | List immediate directory entries (1–500) with types, sizes, and `skipped_entries` count |
| `ssh_read_file` | `(rel_path, start_line=1, end_line=200)` | Stream-read line range with full-file `sha256` and `total_lines` |
| `ssh_write_file` | `(rel_path, content, expected_sha256=None, create_only=False)` | Atomic UTF-8 write via `0o600` sibling temp file with optional SHA-256 or `create_only` guard |
| `ssh_patch_file` | `(rel_path, edits, expected_sha256)` | Atomically apply ordered unique text replacements and return unified diff preview |
| `ssh_job_start` | `(command, cwd=".")` | Start a persistent background job (`~/.ghosthand-jobs/`, `0700`/`0600`, 256 KiB merged log cap) |
| `ssh_job_status` | `(job_id, offset=0, length=8000)` | Poll job state (`running`/`exited`/`killed`/`lost`), exit code, and paginated redacted log |
| `ssh_job_kill` | `(job_id)` | Request verified `TERM` -> `KILL` termination of the job process group |
| `ssh_sudo_exec` | `(argv, cwd=".", timeout=30)` | Optional (`SSH_MCP_ENABLE_SUDO=1`): run one root command after Windows desktop approval |

Key contracts:
- Redaction & terminal cleanup: `ssh_exec`, `ssh_sudo_exec`, and `ssh_job_status` strip ANSI CSI/OSC control sequences, collapse CR progress redraws (foreground tools), and redact standard PEM private key blocks plus common credential assignments (`PASSWORD`, `SECRET`, `*_API_KEY`, `GITHUB_TOKEN`, `Bearer `).
- Error structure: errors return `error_code`, `message`, and `details` covering config/connection (`CONFIG_MISSING`, `CONFIG_INVALID`, `CONNECTION_FAILED`, `AUTH_FAILED`, `HOST_KEY_FAILED`), paths/files (`INVALID_ARGUMENT`, `PATH_OUTSIDE_ROOT`, `PATH_NOT_FOUND`, `PERMISSION_DENIED`, `SHA256_CONFLICT`, `TARGET_EXISTS`, `PATCH_MATCH_FAILED`, `ATOMIC_UNSUPPORTED`, `IO_ERROR`), execution/jobs (`TIMEOUT`, `EXEC_START_FAILED`, `COMMAND_BLOCKED`, `SEARCH_BACKEND_MISSING`, `OUTPUT_NOT_FOUND`, `JOB_NOT_FOUND`, `JOB_UNAVAILABLE`), and sudo (`SUDO_DISABLED`, `SUDO_BUSY`, `SUDO_NOT_STARTED`, `APPROVAL_CANCELLED`, `APPROVAL_TIMEOUT`, `APPROVAL_UNAVAILABLE`).

## Privilege Escalation (`sudo`)

- Unattended recurring tasks: configure narrow `NOPASSWD` sudoers rules for dedicated wrapper scripts on the host and invoke `sudo -n` via `ssh_exec`.
- One-time root commands (`ssh_sudo_exec`): set `SSH_MCP_ENABLE_SUDO=1` in the MCP client process environment on an interactive Windows desktop with `tkinter`. The Agent submits an absolute-path `argv` array; a local Tk window (automatically following Windows dark/light theme) displays the real target (`user@host:port` or `wsl:<user>@<distro>`), `cwd`, `argv`, and timeout for manual review.
  - Non-root users: uses `/usr/bin/sudo -k -S` with a per-call random prompt token and `/bin/dash` release gate (verified on Ubuntu 22.04 with `!use_pty`, single-password `pam_unix`, and no sudo lecture; MFA/PTY prompts are unsupported).
  - WSL default `root` (`uid=0`): still requires manual click approval in the Windows window (password input hidden, initial focus on Cancel, Enter-key approval disabled), then runs directly through the `/bin/sh` release gate.
  - On `process_state=unknown`, timeout, or cancellation, inspect remote state read-only before retrying.

| Dark Theme | Light Theme |
| --- | --- |
| ![Ghosthand Windows sudo approval dialog (dark theme)](docs/images/sudo-approval-dark.png) | ![Ghosthand Windows sudo approval dialog (light theme)](docs/images/sudo-approval-light.png) |

## Verification & Tests

```powershell
.\.venv\Scripts\python.exe -m compileall -q server.py ghosthand tests
.\.venv\Scripts\python.exe -m pytest -q
```

Optional integration tests on a Windows host with WSL2 (e.g. `Ubuntu-22.04`):

```powershell
# End-to-end native WSL MCP tests (no sshd required)
$env:GHOSTHAND_TEST_WSL='Ubuntu-22.04'
.\.venv\Scripts\python.exe -m pytest -q tests/test_wsl_linux.py

# Isolated Linux SSH + sudo/PAM tests (requires sudo, sshd, openssl, nc, unshare)
$env:GHOSTHAND_SUDO_TEST_WSL='Ubuntu-22.04'
.\.venv\Scripts\python.exe -m pytest -q tests/test_sudo_linux.py
```

## License

[MIT License](LICENSE)
