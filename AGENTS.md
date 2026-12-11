# 维护说明

通用规则见 [共享交易工程规范](https://github.com/dsoyet/share/blob/main/standards/trading-development.md)。

- 通过 vn.py RPC 查询 Phase 1，MCP 进程不初始化 OMS 或 Gateway。
- 交易默认关闭。仅从经过校验的 OAuth 主体接收操作权限，确认必须绑定持久预览的摘要和有效期。受信客户端采集用户同意，MCP 核对精确意图。未经单独授权不执行真实交易来测试。
- RPC 只连接受信端点。跨主机使用 SSH 隧道或等效的受控通道。认证配置、真实账户数据和凭据不得进入 Git 或日志。
- MCP 时间戳输出 ISO 8601 UTC。对带时区时间使用 `astimezone`，无来源的 naive 时间输出 `null`。历史请求要求显式时区偏移，持续时间与等待使用单调时钟。验证 UTC、非 UTC 和夏令时行为。
- 使用 `uv sync --locked`、`uv run pytest` 和 `uv run ruff check .` 验证。报告真实执行的结果。
- Git 使用 Codex 项目根目录的 .gitconfig，遵守项目级身份隔离。

## 单用户交易授权

本系统只服务一位 OAuth 用户。实盘策略和停止开关覆盖所有已配置、动态发现真实账户并具备原生报撤能力的 Gateway。禁止新增逐 Gateway 或逐账户实盘开关、静态账户授权名单和重复 OAuth 授权流程。报单和撤单均须核验目标账户，并将 Gateway、账户和操作参数绑定到逐笔确认。保留幂等及审计。
