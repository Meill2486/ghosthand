# 本地 WSL 项目协作规则（WSL / ghosthand-mcp）

## 运行环境与入口
- 本项目源码与运行环境位于本机 WSL Linux 发行版内，当前 Windows 目录仅作为控制与配置入口，不要将其当作完整代码库。
- 浏览代码、修改文件与执行命令统一通过 `ghosthand-mcp` 提供的 `ssh_*` 工具完成，所有路径均相对 `REMOTE_PROJECT_ROOT` 使用 WSL 内的 POSIX 路径。
- 工具发现与延迟加载：部分宿主对 MCP 采用延迟加载，顶层工具列表中可能不直接展开 `ssh_*`；先检查当前会话已挂载的 MCP 服务列表（服务名可能带前缀或后缀，如 `ghosthand-mcp_*`）并按宿主的 MCP 发现或调用入口加载工具，不要仅因顶层未列出或本地配置文件（如 `mcp_config.json`）未登记就判定服务未启用。

## 推荐工具链工作流
- 定位文件与代码：优先使用 `ssh_ls` 查看目录、`ssh_search` 搜索关键字。
- 读取代码：使用 `ssh_read_file` 按行区间读取，避免一次性拉取超大文件。
- 修改文件：局部修改优先使用 `ssh_patch_file` 并携带读取得到的 `expected_sha256`；新建或整文件覆写使用 `ssh_write_file`（新建时可设 `create_only=True`）。
- 执行命令与大输出：短时命令使用 `ssh_exec`，输出被截断且返回 `output_id` 时使用 `ssh_output` 分页读取。
- 长耗时任务：构建、测试或持续任务使用 `ssh_job_start` 启动，通过 `ssh_job_status` 轮询日志，必要时用 `ssh_job_kill` 终止；遇超时、断线或状态不确定时，先查询状态再决定是否重试，避免重复启动。

## WSL 专属注意事项
- 路径与 DrvFs：始终使用 WSL 内相对 POSIX 路径，不混用 Windows 路径或 `\\wsl.localhost\...`。若项目位于 `/mnt/*`（DrvFs），搜索通常较慢，且部分挂载文件系统不支持硬链或非覆盖原子重命名，新建写入可能返回 `ATOMIC_UNSUPPORTED`。
- 默认 root 审慎原则：若未指定 `WSL_USER` 且发行版默认用户为 `root`，普通工具已具备 root 权限，执行删除、覆盖或系统级变更前须先核实影响范围。
- 后台任务生命周期：`ssh_job_start` 依赖 WSL2 发行版保持运行；当没有活跃 WSL 会话触发空闲休眠，或执行 `wsl --shutdown` / `--terminate` 后，后台任务会终止并在后续查询中显示为 `lost`。

## 安全边界
- 禁止读取、回显、记录或提交 `.ghosthand.env`、`.env` 及其他敏感配置。
- 仅在已启用 `ssh_sudo_exec` 且确需提权审批时调用该工具，每次均须人工在 Windows 审批窗口核对参数并确认；禁止在命令、参数或对话中传递密码。
- 若命令或提权调用返回 `process_state=unknown`、超时或中断，先通过只读命令核查 WSL 内实际状态，再决定是否重试。
