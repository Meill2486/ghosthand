# ghosthand

[English](README.md) | 简体中文

轻量级 **AsyncSSH / 本地 WSL** 远端开发工具：以薄 `ghosthand` CLI + 本地会话 Daemon + Agent Skill 为主用形态，同时保留兼容的 `stdio` MCP Server，供 AI Agent 开发与运维远端 Linux 主机或 Windows 本机 WSL 发行版。

- CLI + Daemon + Skill（主用）：任意 Agent 的 Shell 都能直接调用 `ghosthand ls/read/patch/exec/...`；后台 Daemon 按项目复用连接，`ghosthand` Skill 告诉 Agent 何时及如何使用，无需为每个宿主维护 MCP 配置。
- 远端零安装与本地 WSL 原生直连：远端通过标准 `sshd`（`exec` + SFTP）访问；Windows 上也可通过 `wsl.exe` 直连本机 WSL，无需在 WSL 中安装或启动 `sshd`。
- 多路复用与断线自愈：SSH 模式维护单条加密长连接与常驻 SFTP 通道；WSL 模式通过常驻轻量 `wsl_fs.py` 提供原生 POSIX 文件操作；默认 4 并发执行槽，只读工具断线时自动重连一次。
- 内置项目模板：提供开箱即用的 SSH / WSL 模板目录（`.ghosthand.env.example` + `AGENTS.md`），通过 `ghosthand init`（兼容别名 `ghosthand-init`）生成。
- 安全基线：严格校验 SSH 主机公钥（`known_hosts`）、禁用 agent/X11 转发、服务端 `realpath` 根目录约束、拒绝覆盖符号链接的原子写入，以及可选的 Windows 桌面逐次 `sudo` 审批。

## 架构概览

```text
Agent Shell / 终端                              Local AI Client（MCP 兼容模式）
   │  ghosthand <command>（仅标准库的薄 CLI）       │  stdio (JSON-RPC)
   ▼                                              ▼
ghosthand.daemon（127.0.0.1 + token, NDJSON）   server.py → ghosthand.mcp_server (FastMCP)
   │  按项目根目录隔离会话                          │
   └──────────────► ghosthand.project (SSHProject) ◄┘
                      │
   ┌──────────────────┘
   │
   ├─[SSH 模式] Single AsyncSSH Connection (keepalive=30s)
   │   ├──► Persistent SFTP Channel      ──► ssh_ls / ssh_read_file / ssh_write_file / ssh_patch_file
   │   └──► Semaphore(4) Exec / Job Pool ──► ssh_exec / ssh_search / ssh_job_* / ssh_sudo_exec
   │   ▼
   │   Remote Linux sshd (as SSH_USER)
   │
   └─[WSL 模式 (Windows)] wsl.exe --cd / --exec (WSL_UTF8=1, 清除 WSLENV)
       ├──► Persistent wsl_fs.py (stdio) ──► ssh_ls / ssh_read_file / ssh_write_file / ssh_patch_file
       └──► Semaphore(4) Exec / Job Pool ──► ssh_exec / ssh_search (净化 Linux PATH) / ssh_job_* / ssh_sudo_exec
       ▼
       Local WSL Distribution (as WSL_USER 或发行版默认用户)
```

## 环境准备与安装

- 本机环境：Python 3.10+（仅启用 `sudo` 时要求带 `tkinter` 的交互式 Windows 桌面）。
- 目标 Linux（SSH 或 WSL）：支持 POSIX shell、util-linux `setsid --wait`、`ps`/`awk`/小数秒 `sleep`，以及 Linux 侧的 `rg` 或 `git`。后台任务（`ssh_job_*`）和 WSL 模式要求目标 Linux 装有 Python 3.9+（WSL 无需 `sshd`）。

Windows PowerShell 安装示例（纯 Python 环境即可，无需 `uv` / `pipx`）：

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\ghosthand.exe install --with-skill   # 注册全局 ghosthand 命令并安装全局 Skill
# 如需运行本地测试：
# .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

`ghosthand install` 仅把 `.venv\Scripts\ghosthand.exe` 启动器（内部绑定 venv 解释器绝对路径）复制到 `%USERPROFILE%\.local\bin\ghosthand.exe`，在用户级 `PATH`（`HKCU\Environment`）缺少该目录时追加，并在用户级 `config.toml` 不存在时自动生成带注释的默认模板（`enable_sudo = false`，已有文件绝不覆盖），新开终端后生效；不会把 `.venv\Scripts` 加入 `PATH`，也不生成 `.bat/.cmd` 包装。Linux/macOS 下创建 `~/.local/bin/ghosthand` 软链。日常修改源码即时生效，仅在移动仓库或重建 `.venv` 后需重新执行一次。`ghosthand uninstall` 会停止 Daemon 并删除启动器（不改动 `PATH`、`config.toml` 与已装 Skill）。也兼容 `uv tool install -e .` / `pipx install -e .`。

## 快速开始

### 1. 安装 Agent Skill

```powershell
ghosthand skill install                 # 全局（默认，等价 -g）：~/.agents/skills/ghosthand/SKILL.md
ghosthand skill install --project .     # 项目级：./.agents/skills/ghosthand/SKILL.md
ghosthand skill install --dir .claude/skills   # 自定义目录：<dir>/ghosthand/SKILL.md
ghosthand skill status                  # not_installed / up_to_date / outdated / modified
```

Skill 以复制方式落盘（不用 symlink），并在文末附加自校验注释标记（`<!-- ghosthand-managed: sha256=... -->`，不改动 YAML frontmatter）：内容一致时幂等，未被本地修改的落后副本（`outdated`）在 `skill install`、`install --with-skill`、`init --with-skill` 与 `update` 时均可免 `--force` 自动平滑升级，本地手动修改过的副本（`modified`）仍需显式 `--force` 才覆盖，目标为符号链接或类型冲突时一律拒绝；`ghosthand skill uninstall` 仅删除 `ghosthand/SKILL.md` 并在目录为空时清理。

### 2. 用内置模板初始化项目目录

仓库内置两套模板：`ghosthand/templates/ssh/` 与 `ghosthand/templates/wsl/`（均含 `.ghosthand.env.example` 与 `AGENTS.md`），可通过 `ghosthand init`（或兼容别名 `ghosthand-init`、`python -m ghosthand.init`）快速生成：

```powershell
# SSH 直连模式（省略参数时保留模板占位值）
ghosthand init ssh D:\work\my-app --host dev.example.com --user developer --root /srv/my-app

# SSH 别名 / 跳板模式（自动注释 SSH_HOST 与默认 SSH_USER）
ghosthand init ssh D:\work\my-app --alias app --root /srv/my-app

# Windows 本地 WSL 模式（默认 WSL_DISTRO=*）；--with-skill 同时写入项目级 Skill
ghosthand init wsl D:\work\my-wsl-app
ghosthand init wsl D:\work\my-wsl-app --distro Ubuntu-22.04 --user developer --root /home/developer/my-wsl-app --with-skill
```

已有 `.ghosthand.env` 或 `AGENTS.md` 时默认拒绝覆盖且不写半成品（传 `--force` 可覆盖普通文件，符号链接始终拒绝）；若已提前写好 `.ghosthand.env`，可传 `--skip-existing` 保留已有文件、仅补全缺失的 `AGENTS.md`/`.gitignore`（以及可选 `--with-skill`）。目标目录缺少 `.gitignore` 时自动生成最小忽略文件（可用 `--no-gitignore` 跳过）；已有 `.gitignore` 绝不修改，仅在未忽略 `.ghosthand.env` 时给出提醒。

### 3. 配置 `.ghosthand.env`

CLI 与 MCP 均从当前目录向上查找 `.ghosthand.env` 确定项目目录（找不到时回退当前目录）。MCP 模式配置优先级：非空进程环境变量 > `.ghosthand.env` > `.env`（`.ghosthand.env` 中赋空值可清空 `.env` 同名键；按字面量读取不做变量插值）；CLI 的 Daemon 忽略进程环境变量，只读取各项目自己的 dotenv 文件。切勿将 `.ghosthand.env` 提交到 Git。

SSH 直连示例：

```dotenv
SSH_HOST=dev.example.com
SSH_USER=developer
REMOTE_PROJECT_ROOT=/srv/project
SSH_KNOWN_HOSTS=C:/Users/Developer/.ssh/known_hosts
```

SSH 别名 / 跳板：将 `SSH_HOST` 替换为 `SSH_HOST_ALIAS=app`，读取受信任的本机 `~/.ssh/config`（支持 `Host`、`HostName`、`Port`、`User`、`IdentityFile`、`Include` 与目标上的逗号分隔 `ProxyJump`；拒绝 `Match`、`ProxyCommand` 及嵌套跳板链）。请将每跳与目标的主机公钥核验指纹后加入 `SSH_KNOWN_HOSTS`（非 22 端口使用 `[host]:port`）：

```powershell
$hostKey = ssh-keyscan -H -p 22 -t ed25519 dev.example.com
$hostKey | ssh-keygen -lf -   # 核对指纹一致后再追加
$hostKey | Out-File -FilePath "$HOME/.ssh/known_hosts" -Append -Encoding ascii
```

Windows 本地 WSL 示例：

```dotenv
WSL_DISTRO=*                  # '*' 使用默认发行版，或填写如 Ubuntu-22.04
REMOTE_PROJECT_ROOT=/home/developer/project
# WSL_USER=developer          # 可选；省略时跟随发行版默认用户（含 root）
```

WSL 边界注意事项：
- 默认 `root` 用户：发行版默认用户为 `root` 时，普通工具本身即具 `root` 权限。
- Windows interop 与 `/mnt/*`：`ssh_search`、超时清理与后台任务会过滤掉 `9p`/`drvfs` 挂载目录；`ssh_exec` 保留发行版默认 `PATH`。
- DrvFs 原子写：位于 `/mnt/*` 且不支持硬链和 `renameat2(RENAME_NOREPLACE)` 的文件系统上，新建或 `create_only` 写入严格报 `ATOMIC_UNSUPPORTED`，不会静默覆盖。
- WSL2 空闲休眠：若所有 WSL 会话退出触发空闲休眠或执行 `wsl --shutdown`，后台 `ssh_job_start` 任务会终止并变为 `lost`。MCP 关闭会话时绝不调用 `wsl --shutdown`/`--terminate`。

## CLI 用法

在项目目录中执行（或用 `-C <dir>` 指定）；`-C` 与 `--json` 写在子命令前后均可。远端路径为相对 `REMOTE_PROJECT_ROOT` 的 POSIX 路径，完整参数见 `ghosthand <command> --help`。

```powershell
ghosthand ls src
ghosthand search "TODO|FIXME" src -E -i -g "*.py" -g "!tests/**" --max-results 20
ghosthand read src/app.py -n --start-line 1                   # 默认 200 行窗口；首行输出 sha256、total_lines 与 eol
ghosthand patch src/app.py --sha256 <sha> --old "DEBUG = True" --new "DEBUG = False"
ghosthand patch src/app.py --sha256 <sha> --old "obsolete" --delete
ghosthand patch src/app.py --sha256 <sha> --edits-file .\edits.json   # [{"old_text": ..., "new_text": ...}]
ghosthand write notes.md --create-only --from-file .\notes.md
ghosthand pull dist/app.tar.gz .\downloads\                   # 二进制/大文件下载；--force 允许覆盖
ghosthand push .\assets\logo.png public/logo.png --create-only
ghosthand exec --from-file .\scripts\build.sh --timeout 300   # 或 --script-file；自动去 BOM 并转换 CRLF->LF
ghosthand exec --cwd . -- ls -la                              # 选项须写在命令之前
ghosthand exec --max-output-chars 8000 -- pytest -q           # 单次调低预览上限（>= 100，不超过 SSH_MAX_OUTPUT_CHARS）
ghosthand exec --argv -- python3 -c "import sys; print(sys.argv[1:])" "a b" "c;d"
ghosthand output <output_id> --stream stderr --omitted-only --length 16000
ghosthand job start -- make test; ghosthand job list; ghosthand job status <job_id> --tail-lines 50; ghosthand job kill <job_id>; ghosthand job prune
ghosthand sudo --timeout 60 -- /usr/bin/systemctl restart nginx
ghosthand daemon status | reload | stop
ghosthand --version | version [--json]
ghosthand update [--check] [--with-skill | --no-skill] [--force] [--json]
```

- 输出与退出码：默认输出清爽文本（突出 `sha256`、`total_lines`、`output_id`、`job_id`、`exit_code` 与截断/续读提示）；`--json` 直接输出未转义的 UTF-8 JSON（在旧式控制台代码页上仅对不可编码字符做合法 JSON 转义）。截断后的 `exec` 输出与 `output` / `job status` 分页均按行边界对齐（仅当单行超过预算时才回退到字符偏移）。`exec` 截断元数据包含 `stdout_omitted_offset..stdout_omitted_end`（及 `stderr_*`），并直接提示 `ghosthand output <output_id> [--stream stderr] --omitted-only`；`--omitted-only` 仅分页读取中间被省略的区间而不重复已显示的头尾，`--length` 默认 `8000`、最高可显式指定到 `SSH_MAX_OUTPUT_CHARS`（默认 `20000`）。单次执行可传 `exec --max-output-chars N`（`>= 100` 且不超过 `SSH_MAX_OUTPUT_CHARS`）按需收紧预览上限，在输出上限较小的 Agent 宿主中避免双重截断，同时仍保留 200k 字符缓存供 `output --omitted-only` 续读。失败时向 stderr 输出 `ERROR [<error_code>]: <message>` 及安全上下文详情（`--json` 下为 JSON 错误对象）并返回非零退出码；`exec`/`sudo` 透传远端退出码，脚本若需无歧义区分远端退出码与 ghosthand 自身报错应使用 `--json`（或 MCP `server.py`）。
- 文件读取、搜索、传输与补丁：`read` 默认读取 200 行窗口（`--end-line` 可选），非 LF 文件标注 `eol=crlf`/`mixed`，严格要求 32 MiB 以内无 NUL 的 UTF-8 文本（`FILE_TOO_LARGE`、`BINARY_FILE`、`NON_UTF8_FILE`、`IS_A_DIRECTORY`）。`search` 默认精确大小写字面量搜索，支持 `-E`/`--regex`（`rg` 与回退 `git grep -E` 均可用）、`-i`/`--ignore-case` 以及可重复的 `-g`/`--glob` 过滤（`!` 前缀排除，如 `-g "*.py" -g "!tests/**"`，拒绝含 `..` 路径段，并在 `rg` 与 `git grep` 下遵循忽略规则）；传入 `sub_path` 时直接从该子目录或单文件作用域开始遍历（单文件仅在父目录以 `--max-depth 1` 检查以遵循忽略与 glob 规则，不扫描其余 `REMOTE_PROJECT_ROOT`），`sub_path` 为隐藏路径（如 `.github/`）时自动包含隐藏项，`--include-hidden` 默认排除 `.git/` 元数据（除非 `sub_path` 明确指向 `.git`），并截断超长行。`ls` 与 `search` 返回相对 `REMOTE_PROJECT_ROOT` 的路径，可直接传给 `read`/`patch`/`write`/`pull`（配置 `SSH_READONLY_ROOTS` 时返回绝对路径）。`pull` 与 `push` 在 SSH（SFTP）和 WSL（`wsl_fs.py`）后端下均以流式传输、SHA-256 校验与原子写入收发任意二进制或大文件，成功输出与错误详情均按项目根路径报告（前置校验错误在建连前以规范化的 `REMOTE_PROJECT_ROOT` 格式化 `details["path"]`，建连后更新为远端 `realpath` 解析路径；`pull` 省略 `local_path` 或传入目录时按远端文件名保存，未传 `--force` 拒绝覆盖本地已有文件；`push` 严格受限于 `REMOTE_PROJECT_ROOT` 并支持 `--sha256` / `--create-only` 并发保护；仅限 CLI/Daemon，MCP 保持纯远端操作）。`patch` 拒绝二进制/超大文件，`PATCH_MATCH_FAILED` 报告实际命中次数及行尾不匹配，`--old`/`--new`/`--content` 可直接传递以 `-` 开头的值。
- PowerShell：`exec` / `job start` 传递含空格或特殊字符的单条命令参数可用 `--argv -- ...` 逐词 POSIX 转义；多行、复杂引号或非 ASCII 内容请用 `--from-file`、`--edits-file` 或 `--stdin`。在 Windows PowerShell 5.1 中执行多行或含中文等非 ASCII 内容的 shell 脚本，推荐直接使用 `ghosthand exec --from-file <local_path>` / `ghosthand job start --from-file <local_path>`（别名 `--script-file`），它会自动读取 UTF-8、去除 UTF-8 BOM 并将 CRLF 转为 LF，避免 `--stdin` 管道编码问题。Windows PowerShell 5.1 管道默认按 ASCII 编码并追加换行，若仍用 `--stdin` 传非 ASCII 内容需先设置 `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)`。

### 本地 Daemon 与 `config.toml`

首次调用 CLI 时会在后台拉起 `python -m ghosthand.daemon`（不弹控制台窗口；Windows 下保留交互式桌面以显示 sudo 审批弹窗）。Daemon 监听 `127.0.0.1` 随机端口，端口与每次启动随机生成的 token 写入 `%LOCALAPPDATA%\ghosthand\daemon.json`（POSIX：`$XDG_RUNTIME_DIR/ghosthand/` 或 `~/.cache/ghosthand/`；可用 `GHOSTHAND_STATE_DIR` 覆盖），并以单实例锁防止重复启动。会话按项目根目录缓存，`.ghosthand.env`/`.env`、`config.toml` 或 `~/.ssh/config` 变化时自动重建。`ghosthand daemon status` 显示运行时长、空闲时长、版本、各会话连接状态、`config.toml` 解析/校验报错，并在运行中 Daemon 与已安装代码版本或 commit 不一致时给出重启提醒；`daemon reload` 会先校验 `config.toml` 再关闭会话。Daemon 空闲 20 分钟后自动退出（请求进行中绝不退出）。手动升级 ghosthand 后执行 `ghosthand daemon stop`，下次调用即加载新代码。

用户级策略位于 `%APPDATA%\ghosthand\config.toml`（POSIX：`$XDG_CONFIG_HOME/ghosthand/config.toml` 或 `~/.config/ghosthand/config.toml`）：

```toml
enable_sudo = false                      # 为所有项目启用 `ghosthand sudo`
sudo_projects = ["D:/work/my-app"]       # 或仅对这些项目根目录启用（按规范化路径匹配）
idle_timeout_seconds = 1200
```

仅当 `enable_sudo = true` 或项目根目录命中 `sudo_projects` 时才启用 sudo；CLI 参数、调用方环境变量（含 `SSH_MCP_ENABLE_SUDO`）与项目 `.ghosthand.env` 均无法开启，且每次提权仍须在 Windows 桌面弹窗中人工审批。未知键或非法取值统一报 `CONFIG_INVALID`。

### 版本查看与平滑升级

- 极速版本号：`ghosthand -V` / `ghosthand --version`（支持 `--json`，零子进程、零 Git、零网络、不拉起 Daemon）。
- 完整版本诊断：`ghosthand version [--json]` 输出代码与已安装版本、安装方式、安装器、源码目录、纯 Python 读取的 Git commit、Python/launcher 路径及运行中 Daemon 摘要（若版本或 commit 不一致会提示执行 `ghosthand daemon stop`）。
- 原地更新（`ghosthand update`）：
  - `--check` 仅执行只读 `git ls-remote origin refs/heads/main` 判定更新状态（`up_to_date` / `behind` / `local_ahead` / `diverged` / `remote_changed`），不拉取、不停 Daemon、不改 Skill。
  - 正式更新仅在干净的官方 `Meill2486/ghosthand` `main` 分支上执行受控快进；若涉及 `MANIFEST.in` 或 `pyproject.toml` 依赖/构建/入口变更，会在改树与停服前阻断并给出对应的 `uv` / `pip` 重装命令；停服阶段通过 `daemon.stop_if_idle` 原子关闭空闲 Daemon 并持有 `daemon.lock`（有在途请求时拒绝更新），合并后执行 `--version` 冒烟校验（失败绝不强行重置工作树）；最后自动同步未修改的已装全局 Skill（被本地修改的副本会保留并告警，需 `--force` 覆盖；未安装时仅在传 `--with-skill` 时安装，`--no-skill` 跳过）。

| 安装方式 | `ghosthand update` 支持情况 | 推荐升级命令 |
| --- | --- | --- |
| `editable`（独立 venv 中的本地 Git 仓库） | 支持原地更新 | `ghosthand update` |
| `uv_tool` | 报 `UPDATE_UNSUPPORTED` | `uv tool upgrade ghosthand` |
| `pipx` | 报 `UPDATE_UNSUPPORTED` | `pipx upgrade ghosthand` |
| `vcs` / `pypi` / `system` / `local_non_git` / `source_uninstalled` | 报 `UPDATE_UNSUPPORTED` | 按报错提示中的 `uv` / `pip` 命令升级 |

## MCP Server（兼容模式）

原有 MCP 服务继续完整保留、可并行使用。支持以项目目录作为 `cwd` 启动 MCP 服务的客户端（Orca、Codex、Claude 等）只需全局配置一次。服务采用延迟校验，仅在首次调用 `ssh_*` 工具时读取项目的 `.ghosthand.env`（或 `.env`），普通本地项目不受影响。

标准 `mcpServers` JSON：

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

Codex CLI（`~/.codex/config.toml`）：

```toml
[mcp_servers.ghosthand]
command = "D:/ghosthand/.venv/Scripts/python.exe"
args = ["D:/ghosthand/server.py"]
```

如果只固定连接单一目标，也可以直接在客户端配置块中写静态 `env`。

## 环境变量说明

| 变量名 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `SSH_HOST` | 三选一 | - | SSH 主机名或 IP（与 `SSH_HOST_ALIAS`、`WSL_DISTRO` 互斥） |
| `SSH_HOST_ALIAS` | 三选一 | - | 本机 `~/.ssh/config` 目标别名（与 `SSH_HOST`、`WSL_DISTRO` 互斥） |
| `WSL_DISTRO` | 三选一 | - | 本地 WSL 发行版名或 `*`（默认发行版）；与 `SSH_HOST`、`SSH_HOST_ALIAS`、`SSH_USER` 互斥 |
| `WSL_USER` | 否 | 发行版默认 | WSL Linux 用户名（仅与 `WSL_DISTRO` 配合使用） |
| `SSH_USER` | SSH 直连 | 别名 `User` / 本机用户 | SSH 登录用户（WSL 模式禁止设置，改用 `WSL_USER`） |
| `REMOTE_PROJECT_ROOT` | 是 | - | 目标 Linux POSIX 绝对路径（如 `/srv/project`；不可填 `D:\...` 或 `\\wsl.localhost\...`） |
| `SSH_PORT` | 否 | `22` | SSH 端口 1–65535（WSL 模式忽略） |
| `SSH_KNOWN_HOSTS` | 否 | `~/.ssh/known_hosts` | 严格校验的 OpenSSH 公钥文件（WSL 模式忽略） |
| `SSH_KEY_PATH` | 否 | - | 私钥路径；省略则使用 AsyncSSH 默认密钥与 agent（WSL 模式忽略） |
| `SSH_KEY_PASSPHRASE` | 否 | - | 私钥口令（WSL 模式忽略且不载入内存） |
| `SSH_PASSWORD` | 否 | - | 仅用于 SSH 登录，绝不传给 `sudo`（WSL 模式忽略且不载入内存） |
| `SSH_KEEPALIVE_INTERVAL` | 否 | `30` | SSH 心跳秒数（WSL 模式忽略） |
| `SSH_MAX_CONCURRENT_EXEC` | 否 | `4` | 最大并发前台执行数 |
| `SSH_COMMAND_BLACKLIST` | 否 | `[]` | Python 正则 JSON 数组，在打开会话前拦截 `ssh_exec`/`ssh_job_start`（`COMMAND_BLOCKED`；防误操作而非沙箱） |
| `SSH_READONLY_ROOTS` | 否 | `[]` | 可选的无 `..` 绝对 POSIX 路径 JSON 数组（如 `'["/var/log", "/etc/nginx"]'`）。配置后，只读工具（`ls`、`read`、`search` 与 CLI `pull`）可访问规范化白名单根目录内的绝对 POSIX 路径（符号链接逃逸到白名单外仍报 `PATH_OUTSIDE_ROOT`；`ls`/`search` 会直接返回可用于 `read`/`pull` 的绝对路径）。所有写入与执行工具（`write`、`patch`、`push`、`exec --cwd`、`job start --cwd`、`sudo --cwd`）仍严格限制在 `REMOTE_PROJECT_ROOT` 内 |
| `SSH_MAX_OUTPUT_CHARS` | 否 | `20000` | `ssh_exec`/`exec --max-output-chars` 单流预览默认与上限值、`output --length` 上限及 `ssh_read_file` 正文上限；若 Agent 宿主会在低于 20KB（如约 8–10KB）时二次截断工具输出，可在 `.ghosthand.env` 中调低此值（如 `8000`–`12000`）或按次传 `exec --max-output-chars N` 以避免双重截断（`output --omitted-only` 仍保留 200k 字符缓存） |
| `SSH_TARGET_NAME` | 否 | 自动生成 | 常规响应中的目标展示标签（不会覆盖 `ssh_sudo_exec` 审批窗显示的真实目标） |
| `SSH_MCP_COMPAT_FULL_CONTENT` | 否 | `true` | 默认在 `content` 文本中也输出完整 JSON 以兼容只读取 `content` 的客户端；设为 `0`/`false` 可切回单行摘要 |
| `SSH_MCP_LOG_LEVEL` | 否 | `INFO` | 写往 `stderr` 的日志级别（`DEBUG` 会记录完整命令与搜索词） |
| `SSH_MCP_ENABLE_SUDO` | 否 | 关闭 | 仅 MCP 模式：在可信 MCP 客户端进程环境设 `1` 生效（dotenv 无法启用；CLI 改用 `config.toml`） |

## MCP 工具一览

SSH 与 WSL 模式共用全部 `ssh_*` 工具名（与远端 CLI 命令一一对应：`ls`、`search`、`read`、`write`、`patch`、`exec`、`output`、`job start|status|kill|list|prune`、`sudo`；`pull`/`push` 仅限 CLI/Daemon，MCP 保持纯远端操作）。响应默认在 `structuredContent` 返回完整结构，并在 `content` 同步输出完整 JSON（设为 `SSH_MCP_COMPAT_FULL_CONTENT=0` 可切回简短摘要），同时回显 `request_id` 与 `target`。

| 工具 | 签名 | 用途 |
| --- | --- | --- |
| `ssh_exec` | `(command, cwd=".", timeout=30, max_output_chars=None)` | 在独立 `setsid` 进程组执行非交互命令，超时/取消发 `TERM`/`KILL` 清理（`max_output_chars >= 100` 且不超过 `SSH_MAX_OUTPUT_CHARS`） |
| `ssh_output` | `(output_id, stream="stdout", offset=0, length=8000, omitted_only=False)` | 按行边界对齐分页读取截断后的 `ssh_exec` 缓存（单流前 200k 字符，保留最近 8 次；`omitted_only=True` 仅读中间省略段；`length` 最高到 `SSH_MAX_OUTPUT_CHARS`） |
| `ssh_search` | `(pattern, sub_path=".", max_results=50, include_hidden=False, regex=False, ignore_case=False, globs=None)` | 字面量（默认）或正则搜索，优先 `rg`、回退 `git grep`，支持 `ignore_case` 与 `globs` 过滤并遵循忽略规则（隐藏 `sub_path` 自动包含隐藏项，截断超长行） |
| `ssh_ls` | `(rel_path=".", max_entries=100)` | 列出目录直接子项（目录优先排序，1–500），返回类型、大小与 `skipped_entries` 统计 |
| `ssh_read_file` | `(rel_path, start_line=1, end_line=None)` | 分块读取严格 UTF-8 文本行区间（默认 `start_line + 199`，32 MiB 上限），返回 `end_line`、`eol`、`total_lines` 与全文件 `sha256` |
| `ssh_write_file` | `(rel_path, content, expected_sha256=None, create_only=False)` | 经同目录 `0o600` 临时文件原子写入，支持 SHA-256 防并发与 `create_only` |
| `ssh_patch_file` | `(rel_path, edits, expected_sha256)` | 原子应用有序唯一文本替换并返回零上下文 Unified Diff 预览 |
| `ssh_job_start` | `(command, cwd=".")` | 启动持久后台任务（记录存于 `~/.ghosthand-jobs/`，0700/0600，保留前 256 KiB 日志） |
| `ssh_job_status` | `(job_id, offset=0, length=8000, tail_lines=None)` | 查询状态（`running`/`exited`/`killed`/`lost`）、退出码与脱敏分页或尾部行日志 |
| `ssh_job_kill` | `(job_id)` | 请求监护进程核验身份后向任务组发 `TERM` -> `KILL` |
| `ssh_job_list` | `(max_results=50, state="all")` | 列出当前项目后台任务（运行中优先、其余按时间倒序）并脱敏命令预览 |
| `ssh_job_prune` | `(keep=None, older_than_days=None, prune_all=False)` | 清理已结束后台任务记录（默认保留最新 20 条，绝不删除运行中任务） |
| `ssh_sudo_exec` | `(argv, cwd=".", timeout=30)` | 可选（需 `SSH_MCP_ENABLE_SUDO=1`）：经 Windows 桌面逐次审批后执行一次 root 命令 |

关键契约：
- 去噪与脱敏：`ssh_exec`、`ssh_sudo_exec`、`ssh_job_status` 与 `ssh_job_list` 自动移除 ANSI CSI/OSC 控制序列、折叠 CR 进度重绘（前台工具），并遮盖标准 PEM 私钥块及常见凭据赋值（`PASSWORD`、`SECRET`、`*_API_KEY`、`GITHUB_TOKEN`、`Bearer `）。
- 结构化错误：错误统一返回 `error_code`、`message` 和 `details`，涵盖配置与连接（`CONFIG_MISSING`、`CONFIG_INVALID`、`CONNECTION_FAILED`、`AUTH_FAILED`、`HOST_KEY_FAILED`）、路径与文件（`INVALID_ARGUMENT`、`PATH_OUTSIDE_ROOT`、`PATH_NOT_FOUND`、`NOT_A_DIRECTORY`、`IS_A_DIRECTORY`、`FILE_TOO_LARGE`、`PERMISSION_DENIED`、`BINARY_FILE`、`NON_UTF8_FILE`、`SHA256_CONFLICT`、`TARGET_EXISTS`、`PATCH_MATCH_FAILED`、`ATOMIC_UNSUPPORTED`、`IO_ERROR`）、执行与任务（`TIMEOUT`、`EXEC_START_FAILED`、`COMMAND_BLOCKED`、`SEARCH_BACKEND_MISSING`、`OUTPUT_NOT_FOUND`、`JOB_NOT_FOUND`、`JOB_UNAVAILABLE`）及审批（`SUDO_DISABLED`、`SUDO_BUSY`、`SUDO_NOT_STARTED`、`APPROVAL_CANCELLED`、`APPROVAL_TIMEOUT`、`APPROVAL_UNAVAILABLE`）。

## 提权与桌面审批（`sudo`）

- 固定无人值守操作：由管理员在目标机为固定封装脚本配置精确 `NOPASSWD` sudoers 规则，Agent 通过 `ssh_exec` 调用 `sudo -n`。
- 临时 root 命令（`ghosthand sudo` / `ssh_sudo_exec`）：在带 `tkinter` 的交互式 Windows 桌面下，通过 `config.toml`（CLI）或 MCP 客户端进程环境 `SSH_MCP_ENABLE_SUDO=1`（MCP）启用。Agent 提交绝对路径 `argv` 数组，本机弹窗（自动跟随 Windows 深色/浅色主题）显示真实目标（`user@host:port` 或 `wsl:<user>@<distro>`）、`cwd`、`argv` 和超时供人工核对。
  - 普通用户：使用 `/usr/bin/sudo -k -S` 随机提示令牌与 `/bin/sh` 放行门控（已在 Ubuntu 22.04、`!use_pty`、单密码 `pam_unix`、无首次 lecture 下验证；不支持 MFA/PTY 交互）。
  - WSL 默认 `root`（`uid=0`）：仍需在 Windows 窗口人工点击批准（隐藏密码框、初始焦点在 Cancel、禁用回车误批准），随后经 `/bin/sh` 门控直接执行。
  - 返回 `process_state=unknown`、超时或取消后，请先通过只读命令核查目标状态再决定是否重试。

| 深色主题 | 浅色主题 |
| --- | --- |
| ![Ghosthand Windows sudo 审批弹窗（深色主题）](docs/images/sudo-approval-dark.png) | ![Ghosthand Windows sudo 审批弹窗（浅色主题）](docs/images/sudo-approval-light.png) |

## 本地校验与测试

```powershell
.\.venv\Scripts\python.exe -m compileall -q server.py ghosthand tests
.\.venv\Scripts\python.exe -m pytest -q
```

在装有 WSL2（如 `Ubuntu-22.04`）的 Windows 主机上可开启真实集成测试：

```powershell
# 原生 WSL 端到端 MCP 测试（无需 sshd）
$env:GHOSTHAND_TEST_WSL='Ubuntu-22.04'
.\.venv\Scripts\python.exe -m pytest -q tests/test_wsl_linux.py

# 隔离 Linux SSH + sudo/PAM 测试（需 sudo、sshd、openssl、nc、unshare）
$env:GHOSTHAND_SUDO_TEST_WSL='Ubuntu-22.04'
.\.venv\Scripts\python.exe -m pytest -q tests/test_sudo_linux.py
```

## 许可证

[MIT License](LICENSE)
