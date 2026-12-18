# Ghosthand 进阶参考（REFERENCE）

本文补充同目录 `SKILL.md` 的工作模式、元数据探测、路径策略、批量读取预算、搜索兼容、命令流与缓存落盘、原子写入与目录同步、传输进度、后台任务及审批提权细则。

## 1. 环境探测、工作模式与路径隔离策略
- 工作模式（`GHOSTHAND_MODE`）：在 `.ghosthand.env` 中支持 `remote-workspace`（默认值，未配置时保持兼容：源码与运行环境位于远端 Linux / WSL，本地仅作控制目录）与 `ops-target`（本地为源码仓库、可正常在本地编辑开发，远端仅作部署、测试与运维目标；初始化时可传 `ghosthand init <ssh|wsl> --workspace-mode ops-target`）。
- `ghosthand info`（MCP `ssh_info`）：单次只读往返返回 `target`、`transport`（`ssh`/`wsl`）、`mode`（`remote-workspace`/`ops-target`）、`mode_explicit`（是否显式配置 `GHOSTHAND_MODE`）、解析后的 `root`（及符号链接解析前的 `configured_root`）、`root_exists`、`root_writable`、路径策略（`restrict_to_root`、`readonly_roots`、`writable_roots`）、`sudo_enabled`、`output_limit`、远端 `hostname`/`user`/`uid`/`gid`/`is_root`/`os`/`kernel`/`shell` 与工具可用性（`rg`/`git`/`python3`/`sudo`），WSL 模式额外返回 `wsl_distro`。当未显式配置 `GHOSTHAND_MODE` 且本地目录看起来是源码仓库（尤其是 `root=/`）时，会在文本输出末尾与 JSON `hint` 字段给出温和的 `ops-target` 配置提醒。
- `ghosthand stat <path> [--no-sha256] [--json]`（MCP `ssh_stat(rel_path, include_sha256=True)`）：轻量探测远端路径是否存在、类型（常规文件、目录、符号链接等）、字节大小、权限（mode）、数字及解析后的属主/属组（`uid`/`gid` 与 `user`/`group`，文本输出为 `uid=995(user) gid=994(group)`，SSH 侧单会话缓存且与哈希探测合并零额外往返，WSL 侧零额外开销）、修改时间及常规文件可选 `sha256`（传 `--no-sha256` 或 `include_sha256=False` 可跳过大文件哈希计算），无需把文件内容读入输出预算，适合在 `push`/`write`/`sync` 前快速校验远端状态、属主或二进制文件哈希。
- 默认路径规则：相对 POSIX 路径基于 `REMOTE_PROJECT_ROOT` 解析（在远端经 `realpath` 阻止 `..` 与符号链接越界）；`stat`、`ls`、`read`、`search`、`pull`、`write`、`patch`、`push`、`sync` 与 `--cwd` 默认也接受不含 `..`、`\`、`\0` 的显式绝对 POSIX 路径，实际边界由远端 Linux 用户权限决定。
- 白名单限制：当 `.ghosthand.env` 设置 `SSH_RESTRICT_TO_ROOT=1` 或配置了非空 `SSH_READONLY_ROOTS` / `SSH_WRITABLE_ROOTS`（JSON 绝对路径数组，`SSH_WRITABLE_ROOTS` 自动包含只读与 `--cwd` 权限）时，项目内文件必须使用相对路径；显式绝对路径必须命中对应操作的白名单根目录（`stat`/`ls`/`read`/`search`/`pull` 受只读白名单约束，`write`/`patch`/`push`/`sync`/`--cwd` 受可写白名单约束）。该策略仅校验工具路径与起始 `--cwd`，不对已执行 Shell 命令内部的文件访问构成沙箱。

## 2. `read` 行区间、尾部与多路径批量读取
- 单文件行区间（`ghosthand read <path> [--start-line N] [--end-line M] [-n]`）：默认读取 200 行窗口，要求 32 MiB 以内无 NUL 的严格 UTF-8 文本（超出报 `FILE_TOO_LARGE`，含 NUL 报 `BINARY_FILE`，非 UTF-8 报 `NON_UTF8_FILE`，目录报 `IS_A_DIRECTORY`）；首行返回全文件 `sha256`，非 LF 文件额外标注 `eol=crlf` 或 `eol=mixed`。
- 大文件尾部模式（`--tail-lines N` 1..100000，反向扫描最多 4 MiB；或 `--tail-bytes N` 1..4 MiB）：两者互斥，且不可与 `--start-line`、`--end-line`、`-n` 或多路径批量读混用。通过文件偏移读取绕过 32 MiB 限制，采用容错 UTF-8 解码（自动跳过偏移边界处的截断续字节，仍拒绝 `BINARY_FILE`），返回 `mode=tail` 与 `sha256=none`（不可用于 `patch`）；受输出上限截断时优先保留最新末尾内容。
- 多路径批量读取（`ghosthand read <path1> <path2> ... [--start-line N] [--end-line M] [-n] [--max-chars N]`，MCP `ssh_read_files(files, max_chars=None)`，其中 `files` 为 1–20 个 `{"path": "...", "start_line": 1, "end_line": null}` 对象，`max_chars >= 100` 且受 `SSH_MAX_OUTPUT_CHARS` 封顶）：
  - 单次请求按输入顺序整理结果（SSH 侧有界并发读取），每个成功条目均返回各自的全文件 `sha256`（适合多文件重构前一次性取锁）。
  - 整批共享总字符预算：默认等于 `SSH_MAX_OUTPUT_CHARS`（默认 `12000`），可通过 `--max-chars` / `max_chars` 按次调整（下限 `100`，上限不超过 `SSH_MAX_OUTPUT_CHARS`）；命中预算截断时按行边界对齐（仅首行超出预算时回退按字符切分）。
  - 校验与容错边界：非法参数（空列表、超过 20 个文件、非法行号/`max_chars` 或静态路径格式错误）整批报 `INVALID_ARGUMENT` / `PATH_OUTSIDE_ROOT`；运行时单个路径报错（如 `PATH_NOT_FOUND`、`BINARY_FILE`、`PERMISSION_DENIED`）仅在该条目的 `ok=false` / `error_code` / `message` 与顶层 `failed` 中记录（MCP 顶层 `isError=false`；CLI 在 `stdout` 输出全部条目并在 `failed > 0` 时退出码 1），其余路径照常返回；总预算耗尽时，当前或后续条目会标记 `budget_exhausted=true` 并保留 `sha256` 元数据，可调高 `--max-chars` 或单独读取。

## 3. `search` 忽略规则与旧版工具兼容
- 模式与过滤：默认大小写敏感字面量匹配；`-E`/`--regex` 启用正则，`-i`/`--ignore-case` 忽略大小写，`-g`/`--glob` 可重复传入（`!` 前缀排除，拒绝含 `..` 的 glob）。以 `-` 开头的搜索词或 glob 可直接跟在 `-e`/`--pattern`、`-g`/`--glob` 后（无需写成 `=`），搜索词也可置于 `--` 之后。
- 多路径与隐藏项：CLI 支持零或多个位置 `sub_path`（默认 `.`；MCP/Daemon 支持与非默认 `sub_path` 互斥的 `paths` 列表），直接限定遍历起点而不扫描整个 `REMOTE_PROJECT_ROOT`（单文件仅检查其父目录一层）。`sub_path` 指向隐藏路径时自动包含隐藏项；`--include-hidden` 默认仍排除 `.git/`（除非 `sub_path` 明确指向 `.git`）。
- 低版本 `rg` / `git grep` 自动兼容：优先使用 `rg`，缺失时回退 `git grep`，两者均遵循忽略规则；远端在同一命令内自动探测旧版 `rg`（`<13` 省去 `--no-require-git`、`<0.8.1` 省去 `--no-config`）与旧版 `git grep`（`<2.19` 省去 `--no-column`），无需额外 SSH 往返。

## 4. `exec` 参数模式、流控制、中断清理与 `output_id` 持久化缓存
- 选项位置与输出行尾：`-C` 与 `--json` 可写在子命令前后，但 `exec`、`job start`、`sudo` 的所有选项必须写在远端命令（及 `--`）之前。`exec` 与 `sudo` 透传远端退出码（脚本需严格区分远端退出码与 ghosthand 报错时请传 `--json`）。Windows 下 CLI 按原始 LF 输出 `stdout`/`stderr`，不做 `\r\n` 转换，避免产生 `\r\r\n`。前台 `exec` 在超时或客户端中断（如 Windows Ctrl+C）时会触发远端 `setsid` 进程组 `TERM` -> `KILL` 回收，避免遗留孤儿进程。
- Shell 与 argv 解析：优先使用远端用户登录 Shell（`$SHELL`，不可用时回退 `/bin/sh`）。传入单个位置参数时默认作为 shell 字符串执行（传 `--argv` 则按单词引用）；传入 2 个及以上位置参数时默认按 `shlex.join` 逐词安全引用（避免本机 Shell 吃掉引号），确需把多词拼成远端 shell 语句时显式传 `--shell`。`--stdin`、`--stdin-b64`、`--command-b64`、`--from-file`/`--script-file` 均自动去除 UTF-8 BOM 并将 CRLF 转为 LF。
- 独立标准输入数据：`--input`（可直接跟 `-` 开头文本）、`--input-b64`、`--input-stdin`、`--input-stdin-b64`、`--input-file` 五者互斥，用于向远端进程喂入标准输入（`--input-stdin*` 不可与传命令本身的 `--stdin*` 同时使用；同时传 `--stdin*` 与位置命令参数会直接报 `INVALID_ARGUMENT`）。其中 `--input-b64`、`--input-stdin-b64`、`--input-file` 按精确 UTF-8 字节透传，不改行尾。
- 流分离与合并：默认分离 `stdout` 与 `stderr`（CLI 先刷新 `stdout` 再写 `stderr`）；需要远端按时间顺序合并输出（`2>&1`）时向 `exec` 传 `--merge-stderr`（在 PGID 握手完成后合并，不适用于 `job start` 或 `sudo`）。
- 截断首行句柄与落盘分页：
  - 单流默认上限 `SSH_MAX_OUTPUT_CHARS=12000`（可按次传 `exec --max-output-chars N`，`N >= 100` 且不超过 `SSH_MAX_OUTPUT_CHARS`）。
  - `exec` 未截断且 `exit_code=0` 时保持纯原始 `stdout`；发生截断时在 `stdout` 首行之前打印 `[truncated ... output_id=...]` 并在底部打印 `[exit_code=...]`。`output` 与 `job status` 始终在正文前首行打印 `# ...` 分页/状态头（底部同步保留 `[...]`），防止宿主尾部截断丢失句柄或 `next_offset`。
  - 分页按行边界对齐（仅单行超预算时按字符切分）。用 `ghosthand output <output_id> [--stream stderr] --omitted-only [--length 8000]` 只读中间省略段，后续页传 `--offset <next_offset>` 直至 `next_offset=eof`。
  - 单流最多缓存前 200,000 个去 ANSI、折叠 CR 且凭据脱敏后的字符。Daemon 模式下按规范化本地项目根目录隔离落盘于 `state_dir()/outputs/<project_hash>/<output_id>.json`（原子 `0600` 写入、8 条 FIFO 上限、1 小时 TTL），跨 Daemon 重启、`daemon reload`、空闲退出或 Windows Job Object 回收后仍可直接从本地磁盘分页读取，且无后台 Daemon 运行时 `ghosthand output` 直接在当前进程读取磁盘缓存，无需拉起 Daemon 或重开 SSH/WSL 连接。

## 5. `patch`、`write`、`pull`、`push`、`sync` 覆盖、权限与进度心跳细则
- 原子写入与默认权限：`write`、`patch`、`push`、`sync` 均要求目标文件为常规文件、拒绝目标符号链接，通过同目录 `0600` 临时文件写入后原子重命名提交（WSL `/mnt/*` DrvFs 上若不支持硬链接与 `RENAME_NOREPLACE`，`--create-only` 会安全报错 `ATOMIC_UNSUPPORTED` 而非覆盖）。新建远端文件默认权限设为 `0644`（不再遗留临时文件的 `0600`）；覆盖已有常规文件时默认保留原 `uid`/`gid` 与原权限；`push` 与 `sync` 可传 `--mode 0644`（八进制权限）显式指定文件权限，未传 `--mode` 时 `sync` 会为本地带可执行位的文件保留 `0755`。
- 覆盖保护策略：`patch` 强制要求 `--sha256`；`write` 仅在显式传 `--sha256` 或 `--create-only` 时启用防覆盖校验。`push` 支持互斥的覆盖控制：`--sha256 <sha256>`（并发乐观锁）、`--create-only`（仅新建，已存在则拒绝）与 `--force` / `--overwrite`（显式允许覆盖远端已有常规文件）。`pull` 省略 `local_path` 或传目录时按远端文件名保存，未传 `--force` 拒绝覆盖本地已有文件。
- 目录同步（`ghosthand sync <local_dir> <remote_dir> [--delete] [--dry-run] [--exclude GLOB]... [--chown USER:GROUP] [--mode 0644] [--concurrency 4] [--progress | --no-progress]`，仅 CLI/Daemon）：比对本地与远端目录 SHA-256 增量传输变更文件，严格保证三阶段执行顺序——先全部 `created`（新建）→ 再全部 `updated`（覆盖）→ 最后 `deleted`（清理多余文件与空目录，仅大小写碰撞旧文件名在 `--delete` 下前置移除），避免前端静态站覆盖入口文件时出现短暂 404。多文件 SSH 同步在远端有 `python3` 时优先走单通道二进制流式传输（`dir_fd` 锚定防目录替换、原子替换前就地 `fchown`/`fchmod` 消除权限窗口、变更属主自动剥离继承 setuid/setgid）；无 `python3`/单文件/WSL 时自动回退到有界并发 SFTP（`--concurrency 1..16`，默认 `4`；WSL 保持串行以保护共享管道），并在 `--json` 中返回 `transfer_mode`（`stream` / `sftp` / `none`）。`--exclude` 可重复传入忽略规则，`--dry-run` 仅预览计划变更（且支持断连取消），`--delete` 删除远端多余文件（执行前务必先 `--dry-run` 核验），`--chown USER:GROUP` 按需设置属主。
- 单文件流水线与统一 IEC 进度：`pull`、`push` 在 SSH SFTP 大文件传输时自动启用 6 路滑动窗口分片流水线（保持 `.tmp` 原子替换与按序 SHA-256 校验），显著提升跨国高 RTT 链路吞吐。`pull`、`push`、`sync` 进度心跳与 `sync`/`job list` 摘要统一使用自适应 IEC 二进制单位（`B`/`KiB`/`MiB`/`GiB` 及 `B/s`/`KiB/s`/`MiB/s`/`GiB/s`），默认向 `stderr` 节流输出（传 `--progress` 显式开启；`--no-progress` 与 `--json` 模式始终静默）。
- `patch` 编辑格式：
  - 单处编辑：`--old` / `--old-b64` 搭配 `--new` / `--new-b64` / `--delete`（可自由混搭，`--old`/`--new` 支持直接传 `-` 开头值；`--old-b64`/`--new-b64` 保留精确 UTF-8 字节、不去 BOM、不改行尾）。
  - 多处 JSON 编辑：`--stdin` / `--stdin-b64` / `--edits-file` / `--edits-b64` 传入 `[{"old_text": "...", "new_text": "..."}]`（按顺序依次要求唯一精确匹配，失配报 `PATCH_MATCH_FAILED` 并提示命中次数与行尾差异）。
  - 单文件 Unified Diff：加 `--unified` 解析标准 `@@ -a,b +c,d @@` 或简写 `@@` hunk（空上下文行须保留前导空格，支持 `\ No newline at end of file`）。输入中的 CRLF 会自动规范为 LF，因此 `--unified` 仅适用于远端 LF 文件；远端 `eol=crlf` 文件请用 JSON 编辑数组或 `--old-b64`/`--new-b64`。
- `write` 精确字节：`write --content` 支持直接传 `-` 开头文本，精确控制末尾换行或行尾优先用 `--stdin-b64`、`--content-b64` 或 `--from-file`（PowerShell 文本管道 `--stdin` 会在末尾追加换行）。

## 6. `job` 后台任务生命周期
- `ghosthand job start [--cwd DIR] -- <command>`：使用远端登录 Shell（`$SHELL`，不可用时回退 `/bin/sh`）在独立会话中启动后台监护进程，状态与合并脱敏日志保存在远端 `~/.ghosthand-jobs/`（目录 `0700`、文件 `0600`，日志保留前 256 KiB）。
- `ghosthand job status <job_id>`：支持 `--offset` / `--length` 增量续读，或 `--tail-lines N` 查看末尾 N 行（截断同样对齐行边界，不可与显式 `--offset`/`--length` 同用）；根据首行 `# job_id=... state=running|exited|killed|lost ... next_offset=... available_chars=...` 轮询。
- `ghosthand job kill <job_id>`：监护进程核验进程组身份（防 PID 复用）后发送 `TERM` -> `KILL`。
- `ghosthand job list [--state all|running|finished]` 与 `ghosthand job prune [--keep 20 | --older-than-days N | --all]`：管理历史任务，`job prune` 绝不删除运行中任务。WSL 模式下若触发 WSL2 空闲休眠或 `wsl --shutdown`，运行中任务会变为 `lost`。

## 7. `sudo` Windows 桌面审批与异常恢复
- 启用边界：CLI `sudo` 仅受用户级 `config.toml` 控制（`enable_sudo = true` 或规范化项目目录命中 `sudo_projects`；可用 `ghosthand config path` 查看路径、`ghosthand config open` 打开编辑），项目 `.ghosthand.env`、环境变量与 CLI 参数均无法开启。
- 调用方式：`ghosthand sudo [--cwd DIR] [--timeout SEC] -- /abs/path/to/bin [args...]`，首个命令参数必须是绝对路径（不经过远端用户 Shell 解析字符串）。每次调用在 Windows 交互式桌面弹出审批窗展示真实目标、`cwd`、`argv` 与超时，由用户本人核对并输入密码。默认文本模式下，弹窗打开与批准后 `stderr` 会输出 `[ghosthand] waiting for Windows sudo approval...` 与 `[ghosthand] sudo approved; running remote command...`（`--json` 模式下 `stderr` 保持纯 JSON）。
- 异常恢复：遇到 `process_state=unknown`、`TIMEOUT` 或连接中断时，远端命令可能仍在执行或已完成，必须先用 `stat`/`read`/`ls`/`exec` 只读命令核查实际状态，切勿自动重试提权、写入、`push`、`sync` 或 `job start`。

## 8. Daemon 生命周期与 Windows 沙箱常驻
- 配置热感知：修改 `.ghosthand.env`/`.env`、`config.toml` 或 `~/.ssh/config` 后，下次请求会自动重建对应项目会话；也可手动执行 `ghosthand daemon start|status|reload|stop|run`（`reload` 会重置连接池但保留磁盘上的 `output_id` 缓存；默认空闲 1200 秒自动退出）。
- Windows Job Object 脱离：后台自启动优先尝试 `CREATE_BREAKAWAY_FROM_JOB` 脱离宿主 Job Object 以跨命令保持连接池常驻，被宿主拒绝（`WinError 5`）时自动回退普通后台启动。若宿主沙箱禁止脱离且在每次工具调用结束后强杀子进程组，可提示用户在外部独立终端运行一次 `ghosthand daemon start`（或前台 `ghosthand daemon run`）以复用热会话。
