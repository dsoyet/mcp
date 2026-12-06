# 维护说明

- 通过 vn.py RPC 查询 Phase 1，MCP 进程不初始化 OMS 或 Gateway。
- 交易默认关闭。逐单确认由受信任的操作员在 MCP 之外完成。未经单独授权，不连接实盘测试或发出任何真实交易指令。
- RPC 只连接受信端点。跨主机使用 SSH 隧道或等效的受控通道。认证配置、真实账户数据和凭据不得进入 Git 或日志。
- MCP 时间戳输出 ISO 8601 UTC。对带时区时间使用 `astimezone`，无来源的 naive 时间输出 `null`。历史请求要求显式时区偏移，持续时间与等待使用单调时钟。验证 UTC、非 UTC 和夏令时行为。
- 使用 `uv sync --locked`、`uv run pytest` 和 `uv run ruff check .` 验证。报告真实执行的结果。
- Git 使用 Codex 项目根目录的 .gitconfig，遵守项目级身份隔离。
