# 远端项目协作规则（SSH / ghosthand-mcp）

## 运行环境与入口
- 本项目源码与运行环境位于远端 Linux 主机，当前本地目录仅作为控制与配置入口，不要将其当作完整代码库。
- 浏览代码、修改文件与执行命令统一通过 `ghosthand-mcp` 提供的 `ssh_*` 工具完成，所有路径均相对远端 `REMOTE_PROJECT_ROOT` 使用 POSIX 路径。

## 推荐工具链工作流
- 定位文件与代码：优先使用 `ssh_ls` 查看目录、`ssh_search` 搜索关键字。
- 读取代码：使用 `ssh_read_file` 按行区间读取，避免一次性拉取超大文件。
- 修改文件：局部修改优先使用 `ssh_patch_file` 并携带读取得到的 `expected_sha256`；新建或整文件覆写使用 `ssh_write_file`（新建时可设 `create_only=True`）。
- 执行命令与大输出：短时命令使用 `ssh_exec`，输出被截断且返回 `output_id` 时使用 `ssh_output` 分页读取。
- 长耗时任务：构建、测试或持续任务使用 `ssh_job_start` 启动，通过 `ssh_job_status` 轮询日志，必要时用 `ssh_job_kill` 终止；遇超时、断线或状态不确定时，先查询状态再决定是否重试，避免重复启动。

## 安全边界
- 禁止读取、回显、记录或提交 `.ghosthand.env`、`.env`、私钥与口令等敏感内容。
- 仅在已启用 `ssh_sudo_exec` 且确需提权时调用该工具，每次均须人工在 Windows 审批窗口核对参数并确认；禁止在命令、参数或对话中传递密码。
- 若命令或提权调用返回 `process_state=unknown`、超时或连接中断，先通过只读命令核查远端实际状态，再决定后续操作。
