---
name: ghosthand
description: 通过 ghosthand CLI 操作远端 SSH 主机或本机 WSL 目标。当工作目录或上级存在 .ghosthand.env，或 AGENTS.md 说明使用 ghosthand 时启用，支持远端工作区（remote-workspace）与本地开发远端运维（ops-target），用于探测、浏览、搜索、读写、补丁、同步传输、命令执行、后台任务与审批提权。
---

# Ghosthand 远端项目速查

## 定位与路径
- 先用 `ghosthand info` 确认目标与工作模式（`mode`）：
  - `remote-workspace`（默认）：源码与运行环境位于远端 Linux 或本机 WSL 的 `REMOTE_PROJECT_ROOT`，本地仅作控制入口，不要在本地查找或修改源码。
  - `ops-target`（`.ghosthand.env` 设 `GHOSTHAND_MODE=ops-target`，或本地目录即源码仓库 / `AGENTS.md` 明确远端仅作部署运维目标）：正常在本地开发修改源码，用 `ghosthand sync`/`push`/`exec`/`stat` 等完成远端部署与运维。
- 默认允许相对 `REMOTE_PROJECT_ROOT` 的 POSIX 路径及显式绝对 POSIX 路径（如 `/etc/caddy/Caddyfile`）；启用白名单时项目内用相对路径，显式绝对路径须命中对应白名单根目录。
- 首次调用自动在后台拉起本地 Daemon 复用连接（沙箱每次回收子进程时可在外部终端预启动 `ghosthand daemon start`）。

## 高频命令速查
```shell
ghosthand info
ghosthand stat <path> [--no-sha256] [--json]
ghosthand ls [path]
ghosthand search "literal" [sub_path...] [-E] [-i] [-g "*.py" -g "!tests/**"]
ghosthand search -e "--flag" src app.py
ghosthand read src/app.py -n --start-line 1
ghosthand read src/a.py src/b.py --max-chars 12000
ghosthand read logs/app.log --tail-lines 200
ghosthand patch src/app.py --sha256 <sha256> --old "old text" --new "new text"
ghosthand patch src/app.py --sha256 <sha256> --old "DEBUG = True" --delete
ghosthand patch src/app.py --sha256 <sha256> --unified --stdin
ghosthand write docs/new.md --create-only --from-file ./new.md
ghosthand pull <remote_path> [local_path] [--force] [--progress | --no-progress]
ghosthand push <local_path> <remote_path> [--sha256 <sha256> | --create-only | --force | --overwrite] [--mode 0644] [--progress | --no-progress]
ghosthand sync <local_dir> <remote_dir> [--delete] [--dry-run] [--exclude GLOB]... [--chown USER:GROUP] [--mode 0644] [--concurrency 4] [--progress | --no-progress]
ghosthand exec --cwd . --timeout 120 [--max-output-chars 8000] [--merge-stderr] -- pytest -q
ghosthand exec --shell -- ls -la '|' head -n 5
ghosthand exec --input-stdin -- python3 -c "import sys; print(len(sys.stdin.read()))"
ghosthand output <output_id> [--stream stderr] --omitted-only [--offset <next_offset>]
ghosthand job start -- make build
ghosthand job status <job_id> --tail-lines 50
ghosthand job list --state all
ghosthand job prune --keep 20
```

## 核心规则与红线
- 探测与防覆盖：`ghosthand stat` 查元数据、属主（`uid=995(user)`）与哈希（免哈希加 `--no-sha256`）。修改前先 `read`/`stat` 取 `sha256`（批量用 `read f1 f2`，`--tail-lines` 无哈希），再 `patch`/`write --sha256`/`push --sha256`；覆盖用 `push --force`；目录同步用 `sync`（先 `--dry-run`，慎用 `--delete`；按 `created->updated->deleted` 提交，SSH 流式加速/回退 `--concurrency`）。
- 权限与进度：新文件默认 `0644`（`sync` 保留 `0755`，覆盖保留原权限与属主，支持 `--mode`）；进度按 IEC 单位输出到 `stderr`（`--json`/`--no-progress` 静默）。
- 截断续读：单流输出默认上限 `12000` 字符（可用 `SSH_MAX_OUTPUT_CHARS` 或 `exec --max-output-chars` 调整）；截断时用 `ghosthand output <id> [--stream stderr] --omitted-only` 续读省略段。
- `exec` 选项与输入分离：所有选项须写在远端命令（及 `--`）之前；`--stdin` / `--stdin-b64` 传命令脚本，`--input` / `--input-stdin` / `--input-stdin-b64` / `--input-file` / `--input-b64` 传命令标准输入。
- `patch --unified` 与 Shell：`--unified` 自动将 CRLF 转为 LF，仅适用于远端 LF 文件（`eol=crlf` 请用 JSON 编辑或 `--old-b64`/`--new-b64`）。`exec` 与 `job start` 均优先使用远端登录 Shell（`$SHELL`，回退 `/bin/sh`）；单参数按 shell 执行，多参数按 argv 引用（拼语句加 `--shell`）。
- 安全红线：严禁读取、回显、记录或提交 `.ghosthand.env`、`.env`、私钥与口令；`ghosthand sudo -- /abs/path args...` 走 Windows 桌面人工审批，绝不在命令或对话中传密码；`process_state=unknown`、超时或断线时先只读核查，禁止自动重试写入、`push`、`sync`、`job start` 或提权。

## Windows PowerShell 分层传参
- 纯 ASCII 复杂命令或 PowerShell 7（`pwsh`）：含 `$`、`{{...}}`、引号、`awk`/`jq` 或管道 `|` 的命令与 unified diff，直接走 `@' ... '@ | ghosthand exec --stdin` 或 `patch ... --unified --stdin`（自动去 BOM 并规范 CRLF 为 LF；`pwsh` 默认 UTF-8 无 BOM）：
```powershell
@'
docker inspect -f '{{.State.Status}}' app | awk '{print $1}'
'@ | ghosthand exec --stdin --timeout 120

@'
@@
 context
-old line
+new line
'@ | ghosthand patch src/app.py --sha256 $sha --unified --stdin
```
- Windows PowerShell 5.1（`powershell.exe`）传非 ASCII，或 `write` / `exec --input-*` 需精确字节/无尾换行时：用 `--stdin-b64`（或 `--old-b64`/`--new-b64`、`--content-b64`、`--edits-b64`、`--command-b64`）或 `--from-file` / `--edits-file` / `--input-file`：
```powershell
[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(@'
中文或多行精确内容
'@)) | ghosthand write docs/note.md --sha256 $sha --stdin-b64

[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(@'
import sys; print("中文", len(sys.stdin.read()))
'@)) | ghosthand exec --input-stdin-b64 -- python3 -

$oldB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("旧文本"))
$newB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("新文本"))
ghosthand patch src/settings.py --sha256 $sha --old-b64 $oldB64 --new-b64 $newB64
```

## 进阶参考
工作模式、白名单、`stat`/`sync`/权限与进度、低版本 `rg`/`git` 兼容、Daemon/缓存落盘、批量 `read` 预算详见同目录 `REFERENCE.md` 或 `ghosthand <command> --help`。
