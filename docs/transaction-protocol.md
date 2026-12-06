# Transaction RPC contract

The deployed Phase 1 revision exposes legacy native mutations to trusted RPC clients. Trading MCP refuses those mutations. The optional `trading_mcp.phase1_guard` module runs inside the Trading Server and provides the contract below. The [Phase 1 patch](../deploy/phase1-rpc.patch) adds its opt-in registration and preserves existing behavior on unconfigured instances.

| RPC | Contract |
| --- | --- |
| get_trading_protocol() | Report version 1, operator_approval=true, durable_request_ids=true and the allowed gateways after enabling server-side restrictions |
| preview_trading_intent(action, payload) | Validate venue, contract, account, native order semantics and limits without submitting. Return valid=true only when the requested action is supported |
| execute_trading_intent(request_id, action, payload, approval) | Verify the configured operator public key, repeat the authorization and risk checks, durably claim the ID before making a single native request, and persist the result |

Approval includes actor, Unix expiration and a base64url Ed25519 signature. The signed message is the compact sorted-key JSON encoding of `["trading-mcp-approval-v1", request_id, actor, action, payload, expires]` using Python's default ASCII escaping. Verify expiry and signatures, and only accept the backend's independently configured key and permissions. Store request ID and payload together, reject a conflicting replay, and never resend a request whose execution is unknown. The backend must remove or enforce equivalent controls on legacy direct mutation RPCs before reporting support.

Valid immediate responses are ACCEPTED or REJECTED with optional vt_orderid and code. `get_trading_operation(request_id, actor)` lets MCP recover a durable response after a network timeout. If both journals still report UNKNOWN, use broker reconciliation. No missing OMS row proves rejection.

Install the same `trading-mcp` package into the Phase 1 environment, apply the patch to the matching Phase 1 source and add `transactional_rpc` to the existing server JSON:

```json
{
  "transactional_rpc": {
    "public_key_file": "/etc/trading/operator-public.pem",
    "accounts": {
      "MOCK": {
        "account": "test-account",
        "symbols": ["DEMO.LOCAL"],
        "max_order_volume": "1",
        "max_order_notional": "100"
      }
    }
  }
}
```

The public key is configured by the Trading Server operator. On an enabled node, legacy send_order and cancel_order RPC calls are rejected by the guard. Native strategy and GUI entry points remain under Phase 1's own policy. The configured account label must identify the single account bound to each gateway; when the gateway exposes its actual account, the guard checks that it matches. Preview enforces the known native contract and limits, and leaves margin and venue-specific execution to the native gateway. The guard accepts priced LIMIT, FAK and FOK requests, with venue support still required. Its notional cap uses native contract multiplier and quote currency without currency conversion. Start with a mock or broker sandbox before enabling a real account.
