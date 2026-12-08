# Account income tools

Both tools require `account:read` and apply the gateway allowlist to every requested gateway. `get_gateway_capabilities` reports `income_history` support and available sources. The current implementation covers Binance Portfolio Margin USDⓈ-M and Binance Spot wallet and Earn records. IB and CTP report unsupported.

| Parameter | Usage |
| --- | --- |
| `gateway`, `gateways` | One gateway name or an explicit list of up to eight gateways. Supply exactly one of these parameters |
| `account` | Optional account ID returned by `get_accounts` |
| `contract` | Optional unified contract ID, for example `BTCUSDT_SWAP_BINANCE.GLOBAL` |
| `income_type` | Optional original exchange type such as `FUNDING_FEE`, `REALIZED_PNL`, `COMMISSION`, or `TRANSFER` |
| `asset` | Optional currency filter such as `USDT` |
| `product_type`, `product_id`, `original_income_type` | Optional product and original exchange type filters. BFUSD rewards use `product_type="BFUSD"`, `income_type="EARN_REWARD"` |
| `start`, `end` | Inclusive start and exclusive end in ISO 8601 with an offset. Defaults to the latest 24 hours |
| `limit`, `cursor` | History only. Default page size 100, maximum 200. Continue with `next_cursor` and the same filters. Restart pagination if the ledger revision changes |
| `group_by` | Summary only. Combine `contract`, `income_type`, `original_income_type`, `asset`, `account`, `gateway`, `product_type` and `product_id`. Assets remain separate in all summaries |

For per-contract funding totals call `get_income_summary` with `income_type="FUNDING_FEE"` and `group_by=["contract"]`. For net realized trading income leave `income_type` unset and read `net_realized_trading_income` separately for each asset. `income_total` is the signed total of requested ledger movements and can include transfers. Amounts in both tools are decimal strings.

Check `complete_in_scope`, `coverage_intervals`, and `missing_intervals` before treating a total or an empty result as complete. A partially covered query may return records. `live` means the gateway is connected and a locally synchronized record or covered interval is available. `cached` means persisted data is available while disconnected or after a sync failure. `unavailable` means the requested interval has no confirmed coverage or records. The current tail can lag the latest exchange event; use the reported `coverage_end` for an explicit synchronized cutoff. Historical requests may require a later retry after the backend fills gaps.

The `sources` array describes coverage and errors by gateway and source; a `partial` state indicates mixed availability. Summaries additionally return `net_earn_income`, `net_interest_income`, `net_other_income`, and `net_total_income`. The net total combines the four signed income components per original asset, with no conversion. Principal and wallet movements remain visible in detail and `income_total`. These figures represent booked ledger records and omit market valuation changes.
