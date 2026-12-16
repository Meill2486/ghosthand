# ghosthand

English | [简体中文](README.zh-CN.md)

Lightweight toolkit for operating remote Linux hosts over **AsyncSSH** or local **WSL** distributions on Windows: a thin `ghosthand` CLI backed by a local session daemon (with an Agent Skill), plus a compatible `stdio` MCP server.

- CLI + daemon + Skill (primary): any agent shell can run `ghosthand ls/read/patch/exec/...`; a background daemon keeps one connection per project, and the `ghosthand` Skill tells agents when and how to use it. No per-host MCP configuration needed.
- Zero remote agent setup: accesses remote Linux via standard `sshd` (`exec` + SFTP), or connects natively to local Windows WSL distros via `wsl.exe` without `sshd`.
- Multiplexed and resilient: single AsyncSSH connection + persistent SFTP channel (or persistent `wsl_fs.py` stdio agent in WSL mode), bounded concurrent execution (`Semaphore`, default 4), and automatic single reconnect for read-only tools.
- Project templates included: ready-to-use SSH and WSL templates (`.ghosthand.env.example` + `AGENTS.md`) via `ghosthand init` (alias `ghosthand-init`).
- Security baseline: strict SSH host key verification (`known_hosts`), disabled agent/X11 forwarding, server-side `realpath` root confinement, symlink-safe atomic writes, and optional Windows desktop approval for one-time `sudo`.

## Architecture

```text
Agent shell / terminal                         Local AI Client (MCP, compatible mode)
   │  ghosthand <command> (stdlib-only CLI)       │  stdio (JSON-RPC)
   ▼                                              ▼
ghosthand.daemon (127.0.0.1 + token, NDJSON)   server.py → ghosthand.mcp_server (FastMCP)
   │  one session per project root                │
   └──────────────► ghosthand.project (SSHProject) ◄┘
                      │
   ┌──────────────────┘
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

- Local host: Python 3.10+ (`tkinter` on an interactive Windows desktop only if enabling `sudo`).
- Target Linux (SSH or WSL): POSIX shell, util-linux `setsid --wait`, `ps`, `awk`, fractional `sleep`, and Linux `rg` or `git` for search. Background jobs (`ssh_job_*`) and WSL mode require Python 3.9+ on the target Linux side (no `sshd` needed for WSL).

Install in a virtual environment and register the global command (Windows PowerShell, pure Python, no `uv`/`pipx` required):

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\ghosthand.exe install --with-skill   # CLI on PATH + global Skill
# Include test dependencies:
# .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

`ghosthand install` copies only the `.venv\Scripts\ghosthand.exe` launcher (which embeds the venv interpreter path) to `%USERPROFILE%\.local\bin\ghosthand.exe`, appends that directory to the user `PATH` (`HKCU\Environment`) if missing, and creates a commented default user `config.toml` (with `enable_sudo = false`) if absent without overwriting an existing one; open a new terminal afterwards. It never adds `.venv\Scripts` to `PATH`. On Linux/macOS it symlinks `~/.local/bin/ghosthand`. Re-run it after moving the repository or rebuilding `.venv`; source edits take effect immediately. `ghosthand uninstall` stops the daemon and removes the launcher (PATH, `config.toml`, and Skills are left untouched). `uv tool install -e .` / `pipx install -e .` work too.

## Quick Start

### 1. Install the Agent Skill

```powershell
ghosthand skill install                 # global: ~/.agents/skills/ghosthand/SKILL.md (default, same as -g)
ghosthand skill install --project .     # project: ./.agents/skills/ghosthand/SKILL.md
ghosthand skill install --dir .claude/skills   # custom: <dir>/ghosthand/SKILL.md
ghosthand skill status                  # not_installed / up_to_date / outdated / modified
```

Skills are copied (no symlinks) with a trailing self-verification comment (`<!-- ghosthand-managed: sha256=... -->`, leaving YAML frontmatter untouched): unchanged installs are idempotent, unmodified `outdated` copies auto-update without `--force` (including during `ghosthand update`), locally `modified` copies are only overwritten with `--force`, and symlinked or conflicting targets are refused. `ghosthand skill uninstall` removes `ghosthand/SKILL.md` and the folder when empty.

### 2. Initialize a Project Folder from Templates

Built-in templates live under `ghosthand/templates/ssh/` and `ghosthand/templates/wsl/` (`.ghosthand.env.example` + `AGENTS.md`). Use `ghosthand init` (or the `ghosthand-init` alias / `python -m ghosthand.init`):

```powershell
# SSH direct connection (omit flags to keep template placeholders)
ghosthand init ssh D:\work\my-app --host dev.example.com --user developer --root /srv/my-app

# SSH alias / ProxyJump mode (comments out SSH_HOST and default SSH_USER)
ghosthand init ssh D:\work\my-app --alias app --root /srv/my-app

# Windows local WSL mode (defaults to WSL_DISTRO=*); --with-skill also writes the project Skill
ghosthand init wsl D:\work\my-wsl-app
ghosthand init wsl D:\work\my-wsl-app --distro Ubuntu-22.04 --user developer --root /home/developer/my-wsl-app --with-skill
```

Existing `.ghosthand.env` or `AGENTS.md` files are never overwritten unless `--force` is passed (symlinks are always refused); pass `--skip-existing` to keep already-written files (such as a hand-crafted `.ghosthand.env`) and create only the missing ones. A minimal `.gitignore` is created only if absent (`--no-gitignore` skips it); existing `.gitignore` files are never modified and only checked for a `.ghosthand.env` rule.

### 3. Configure `.ghosthand.env`

The CLI and MCP server find the project by searching upward from the current directory for `.ghosthand.env` (falling back to the current directory). MCP precedence: non-empty process env > `.ghosthand.env` > `.env` (an empty assignment in `.ghosthand.env` clears the key from `.env`; values are literal with no interpolation). The CLI daemon ignores process environment variables and reads each project's dotenv files only. Always keep `.ghosthand.env` out of Git.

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

## CLI Usage

Run from the project folder (or pass `-C <dir>`); `-C` and `--json` work before or after the subcommand. Remote paths are POSIX paths relative to `REMOTE_PROJECT_ROOT`. Run `ghosthand <command> --help` for all options.

```powershell
ghosthand ls src
ghosthand search "TODO|FIXME" src -E -i -g "*.py" -g "!tests/**" --max-results 20
ghosthand read src/app.py -n --start-line 1                   # defaults to 200-line window; shows sha256, total_lines, eol
ghosthand patch src/app.py --sha256 <sha> --old "DEBUG = True" --new "DEBUG = False"
ghosthand patch src/app.py --sha256 <sha> --old "obsolete" --delete
ghosthand patch src/app.py --sha256 <sha> --edits-file .\edits.json   # [{"old_text": ..., "new_text": ...}]
ghosthand write notes.md --create-only --from-file .\notes.md
ghosthand pull dist/app.tar.gz .\downloads\                   # binary/large file download; --force to overwrite
ghosthand push .\assets\logo.png public/logo.png --create-only
ghosthand exec --from-file .\scripts\build.sh --timeout 300   # or --script-file; strips UTF-8 BOM & normalizes CRLF->LF
ghosthand exec --cwd src -- ls -la                            # options go before the command
ghosthand exec --max-output-chars 8000 -- pytest -q           # per-call preview cap (>= 100, <= SSH_MAX_OUTPUT_CHARS)
ghosthand exec --argv -- python3 -c "import sys; print(sys.argv[1:])" "a b" "c;d"
ghosthand output <output_id> --stream stderr --omitted-only --length 16000
ghosthand job start -- make test; ghosthand job list; ghosthand job status <job_id> --tail-lines 50; ghosthand job kill <job_id>; ghosthand job prune
ghosthand sudo --timeout 60 -- /usr/bin/systemctl restart nginx
ghosthand daemon status | reload | stop
ghosthand --version | version [--json]
ghosthand update [--check] [--with-skill | --no-skill] [--force] [--json]
```

- Output & exit codes: compact text by default (key fields such as `sha256`, `total_lines`, `output_id`, `job_id`, `exit_code`, truncation/resume notices); `--json` prints unescaped UTF-8 structured JSON (safely escaping only characters unrepresentable on legacy console code pages). Truncated `exec` output and `output` / `job status` pages align to line boundaries (falling back to character offsets only when a single line exceeds the budget). Truncated `exec` responses include `stdout_omitted_offset..stdout_omitted_end` (and `stderr_*`) and print a `ghosthand output <output_id> [--stream stderr] --omitted-only` hint; `--omitted-only` pages strictly through the omitted middle range without repeating the displayed head/tail, and `--length` defaults to `8000` (accepting up to `SSH_MAX_OUTPUT_CHARS`, default `20000`). Pass `exec --max-output-chars N` (`>= 100`, capped at `SSH_MAX_OUTPUT_CHARS`) per command to avoid double truncation in agent hosts with smaller output limits while still caching up to 200k chars for `output --omitted-only`. Errors go to stderr as `ERROR [<error_code>]: <message>` with safe contextual details (or a JSON error object with `--json`) and a non-zero exit code; `exec`/`sudo` propagate the remote exit code—scripts needing unambiguous separation between remote exit code and ghosthand errors should use `--json` (or MCP `server.py`).
- File reads, search, transfer & patches: `read` defaults to a 200-line window (`--end-line` optional), reports `eol=crlf`/`mixed` when non-LF, and strictly requires UTF-8 text up to 32 MiB (`FILE_TOO_LARGE`, `BINARY_FILE`, `NON_UTF8_FILE`, `IS_A_DIRECTORY`). `search` defaults to literal case-sensitive matching and supports `-E`/`--regex` (works with both `rg` and `git grep -E` fallback), `-i`/`--ignore-case`, and repeatable `-g`/`--glob` filters (`!` to exclude, e.g. `-g "*.py" -g "!tests/**"`, rejecting `..` path segments while honoring ignore rules on both `rg` and `git grep`); `sub_path` scopes traversal directly to that subdirectory or single file (single files check only their parent directory at `--max-depth 1` without scanning the rest of `REMOTE_PROJECT_ROOT`), auto-includes hidden targets when `sub_path` is hidden (e.g. `.github/`), excludes `.git/` metadata under `--include-hidden` unless `sub_path` explicitly targets `.git`, and truncates ultra-long lines. `ls` and `search` return project-relative paths usable directly with `read`/`patch`/`write`/`pull` (or absolute paths under `SSH_READONLY_ROOTS`). `pull` and `push` stream arbitrary binary/large files across both SSH (SFTP) and WSL (`wsl_fs.py`) backends with SHA-256 verification, atomic writes, and project-root paths in success output and error details (pre-flight errors format `details["path"]` under normalized `REMOTE_PROJECT_ROOT` before connecting, updating to the resolved remote `realpath` once connected; `pull` saves using the remote basename when `local_path` is omitted or a directory and refuses to overwrite existing local files without `--force`; `push` stays under `REMOTE_PROJECT_ROOT` with `--sha256` / `--create-only` guards; CLI/daemon-only). `patch` rejects binary/oversized files, reports exact match counts (and EOL mismatches) on `PATCH_MATCH_FAILED`, and `--old`/`--new`/`--content` accept leading `-` values directly.
- PowerShell: use `--argv -- ...` to POSIX-quote individual arguments for `exec` / `job start`, or pass multi-line, quoted, or non-ASCII content with `--from-file`, `--edits-file`, or `--stdin`. For multiline or non-ASCII shell scripts on Windows PowerShell 5.1, prefer `ghosthand exec --from-file <local_path>` / `ghosthand job start --from-file <local_path>` (alias `--script-file`), which reads UTF-8, strips a leading UTF-8 BOM, and normalizes CRLF to LF instead of piping via `--stdin`. Windows PowerShell 5.1 pipes text as ASCII by default and appends a newline; set `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)` when using `--stdin` with non-ASCII text.

### Local Daemon & `config.toml`

The first CLI call starts `python -m ghosthand.daemon` in the background (no console window; Windows keeps the interactive desktop for the sudo dialog). It listens on `127.0.0.1` with a random port and per-run token stored in `%LOCALAPPDATA%\ghosthand\daemon.json` (POSIX: `$XDG_RUNTIME_DIR/ghosthand/` or `~/.cache/ghosthand/`; override with `GHOSTHAND_STATE_DIR`), guarded by a single-instance lock. Sessions are pooled per project root and rebuilt automatically when `.ghosthand.env`/`.env`, `config.toml`, or `~/.ssh/config` change. `ghosthand daemon status` shows uptime, idle time, version, per-session connection state, any `config.toml` parse/validation error, and warns if the running daemon's version/commit differs from the installed code; `daemon reload` validates `config.toml` before closing sessions. The daemon exits after 20 idle minutes (never during a request). Run `ghosthand daemon stop` after manually upgrading ghosthand so the next call starts the new code.

User-level policy lives in `%APPDATA%\ghosthand\config.toml` (POSIX: `$XDG_CONFIG_HOME/ghosthand/config.toml` or `~/.config/ghosthand/config.toml`):

```toml
enable_sudo = false                      # allow `ghosthand sudo` for every project
sudo_projects = ["D:/work/my-app"]       # or only for these project roots (canonical path match)
idle_timeout_seconds = 1200
```

Sudo is enabled for a project only if `enable_sudo = true` or its root matches `sudo_projects`. CLI flags, caller environment variables (including `SSH_MCP_ENABLE_SUDO`), and project `.ghosthand.env` can never enable it, and every call still requires approval in the Windows desktop dialog. Unknown keys or invalid values are reported as `CONFIG_INVALID`.

### Version & Updates

- Fast version check: `ghosthand -V` / `ghosthand --version` (supports `--json`, zero subprocesses/Git/IPC/daemon startup).
- Detailed diagnostics: `ghosthand version [--json]` reports the package version, installation mode, installer, source directory, Git commit (pure-Python `.git` read), Python/launcher paths, and running daemon status (warning when the running daemon's version/commit does not match).
- Self-update (`ghosthand update`):
  - `--check` performs a read-only `git ls-remote origin refs/heads/main` check (`up_to_date` / `behind` / `local_ahead` / `diverged` / `remote_changed`) without fetching, stopping the daemon, or touching Skills.
  - Applying an update fast-forwards a clean `main` checkout from the official `Meill2486/ghosthand` origin, blocks before mutating if `MANIFEST.in` or packaging/dependency metadata in `pyproject.toml` changed (printing the exact `uv` / `pip` reinstall command), atomically stops an idle daemon via `daemon.stop_if_idle` while holding `daemon.lock` (refusing if requests are in flight), runs a `--version` smoke test without destructive resets on failure, and syncs an installed unmodified global Skill automatically (locally modified Skills are kept with a warning unless `--force` is passed; `--with-skill` installs if missing, `--no-skill` skips).

| Install mode | `ghosthand update` support | Upgrade method |
| --- | --- | --- |
| `editable` (Git checkout in dedicated venv) | Supported in-place | `ghosthand update` |
| `uv_tool` | Reports `UPDATE_UNSUPPORTED` | `uv tool upgrade ghosthand` |
| `pipx` | Reports `UPDATE_UNSUPPORTED` | `pipx upgrade ghosthand` |
| `vcs` / `pypi` / `system` / `local_non_git` / `source_uninstalled` | Reports `UPDATE_UNSUPPORTED` | Follow the suggested `uv` / `pip` command in the error output |

## MCP Server (Compatible Mode)

The original MCP server stays fully supported in parallel. Configure `ghosthand` globally in your MCP client; when the client launches the server with the project folder as `cwd`, configuration is loaded lazily from that project's `.ghosthand.env` (or `.env`) on the first tool call—normal local projects initialize cleanly without SSH settings.

Standard `mcpServers` JSON:

```json
{
  "mcpServers": {
    "ghosthand": {
      "command": "D:/ghosthand/.venv/Scripts/python.exe",
      "args": ["D:/ghosthand/server.py"]
    }
  }
}
```

Codex CLI (`~/.codex/config.toml`):

```toml
[mcp_servers.ghosthand]
command = "D:/ghosthand/.venv/Scripts/python.exe"
args = ["D:/ghosthand/server.py"]
```

Static client-level `env` can also be added directly if you only target a single host.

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
| `SSH_READONLY_ROOTS` | No | `[]` | Optional JSON array of absolute POSIX paths without `..` (e.g. `'["/var/log", "/etc/nginx"]'`). When set, read-only tools (`ls`, `read`, `search`, and CLI `pull`) may access paths inside canonicalized allowlisted roots (symlink escapes outside still fail with `PATH_OUTSIDE_ROOT`; `ls`/`search` return absolute paths directly usable with `read`/`pull`). Mutating/execution tools (`write`, `patch`, `push`, `exec --cwd`, `job start --cwd`, `sudo --cwd`) remain strictly confined to `REMOTE_PROJECT_ROOT` |
| `SSH_MAX_OUTPUT_CHARS` | No | `20000` | Default and upper cap for `ssh_exec`/`exec --max-output-chars` per-stream previews, max `--length` for `output`, and content cap for `ssh_read_file`; if an agent host truncates tool outputs below 20KB (e.g. ~8–10KB), lower this (e.g. `8000`–`12000`) in `.ghosthand.env` or pass `exec --max-output-chars N` per call to avoid double truncation (200k chars remain cached for `output --omitted-only`) |
| `SSH_TARGET_NAME` | No | Auto | Display label in tool responses (never overrides the `ssh_sudo_exec` approval window) |
| `SSH_MCP_COMPAT_FULL_CONTENT` | No | `true` | Echo full JSON in text `content` alongside `structuredContent` for clients that ignore `structuredContent`; set `0`/`false` for a compact single-line summary |
| `SSH_MCP_LOG_LEVEL` | No | `INFO` | Log level to `stderr` (`DEBUG` logs full commands and search patterns) |
| `SSH_MCP_ENABLE_SUDO` | No | Off | MCP mode only: set `1` in trusted MCP client process env (dotenv cannot enable it; the CLI uses `config.toml`) |

## MCP Tools

All tool names stay `ssh_*` in both SSH and WSL modes (remote CLI commands map 1:1: `ls`, `search`, `read`, `write`, `patch`, `exec`, `output`, `job start|status|kill|list|prune`, `sudo`; `pull`/`push` are CLI/daemon-only so MCP stays strictly remote-only). Responses return full data in `structuredContent` and echo full JSON in `content` by default (set `SSH_MCP_COMPAT_FULL_CONTENT=0` for a compact summary), echoing `request_id` and `target`.

| Tool | Signature | Purpose |
| --- | --- | --- |
| `ssh_exec` | `(command, cwd=".", timeout=30, max_output_chars=None)` | Run non-interactive command in an isolated `setsid` process group with `TERM`/`KILL` cleanup (`max_output_chars >= 100`, capped at `SSH_MAX_OUTPUT_CHARS`) |
| `ssh_output` | `(output_id, stream="stdout", offset=0, length=8000, omitted_only=False)` | Line-aligned paging through cached truncated `ssh_exec` output (up to 200k chars/stream, last 8 runs; `omitted_only=True` reads only the omitted middle range; `length` up to `SSH_MAX_OUTPUT_CHARS`) |
| `ssh_search` | `(pattern, sub_path=".", max_results=50, include_hidden=False, regex=False, ignore_case=False, globs=None)` | Literal (default) or regex search via `rg` (fallback `git grep`), with optional `ignore_case` and `globs` while honoring ignore rules (auto-includes hidden `sub_path`, truncates ultra-long lines) |
| `ssh_ls` | `(rel_path=".", max_entries=100)` | List immediate directory entries sorted directories-first (1–500) with types, sizes, and `skipped_entries` count |
| `ssh_read_file` | `(rel_path, start_line=1, end_line=None)` | Stream-read strict UTF-8 line range (default `start_line + 199`, 32 MiB cap) with `end_line`, `eol`, `total_lines`, and full-file `sha256` |
| `ssh_write_file` | `(rel_path, content, expected_sha256=None, create_only=False)` | Atomic UTF-8 write via `0o600` sibling temp file with optional SHA-256 or `create_only` guard |
| `ssh_patch_file` | `(rel_path, edits, expected_sha256)` | Atomically apply ordered unique text replacements and return unified diff preview |
| `ssh_job_start` | `(command, cwd=".")` | Start a persistent background job (`~/.ghosthand-jobs/`, `0700`/`0600`, 256 KiB merged log cap) |
| `ssh_job_status` | `(job_id, offset=0, length=8000, tail_lines=None)` | Poll job state (`running`/`exited`/`killed`/`lost`), exit code, and paginated or tail-lines redacted log |
| `ssh_job_kill` | `(job_id)` | Request verified `TERM` -> `KILL` termination of the job process group |
| `ssh_job_list` | `(max_results=50, state="all")` | List project background jobs (running first, then newest) with redacted command previews |
| `ssh_job_prune` | `(keep=None, older_than_days=None, prune_all=False)` | Remove finished background job records (default: keep newest 20; never deletes running jobs) |
| `ssh_sudo_exec` | `(argv, cwd=".", timeout=30)` | Optional (`SSH_MCP_ENABLE_SUDO=1`): run one root command after Windows desktop approval |

Key contracts:
- Redaction & terminal cleanup: `ssh_exec`, `ssh_sudo_exec`, `ssh_job_status`, and `ssh_job_list` strip ANSI CSI/OSC control sequences, collapse CR progress redraws (foreground tools), and redact standard PEM private key blocks plus common credential assignments (`PASSWORD`, `SECRET`, `*_API_KEY`, `GITHUB_TOKEN`, `Bearer `).
- Error structure: errors return `error_code`, `message`, and `details` covering config/connection (`CONFIG_MISSING`, `CONFIG_INVALID`, `CONNECTION_FAILED`, `AUTH_FAILED`, `HOST_KEY_FAILED`), paths/files (`INVALID_ARGUMENT`, `PATH_OUTSIDE_ROOT`, `PATH_NOT_FOUND`, `NOT_A_DIRECTORY`, `IS_A_DIRECTORY`, `FILE_TOO_LARGE`, `PERMISSION_DENIED`, `BINARY_FILE`, `NON_UTF8_FILE`, `SHA256_CONFLICT`, `TARGET_EXISTS`, `PATCH_MATCH_FAILED`, `ATOMIC_UNSUPPORTED`, `IO_ERROR`), execution/jobs (`TIMEOUT`, `EXEC_START_FAILED`, `COMMAND_BLOCKED`, `SEARCH_BACKEND_MISSING`, `OUTPUT_NOT_FOUND`, `JOB_NOT_FOUND`, `JOB_UNAVAILABLE`), and sudo (`SUDO_DISABLED`, `SUDO_BUSY`, `SUDO_NOT_STARTED`, `APPROVAL_CANCELLED`, `APPROVAL_TIMEOUT`, `APPROVAL_UNAVAILABLE`).

## Privilege Escalation (`sudo`)

- Unattended recurring tasks: configure narrow `NOPASSWD` sudoers rules for dedicated wrapper scripts on the host and invoke `sudo -n` via `ssh_exec`.
- One-time root commands (`ghosthand sudo` / `ssh_sudo_exec`): enable via `config.toml` (CLI) or `SSH_MCP_ENABLE_SUDO=1` in the MCP client process environment, on an interactive Windows desktop with `tkinter`. The Agent submits an absolute-path `argv` array; a local Tk window (automatically following Windows dark/light theme) displays the real target (`user@host:port` or `wsl:<user>@<distro>`), `cwd`, `argv`, and timeout for manual review.
  - Non-root users: uses `/usr/bin/sudo -k -S` with a per-call random prompt token and `/bin/sh` release gate (verified on Ubuntu 22.04 with `!use_pty`, single-password `pam_unix`, and no sudo lecture; MFA/PTY prompts are unsupported).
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
