---
name: ghosthand
description: 通过 ghosthand CLI 操作位于远端 SSH 主机或本机 WSL 中的项目。当工作目录或其上级目录存在 .ghosthand.env，或 AGENTS.md 说明源码位于远端 / WSL 时使用，用于浏览、搜索、读写、补丁、执行命令、后台任务与审批提权。
---

# Ghosthand 远端项目操作

## 触发与定位
- 当前目录或上级目录存在 `.ghosthand.env`：真实源码与运行环境位于 `REMOTE_PROJECT_ROOT`（远端 Linux 或本机 WSL），本地目录只是控制入口，不要在本地查找或修改源码。
- 远端路径一律使用相对 `REMOTE_PROJECT_ROOT` 的 POSIX 路径（如 `src/app.py`），不要使用 Windows 路径、绝对路径或 `..`。
- `ghosthand` 自动向上查找 `.ghosthand.env`，也可用 `-C <本地项目目录>` 指定；首次调用会在后台拉起本地 Daemon 并复用连接。

## 核心工作流
```shell
ghosthand ls [path]
ghosthand search "literal text" [sub_path]
ghosthand read src/app.py -n --start-line 1
ghosthand patch src/app.py --sha256 <sha256> --old "old text" --new "new text"
ghosthand patch src/app.py --sha256 <sha256> --old "DEBUG = True" --delete
ghosthand write docs/new.md --create-only --from-file ./new.md
ghosthand exec --cwd . --timeout 120 -- pytest -q
ghosthand exec --argv -- python3 -c "import sys; print(sys.argv[1:])" "a b" "c;d"
ghosthand job start -- make build
ghosthand job list --state all
ghosthand job status <job_id> --tail-lines 50
ghosthand job prune --keep 20
```
- 修改前先 `read` 取得首行输出的 `sha256`（加 `-n` 显示 1-based 行号），再 `patch` / `write --sha256`；返回 `SHA256_CONFLICT` 时重新读取后再改。
- `read --start-line N` 默认读取 200 行窗口（`--end-line` 可选），仅读取 32 MiB 以内的 UTF-8 文本（超出报 `FILE_TOO_LARGE`，含 NUL 报 `BINARY_FILE`，非 UTF-8 报 `NON_UTF8_FILE`）；CRLF/混合行尾文件会在首行标注 `eol=crlf` 或 `eol=mixed`。
- `search` 当 `sub_path` 指向隐藏目录/文件（如 `.github/`）时自动包含隐藏项，并对超长行截断；`--old` / `--new` / `--content` 可直接接收以 `-` 开头的值，删除单段文本可用 `patch --old ... --delete`。
- `exec` / `job start` / `sudo` 的选项必须写在命令之前，命令前可加 `--`；`exec` 退出码透传远端命令。
- 需传递含空格、分号或引号的单条命令参数时用 `exec --argv -- ...`（逐词 POSIX 转义）；需管道、重定向或多行 shell 脚本时用 `--stdin`。
- 输出被截断并给出 `output_id` 时，用 `ghosthand output <output_id> [--stream stderr] --offset <next_offset>` 分页读取。
- 长耗时构建或测试用 `job start`，用 `job list` 查看项目任务、`job status` 轮询、`job kill` 终止、`job prune` 清理已结束记录（绝不删运行中任务）。
- 需要结构化结果时加 `--json`；失败时 stderr 输出 `ERROR [error_code]: ...` 且退出码非零。

## PowerShell 传参范式
多行文本、复杂引号或非 ASCII 内容不要直接拼进普通命令行参数：单条命令含特殊字符优先用 `--argv -- ...`，shell 管道/脚本或多行文本改用本地文件或 `--stdin`：
```powershell
ghosthand write src/config.py --sha256 $sha --from-file .\tmp\config.py
ghosthand patch src/settings.py --sha256 $sha --edits-file .\tmp\edits.json
ghosthand patch src/settings.py --sha256 $sha --old "DEBUG = True" --delete
'[{"old_text": "DEBUG = True", "new_text": "DEBUG = False"}]' | ghosthand patch src/settings.py --sha256 $sha --stdin
ghosthand exec --argv -- python3 -c "import sys; print(sys.argv[1:])" "a b" "c;d"
'cd build && make -j4 2>&1 | tail -n 50' | ghosthand exec --stdin --timeout 300
```
- `--edits-file` / `--stdin` 补丁格式为 JSON 数组：`[{"old_text": "...", "new_text": "..."}]`，每个 `old_text` 必须在文件中恰好匹配一次（失败会报实际命中次数）。
- Windows PowerShell 5.1 管道默认按 ASCII 编码且会在末尾追加换行：传非 ASCII 内容前先执行 `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)`；需要逐字节精确的文件内容时使用 `--from-file`。
- 临时文件放在本地临时目录，用完删除，不要提交。

## 安全边界
- 禁止读取、回显、记录或提交 `.ghosthand.env`、`.env`、私钥与口令。
- `ghosthand sudo -- /abs/path args...` 仅在用户级 `config.toml` 已允许且确需 root 时使用（未启用时 `SUDO_DISABLED` 会给出确切 `config.toml` 路径）；每次都会弹出 Windows 审批窗口，由用户本人核对并输入密码，绝不在命令、参数或对话中传递密码。
- 出现 `process_state=unknown`、超时或连接中断时，先用只读命令核查远端实际状态再决定是否重试；`job start`、写入与提权操作不要自动重试。
- 完整参数见 `ghosthand <command> --help`；修改 `.ghosthand.env` 或 `~/.ssh/config` 后 Daemon 会自动重建会话，也可执行 `ghosthand daemon reload`，用 `ghosthand daemon status` 查看会话状态与 `config.toml` 报错。
