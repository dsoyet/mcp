# 账户与持仓数据状态

`get_accounts` 和 `get_positions` 从 Trading Server 获取查询视图。返回 `live` 表示当前会话已有完整同步，`cached` 表示最近一次已落盘的完整快照，`unavailable` 表示没有可信数据。多网关结果可返回 `mixed`，逐个网关的状态在 `gateways` 中。发生 RPC 或过滤错误时检查 `failures`。

空列表只有在 `sync_complete` 为真时才能作为该查询范围内的完整空结果。历史数据不可用于判断当前可用资金或风险敞口。区分 `recorded_at` 查询时间、`data_at` 数据时间和 `snapshot_at` 落盘时间。分页期间，结果内容或数据来源发生变化会返回 `INVALID_OR_STALE_CURSOR`，请从第一页重新查询。连接旧版 RPC 时沿用原有返回字段和状态值。
