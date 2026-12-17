# 项目规则（ghosthand）

## 文档加载与适用范围
- 本文件是项目通用规则，纳入版本控制，不绑定特定机器、Agent 宿主、CLI 或技能。
- 开始任务前，先直接检查工作目录是否存在 `AGENTS.local.md`（不依赖宿主自动加载，也不以 Glob、搜索或 git 列表判断，避免被忽略规则过滤）。
- `AGENTS.local.md` 不纳入版本控制，仅补充本机环境与测试主机等操作方式，不得覆盖本文件的安全要求、变更边界和用户约定。

## 项目结构与边界
- 技术栈为 Python >= 3.10（AsyncSSH + MCP），核心代码在 `ghosthand/`，服务入口为 `server.py`，测试在 `tests/`，辅助脚本在 `scripts/`。
- 涉及 MCP 工具签名、返回结构、SSH/WSL 命令拼接或 sudo 交互变更时，同步检查对应测试（如 `tests/test_mcp_server.py`、`tests/test_sudo*.py`、`tests/test_wsl*.py`）及受影响的 `README.md` 说明。
- 涉及 CLI 参数解析、引号/编码/BOM/CRLF、`--stdin`/`--*-b64`/`--argv`/`--shell` 或 PowerShell 调用示例变更时，同步检查 `tests/test_cli.py`、`ghosthand/templates/skill/SKILL.md` 与 `README*.md`，并在 Windows 上分别用 Windows PowerShell 5.1（`powershell.exe -NoProfile`）和 PowerShell 7（`pwsh.exe -NoProfile`）实测关键传参、管道与中文场景，避免仅在 PS7 下通过而破坏 PS 5.1 兼容性。
- `.ghosthand.env`、SSH 私钥与主机配置属于本机敏感文件，仅可在明确需要时读取必要信息，禁止在回复、日志、测试夹具或提交内容中泄露凭据与主机隐私。

## Python 静态检查与格式化
- 使用项目 `.venv` 中的 Python 解释器复现 IDE 诊断，分别核对 Python 编译、Pyright/BasedPyright 类型检查和 Ruff lint 结果。
- 先修复真实的类型问题；对可空字段或联合类型，优先使用符合实际契约的类型收窄与断言，类型转换仅限于已核实的第三方类型声明差异或测试替身边界。
- 若 pytest 动态夹具或 mock 在严格模式下产生大量推断噪声，可仅在受影响的测试文件顶部添加 `# pyright: standard` 保留标准检查，生产代码保持原有检查配置。
- 格式化与 lint 自动修复须保持字符串及测试夹具语义，重点核对协议分隔符、相邻字符串和 shell 命令；NUL 后紧接数字时使用明确的 `\x00` 转义。
- 修改完成后对改动文件重跑静态检查并运行受影响的 pytest 用例；批量格式化时运行全量 pytest。
