---
name: ghosthand
description: 通过 ghosthand CLI 操作位于远端 SSH 主机或本机 WSL 中的项目。当工作目录或其上级目录存在 .ghosthand.env，或 AGENTS.md 说明源码位于远端 / WSL 时使用，用于浏览、搜索、读写、补丁、传输、执行命令、后台任务与审批提权。
---

# Ghosthand 远端项目操作

## 触发与定位
- 当前目录或上级目录存在 `.ghosthand.env`：真实源码与运行环境位于 `REMOTE_PROJECT_ROOT`（远端 Linux 或本机 WSL），本地目录只是控制入口，不要在本地查找或修改源码。
- 相对路径基于 `REMOTE_PROJECT_ROOT` 解析（仍阻止 `..` 与符号链接越界）；默认也允许在 `ls`/`read`/`search`/`pull`/`write`/`patch`/`push` 与 `--cwd` 中使用显式绝对 POSIX 路径（如 `/etc/caddy/Caddyfile`，无 `..`、`\`、`\0`，受远端 Linux 用户权限约束；`write`/`patch`/`push` 均拒绝目标符号链接、原子替换并尽力保留原属主与权限，其中 `patch` 强制要求 `--sha256`，`write`/`push` 仅在显式传入 `--sha256`/`--create-only` 时启用防覆盖校验）。若 `.ghosthand.env` 配置了 `SSH_RESTRICT_TO_ROOT=1`、`SSH_READONLY_ROOTS` 或 `SSH_WRITABLE_ROOTS`，则工具路径与 `--cwd` 受限：项目内请使用相对路径，显式绝对路径须命中对应白名单根目录（不构成命令执行沙箱）。
- `ghosthand` 自动向上查找 `.ghosthand.env`，也可用 `-C <本地项目目录>` 指定；首次调用会在后台拉起本地 Daemon 并复用连接（Windows 下优先尝试 `CREATE_BREAKAWAY_FROM_JOB` 脱离外层 Job Object 保持常驻，被宿主禁止时自动回退；若严格沙箱在每次命令结束后回收子进程，可由用户在外部终端预启动 `ghosthand daemon start` 或 `ghosthand daemon run` 保持 SSH 会话常热）。

## 核心工作流
```shell
ghosthand info
ghosthand ls [path]
ghosthand search "literal" [sub_path...] [-E] [-i] [-g "*.py" -g "!tests/**"]
ghosthand search -e "--flag" src a.py
ghosthand read src/app.py -n --start-line 1
ghosthand read logs/app.log --tail-lines 200
ghosthand patch src/app.py --sha256 <sha256> --old "old text" --new "new text"
ghosthand patch src/app.py --sha256 <sha256> --old-b64 <b64> --new-b64 <b64>
ghosthand patch src/app.py --sha256 <sha256> --old "DEBUG = True" --delete
ghosthand write docs/new.md --create-only --from-file ./new.md
ghosthand pull <remote_path> [local_path] [--force]
ghosthand push <local_path> <remote_path> [--sha256 <sha256> | --create-only]
ghosthand exec --cwd . --timeout 120 [--max-output-chars 8000] [--merge-stderr] -- pytest -q
ghosthand exec --from-file ./run.sh --timeout 300
ghosthand exec --input-file ./payload.json -- python3 -c "import sys, json; print(len(json.load(sys.stdin)))"
ghosthand exec -- "echo hi | wc -l"
ghosthand exec -- sh -c 'ps aux | grep -iE "a|b"'
ghosthand exec --shell -- ls -la '|' head -n 5
ghosthand output <output_id> [--stream stderr] --omitted-only [--length 16000]
ghosthand job start -- make build
ghosthand job list --state all
ghosthand job status <job_id> --tail-lines 50
ghosthand job prune --keep 20
```
- `info` 单次只读往返探测远端主机（`hostname`/`user`/`uid`/`gid`/`is_root`/`os`/`kernel`/`shell`）、解析后 `root`（及 `configured_root`）与可写性（`root_exists`/`root_writable`）、路径策略、`sudo_enabled`、`output_limit` 与可用工具（`rg`/`git`/`python3`/`sudo`），WSL 模式额外返回 `wsl_distro`。
- 修改前先 `read` 取得首行 `sha256`（加 `-n` 显示 1-based 行号），再 `patch` / `write --sha256` / `push --sha256`；返回 `SHA256_CONFLICT` 时重新读取后再改。
- `read --start-line N` 默认读取 200 行窗口（`--end-line` 可选），仅读取 32 MiB 以内的 UTF-8 文本（超出报 `FILE_TOO_LARGE`，含 NUL 报 `BINARY_FILE`，非 UTF-8 报 `NON_UTF8_FILE`）；非 LF 文件首行标注 `eol=crlf`/`eol=mixed`。查看大日志或大文件末尾用 `--tail-lines N`（1..100000，反向扫描最多 4 MiB）或 `--tail-bytes N`（1..4 MiB）：两者互斥且不可与 `--start-line`/`--end-line`/`-n` 混用，以偏移读取绕过 32 MiB 限制、容错 UTF-8 解码（跳过截断续字节，仍拒 `BINARY_FILE`）、返回 `mode=tail` 与 `sha256=none`（不可用于 `patch`），受 `output_limit` 截断时优先保留最新末尾内容。
- `search` 默认精确大小写字面量搜索；`-E`/`--regex` 启用正则，`-i`/`--ignore-case` 忽略大小写，`-g`/`--glob` 可重复指定过滤（`!` 排除，拒绝 `..`），在 `rg` 与回退 `git grep` 下均遵循忽略规则，并自动探测低版本 `rg`（`<13` 省去 `--no-require-git`、`<0.8.1` 省去 `--no-config`）与 `git grep`（`<2.19` 省去 `--no-column`），无额外 SSH 往返。支持传入多个位置 `sub_path`（省略时默认 `.`；MCP/Daemon 除兼容 `sub_path` 外新增互斥的 `paths` 列表），以 `-` 开头的模式可用 `-e`/`--pattern` 或 `--` 传入。`sub_path` 直接限定遍历起点而不扫描整个根目录（单文件仅检查其父目录一层）；`sub_path` 为隐藏路径时自动包含隐藏项，`--include-hidden` 默认排除 `.git/`（除非 `sub_path` 明确指向 `.git`）。
- `pull` / `push` 以流式传输与 SHA-256 校验原子收发二进制或大文件：`pull` 省略 `local_path` 或传目录时按远端文件名保存，未传 `--force` 拒绝覆盖本地已有文件；`push` 支持 `--sha256` / `--create-only` 保护及项目内或允许的绝对路径。
- `-C` 与 `--json` 可写在子命令前后，但 `exec` / `job start` / `sudo` 的所有选项必须写在远端命令（及 `--`）之前；`exec` 退出码透传远端命令，脚本需严格区分远端退出码与 ghosthand 报错时应使用 `--json`（失败时 stderr 输出 `ERROR [error_code]: ...` 且退出码非零）。
- `exec` / `job start` 参数规则：单个位置参数默认按远端 shell 字符串执行（除非传 `--argv`）；多个位置参数默认按 argv 模式逐词 POSIX 引用（`shlex.join`），避免 PowerShell/bash 引号丢失；需多词拼成 shell 命令时显式传 `--shell`。默认分离 stdout/stderr 且 CLI 先刷新 stdout 再输出 stderr；`exec` 需要远端按时间顺序合并输出（`2>&1`）时传 `--merge-stderr`（不适用于 `job start` 或 `sudo`）。
- `exec` 独立标准输入数据：传给远端命令的数据流使用 `--input TEXT`、`--input-b64 BASE64`、`--input-stdin`、`--input-stdin-b64` 或 `--input-file LOCAL_PATH`（五者互斥；`--input-stdin`/`--input-stdin-b64` 不可与命令侧 `--stdin`/`--stdin-b64` 同用）。`--stdin`/`--stdin-b64` 仅用于提供 Shell 命令本身，若同时附带命令参数会报错并提示改用 `--input-stdin`/`--input-stdin-b64`。
- `exec` 与 `output`/`job status` 分页按行边界对齐（仅单行超限时按字符回退）：`exec` 仅在输出被截断时于 `stdout` 首行之前额外打印 `[truncated ... output_id=...]` 并在底部保留 `[exit_code=...]`（未截断且 `exit_code=0` 时保持纯原始 `stdout`）；`output` 与 `job status` 均在正文前首行打印 `# ...` 摘要头（并在底部保留 `[...]`），确保外层终端尾部截断不会丢失 `output_id`、`next_offset` 或 `state`。截断提示中的 `omitted=<start>..<end>` 可用 `ghosthand output <output_id> [--stream stderr] --omitted-only` 只读中间省略段（`--length` 默认 `8000`，最高到 `SSH_MAX_OUTPUT_CHARS`，默认 `20000`），后续页传 `--offset <next_offset>` 直到 `next_offset` 为空/EOF；`job status` 可对照 `available_chars` 与任务状态续页轮询。若当前 Agent 宿主会在低于 20KB 时截断输出，可在 `.ghosthand.env` 调低 `SSH_MAX_OUTPUT_CHARS` 或按次传 `exec --max-output-chars <N>`（`>= 100` 且受限于 `SSH_MAX_OUTPUT_CHARS`），仍会缓存前 200k 字符供 `output --omitted-only` 续读。Daemon 模式下 `output_id` 缓存在 `state_dir()/outputs/<project_hash>/` 落盘（去 ANSI 与凭据脱敏后原子 `0600` 写入，按项目隔离、8 条 FIFO 上限、1 小时 TTL），跨 Daemon 重启、`daemon reload` 或 Windows Job Object 回收后仍可直接分页读取而无需重开 SSH。
- 长耗时任务用 `job start`，配合 `job list`、`job status`、`job kill`、`job prune` 管理（绝不删运行中任务）。

## PowerShell 传参范式
在 Windows PowerShell（5.1 与 7）下，**任何包含 `$` 变量、Go 模板（`{{...}}`，如 `docker inspect -f`）、单双引号混用、`awk`/`jq` 或管道 `|` 的命令**，不要尝试内联引号转义，直接走 `--stdin-b64` 或 `--command-b64`；多行文本、复杂引号或非 ASCII 内容同样优先用零临时文件的 Base64 通道（Windows PowerShell 5.1 默认管道按 ASCII 编码且会追加换行），也可用 `--from-file` / `--edits-file` / `--input-file`：
```powershell
[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(@'
...中文或多行内容...
'@)) | ghosthand write docs/note.md --sha256 $sha --stdin-b64

[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(
  '[{"old_text": "旧文本", "new_text": "新文本"}]'
)) | ghosthand patch src/settings.py --sha256 $sha --stdin-b64

[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(@'
@@
 context
-old line
+new line
'@)) | ghosthand patch src/settings.py --sha256 $sha --unified --stdin-b64

$oldB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("旧文本"))
$newB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("新文本"))
ghosthand patch src/settings.py --sha256 $sha --old-b64 $oldB64 --new-b64 $newB64

[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(@'
docker inspect -f '{{.State.Status}}' app | awk '{print $1}'
'@)) | ghosthand exec --stdin-b64 --timeout 300

# 通过 --input-stdin-b64 向内联解释器（如 python3 -）直传标准输入数据/脚本
[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(@'
import sys
print("中文", len(sys.stdin.read()))
'@)) | ghosthand exec --input-stdin-b64 -- python3 -

ghosthand write src/config.py --sha256 $sha --from-file .\tmp\config.py
ghosthand patch src/settings.py --sha256 $sha --edits-file .\tmp\edits.json
ghosthand exec --from-file .\tmp\run.sh --timeout 300
```
- `write` 支持 `--stdin-b64` / `--content-b64 <B64>`（严格 ASCII Base64 解码为精确 UTF-8 字节，不加尾换行、不改写行尾）；`patch` 支持 `--stdin-b64` / `--edits-b64 <B64>`（JSON 数组 `[{"old_text": "...", "new_text": "..."}]`）、单处编辑 `--old-b64` / `--new-b64`（精确 UTF-8 字节、不去 BOM/不改行尾，可与 `--old`/`--new`/`--delete` 自由组合），以及 `--unified`（搭配 `--stdin`/`--stdin-b64`/`--edits-file`/`--edits-b64` 传入单文件 unified diff，支持标准 `@@ -a,b +c,d @@` 或简写 `@@` 头、自动将 CRLF 规范为 LF 以适配 PowerShell here-string、支持 `\ No newline at end of file`，免去多 hunk JSON 转义）；`exec` / `job start` 支持 `--stdin-b64` / `--command-b64 <B64>`（自动去 BOM 并将 CRLF 转为 LF，与 `--from-file` / `--script-file` 一致）；`exec` 的 `--input-b64` / `--input-stdin-b64` / `--input-file` 按精确 UTF-8 字节透传给远端命令标准输入。
- 使用普通 `--stdin` 传非 ASCII 内容前需先执行 `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)`；若创建了本地临时文件，用完删除，不要提交。

## 安全边界
- 禁止读取、回显、记录或提交 `.ghosthand.env`、`.env`、私钥与口令。
- `ghosthand sudo -- /abs/path args...` 仅在用户级 `config.toml` 已允许且确需 root 时使用（未启用时 `SUDO_DISABLED` 会给出确切 `config.toml` 路径）；每次都会弹出 Windows 审批窗口，由用户本人核对并输入密码，绝不在命令、参数或对话中传递密码。默认文本模式下，审批弹窗打开后 CLI 会向 `stderr` 输出 `[ghosthand] waiting for Windows sudo approval (timeout 120s)...`，批准后输出 `[ghosthand] sudo approved; running remote command...`；`--json` 模式下 `stderr` 保持纯 JSON（无纯文本提示）。
- 出现 `process_state=unknown`、超时或连接中断时，先用只读命令核查远端实际状态再决定是否重试；`job start`、写入、`push` 与提权操作不要自动重试。
- 完整参数见 `ghosthand <command> --help`；修改 `.ghosthand.env` 或 `~/.ssh/config` 后 Daemon 会自动重建会话，也可用 `ghosthand daemon start|status|reload|stop|run` 管理后台或前台 Daemon。
