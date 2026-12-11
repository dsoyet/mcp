# Phase 1 对接

审计版本为 [trade e2c0249](https://github.com/dsoyet/trade/commit/e2c0249444dfc2a72c8014ab1376efde8a5fd37e)。

| MCP 能力 | Phase 1 接口或来源 |
| --- | --- |
| 运行状态及网关发现 | `get_server_status()` 的 `gateways`，包含启用状态、同步标记和运行实例 |
| 各 Gateway 的账户、持仓、委托、成交、合约、行情 | `get_gateway_snapshot(name)`。Phase 1 在 EventEngine 上取 OMS 快照并按 Gateway 过滤 |
| 行情订阅 | 原生 `subscribe(SubscribeRequest, gateway_name)`。无返回值，收到 Tick 后才有最新行情 |
| 历史 K 线 | 原生 `query_history(HistoryRequest, gateway_name)`。仅在对应合约标注 `history_data` 时使用 |
| 断线恢复 | 原生 RpcClient 的 REQ 超时后重建；只读查询可重新取快照。实例 ID 变化时分页游标失效 |
| 交易 | Phase 1 有原生 `send_order` 和 `cancel_order`。当前版本缺少逐单授权、服务端事务请求 ID 和统一风险门禁 |

Phase 1 按全局 vt_symbol 缓存合约和 Tick，记录跨 Gateway 的标识冲突。MCP 保留 Gateway 归属并暴露冲突。被上游覆盖的缓存无法由 MCP 重建。

两端应使用一样的 vn.py 版本和 gettext 语言。ZeroMQ REQ/PUB 使用 pickle，跨主机部署通过受信的 SSH 隧道连接回环地址。MCP 不启动 MainEngine、OmsEngine、EventEngine 或本地 Gateway。

默认只读工具可直接连接现有生产节点。交易部署由 Trading Server 注册[确认协议](transaction-protocol.md)，并关闭原生交易直通入口。两端持久化同一请求 ID，超时后从后端记录查找结果。缺少确定的交易所证据时保持未知状态。
