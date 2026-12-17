---
name: ghosthand
description: 通过 ghosthand CLI 操作位于远端 SSH 主机或本机 WSL 中的项目。当工作目录或其上级目录存在 .ghosthand.env，或 AGENTS.md 说明源码位于远端 / WSL 时使用，用于浏览、搜索、读写、补丁、传输、执行命令、后台任务与审批提权。
---

# Ghosthand 远端项目速查

## 定位与路径
- 目录或上级存在 `.ghosthand.env`（或传 `-C <本地目录>`）时，真实源码与运行环境位于远端 Linux 或本机 WSL 的 `REMOTE_PROJECT_ROOT`；本地仅作控制入口，不要在本地查找或修改源码。
- 默认允许相对 `REMOTE_PROJECT_ROOT` 的 POSIX 路径及显式绝对 POSIX 路径（如 `/etc/caddy/Caddyfile`）；若配置了路径白名单，项目内须用相对路径，显式绝对路径须命中对应白名单根目录。
- 首次调用自动在后台拉起本地 Daemon 复用连接（若宿主沙箱每次回收子进程，可在外部终端预启动 `ghosthand daemon start`）。

## 高频命令速查
```shell
ghosthand info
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
ghosthand pull <remote_path> [local_path] [--force]
ghosthand push <local_path> <remote_path> [--sha256 <sha256> | --create-only]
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
- 改前先 `read` 取 `sha256`：多文件重构可用 `ghosthand read f1 f2 ...` 一次取回多个文件及各自 `sha256`（`--tail-lines` 无 `sha256`），再 `patch` / `write --sha256` / `push --sha256`；冲突时重读再改。
- 输出截断与续读：单流输出默认上限 `12000` 字符（可用 `SSH_MAX_OUTPUT_CHARS` 或 `exec --max-output-chars` 调整）；截断时用 `ghosthand output <id> [--stream stderr] --omitted-only` 续读省略段。
- `exec` 选项与输入分离：所有选项必须写在远端命令（及 `--`）之前；`--stdin` / `--stdin-b64` 传命令脚本，`--input` / `--input-stdin` / `--input-stdin-b64` / `--input-file` / `--input-b64` 传命令标准输入。
- `patch --unified` 行尾约束：自动将输入 CRLF 转为 LF，仅适用于远端 LF 文件；远端 `eol=crlf` 文件请用 JSON 编辑数组或 `--old-b64` / `--new-b64`。
- 登录 Shell：与 `exec` 一样，`job start` 优先使用远端登录 Shell（`$SHELL`，不可用时回退 `/bin/sh`）；单参数按 shell 字符串执行，多参数默认按 argv 逐词引用（拼 shell 语句加 `--shell`）。
- 安全红线：严禁读取、回显、记录或提交 `.ghosthand.env`、`.env`、私钥与口令；`ghosthand sudo -- /abs/path args...` 走 Windows 桌面人工审批，绝不在命令或对话中传密码；`process_state=unknown`、超时或断线时先只读核查，禁止自动重试写入、`push`、`job start` 或提权。

## Windows PowerShell 分层传参
- 纯 ASCII 复杂命令或 PowerShell 7（`pwsh`）：含 `$`、`{{...}}`、引号、`awk`/`jq` 或管道 `|` 的命令与 unified diff，直接用 `@' ... '@ | ghosthand exec --stdin` 或 `patch ... --unified --stdin`（CLI 自动去 BOM 并将命令/diff 的 CRLF 规范为 LF；`pwsh` 默认 UTF-8 无 BOM），无需 Base64：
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
- Windows PowerShell 5.1（`powershell.exe`）传非 ASCII，或 `write` / `exec --input-*` 需要精确字节/无尾换行时：再使用 `--stdin-b64`（或 `--old-b64`/`--new-b64`、`--content-b64`、`--edits-b64`、`--command-b64`）或 `--from-file` / `--edits-file` / `--input-file`（PS 5.1 也可先设 `$OutputEncoding = [Text.UTF8Encoding]::new($false)` 后走 `--stdin`）：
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
路径白名单、低版本 `rg`/`git` 兼容、Daemon/缓存落盘、批量 `read` 预算细节与完整参数详见同目录 `REFERENCE.md` 或 `ghosthand <command> --help`。
