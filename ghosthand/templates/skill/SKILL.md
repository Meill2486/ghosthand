---
name: ghosthand
description: 通过 ghosthand CLI 操作位于远端 SSH 主机或本机 WSL 中的项目。当工作目录或其上级目录存在 .ghosthand.env，或 AGENTS.md 说明源码位于远端 / WSL 时使用，用于浏览、搜索、读写、补丁、传输、执行命令、后台任务与审批提权。
---

# Ghosthand 远端项目操作

## 触发与定位
- 当前目录或上级目录存在 `.ghosthand.env`：真实源码与运行环境位于 `REMOTE_PROJECT_ROOT`（远端 Linux 或本机 WSL），本地目录只是控制入口，不要在本地查找或修改源码。
- 远端路径默认使用相对 `REMOTE_PROJECT_ROOT` 的 POSIX 路径（如 `src/app.py`），不要使用 Windows 路径或 `..`；仅当 `.ghosthand.env` 配置了 `SSH_READONLY_ROOTS` 时，`ls`/`read`/`search`/`pull` 可访问白名单内的绝对 POSIX 路径（`ls`/`search` 会直接返回可用于 `read`/`pull` 的绝对路径），所有写入与执行仍严格限制在 `REMOTE_PROJECT_ROOT` 内。
- `ghosthand` 自动向上查找 `.ghosthand.env`，也可用 `-C <本地项目目录>` 指定；首次调用会在后台拉起本地 Daemon 并复用连接。

## 核心工作流
```shell
ghosthand ls [path]
ghosthand search "literal" [sub_path] [-E] [-i] [-g "*.py" -g "!tests/**"]
ghosthand read src/app.py -n --start-line 1
ghosthand patch src/app.py --sha256 <sha256> --old "old text" --new "new text"
ghosthand patch src/app.py --sha256 <sha256> --old "DEBUG = True" --delete
ghosthand write docs/new.md --create-only --from-file ./new.md
ghosthand pull <remote_path> [local_path] [--force]
ghosthand push <local_path> <remote_path> [--sha256 <sha256> | --create-only]
ghosthand exec --cwd . --timeout 120 [--max-output-chars 8000] -- pytest -q
ghosthand exec --from-file ./run.sh --timeout 300
ghosthand exec --argv -- python3 -c "import sys; print(sys.argv[1:])" "a b" "c;d"
ghosthand output <output_id> [--stream stderr] --omitted-only [--length 16000]
ghosthand job start -- make build
ghosthand job list --state all
ghosthand job status <job_id> --tail-lines 50
ghosthand job prune --keep 20
```
- 修改前先 `read` 取得首行 `sha256`（加 `-n` 显示 1-based 行号），再 `patch` / `write --sha256` / `push --sha256`；返回 `SHA256_CONFLICT` 时重新读取后再改。
- `read --start-line N` 默认读取 200 行窗口（`--end-line` 可选），仅读取 32 MiB 以内的 UTF-8 文本（超出报 `FILE_TOO_LARGE`，含 NUL 报 `BINARY_FILE`，非 UTF-8 报 `NON_UTF8_FILE`）；非 LF 文件首行标注 `eol=crlf`/`eol=mixed`。
- `search` 默认精确大小写字面量搜索；`-E`/`--regex` 启用正则，`-i`/`--ignore-case` 忽略大小写，`-g`/`--glob` 可重复指定过滤（`!` 排除，拒绝 `..`）。`sub_path` 直接限定遍历起点而不扫描整个根目录（单文件仅检查其父目录一层）；`sub_path` 为隐藏路径时自动包含隐藏项，`--include-hidden` 默认排除 `.git/`（除非 `sub_path` 明确指向 `.git`）。
- `pull` / `push` 以流式传输与 SHA-256 校验原子收发二进制或大文件：`pull` 省略 `local_path` 或传目录时按远端文件名保存，未传 `--force` 拒绝覆盖本地已有文件；`push` 受 `REMOTE_PROJECT_ROOT` 与 `--sha256` / `--create-only` 保护。
- `exec` / `job start` / `sudo` 的选项必须写在命令之前，命令前可加 `--`；`exec` 退出码透传远端命令，脚本需严格区分远端退出码与 ghosthand 报错时应使用 `--json`（失败时 stderr 输出 `ERROR [error_code]: ...` 且退出码非零）。
- 含空格、分号或引号的单条命令参数用 `exec --argv -- ...`；多行或非 ASCII shell 脚本优先用 `exec --from-file` / `job start --from-file`（别名 `--script-file`，自动去 BOM 并将 CRLF 转为 LF），也可用 `--stdin`。
- `exec` 与 `output`/`job status` 分页按行边界对齐（仅单行超限时按字符回退）；输出截断时会提示 `omitted=<start>..<end>` 与 `ghosthand output <output_id> [--stream stderr] --omitted-only`（只读中间省略段、不重复已显示的头尾；`--length` 默认 `8000`，最高可设到 `SSH_MAX_OUTPUT_CHARS`，默认 `20000`）。若当前 Agent 宿主会在低于 20KB 时截断输出，可在 `.ghosthand.env` 调低 `SSH_MAX_OUTPUT_CHARS` 或按次传 `exec --max-output-chars <N>`（`>= 100` 且受限于 `SSH_MAX_OUTPUT_CHARS`），仍会缓存前 200k 字符供 `output --omitted-only` 续读。
- 长耗时任务用 `job start`，配合 `job list`、`job status`、`job kill`、`job prune` 管理（绝不删运行中任务）。

## PowerShell 传参范式
多行文本、复杂引号或非 ASCII 内容不要直接拼进普通命令行参数；在 Windows PowerShell 5.1 中执行多行或含中文的 shell 脚本优先使用 `--from-file`：
```powershell
ghosthand write src/config.py --sha256 $sha --from-file .\tmp\config.py
ghosthand patch src/settings.py --sha256 $sha --edits-file .\tmp\edits.json
'[{"old_text": "DEBUG = True", "new_text": "DEBUG = False"}]' | ghosthand patch src/settings.py --sha256 $sha --stdin
ghosthand exec --from-file .\tmp\run.sh --timeout 300
ghosthand exec --argv -- python3 -c "import sys; print(sys.argv[1:])" "a b" "c;d"
```
- `--edits-file` / `--stdin` 补丁格式为 JSON 数组：`[{"old_text": "...", "new_text": "..."}]`，每个 `old_text` 必须在文件中恰好匹配一次。
- Windows PowerShell 5.1 管道默认按 ASCII 编码且会在末尾追加换行：用 `--stdin` 传非 ASCII 内容前先执行 `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)`；逐字节精确的文件内容或非 ASCII 脚本请用 `--from-file`。临时文件用完删除，不要提交。

## 安全边界
- 禁止读取、回显、记录或提交 `.ghosthand.env`、`.env`、私钥与口令。
- `ghosthand sudo -- /abs/path args...` 仅在用户级 `config.toml` 已允许且确需 root 时使用（未启用时 `SUDO_DISABLED` 会给出确切 `config.toml` 路径）；每次都会弹出 Windows 审批窗口，由用户本人核对并输入密码，绝不在命令、参数或对话中传递密码。
- 出现 `process_state=unknown`、超时或连接中断时，先用只读命令核查远端实际状态再决定是否重试；`job start`、写入、`push` 与提权操作不要自动重试。
- 完整参数见 `ghosthand <command> --help`；修改 `.ghosthand.env` 或 `~/.ssh/config` 后 Daemon 会自动重建会话，也可执行 `ghosthand daemon reload`，用 `ghosthand daemon status` 查看状态。
