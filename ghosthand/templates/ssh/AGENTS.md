# 远端项目协作规则（SSH / ghosthand）

## 运行环境与入口
- 本项目源码与运行环境位于远端 Linux 主机的 `REMOTE_PROJECT_ROOT`，当前本地目录仅保存 `.ghosthand.env` 等控制配置，不要将其当作完整代码库。
- 浏览、读写与执行统一通过 `ghosthand` CLI 完成（配合 `ghosthand` Skill，或查看 `ghosthand --help`），所有路径均相对 `REMOTE_PROJECT_ROOT` 使用 POSIX 路径。
- 若宿主已挂载 `ghosthand-mcp` MCP 服务，也可使用等价的 `ssh_*` 工具；部分宿主会延迟加载 MCP 工具，需先在已挂载的 MCP 服务列表中发现。

## 工作约定
- 修改文件前先 `ghosthand read` 取得 `sha256`，再用 `patch` / `write --sha256` 修改；多行或含引号的内容通过 `--from-file`、`--edits-file` 或 `--stdin` 传入。
- 构建、测试等长耗时任务使用 `ghosthand job start` 并轮询 `job status`；遇超时、断线或状态不确定时，先只读核查远端状态再决定是否重试。

## 安全边界
- 禁止读取、回显、记录或提交 `.ghosthand.env`、`.env`、私钥与口令等敏感内容。
- 仅在用户已允许且确需提权时使用 `ghosthand sudo`，每次由用户本人在 Windows 审批窗口核对参数并输入密码；禁止在命令、参数或对话中传递密码。
