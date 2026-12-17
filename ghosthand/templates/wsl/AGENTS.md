# 本地 WSL 项目协作规则（WSL / ghosthand）

## 运行环境与入口
- 本项目源码与运行环境位于本机 WSL 发行版内的 `REMOTE_PROJECT_ROOT`，当前 Windows 目录仅保存 `.ghosthand.env` 等控制配置，不要将其当作完整代码库。
- 浏览、读写与执行统一通过 `ghosthand` CLI 完成（配合 `ghosthand` Skill，或查看 `ghosthand --help`），项目内优先使用相对 `REMOTE_PROJECT_ROOT` 的 WSL POSIX 路径；默认也支持显式绝对 POSIX 路径（若 `.ghosthand.env` 启用了路径限制，则项目内需用相对路径，显式绝对路径仅允许命中对应白名单根目录），不混用 Windows 路径或 `\\wsl.localhost\...`。
- 若宿主已挂载 `ghosthand` MCP 服务，也可使用等价的 `ssh_*` 工具；部分宿主会延迟加载 MCP 工具，需先在已挂载的 MCP 服务列表中发现。

## 工作约定
- 修改文件前先 `ghosthand read` 取得 `sha256`，再用 `patch` / `write --sha256` 修改；多行、含引号或非 ASCII 内容优先通过 `--stdin-b64`（PowerShell 零临时文件）、`--from-file`、`--edits-file` 或 `--stdin` 传入。
- 构建、测试等长耗时任务使用 `ghosthand job start` 并轮询 `job status`；遇超时、断线或状态不确定时，先只读核查 WSL 内实际状态再决定是否重试。
- 项目位于 `/mnt/*`（DrvFs）时搜索较慢，部分写入可能返回 `ATOMIC_UNSUPPORTED`；后台任务依赖发行版保持运行，`wsl --shutdown` 后会显示为 `lost`。
- 未指定 `WSL_USER` 且发行版默认用户为 `root` 时，普通命令已具备 root 权限，删除、覆盖或系统级变更前须先核实影响范围。

## 安全边界
- 禁止读取、回显、记录或提交 `.ghosthand.env`、`.env` 及其他敏感配置。
- 仅在用户已允许且确需提权时使用 `ghosthand sudo`，每次由用户本人在 Windows 审批窗口核对参数并确认；禁止在命令、参数或对话中传递密码。
