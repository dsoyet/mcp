# Trading MCP

This is a Phase 1 RPC client. The Trading Server owns gateways, account credentials, OMS caches and native execution.

| Category | Tools |
| --- | --- |
| Status | get_server_status, list_gateways, get_gateway_status, get_gateway_snapshot, get_gateway_capabilities |
| Accounts and activity | get_accounts, get_positions, get_orders, get_active_orders, get_order, get_trades |
| Instruments and quotes | get_contracts, get_contract, search_contracts, get_tick, get_ticks, get_bars |
| Opt-in subscription | subscribe_market_data |
| Opt-in transaction workflow | preview_order, preview_cancel, send_order, cancel_order, get_operation_status |

Query responses identify the OMS cache, observed connection state, synchronization evidence and failed gateways. A present row may be stale while disconnected. An empty unsynchronized cache or missing tick is distinct from confirmed empty data. Account filtering uses IDs attributable to returned rows. A cache row with no attributable account does not imply that account had no activity. Standard pagination is bounded and valid within a server instance, using current snapshots rather than a frozen exchange view. Filter changes or server restarts invalidate cursors.

The Phase 1 default vn.py language is deployment-dependent. Set `rpc.language` to match the server, including its locale for enum pickles. `rpc.timezone` specifies the source timezone for any naive vn.py timestamps.

## Transaction lifecycle

Read-only mode omits transaction tools. The guarded workflow requires an explicitly configured Gateway, account and symbol allowlist and positive order limits. Use the [Phase 1 compatibility patch and transaction protocol](../../docs/transaction-protocol.md) on a compatible backend. An unpatched Phase 1 is rejected before execution.

An operator uses `trading-mcp --config CONFIG show REQUEST_ID` to inspect the exact intent, then `trading-mcp --config CONFIG approve REQUEST_ID --digest DIGEST --signing-key FILE`. Run these through the operator account with authorized access to the private state database and Ed25519 signing key. The key is not configured in MCP or delivered by an MCP tool. A request times out as UNKNOWN and is not submitted automatically again. ACCEPTED means the backend received the request, not that an order filled.
