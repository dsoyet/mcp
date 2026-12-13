# Trading MCP

This is a Phase 1 RPC client. The Trading Server owns gateways, account credentials, OMS caches and native execution.

| Category | Tools |
| --- | --- |
| Status | get_server_status, list_gateways, get_gateway_status, get_gateway_snapshot, get_gateway_capabilities, get_strategy_capabilities |
| Accounts and activity | get_accounts, get_positions, get_orders, get_active_orders, get_order, get_trades |
| [Account income](INCOME-HISTORY.md) | get_income_history, get_income_summary |
| Instruments and quotes | get_contracts, get_contract, search_contracts, get_tick, get_ticks, get_bars |
| Bounded market resources | subscribe_market_data, release_market_data |
| Opt-in persistent history tracking | track_trade_history |
| Opt-in transaction workflow | preview_order, preview_cancel, send_order, cancel_order, get_operation_status |

Query responses identify the OMS cache, observed connection state, synchronization evidence and failed gateways. A present row may be stale while disconnected. An empty unsynchronized cache or missing tick is distinct from confirmed empty data. Account filtering uses IDs attributable to returned rows. A cache row with no attributable account does not imply that account had no activity. Standard pagination is bounded and valid within a server instance, using current snapshots rather than a frozen exchange view. Filter changes or server restarts invalidate cursors.

Set `rpc.language` to match Phase 1, including its locale for enum pickles. MCP emits timestamp values as ISO 8601 UTC. The Gateway and Trading Server identify the source zone of native fields. MCP returns `null` for an unqualified timestamp, including `localtime` from older RPC servers. The legacy `rpc.timezone` config key is accepted for compatibility and no longer assigns an offset to unauthenticated wall-clock values. `market_state.received_at` is Trading Server reception time, and `age_seconds` measures elapsed time since reception. Historical request times must include a numeric offset or `Z`. Present times in the user's timezone at the UI layer.

## Market data and fill coverage

`get_tick` returns the cached tick and its freshness in `market_state`. In read-only mode `permissions.subscribe` defaults to `true`, uses the existing `market:read` grant, and permits a bounded temporary subscription. The Trading Server owns leasing, sharing, release and reconnect behavior. MCP polls for the first valid tick for up to `market_wait_seconds` (default 4), using `market_stale_seconds` (default 60) for freshness. Query results distinguish timeouts, disconnection, stale ticks, and exhausted subscription capacity. A temporary lease is released after the query and also expires server-side. Use `subscribe_market_data` only when the caller needs the lease for subsequent queries. `permissions.subscribe=false` permits cache reads with no subscription side effects.

`get_bars` accepts `MINUTE`, `HOUR`, and `DAILY` for Binance Portfolio, ISO timestamps with offsets, and a page size up to 200. Each query is bounded to 31 days, with a tighter limit of 8,000 minutes for minute data. Split larger ranges into adjacent requests. `data_state=empty` means a successful empty query. Gateway capability, invalid requests, upstream errors and timeout use explicit error codes.

`get_trades` returns scoped reconciliation evidence under `trade_history`, including tracked and synchronized contracts, coverage start, last successful reconciliation, and errors. `complete_in_scope` refers to the coverage reported by the upstream, which for Portfolio is the initial 24-hour window per tracked contract followed by cursor-based reconciliation. `track_trade_history` changes durable Trading Server state and is disabled by default. The query tools do not expand the tracking scope.

## Transaction lifecycle

The configured OAuth client grants independent preview, submit and cancel scopes. Use get_trading_permissions to inspect the effective scopes, global stop state, and native readiness for the connected account. preview_order and preview_cancel return the exact normalized intent, a request ID, digest and expiry. The trusted client prompts the user and calls send_order or cancel_order with the same preview ID, digest and confirm=true only after consent. A different order requires a new preview.

get_operation_status reads the durable operation record. An unknown result is reconciled with broker evidence under the same ID. The service does not resend it. Native execution rules, limits and cancellation permissions are enforced by the broker adapter. See the [transaction protocol](../../docs/transaction-protocol.md).
